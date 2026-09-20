import asyncio
import hashlib
import logging
import sys
from typing import Optional

from elevenlabs.client import ElevenLabs
from elevenlabs.core.api_error import ApiError
from elevenlabs.types import PronunciationDictionaryVersionLocator
from elevenlabs.types.voice_settings import VoiceSettings

from config import (
    PRONUNCIATION_ALIASES,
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


class TTSError(Exception):
    """Raised when ElevenLabs synthesis fails for a single message."""


class TTSEngine:
    def __init__(self, api_key: str):
        self._client = ElevenLabs(api_key=api_key)
        self._dictionary: Optional[PronunciationDictionaryVersionLocator] = None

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

    async def synthesize(self, text: str, voice_id: str, language_code: Optional[str]) -> bytes:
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

    def _synthesize_sync(self, text: str, voice_id: str, language_code: Optional[str]) -> bytes:
        extra = {"language_code": language_code} if language_code else {}
        audio_chunks = self._client.text_to_speech.convert(
            voice_id=voice_id,
            text=text,
            model_id=TTS_MODEL_ID,
            output_format="mp3_44100_128",
            voice_settings=_VOICE_SETTINGS,
            seed=TTS_SEED,
            pronunciation_dictionary_locators=[self._dictionary] if self._dictionary else None,
            **extra,
        )
        return b"".join(audio_chunks)
