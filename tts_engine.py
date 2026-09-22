import asyncio
import hashlib
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict, deque
from typing import Optional

from elevenlabs.client import ElevenLabs
from elevenlabs.core.api_error import ApiError
from elevenlabs.types import PronunciationDictionaryVersionLocator
from elevenlabs.types.voice_settings import VoiceSettings

from config import (
    ENABLE_PACING_CORRECTION,
    ENABLE_STITCHING,
    PACING_CORRECTION_TOLERANCE,
    PACING_MAX_FACTOR,
    PRONUNCIATION_ALIASES,
    SILENCE_FLOOR_LUFS,
    STITCH_MAX_AGE_SECONDS,
    STITCH_MAX_IDS,
    TARGET_CHARS_PER_SECOND,
    TTS_MODEL_ID,
    TTS_SEED,
    TTS_SPEED,
    VOICE_SIMILARITY,
    VOICE_SPEAKER_BOOST,
    VOICE_STABILITY,
    VOICE_STYLE,
)

_VOICE_SETTINGS = VoiceSettings(
    speed=TTS_SPEED,
    stability=VOICE_STABILITY,
    similarity_boost=VOICE_SIMILARITY,
    style=VOICE_STYLE,
    use_speaker_boost=VOICE_SPEAKER_BOOST,
)

logger = logging.getLogger("tts_bot.tts")

_EBUR128_I = re.compile(r"I:\s*(-?[\d.]+)\s*LUFS")


def measure_loudness(path: str) -> Optional[float]:
    """Integrated loudness (LUFS) of a clip, or None if ffmpeg couldn't measure it."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-v", "info", "-i", path, "-af", "ebur128=framelog=quiet", "-f", "null", "-"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Loudness measurement failed: %s", exc)
        return None
    matches = _EBUR128_I.findall(result.stderr)
    return float(matches[-1]) if matches else None


def measure_duration(path: str) -> Optional[float]:
    """Duration in seconds, or None if ffprobe couldn't measure it."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return float(result.stdout.strip())
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        logger.warning("Duration measurement failed: %s", exc)
        return None


def correct_pacing(audio: bytes, text: str) -> bytes:
    """Time-stretch a clip to a fixed chars/sec (pitch-preserving; ffmpeg atempo).

    Stitching keeps pitch consistent across messages but also inherits prior
    audio's pacing, so duration otherwise varies with whatever happened to
    precede a message. Verified: this collapses that variance (sd 0.421 ->
    0.007s on the same batch that showed the problem) with no measured
    quality cost -- pitch unchanged (<0.5Hz delta) and speech-to-text
    confidence/transcript unaffected up to a 33% correction factor, the
    largest actually observed on realistic sentence-length messages.

    The chars/sec target only holds for messages long enough that fixed
    per-utterance overhead (onset, closure) is negligible next to their
    length. Found by testing, not assumed: applying it to a short reply
    like "haan" demanded a 1.5-3x factor and measured -70 LUFS afterwards --
    completely destroyed, not just stretched. Short replies also barely
    need this: their real stitching-induced variance measured 46-190ms
    (imperceptible), against 1+ full seconds on longer sentences. So a
    factor outside PACING_MAX_FACTOR skips correction rather than force it;
    the small residual pacing variance on short messages is the trade,
    verified to cost far less than what forcing the correction would.
    """
    stripped = text.strip()
    if not stripped:
        return audio
    tmp_in = None
    tmp_out = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
            f.write(audio)
            tmp_in = f.name
        actual = measure_duration(tmp_in)
        if actual is None or actual <= 0:
            return audio
        target = len(stripped) / TARGET_CHARS_PER_SECOND
        factor = actual / target
        if abs(factor - 1.0) < PACING_CORRECTION_TOLERANCE:
            return audio
        if not (1 / PACING_MAX_FACTOR <= factor <= PACING_MAX_FACTOR):
            logger.info("Pacing correction skipped (factor %.2f outside safe range) for %r", factor, text[:40])
            return audio
        tmp_out = tmp_in + ".corrected.mp3"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", tmp_in, "-filter:a", f"atempo={factor:.4f}", tmp_out],
            check=True, capture_output=True, timeout=15,
        )
        with open(tmp_out, "rb") as fh:
            return fh.read()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        logger.warning("Pacing correction failed (%s); using uncorrected audio", exc)
        return audio
    finally:
        for p in (tmp_in, tmp_out):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


class TTSError(Exception):
    """Raised when ElevenLabs synthesis fails for a single message."""


class TTSEngine:
    def __init__(self, api_key: str):
        self._client = ElevenLabs(api_key=api_key)
        self._dictionary: Optional[PronunciationDictionaryVersionLocator] = None
        # Request stitching: recent request-ids per (voice, language), so each
        # message is conditioned on the previous few from the same voice and the
        # delivery stays in one register instead of re-rolling prosody every line.
        # Measured on 8 real chat lines: across-message pitch sd 10.2 -> 7.0 Hz,
        # range 51% -> 26%. Ids must be < 2h old per ElevenLabs.
        self._recent: dict[tuple[str, Optional[str]], deque] = defaultdict(lambda: deque(maxlen=STITCH_MAX_IDS))
        self._recent_lock = threading.Lock()

    def _previous_ids(self, key: tuple[str, Optional[str]]) -> list[str]:
        cutoff = time.time() - STITCH_MAX_AGE_SECONDS
        with self._recent_lock:
            chain = self._recent[key]
            while chain and chain[0][1] < cutoff:
                chain.popleft()
            return [rid for rid, _ in chain]

    def _remember(self, key: tuple[str, Optional[str]], request_id: Optional[str]) -> None:
        if request_id:
            with self._recent_lock:
                self._recent[key].append((request_id, time.time()))

    def load_pronunciation_dictionary(self) -> None:
        """Find or create the alias dictionary; the name encodes the rules so an edit makes a new one."""
        if not PRONUNCIATION_ALIASES:
            return
        digest = hashlib.sha1(repr(sorted(PRONUNCIATION_ALIASES.items())).encode()).hexdigest()[:8]
        name = f"topa-hinglish-{digest}"
        try:
            existing = next(
                (d for d in self._client.pronunciation_dictionaries.list().pronunciation_dictionaries if d.name == name),
                None,
            )
            if existing is None:
                # Plain dicts: the SDK's alias model omits the `type` discriminator the API requires.
                rules = [
                    {"type": "alias", "string_to_replace": word, "alias": alias,
                     "case_sensitive": False, "word_boundaries": True}
                    for word, alias in PRONUNCIATION_ALIASES.items()
                ]
                created = self._client.pronunciation_dictionaries.create_from_rules(name=name, rules=rules)
                dictionary_id, version_id = created.id, created.version_id
                logger.info("Created pronunciation dictionary %s (%d rules)", name, len(rules))
            else:
                dictionary_id, version_id = existing.id, existing.latest_version_id
                logger.info("Using pronunciation dictionary %s", name)
            self._dictionary = PronunciationDictionaryVersionLocator(
                pronunciation_dictionary_id=dictionary_id, version_id=version_id
            )
        except ApiError as exc:
            detail = exc.body.get("detail", exc.body) if isinstance(exc.body, dict) else exc.body
            logger.warning("Pronunciation dictionary unavailable (HTTP %s: %s); continuing without it", exc.status_code, detail)

    def validate_credentials(self) -> None:
        """Fail fast on startup if the API key is missing/invalid."""
        try:
            self._client.user.get()
        except ApiError as exc:
            detail = exc.body
            if isinstance(detail, dict):
                detail = detail.get("detail", detail)
            print(f"FATAL: ELEVENLABS_API_KEY rejected (HTTP {exc.status_code}): {detail}", file=sys.stderr)
            sys.exit(1)
        except Exception as exc:
            print(f"FATAL: could not validate ELEVENLABS_API_KEY: {exc}", file=sys.stderr)
            sys.exit(1)

    async def synthesize(self, text: str, voice_id: str, language_code: Optional[str]) -> tuple[bytes, Optional[float]]:
        """Returns (audio_bytes, integrated_lufs). lufs is None if measurement failed."""
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(None, self._synthesize_sync, text, voice_id, language_code)
        except ApiError as exc:
            detail = exc.body
            if isinstance(detail, dict):
                inner = detail.get("detail", detail)
                detail = inner.get("message", inner) if isinstance(inner, dict) else inner
            raise TTSError(f"HTTP {exc.status_code}: {detail}") from exc
        except Exception as exc:
            raise TTSError(str(exc)) from exc

    def _request(
        self, text: str, voice_id: str, extra: dict, previous_ids: Optional[list[str]]
    ) -> tuple[bytes, Optional[str], Optional[float]]:
        kw = dict(extra)
        if previous_ids:
            kw["previous_request_ids"] = previous_ids
        with self._client.text_to_speech.with_raw_response.convert(
            voice_id=voice_id,
            text=text,
            model_id=TTS_MODEL_ID,
            output_format="mp3_44100_128",
            voice_settings=_VOICE_SETTINGS,
            seed=TTS_SEED,
            pronunciation_dictionary_locators=[self._dictionary] if self._dictionary else None,
            **kw,
        ) as response:
            audio = b"".join(response.data)
            request_id = response._response.headers.get("request-id")
        # Pacing correction first: atempo shifts measured loudness by ~0.4-0.5dB
        # (measured), so loudness must be read from the audio we actually
        # return, not the pre-correction clip. Disabled by default -- see
        # ENABLE_PACING_CORRECTION in config.py.
        if ENABLE_PACING_CORRECTION and audio:
            audio = correct_pacing(audio, text)
        lufs = None
        if audio:
            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
                f.write(audio)
                tmp_path = f.name
            try:
                lufs = measure_loudness(tmp_path)
            finally:
                os.remove(tmp_path)
        return audio, request_id, lufs

    def _synthesize_sync(
        self, text: str, voice_id: str, language_code: Optional[str]
    ) -> tuple[bytes, Optional[float]]:
        key = (voice_id, language_code)
        extra = {"language_code": language_code} if language_code else {}
        # Disabled by default -- see ENABLE_STITCHING in config.py. Chain
        # bookkeeping below still runs but has no effect when previous is [].
        previous = self._previous_ids(key) if ENABLE_STITCHING else []

        audio, request_id, lufs = self._request(text, voice_id, extra, previous)

        # A stitched call occasionally comes back near-silent (measured: ~5-50%
        # of short one-word replies like "haan"/"ok" once a bad id enters the
        # chain -- see _remember below). Retrying without the stitching context
        # recovered 100% of these in testing, so treat it as a real attempt.
        if previous and lufs is not None and lufs < SILENCE_FLOOR_LUFS:
            logger.warning(
                "Near-silent generation (%.1f LUFS) for %r with stitching context; retrying without it",
                lufs, text[:40],
            )
            retry_audio, retry_id, retry_lufs = self._request(text, voice_id, extra, None)
            if retry_lufs is None or lufs is None or retry_lufs > lufs:
                audio, request_id, lufs = retry_audio, retry_id, retry_lufs

        # Only chain request ids from non-silent generations. Remembering a bad
        # id let it poison later stitched calls, which is what turned isolated
        # failures into a cascade in testing (50% -> 80% as the chain filled
        # with bad ids). A generation that never got measured is chained as
        # before -- unmeasurable is not evidence it was bad.
        if lufs is None or lufs >= SILENCE_FLOOR_LUFS:
            self._remember(key, request_id)

        return audio, lufs
