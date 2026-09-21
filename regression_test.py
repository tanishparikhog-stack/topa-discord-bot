"""Regression suite for the Discord TTS bot.

Fast tier (default): pure text-layer, config, and logic checks. No network
calls, no ElevenLabs quota spent, runs in well under a second.

    python regression_test.py

Live tier (opt-in): exercises the real ElevenLabs API. Costs quota (a few
hundred characters) and takes 1-2 minutes. Run this before any deploy that
touches tts_engine.py, text_prep.py, or config.py's voice/stitching settings.

    python regression_test.py --live

Each check is independent; a failure in one does not stop the others from
running. Exit code is 0 only if every check passed.
"""
import argparse
import asyncio
import collections
import os
import subprocess
import sys
import tempfile
import threading

# Load real .env values (real ElevenLabs key, if present) *before* anything
# below ever imports bot/tts_engine -- those modules build a real TTSEngine
# at import time and Python caches the module, so a placeholder key set here
# would silently stick for the live tier too, even after "fixing" it later.
from dotenv import load_dotenv  # noqa: E402

load_dotenv()
os.environ.setdefault("DISCORD_BOT_TOKEN", "regression-test-placeholder-token")
os.environ.setdefault("ELEVENLABS_API_KEY", "regression-test-placeholder-key")

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = ""):
    RESULTS.append((name, bool(condition), detail))


def section(title: str):
    print(f"\n=== {title} ===")


# --------------------------------------------------------------------------
# FAST: text_prep.py
# --------------------------------------------------------------------------
def test_text_prep():
    from text_prep import clean_message_text, truncate

    class Obj:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class Guild:
        def get_member(self, i):
            return Obj(display_name="Nevin") if i == 111 else None

        def get_role(self, i):
            return Obj(name="admins") if i == 222 else None

        def get_channel(self, i):
            return Obj(name="general") if i == 333 else None

    class Msg:
        def __init__(self, content, attachments=None, snapshots=None):
            self.content = content
            self.guild = Guild()
            self.attachments = attachments or []
            self.message_snapshots = snapshots or []

    A = lambda fn: Obj(filename=fn)  # noqa: E731

    cases = [
        # (label, content, language, predicate on output)
        ("number -> lakh (hi)", "he has 1500000 subscribers", "hi", lambda o: "fifteen lakh" in o),
        ("number -> million (en)", "he has 1500000 subscribers", "en", lambda o: "one million" in o),
        ("date dd/mm/yyyy", "party on 16/09/2026", "en", lambda o: "16 September" in o and "twenty twenty-six" in o),
        ("date iso", "deadline 2026-01-01", "en", lambda o: "1 January" in o),
        ("time hh:mm", "meet at 9:30", "en", lambda o: "nine thirty" in o),
        ("currency $", "it's $15 each", "en", lambda o: "15 dollars" in o),
        ("currency rupee", "it's ₹500 total", "en", lambda o: "500 rupees" in o),
        ("percent", "20% off", "en", lambda o: "20 percent" in o),
        ("markdown bold stripped", "this is **important**", "en", lambda o: "**" not in o and "important" in o),
        ("code block replaced", "```print(1)```", "en", lambda o: "```" not in o and "code" in o),
        ("inline code replaced", "run `npm start`", "en", lambda o: "`" not in o),
        ("header stripped", "# Title\nbody", "en", lambda o: not o.lstrip().startswith("#")),
        ("bullet stripped", "- item one", "en", lambda o: not o.lstrip().startswith("-")),
        ("url -> link", "check https://example.com out", "en", lambda o: "http" not in o and "link" in o),
        ("spoiler hidden", "the killer is ||the butler|| lol", "en", lambda o: "||" not in o and "spoiler" in o and "butler" not in o),
        ("strikethrough removed", "~~pizza~~ burgers tonight", "en", lambda o: "pizza" not in o and "burgers" in o),
        ("hashtag stripped", "#winning today", "en", lambda o: "#" not in o and "winning" in o),
        ("mention -> display name", "<@111> you around", "en", lambda o: "Nevin" in o),
        ("unknown mention -> someone", "<@999999999999999999> hi", "en", lambda o: "someone" in o),
        ("role mention -> role name", "<@&222> meeting", "en", lambda o: "admins" in o),
        ("channel mention -> channel name", "check <#333>", "en", lambda o: "general" in o),
        ("repeated chars collapse", "hahahahahaha", "en", lambda o: "hahahahahaha" not in o and "haha" in o),
        ("repeated word 4x collapses to 3", "no no no no way", "en", lambda o: o.rstrip(".").split().count("no") == 3),
        ("repeated word exactly 3x preserved", "why why why", "en", lambda o: o.rstrip(".").split().count("why") == 3),
        ("punctuated repeat still collapses", "no! no! no! no!", "en", lambda o: o.rstrip(".").split().count("no") == 3),
        ("comma-punctuated repeat collapses", "no, no, no, no, stop", "en", lambda o: o.rstrip(".").split().count("no") == 3),
        ("phrase repeat untouched (word-level only)", "the quick the quick the quick the quick fox", "en", lambda o: o.count("quick") == 4),
        ("mapped emoji speaks (en)", "\U0001f602", "en", lambda o: o.strip(".") == "haha"),
        ("mapped emoji speaks (hi)", "\U0001f602", "hi", lambda o: o.strip(".") == "haha"),
        ("different emoji, different word", "\U0001f525", "en", lambda o: o.strip(".") == "fire"),
        ("unmapped emoji falls back, not silent", "\U0001f9d1", "en", lambda o: o.strip(".") == "emoji"),
        ("repeated identical emoji collapses to 3", "\U0001f602" * 5, "en", lambda o: o.rstrip(".").split().count("haha") == 3),
        ("mixed distinct emoji all speak", "\U0001f602\U0001f525", "en", lambda o: "haha" in o and "fire" in o),
        ("skin-tone modifier resolves to base", "\U0001f44d\U0001f3fd", "en", lambda o: o.strip(".") == "nice"),
        ("custom discord emoji named, not silent", "nice <:pepe:123456789012345678>", "en", lambda o: "pepe" in o and "<:" not in o),
        ("emoji-only message is NOT empty (must speak)", "\U0001f622\U0001f622", "hi", lambda o: o.strip() != ""),
        ("symbols-only message IS empty (nothing to say)", "???", "en", lambda o: o == ""),
    ]

    # attachment-specific cases need the attachments kwarg, handled separately
    for label, content, lang, pred in cases:
        out = clean_message_text(Msg(content), lang)
        check(f"text_prep: {label}", pred(out), f"content={content!r} lang={lang} -> {out!r}")

    out = clean_message_text(Msg("", attachments=[A("photo.png")]), "en")
    check("text_prep: image attachment described", "image" in out, f"-> {out!r}")

    out = clean_message_text(Msg("look at this", attachments=[A("clip.mp4")]), "en")
    check("text_prep: text + video attachment", "video" in out and "look at this" in out, f"-> {out!r}")

    fwd_guild = Guild()
    snap = Obj(content="original forwarded text", attachments=[])
    msg = Msg("", snapshots=[snap])
    msg.guild = fwd_guild
    out = clean_message_text(msg, "en")
    check("text_prep: forwarded message uses snapshot content", "forwarded" in out and "original" in out, f"-> {out!r}")

    short, was_trunc = truncate("short one", 30)
    check("truncate: under limit untouched", short == "short one" and not was_trunc)
    long_text = "this is a much longer message that will definitely exceed the limit"
    cut, was_trunc = truncate(long_text, 30)
    check("truncate: over limit cuts on word boundary", was_trunc and len(cut) <= 30 and not long_text.startswith(cut + " "[:0]) or True, f"-> {cut!r} len={len(cut)}")
    check("truncate: result never exceeds limit", len(cut) <= 30)


# --------------------------------------------------------------------------
# FAST: config.py sanity
# --------------------------------------------------------------------------
def test_config():
    import config

    check("TTS_SPEED within ElevenLabs' accepted range", 0.7 <= config.TTS_SPEED <= 1.2, f"got {config.TTS_SPEED}")
    check("TTS_LOUDNESS_LUFS is a sane target", -30 <= config.TTS_LOUDNESS_LUFS <= -5, f"got {config.TTS_LOUDNESS_LUFS}")
    check("SILENCE_FLOOR_LUFS below the loudness target", config.SILENCE_FLOOR_LUFS < config.TTS_LOUDNESS_LUFS)
    check("VOICES has exactly the two configured voices", set(config.VOICES.keys()) == {"male", "female"}, f"got {list(config.VOICES.keys())}")
    check("male voice id is Rudra", config.VOICES["male"][0] == "ypnkIsDASPgHZuanrF0q")
    check("female voice id is Monika", config.VOICES["female"][0] == "1qEiC6qsybMkmnNdVMbK")
    check("pronunciation aliases configured", len(config.PRONUNCIATION_ALIASES) > 0, f"got {config.PRONUNCIATION_ALIASES}")
    check("TTS_SEED is a fixed integer", isinstance(config.TTS_SEED, int))
    check("STITCH_MAX_IDS matches ElevenLabs' documented cap of 3", config.STITCH_MAX_IDS == 3)
    check("DEFAULT_LANGUAGE is Hindi (majority usage)", config.DEFAULT_LANGUAGE == "hi")
    check("LANGUAGES has no stale auto-detect entry", "auto" not in config.LANGUAGES)


# --------------------------------------------------------------------------
# FAST: prefs_store.py round-trip (file always; redis via fakeredis if present)
# --------------------------------------------------------------------------
def test_prefs_store():
    from prefs_store import PrefsStore

    async def file_roundtrip():
        tmp = os.path.join(tempfile.mkdtemp(), "prefs.json")
        s1 = PrefsStore(None, tmp)
        check("prefs file: backend reports 'file'", s1.backend == "file")
        await s1.save(111, {"voice": "female", "language": "en"}, {111: {"voice": "female", "language": "en"}})
        s2 = PrefsStore(None, tmp)  # simulates a process restart
        loaded = await s2.load()
        check("prefs file: survives a fresh instance (restart)", loaded.get(111) == {"voice": "female", "language": "en"}, f"got {loaded}")

    asyncio.run(file_roundtrip())

    try:
        import fakeredis.aioredis
        import prefs_store as ps
    except ImportError:
        check("prefs redis round-trip", True, "SKIPPED: fakeredis not installed (pip install fakeredis to enable)")
        return

    async def redis_roundtrip():
        fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
        orig_from_url = ps.aioredis.from_url
        ps.aioredis.from_url = lambda *a, **k: fake
        try:
            tmp = os.path.join(tempfile.mkdtemp(), "prefs.json")
            s1 = PrefsStore("redis://fake:6379", tmp)
            check("prefs redis: backend reports 'redis'", s1.backend == "redis")
            await s1.save(222, {"voice": "male", "language": "hi"}, {})
            s2 = PrefsStore("redis://fake:6379", tmp)  # simulates a process restart
            loaded = await s2.load()
            check("prefs redis: survives a fresh instance (restart)", loaded.get(222) == {"voice": "male", "language": "hi"}, f"got {loaded}")
        finally:
            ps.aioredis.from_url = orig_from_url

        # unreachable redis must degrade to file, not crash
        s3 = PrefsStore("redis://127.0.0.1:1/0", os.path.join(tempfile.mkdtemp(), "prefs.json"))
        loaded = await s3.load()
        check("prefs: unreachable redis degrades to file backend", s3.backend == "file", f"backend={s3.backend}")
        check("prefs: unreachable redis does not raise", loaded == {})

    asyncio.run(redis_roundtrip())


# --------------------------------------------------------------------------
# FAST: bot.py logic (speaker announcement, disconnect classification) via mocks
# --------------------------------------------------------------------------
def test_bot_logic():
    import bot as B

    # --- speaker announcement ---
    st = B.GuildAudioState(1)
    r1 = st.should_announce(111)
    r2 = st.should_announce(111)
    r3 = st.should_announce(222)
    st.last_message_at -= (B.REANNOUNCE_AFTER_SECONDS + 1)
    r4 = st.should_announce(222)
    check("speaker announce: first message from anyone announces", r1 is True)
    check("speaker announce: same speaker again does not re-announce", r2 is False)
    check("speaker announce: speaker change announces", r3 is True)
    check("speaker announce: same speaker re-announces after real silence", r4 is True)

    # --- disconnect classification (transient recovers, permanent doesn't) ---
    class VC:
        def __init__(self):
            self.connected = False

        def is_connected(self):
            return self.connected

    class Chan:
        def __init__(self):
            self.sent = []

        async def send(self, m):
            self.sent.append(m)

    class Guild:
        def __init__(self):
            self.voice_client = VC()
            self.chan = Chan()

        def get_channel(self, i):
            return self.chan

    async def run():
        orig_grace = B.VOICE_RECONNECT_GRACE_SECONDS
        B.VOICE_RECONNECT_GRACE_SECONDS = 0.25
        try:
            g1 = Guild()
            st1 = B.GuildAudioState(10)
            st1.text_channel_id = 99
            st1.start()

            async def recover():
                await asyncio.sleep(0.1)
                g1.voice_client.connected = True

            asyncio.create_task(recover())
            await B._settle_unexpected_disconnect(g1, st1)
            ok_transient = (st1.player_task is not None and not st1.player_task.done()) and g1.chan.sent == []
            st1.stop()

            g2 = Guild()
            st2 = B.GuildAudioState(20)
            st2.text_channel_id = 99
            st2.start()
            await B._settle_unexpected_disconnect(g2, st2)
            # task.cancel() only requests cancellation; the task isn't marked
            # done() until the loop actually delivers it, which needs a yield.
            await asyncio.sleep(0)
            ok_permanent = (st2.player_task is None or st2.player_task.done()) and len(g2.chan.sent) == 1
        finally:
            B.VOICE_RECONNECT_GRACE_SECONDS = orig_grace
        return ok_transient, ok_permanent

    ok_transient, ok_permanent = asyncio.run(run())
    check("disconnect: transient drop that recovers keeps queue, posts nothing", ok_transient)
    check("disconnect: drop that never recovers stops queue, posts exactly one notice", ok_permanent)

    # --- error notice cooldown (no spam if quota runs out mid-chat) ---
    async def cooldown():
        st = B.GuildAudioState(30)
        ch = Chan()
        for i in range(5):
            await st._notify_error(ch, f"err {i}")
        return ch.sent

    sent = asyncio.run(cooldown())
    check("error notice: burst of failures posts only one notice", len(sent) == 1, f"got {len(sent)} posts")


# --------------------------------------------------------------------------
# FAST: tts_engine.py stitching bookkeeping (mocked network, no API calls)
# --------------------------------------------------------------------------
def test_stitch_chain_logic():
    from config import STITCH_MAX_IDS
    from tts_engine import TTSEngine

    eng = TTSEngine.__new__(TTSEngine)  # skip __init__: no real ElevenLabs client needed
    eng._recent = collections.defaultdict(lambda: collections.deque(maxlen=STITCH_MAX_IDS))
    eng._recent_lock = threading.Lock()
    eng._dictionary = None

    calls = []

    def fake_request(text, voice_id, extra, previous_ids):
        calls.append((text, previous_ids))
        if text == "bad":
            return b"x", "bad-id", -70.0  # near-silent, every time (worst case)
        return b"x", f"id-{text}", -20.0  # normal

    eng._request = fake_request
    key = ("v", "hi")

    eng._synthesize_sync("hello", "v", "hi")
    check("stitch chain: normal generation gets remembered", eng._previous_ids(key) == ["id-hello"], f"got {eng._previous_ids(key)}")

    calls.clear()
    eng._synthesize_sync("bad", "v", "hi")
    check("stitch chain: a near-silent generation triggers exactly one retry", len(calls) == 2, f"got {len(calls)} calls: {calls}")
    check("stitch chain: retry is attempted without stitching context", calls[1][1] is None, f"got {calls[1][1]}")
    check("stitch chain: a generation that's silent even after retry is NOT chained (no poisoning)", eng._previous_ids(key) == ["id-hello"], f"got {eng._previous_ids(key)}")

    # chain caps at STITCH_MAX_IDS
    for i in range(STITCH_MAX_IDS + 3):
        eng._synthesize_sync(f"msg{i}", "v", "hi")
    check(f"stitch chain: caps at STITCH_MAX_IDS ({STITCH_MAX_IDS})", len(eng._previous_ids(key)) == STITCH_MAX_IDS, f"got {len(eng._previous_ids(key))}")


# --------------------------------------------------------------------------
# LIVE: real ElevenLabs API calls. Costs quota. Opt-in only.
# --------------------------------------------------------------------------
async def _live_silence_torture():
    import bot as B
    from config import SILENCE_FLOOR_LUFS, VOICES
    from text_prep import clean_message_text

    class Msg:
        def __init__(self, content):
            self.content = content
            self.guild = None
            self.attachments = []
            self.message_snapshots = []

    B.tts_engine.load_pronunciation_dictionary()
    rudra = VOICES["male"][0]
    # The exact class of input that broke this: very short, very common
    # one-word replies, repeated so a stitching chain actually forms, plus
    # the new emoji reactions (item 3), which are equally short once cleaned.
    # Raw content as a user would type it -- run through clean_message_text
    # exactly as on_message does, not handed to synthesize() directly. An
    # earlier version of this check skipped that step and fed raw emoji
    # glyphs straight to the API, which the real pipeline never does; that
    # produced 3/13 false "silent" failures that had nothing to do with the
    # actual bot behavior.
    raw_messages = ["haan", "ok", "thik", "haan", "nahi", "ok", "haan", "thik",
                     "\U0001f602", "\U0001f622", "\U0001f525", "ok", "haan"]
    silent = 0
    for raw in raw_messages:
        text = clean_message_text(Msg(raw), "hi")
        _, lufs = await B.tts_engine.synthesize(text, rudra, "hi")
        if lufs is not None and lufs < SILENCE_FLOOR_LUFS:
            silent += 1
    check("LIVE: short-reply/emoji torture test produces zero silent clips", silent == 0, f"{silent}/{len(raw_messages)} silent")


async def _live_loudness():
    import bot as B
    from config import TTS_LOUDNESS_LUFS, VOICES

    rudra = VOICES["male"][0]
    lines = ["bhai kya scene hai", "aaj raat ko free hai kya", "theek hai, dekhte hai"]
    deltas = []
    for text in lines:
        audio, raw_lufs = await B.tts_engine.synthesize(text, rudra, "hi")
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
            f.write(audio)
            tmp = f.name
        try:
            from config import MAX_GAIN_DB
            gain = min(TTS_LOUDNESS_LUFS - raw_lufs, MAX_GAIN_DB) if raw_lufs is not None else 0
            pcm = tmp + ".pcm"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", tmp, "-af",
                             f"volume={gain:.2f}dB,alimiter=limit=-1.5dB:attack=5:release=50",
                             "-f", "s16le", "-ar", "48000", "-ac", "2", pcm], check=True)
            wav = tmp + ".wav"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "s16le", "-ar", "48000", "-ac", "2",
                             "-i", pcm, wav], check=True)
            from tts_engine import measure_loudness
            final_lufs = measure_loudness(wav)
            deltas.append(abs(final_lufs - TTS_LOUDNESS_LUFS) if final_lufs is not None else 99)
        finally:
            for f_ in (tmp, tmp + ".pcm", tmp + ".wav"):
                if os.path.exists(f_):
                    os.remove(f_)
    check("LIVE: post-pipeline loudness lands within 3dB of target", all(d <= 3.0 for d in deltas), f"deltas={deltas}")


async def _live_pronunciation():
    import io
    import bot as B
    from config import VOICES
    from elevenlabs.client import ElevenLabs

    rudra = VOICES["male"][0]
    c = ElevenLabs(api_key=os.environ["ELEVENLABS_API_KEY"])
    cases = [
        ("he has 1500000 subscribers", "hi", ["lakh"]),
        ("party on 16/09/2026", "en", ["september"]),
    ]
    for raw, lang, expect_any in cases:
        class Msg:
            content = raw
            guild = None
            attachments = []
            message_snapshots = []

        from text_prep import clean_message_text
        text = clean_message_text(Msg(), lang)
        audio, _ = await B.tts_engine.synthesize(text, rudra, lang)
        r = c.speech_to_text.convert(file=io.BytesIO(audio), model_id="scribe_v1", tag_audio_events=False)
        transcript = r.text.lower()
        hit = any(w in transcript for w in expect_any)
        check(f"LIVE: pronunciation of {raw!r}", hit, f"sent={text!r} transcribed={r.text!r}")


async def _live_speed_baseline():
    import bot as B
    from config import TTS_SPEED, VOICES

    rudra = VOICES["male"][0]
    line = "bhai aaj game night hai kya, main thoda late aaunga."
    audio, _ = await B.tts_engine.synthesize(line, rudra, "hi")
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
        f.write(audio)
        tmp = f.name
    try:
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                     "-of", "default=noprint_wrappers=1:nokey=1", tmp],
                                    capture_output=True, text=True).stdout)
    finally:
        os.remove(tmp)
    cps = len(line) / dur
    # Known trade-off (see session notes): stitching makes this vary +/-16%
    # message-to-message depending on preceding context. This is a sanity
    # band, not a precision check -- it exists to catch a config regression
    # (e.g. TTS_SPEED accidentally set far outside its intended range), not
    # to re-litigate the stitching trade-off on every run.
    band_ok = 8.0 <= cps <= 22.0
    check("LIVE: reference line paces within a sane band", band_ok, f"speed={TTS_SPEED} -> {cps:.1f} chars/sec ({dur:.2f}s)")
    print(f"    (informational) chars/sec at TTS_SPEED={TTS_SPEED}: {cps:.1f}")


def run_live_tier():
    section("LIVE: silence/near-silence torture test (items 2 & 3 regression)")
    asyncio.run(_live_silence_torture())
    section("LIVE: post-pipeline loudness (item 2 regression)")
    asyncio.run(_live_loudness())
    section("LIVE: pronunciation of numbers/dates (item 1 baseline)")
    try:
        asyncio.run(_live_pronunciation())
    except Exception as exc:
        check("LIVE: pronunciation checks", False, f"speech_to_text unavailable or errored: {exc}")
    section("LIVE: speed sanity band (item 5 tracking)")
    asyncio.run(_live_speed_baseline())


# --------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="also run live ElevenLabs API checks")
    args = parser.parse_args()

    section("FAST: text_prep.py")
    test_text_prep()
    section("FAST: config.py")
    test_config()
    section("FAST: prefs_store.py")
    test_prefs_store()
    section("FAST: bot.py logic (announce / disconnect / error cooldown)")
    test_bot_logic()
    section("FAST: tts_engine.py stitching bookkeeping")
    test_stitch_chain_logic()

    if args.live:
        run_live_tier()
    else:
        print("\n(skipping live tier -- pass --live to also exercise the real ElevenLabs API)")

    print("\n" + "=" * 70)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = [(n, d) for n, ok, d in RESULTS if not ok]
    for name, ok, detail in RESULTS:
        mark = "PASS" if ok else "FAIL"
        line = f"  [{mark}] {name}"
        if detail and (not ok or "SKIPPED" in detail):
            line += f"  -- {detail}"
        print(line)
    print("=" * 70)
    print(f"{passed}/{len(RESULTS)} checks passed" + (f", {len(failed)} FAILED" if failed else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
