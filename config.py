import os
import sys
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()

MAX_MESSAGE_LENGTH = 500

TTS_MODEL_ID = "eleven_flash_v2_5"

# One voice per gender, both used for every language: Flash v2.5 is multilingual,
# so the same voice reads English and Hindi. Both verified by real synthesis in
# both languages (transcribed back word-for-word). Male is Aakash Aryan, a
# Voice Library voice: Hindi-native and Hindi-verified on Flash v2.5; English
# isn't in its verified list but transcribed exactly in testing. Keys stay
# "male"/"female" so saved /setvoice prefs keep resolving across voice swaps.
# Rudra (the previous male voice) is kept as a third choice for comparison.
VOICES: dict[str, tuple[str, str]] = {
    # key: (voice_id, label)
    "male": ("N2al4jd45e882svx17SU", "Aakash (Male)"),
    "rudra": ("ypnkIsDASPgHZuanrF0q", "Rudra (Male)"),
    "female": ("1qEiC6qsybMkmnNdVMbK", "Monika Sogam (Female)"),
}
DEFAULT_VOICE = "male"

# A/B tested on romanised Hindi: forcing "hi" beat auto-detect, so the language
# is always sent explicitly. Hindi is the default because that's what the
# server mostly types; English speakers pick it via /setvoice.
LANGUAGES = {"hi": "hi", "en": "en"}
LANGUAGE_LABELS = {"hi": "Hindi", "en": "English"}
DEFAULT_LANGUAGE = "hi"

PREFS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prefs.json")
# Set on Render (internal Key Value URL) so /setvoice survives deploys; unset locally.
REDIS_URL = os.getenv("REDIS_URL", "").strip() or None

# Measured on the long-message sample: stability 0.5 cut run-to-run duration
# variance from 1.63s to 0.79s at a cost of ~0.5 LU of expressiveness. Higher
# values (0.75) went noticeably flat, lower (0.3) were erratic.
VOICE_STABILITY = 0.5
VOICE_SIMILARITY = 0.75
VOICE_STYLE = 0.0
VOICE_SPEAKER_BOOST = True

# Measured on identical repeated input: without a seed, pitch spread varied
# 33-55 Hz and duration +/-0.23s between takes; with a fixed seed every take
# matched to 0.01s / 0.1 Hz (waveform correlation 0.999). Any constant works.
TTS_SEED = 42

# Alias respellings for Hinglish words Flash v2.5 mispronounces. Flash v2.5
# only honours alias rules (phoneme/IPA rules need flash_v2 or v3), so these
# are spellings that were transcribed correctly from real output. Only words
# with before/after transcript evidence belong here.
PRONUNCIATION_ALIASES = {
    "faltu": "faaltoo",   # was read "phal-too"; this gives फालतू in both modes
    "gaadi": "gaari",     # was read with a dental d; this gives गाड़ी in both modes
}

# Request stitching (previous_request_ids): ElevenLabs' mechanism for keeping
# consecutive generations in the same prosodic register. API caps at 3 ids and
# ignores ids older than 2 hours; expire ours a little earlier.
STITCH_MAX_IDS = 3
STITCH_MAX_AGE_SECONDS = 100 * 60

# Turned off for stability on the live bot: stitching bought pitch consistency
# but cost pacing determinism, and the pacing-correction fix for that had its
# own real residual (short/awkward-length messages can still land outside
# PACING_MAX_FACTOR and skip correction -- see the "welcome heet." case in
# commit dad239c). Neither lever is worth carrying on a live bot. Code for
# both stays in place, gated by these flags, so either can be revisited later
# without re-deriving it.
ENABLE_STITCHING = False
ENABLE_PACING_CORRECTION = False

# Re-announce the same speaker after this much silence; context is lost by then.
REANNOUNCE_AFTER_SECONDS = 60

# A live 1006 voice-socket drop was re-established by discord.py in 5s; the old
# handler killed the queue at 0s and left the bot mute until someone re-ran /join.
VOICE_RECONNECT_GRACE_SECONDS = 15

# If the API quota runs out mid-chat, post one notice per window, not one per message.
ERROR_NOTICE_COOLDOWN_SECONDS = 60

def _load_float(name: str, default: str, low: float, high: float) -> float:
    raw = os.getenv(name, default).strip()
    try:
        value = float(raw)
    except ValueError:
        print(f"FATAL: {name} must be a number, got {raw!r}.", file=sys.stderr)
        sys.exit(1)
    if not low <= value <= high:
        print(f"FATAL: {name} must be between {low} and {high}, got {value}.", file=sys.stderr)
        sys.exit(1)
    return value


# Flash v2.5 delivers ~20 chars/sec at speed 1.0 and reads as rushed; the Google
# TTS bot this replaces ran at ~12-15. 0.8 lands closest. ElevenLabs accepts 0.7-1.2.
TTS_SPEED = _load_float("ELEVENLABS_SPEED", "0.8", 0.7, 1.2)

# Raw ElevenLabs output measures -17 to -25 LUFS and varies between generations,
# so each clip is measured and gain-matched to this target before playback.
TTS_LOUDNESS_LUFS = _load_float("TTS_LOUDNESS_LUFS", "-16", -35.0, -5.0)

# Static gain preserves dynamics; dynamic normalisation flattened long messages
# (loudness range 6.2 -> 3.4) and amplified near-silent clips into static.
MAX_GAIN_DB = 15.0

# Emoji-only messages synthesise to roughly -70 LUFS. Anything below this has no
# speech in it, so it is dropped rather than amplified into audible noise.
SILENCE_FLOOR_LUFS = -40.0

# Cap pending messages so a paste-bomb can't leave the bot talking for minutes.
MAX_QUEUED_MESSAGES = 10

# Request stitching (previous_request_ids) buys pitch consistency (measured:
# across-message F0 sd 10.2 -> 7.0 Hz) but makes duration vary +/-16% (up to
# 33% swing observed) with unrelated preceding messages, since it also
# conditions on prior audio's pacing, not just pitch. Tried previous_text (a
# documented, audio-free alternative) instead: it gave NO pitch benefit
# (12.0 Hz, worse than no stitching's 10.2) while still leaving real speed
# variance, so it isn't used. This corrects pacing after the fact instead:
# every clip is time-stretched (ffmpeg atempo, which preserves pitch) to a
# fixed chars/sec, so stitching's pitch win is kept without its pacing cost.
# Verified: duration sd 0.421 -> 0.007s; F0 unchanged (<0.5Hz delta); speech-
# to-text confidence and transcript unaffected up to a 33% correction factor.
TARGET_CHARS_PER_SECOND = _load_float("TARGET_CHARS_PER_SECOND", "14.4", 8.0, 22.0)

# Skip the extra ffmpeg pass when a clip is already close enough to target;
# atempo below ~3% is inaudible anyway.
PACING_CORRECTION_TOLERANCE = 0.03

# Skip correction entirely when the needed factor is more extreme than this.
# Real 52-char-sentence swings (0.75-1.33x) measured clean via transcription;
# short replies ("haan") needing 1.5-3x measured -70 LUFS -- destroyed, not
# stretched. 1.4 keeps the validated range with a little margin.
PACING_MAX_FACTOR = 1.4


@dataclass
class Settings:
    discord_token: str
    elevenlabs_api_key: str


def load_settings() -> Settings:
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    api_key = os.getenv("ELEVENLABS_API_KEY", "").strip()

    missing = []
    if not token:
        missing.append("DISCORD_BOT_TOKEN")
    if not api_key:
        missing.append("ELEVENLABS_API_KEY")

    if missing:
        print(
            f"FATAL: missing required environment variable(s): {', '.join(missing)}. "
            f"Create a .env file (see .env.example) and set them before starting the bot.",
            file=sys.stderr,
        )
        sys.exit(1)

    return Settings(discord_token=token, elevenlabs_api_key=api_key)
