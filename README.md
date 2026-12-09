# topa-discord-bot

A Discord bot that reads a text channel aloud in a voice channel, in Hindi or English, using
[ElevenLabs](https://elevenlabs.io) voices. It was built for a small friends' server where some
people type while others listen.

## Commands

| Command | What it does |
|---|---|
| `/join` | Joins your current voice channel and reads the text channel you ran it in aloud |
| `/leave` | Disconnects the bot from voice |
| `/skip` | Stops the message being read and moves to the next one |
| `/setvoice` | Picks the voice and language used for your messages; the choice is saved per person |

## How it reads messages

`text_prep.py` turns chat text into something worth hearing:

- Numbers, dates, times, money and percentages are read as words (in Hindi, 1500000 becomes
  "fifteen lakh").
- Markdown is stripped, code becomes "code", links become "link", and spoilers are not read out.
- Mentions are read as display names, role names and channel names.
- Emoji are read by their Unicode names, in English or Hindi; long runs of the same emoji, word or
  laugh are shortened to three.
- Attachments and forwarded messages are described ("sent an image").
- A speaker's name is announced again after 60 seconds of quiet.

`tts_engine.py` handles the audio:

- Every clip is measured and matched to one loudness level (default -16 LUFS), so quiet and loud
  takes sound the same. Clips with no speech in them are dropped, not amplified into noise.
- A fixed seed and voice settings keep repeated phrases sounding the same.
- At most 10 messages wait in the queue, so a long paste can't keep the bot talking for minutes.
- If Discord drops the voice connection, the bot waits up to 15 seconds for it to reconnect
  before giving up.

The settings in `config.py` carry comments with the measurements behind them.

## Run your own copy

You need:

- Python 3 (the test suite passes on 3.13) and the packages in `requirements.txt`, pinned to
  the versions tested
- `ffmpeg` on your PATH
- `libopus` (on Linux, for example `apt install libopus0`; Windows uses the copy bundled with discord.py)
- A Discord bot token ([Discord Developer Portal](https://discord.com/developers/applications))
- An ElevenLabs API key (synthesis uses your ElevenLabs quota)

Steps:

1. `pip install -r requirements.txt`
2. Copy `.env.example` to `.env` and fill in `DISCORD_BOT_TOKEN` and `ELEVENLABS_API_KEY`.
   Never commit `.env`; it is already in `.gitignore`.
3. In the Developer Portal, turn on the bot's **Message Content** and **Server Members** intents
   (it reads message text and display names), then invite it to your server with permission to
   read messages, connect and speak.
4. `python bot.py`

Optional settings (environment variables):

| Variable | Default | Meaning |
|---|---|---|
| `REDIS_URL` | not set | Saves `/setvoice` choices in Redis, so they survive redeploys. Without it they go to `prefs.json` |
| `ELEVENLABS_SPEED` | `0.8` | Speaking speed, 0.7 to 1.2 |
| `TTS_LOUDNESS_LUFS` | `-16` | Loudness every clip is matched to |

The voices are ElevenLabs Voice Library voices, set in `VOICES` in `config.py`. Swap in your own
voice IDs there.

## Tests

```
pip install -r requirements-dev.txt
python regression_test.py          # fast checks, no network, no quota
python regression_test.py --live   # also calls ElevenLabs; uses a little quota
```

## License

MIT. See [LICENSE](LICENSE).
