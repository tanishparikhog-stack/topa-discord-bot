import asyncio
import ctypes.util
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands


from config import (
    DEFAULT_LANGUAGE,
    DEFAULT_VOICE,
    ERROR_NOTICE_COOLDOWN_SECONDS,
    LANGUAGE_LABELS,
    LANGUAGES,
    MAX_GAIN_DB,
    MAX_MESSAGE_LENGTH,
    MAX_QUEUED_MESSAGES,
    PREFS_FILE,
    REANNOUNCE_AFTER_SECONDS,
    REDIS_URL,
    SILENCE_FLOOR_LUFS,
    TTS_LOUDNESS_LUFS,
    TTS_SEED,
    TTS_SPEED,
    VOICE_RECONNECT_GRACE_SECONDS,
    VOICES,
    load_settings,
)
from prefs_store import PrefsStore
from text_prep import clean_message_text, truncate
from tts_engine import TTSEngine, TTSError

# Windows consoles default to cp1252, which raises on any non-ASCII log record.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("tts_bot")

intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

settings = load_settings()
tts_engine = TTSEngine(settings.elevenlabs_api_key)

# Per-user {"voice": key, "language": key}, set via /setvoice. Cached here;
# persisted through PrefsStore (Redis on Render, JSON file locally).
user_voice_prefs: dict[int, dict[str, str]] = {}
prefs = PrefsStore(REDIS_URL, PREFS_FILE)


async def load_prefs():
    loaded = await prefs.load()
    for user_id, pref in loaded.items():
        if pref.get("voice") in VOICES and pref.get("language") in LANGUAGES:
            user_voice_prefs[user_id] = pref
    logger.info("Prefs store: %s; loaded voice preferences for %d user(s)", prefs.backend, len(user_voice_prefs))
    if prefs.backend == "file" and os.getenv("RENDER"):
        logger.warning("Running on Render without REDIS_URL: /setvoice choices will not survive a restart")


def user_voice(user_id: int) -> tuple[str, Optional[str], str]:
    """(voice_id, language_code_or_None, voice_key) for a user."""
    pref = user_voice_prefs.get(user_id, {"voice": DEFAULT_VOICE, "language": DEFAULT_LANGUAGE})
    return VOICES[pref["voice"]][0], LANGUAGES[pref["language"]], pref["voice"]


_EBUR128_I = re.compile(r"I:\s*(-?[\d.]+)\s*LUFS")


def _measure_loudness(path: str) -> Optional[float]:
    """Integrated loudness of a clip, or None if ffmpeg couldn't measure it."""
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


class GuildAudioState:
    """One queue + one playback loop per guild, so messages never overlap."""

    def __init__(self, guild_id: int):
        self.guild_id = guild_id
        self.text_channel_id: Optional[int] = None
        self.queue: "asyncio.Queue[tuple[str, str, str]]" = asyncio.Queue()
        self.player_task: Optional[asyncio.Task] = None
        self.last_speaker_id: Optional[int] = None
        self.last_message_at = 0.0
        self.last_error_notice_at = 0.0
        self.intentional_disconnect = False
        self.overflow_notified = False
        self.reconnect_check: Optional[asyncio.Task] = None

    def start(self):
        self.last_speaker_id = None
        if self.player_task is None or self.player_task.done():
            self.player_task = asyncio.create_task(self._run())

    def stop(self):
        if self.player_task and not self.player_task.done():
            self.player_task.cancel()
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
                self.queue.task_done()
            except asyncio.QueueEmpty:
                break
        self.last_speaker_id = None
        self.overflow_notified = False

    def should_announce(self, author_id: int) -> bool:
        """Announce on a speaker change, or when the same speaker resumes after real silence."""
        now = time.monotonic()
        changed = author_id != self.last_speaker_id
        quiet = now - self.last_message_at > REANNOUNCE_AFTER_SECONDS
        self.last_speaker_id = author_id
        self.last_message_at = now
        return changed or quiet

    async def _run(self):
        while True:
            text, voice_id, language = await self.queue.get()
            try:
                await self._speak(text, voice_id, language)
            except Exception:
                logger.exception("Unhandled error while processing a TTS item")
            finally:
                self.queue.task_done()
                if self.queue.empty():
                    self.overflow_notified = False

    async def _text_channel(self, guild: discord.Guild) -> Optional[discord.abc.Messageable]:
        if self.text_channel_id is None:
            return None
        return guild.get_channel(self.text_channel_id)

    async def _wait_for_voice(self, guild: discord.Guild) -> Optional[discord.VoiceClient]:
        deadline = time.monotonic() + VOICE_RECONNECT_GRACE_SECONDS
        while True:
            vc = guild.voice_client
            if vc is not None and vc.is_connected():
                return vc
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.5)

    async def _notify_error(self, channel: Optional[discord.abc.Messageable], message: str):
        # One notice per cooldown window: if the API quota runs out mid-chat, the
        # channel shouldn't fill with an error line per message.
        now = time.monotonic()
        if channel is None or now - self.last_error_notice_at < ERROR_NOTICE_COOLDOWN_SECONDS:
            return
        self.last_error_notice_at = now
        try:
            await channel.send(message)
        except discord.HTTPException as exc:
            logger.warning("Could not post error notice: %s", exc)

    async def _speak(self, text: str, voice_id: str, language: str):
        guild = bot.get_guild(self.guild_id)
        if guild is None:
            return

        text_channel = await self._text_channel(guild)

        # discord.py reconnects voice by itself after a network blip (seen live:
        # a 1006 close recovered in 5s). Wait it out rather than dropping the line.
        voice_client = await self._wait_for_voice(guild)
        if voice_client is None:
            logger.info("Dropped (voice not connected): %s", ascii(text[:40]))
            return

        try:
            audio_bytes = await tts_engine.synthesize(text, voice_id, language)
        except TTSError as exc:
            logger.warning("TTS synthesis failed: %s", exc)
            await self._notify_error(text_channel, f"⚠️ TTS error: could not generate speech ({exc})")
            return

        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
                tmp.write(audio_bytes)
                tmp_path = tmp.name

            if not voice_client.is_connected():
                return

            loop = asyncio.get_running_loop()
            integrated = await loop.run_in_executor(None, _measure_loudness, tmp_path)
            if integrated is not None and integrated < SILENCE_FLOOR_LUFS:
                logger.info("Skipping silent clip (%.1f LUFS): %r", integrated, text[:40])
                return
            if integrated is None:
                audio_filter = None  # measurement failed; play unmodified
            else:
                gain = min(TTS_LOUDNESS_LUFS - integrated, MAX_GAIN_DB)
                audio_filter = f"volume={gain:.2f}dB,alimiter=limit=-1.5dB:attack=5:release=50"

            done = asyncio.Event()

            def after_play(error: Optional[Exception]):
                if error:
                    logger.warning("Playback error: %s", error)
                loop.call_soon_threadsafe(done.set)

            try:
                options = f"-af {audio_filter}" if audio_filter else None
                source = discord.FFmpegPCMAudio(tmp_path, options=options)
                voice_client.play(source, after=after_play)
            except discord.errors.ClientException as exc:
                logger.warning("Could not start playback: %s", exc)
                await self._notify_error(text_channel, f"⚠️ Voice playback error: {exc}")
                return

            await done.wait()
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass


guild_states: dict[int, GuildAudioState] = {}


def get_guild_state(guild_id: int) -> GuildAudioState:
    if guild_id not in guild_states:
        guild_states[guild_id] = GuildAudioState(guild_id)
    return guild_states[guild_id]


async def sync_commands_to(guild: discord.Guild):
    # Guild-scoped commands update in clients instantly; global ones can take up
    # to an hour, which left /setvoice pointing at a stale signature after edits.
    bot.tree.copy_global_to(guild=guild)
    synced = await bot.tree.sync(guild=guild)
    logger.info("Synced %d slash command(s) to guild %r", len(synced), guild.name)


@bot.event
async def on_ready():
    logger.info("Logged in as %s (id=%s)", bot.user, bot.user.id if bot.user else "?")
    # Env-var tunables (ELEVENLABS_SPEED etc.) are invisible once deployed unless
    # logged: a dashboard-only change leaves no diff and no commit to check.
    logger.info(
        "Config: TTS_SPEED=%s TTS_LOUDNESS_LUFS=%s TTS_SEED=%s prefs_backend=%s",
        TTS_SPEED, TTS_LOUDNESS_LUFS, TTS_SEED, prefs.backend,
    )
    try:
        for guild in bot.guilds:
            await sync_commands_to(guild)
        # Drop the global registrations so clients don't show duplicates, without
        # clearing the in-memory tree that on_guild_join copies from.
        await bot.http.bulk_upsert_global_commands(bot.application_id, [])
    except Exception:
        logger.exception("Failed to sync slash commands")


@bot.event
async def on_guild_join(guild: discord.Guild):
    await sync_commands_to(guild)


async def log_command(interaction: discord.Interaction) -> bool:
    cmd = interaction.command.qualified_name if interaction.command else "?"
    opts = interaction.namespace.__dict__ if interaction.namespace else {}
    logger.info("/%s from %s %s", cmd, interaction.user.display_name, opts or "")
    return True


# interaction_check is a method the tree awaits before every command, not a decorator.
bot.tree.interaction_check = log_command


@bot.tree.command(name="join", description="Join your current voice channel and read this text channel aloud")
async def join(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command only works in a server.", ephemeral=True)
        return

    member = interaction.user
    if not isinstance(member, discord.Member) or member.voice is None or member.voice.channel is None:
        await interaction.response.send_message("Join a voice channel first, then run /join.", ephemeral=True)
        return

    voice_channel = member.voice.channel
    guild = interaction.guild

    # Connecting can take several seconds, well past Discord's 3s reply window.
    await interaction.response.defer()

    try:
        if guild.voice_client is None:
            await voice_channel.connect()
        elif guild.voice_client.channel.id != voice_channel.id:
            await guild.voice_client.move_to(voice_channel)
    except discord.errors.ClientException as exc:
        await interaction.followup.send(f"⚠️ Could not join voice channel: {exc}")
        return
    except asyncio.TimeoutError:
        await interaction.followup.send("⚠️ Timed out connecting to the voice channel.")
        return
    except discord.errors.Forbidden:
        await interaction.followup.send("⚠️ Missing permission to join that voice channel.")
        return

    state = get_guild_state(guild.id)
    state.text_channel_id = interaction.channel_id
    state.intentional_disconnect = False
    state.start()

    await interaction.followup.send(
        f"Joined **{voice_channel.name}**. I'll read messages typed in this channel aloud."
    )


@bot.tree.command(name="leave", description="Disconnect the bot from voice")
async def leave(interaction: discord.Interaction):
    if interaction.guild is None or interaction.guild.voice_client is None:
        await interaction.response.send_message("I'm not in a voice channel.", ephemeral=True)
        return

    state = guild_states.get(interaction.guild.id)
    if state:
        state.intentional_disconnect = True
        state.stop()

    try:
        await interaction.guild.voice_client.disconnect(force=True)
    except Exception as exc:
        logger.warning("Error while disconnecting: %s", exc)

    await interaction.response.send_message("Disconnected.")


@bot.tree.command(name="skip", description="Stop reading the current message and move to the next")
async def skip(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None or guild.voice_client is None or not guild.voice_client.is_connected():
        await interaction.response.send_message("I'm not in a voice channel.", ephemeral=True)
        return

    if not guild.voice_client.is_playing():
        await interaction.response.send_message("Nothing is playing.", ephemeral=True)
        return

    guild.voice_client.stop()  # fires the after-callback, so the queue advances
    await interaction.response.send_message("Skipped.")


@bot.tree.command(name="setvoice", description="Pick the voice that reads your messages")
@app_commands.describe(
    voice="Which voice reads your messages",
    language="Force a pronunciation language; leave unset to auto-detect from the text",
)
@app_commands.choices(
    voice=[app_commands.Choice(name=label, value=key) for key, (_, label) in VOICES.items()],
    language=[app_commands.Choice(name=label, value=key) for key, label in LANGUAGE_LABELS.items()],
)
async def setvoice(
    interaction: discord.Interaction,
    voice: app_commands.Choice[str],
    language: Optional[app_commands.Choice[str]] = None,
):
    language_key = language.value if language else DEFAULT_LANGUAGE
    pref = {"voice": voice.value, "language": language_key}
    user_voice_prefs[interaction.user.id] = pref
    await prefs.save(interaction.user.id, pref, user_voice_prefs)
    await interaction.response.send_message(
        f"Your messages will be read by the **{voice.name}** voice "
        f"({LANGUAGE_LABELS[language_key]}).",
        ephemeral=True,
    )


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    logger.exception("Slash command error", exc_info=error)
    message = f"⚠️ Something went wrong: {error}"
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except Exception:
        pass


@bot.event
async def on_message(message: discord.Message):
    # Ignore ourselves, other bots, and webhooks (e.g. music-bot "now playing" spam).
    if message.author.bot or message.webhook_id is not None:
        return
    if message.guild is None:
        return
    guild = message.guild
    voice_client = guild.voice_client
    if voice_client is None or not voice_client.is_connected():
        return  # not in voice: normal chat, nothing to do

    state = guild_states.get(guild.id)
    if state is None or state.text_channel_id != message.channel.id:
        logger.info("Ignored (wrong channel #%s) from %s", message.channel, message.author.display_name)
        return

    if not message.content and not message.attachments and not message.message_snapshots:
        logger.info("Ignored (no text) from %s", message.author.display_name)
        return

    voice_id, language, voice_key = user_voice(message.author.id)

    text = clean_message_text(message, language)
    if not text:
        logger.info("Skipped (nothing speakable) from %s: %s", message.author.display_name, ascii(message.content[:60]))
        return

    if state.queue.qsize() >= MAX_QUEUED_MESSAGES:
        logger.info("Dropped (queue full, %d pending) from %s", state.queue.qsize(), message.author.display_name)
        if not state.overflow_notified:
            state.overflow_notified = True
            await message.channel.send(
                "⏳ Too many messages queued — skipping some until I catch up.",
                delete_after=10,
            )
        return

    text, truncated = truncate(text, MAX_MESSAGE_LENGTH)

    if state.should_announce(message.author.id):
        name = message.author.display_name
        # "Nevin sent an image" reads better than "Nevin said: sent an image".
        text = f"{name} {text}" if text.startswith("sent ") else f"{name} said: {text}"

    logger.info("Queued [%s/%s]: %s", voice_key, language, ascii(text))
    await state.queue.put((text, voice_id, language))

    if truncated:
        await message.channel.send(
            f"✂️ {message.author.mention} your message was truncated to {MAX_MESSAGE_LENGTH} characters for TTS.",
            delete_after=10,
        )


async def _settle_unexpected_disconnect(guild: discord.Guild, state: GuildAudioState):
    await asyncio.sleep(VOICE_RECONNECT_GRACE_SECONDS)
    vc = guild.voice_client
    if vc is not None and vc.is_connected():
        logger.info("Voice dropped and recovered on its own; queue kept")
        return
    state.stop()
    logger.info("Voice disconnected (UNEXPECTED, not recovered in %ss)", VOICE_RECONNECT_GRACE_SECONDS)
    text_channel = guild.get_channel(state.text_channel_id) if state.text_channel_id else None
    if text_channel:
        try:
            await text_channel.send("⚠️ Lost the voice connection — run `/join` to start again.")
        except discord.HTTPException as exc:
            logger.warning("Could not post disconnect notice: %s", exc)


@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    guild = member.guild
    voice_client = guild.voice_client

    if bot.user is not None and member.id == bot.user.id:
        if after.channel is None and before.channel is not None:
            state = guild_states.get(guild.id)
            if state is None:
                return
            if state.intentional_disconnect:
                state.intentional_disconnect = False
                state.stop()
                logger.info("Voice disconnected (clean)")
                return
            # Unplanned drop: discord.py usually reconnects on its own within seconds.
            # Judge it after a grace period instead of killing the queue immediately.
            if state.reconnect_check is None or state.reconnect_check.done():
                state.reconnect_check = asyncio.create_task(_settle_unexpected_disconnect(guild, state))
        return

    # Someone else changed voice state — if that left our channel empty, leave too.
    if voice_client is None or voice_client.channel is None:
        return
    if before.channel != voice_client.channel and after.channel != voice_client.channel:
        return

    non_bot_members = [m for m in voice_client.channel.members if not m.bot]
    if len(non_bot_members) == 0:
        logger.info("Voice channel empty, auto-leaving")
        state = guild_states.get(guild.id)
        text_channel = None
        if state and state.text_channel_id:
            text_channel = guild.get_channel(state.text_channel_id)
        if state:
            state.intentional_disconnect = True
            state.stop()
        try:
            await voice_client.disconnect(force=True)
        except Exception as exc:
            logger.warning("Error disconnecting after channel emptied: %s", exc)
        if text_channel:
            await text_channel.send("Voice channel is empty — disconnecting.")


def _ensure_opus_loaded():
    """discord.py needs libopus for voice encoding but does not auto-load it."""
    if discord.opus.is_loaded():
        return
    try:
        discord.opus._load_default()  # bundled DLL on Windows
    except Exception:
        pass
    if not discord.opus.is_loaded():
        lib = ctypes.util.find_library("opus")
        if lib:
            try:
                discord.opus.load_opus(lib)
            except Exception:
                pass
    if not discord.opus.is_loaded():
        print(
            "FATAL: could not load libopus (required for voice playback). "
            "On Linux install it with e.g. `apt install libopus0` and retry.",
            file=sys.stderr,
        )
        sys.exit(1)


async def _run_bot():
    """bot.run() has no hook for SIGTERM, so this reimplements it with one.

    Render sends SIGTERM on every deploy/restart and SIGKILLs after a 30s
    grace period (default) if the process hasn't exited. Python's default
    SIGTERM disposition is immediate termination with no cleanup, so without
    this the process would die mid-playback and never close the voice
    connection. bot.close() disconnects every voice client gracefully
    (stops the ffmpeg player, closes the voice socket) before returning.
    """
    loop = asyncio.get_running_loop()
    shutting_down = False

    def request_shutdown(sig_name: str):
        nonlocal shutting_down
        if shutting_down:
            return
        shutting_down = True
        logger.info("Received %s, disconnecting voice and shutting down...", sig_name)
        # bot.close() disconnects voice clients directly, bypassing /leave's own
        # intentional_disconnect flag. Set it here too so on_voice_state_update
        # logs this as clean instead of treating it as a dropped connection.
        for state in guild_states.values():
            state.intentional_disconnect = True
        asyncio.create_task(bot.close())

    if sys.platform != "win32":
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, request_shutdown, sig.name)
    else:
        # os.kill(pid, SIGTERM) on Windows calls TerminateProcess and bypasses
        # Python signal handlers entirely, so this only ever fires for Ctrl+C
        # here. The branch above is what actually runs on Render (Linux).
        signal.signal(signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(request_shutdown, "SIGTERM"))
        signal.signal(signal.SIGINT, lambda *_: loop.call_soon_threadsafe(request_shutdown, "SIGINT"))

    await load_prefs()
    try:
        async with bot:
            await bot.start(settings.discord_token)
    finally:
        await prefs.close()

    if shutting_down:
        logger.info("Shutdown complete")


def main():
    if shutil.which("ffmpeg") is None:
        print(
            "FATAL: ffmpeg was not found on PATH. Install ffmpeg and make sure it's on PATH, then retry.",
            file=sys.stderr,
        )
        sys.exit(1)

    _ensure_opus_loaded()
    tts_engine.validate_credentials()
    tts_engine.load_pronunciation_dictionary()

    try:
        asyncio.run(_run_bot())
    except discord.errors.LoginFailure:
        print("FATAL: DISCORD_BOT_TOKEN is invalid.", file=sys.stderr)
        sys.exit(1)
    except discord.errors.PrivilegedIntentsRequired:
        print(
            "FATAL: this bot needs the 'Message Content Intent' and 'Server Members Intent' "
            "enabled. Go to https://discord.com/developers/applications -> your app -> Bot, "
            "and turn both on, then retry.",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
