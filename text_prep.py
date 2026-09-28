import re

import discord
from num2words import num2words

_SPOILER = re.compile(r"\|\|.*?\|\|", re.S)
_CODE_BLOCK = re.compile(r"```.*?```", re.S)
_INLINE_CODE = re.compile(r"`[^`]*`")
_URL = re.compile(r"(https?://\S+|www\.\S+)")
_CUSTOM_EMOJI = re.compile(r"<(a?):([A-Za-z0-9_]+):\d+>")
_USER_MENTION = re.compile(r"<@!?(\d+)>")
_ROLE_MENTION = re.compile(r"<@&(\d+)>")
_CHANNEL_MENTION = re.compile(r"<#(\d+)>")
_STRIKETHROUGH = re.compile(r"~~.+?~~", re.S)  # "~~pizza~~ burgers" means not pizza
_HEADER = re.compile(r"^#{1,6}\s+", re.M)
_BULLET = re.compile(r"^\s*[-*+•]\s+", re.M)
_QUOTE = re.compile(r"^>\s?", re.M)
_MARKDOWN = re.compile(r"(\*\*\*|\*\*|\*|__|(?<!\w)_(?=\S)|(?<=\S)_(?!\w))")
_HASHTAG = re.compile(r"(?<!\w)#(?=\w)")
_AT = re.compile(r"@(?=\w)")
# Digits are excluded: "1500000" must never collapse to "15000".
_REPEATED_CHAR = re.compile(r"([^\d\s])\1{3,}")
_REPEATED_CHUNK = re.compile(r"((?:[a-z]{2,3}))\1{3,}", re.I)  # hahahaha, lolol
# ha ha ha ha ha / no! no! no! no! -- trailing punctuation on each repeat must
# not let a spammed phrase dodge the cap (found: "no! no! no!" passed through
# uncollapsed because \s+ never matched right after the "!").
_REPEATED_WORD = re.compile(r"\b(\w+)\b[!?.,]*(?:\s+\1\b[!?.,]*){3,}", re.I)
_WHITESPACE = re.compile(r"\s+")
_ONLY_SYMBOLS = re.compile(r"^[\s?.!,'\")(:;-]*$")
_LINE_END_PUNCT = re.compile(r"[.!?,;:]$")

# Flash v2.5 "cannot" generalise number reading (ElevenLabs' words), so the
# common chat cases are spelled out the way their prompting guide recommends.
_CURRENCY = [
    (re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)"), r"\1 dollars"),
    (re.compile(r"₹\s?(\d[\d,]*(?:\.\d+)?)"), r"\1 rupees"),
    (re.compile(r"(?i)\brs\.?\s?(\d[\d,]*(?:\.\d+)?)"), r"\1 rupees"),
    (re.compile(r"£\s?(\d[\d,]*(?:\.\d+)?)"), r"\1 pounds"),
    (re.compile(r"€\s?(\d[\d,]*(?:\.\d+)?)"), r"\1 euros"),
]
_PERCENT = re.compile(r"(\d)\s?%")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}\b)")

# Transcribing the bot's own output showed Flash reading "1500000" as "15,000
# dozen", "16/09/2026" as "Sun Moon Peaks" and "2026-01-01" as Cyrillic
# gibberish, so these are converted to words before synthesis. Order matters:
# dates consume their years before the standalone-year rule sees them.
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_SLASH_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?\b")  # dd/mm(/yyyy)
_TIME = re.compile(r"\b(\d{1,2}):([0-5]\d)\b")
_K_SUFFIX = re.compile(r"\b(\d+(?:\.\d+)?)k\b", re.I)
_YEAR = re.compile(r"\b((?:19|20)\d{2})\b")
_BIG_INT = re.compile(r"\b\d{4,}\b")
_MONTHS = ["January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"]

# Covers the pictographic blocks plus variation selectors/ZWJ/skin-tone modifiers.
_EMOJI = re.compile(
    "["
    "\U0001f000-\U0001faff"
    "\U00002600-\U000027bf"
    "\U00002b00-\U00002bff"
    "\U00002300-\U000023ff"
    "\U0000fe00-\U0000fe0f"
    "\U0001f1e6-\U0001f1ff"
    "]+|‍"
)
# Emoji separated only by whitespace ("😭 😭 😭") form one run, so repeats can
# be capped whether or not the sender put spaces between them.
_EMOJI_RUN = re.compile(rf"(?:{_EMOJI.pattern})(?:\s*(?:{_EMOJI.pattern}))*")

# Official Unicode CLDR names, (english, hindi), copied from the CLDR en/hi
# annotation tables (verbatim except 💯, below). Matches the reference recording of how the server
# wants emoji read: 😭 was spoken as its Hindi CLDR name "ज़ोर–ज़ोर से रोता
# चेहरा", in place of the emoji, once per emoji, with no wrapper words.
_EMOJI_WORDS = {
    "\U0001f602": ("face with tears of joy", "खुशी के आँसुओं वाला चेहरा"),
    "\U0001f923": ("rolling on the floor laughing", "हँसते हँसते लोट-पोट होना"),
    "\U0001f60a": ("smiling face with smiling eyes", "मुस्काती आँखों वाला मुस्काता चेहरा"),
    "\U0001f60d": ("smiling face with heart-eyes", "दिल के आकार वाली आँखों वाला मुस्काता चेहरा"),
    "\U0001f970": ("smiling face with hearts", "प्यार में डूबा चेहरा"),
    "\U00002764": ("red heart", "लाल दिल"),
    "\U0001f495": ("two hearts", "दो दिल"),
    "\U0001f622": ("crying face", "रोता चेहरा"),
    "\U0001f62d": ("loudly crying face", "ज़ोर–ज़ोर से रोता चेहरा"),
    "\U0001f621": ("enraged face", "खीझ में लाल चेहरा"),
    "\U0001f92c": ("face with symbols on mouth", "मुँह पर निशान वाला चेहरा"),
    "\U0001f631": ("face screaming in fear", "डर से चिल्लाता चेहरा"),
    "\U0001f628": ("fearful face", "डरा हुआ चेहरा"),
    "\U0001f60e": ("smiling face with sunglasses", "धूप के चश्मे के साथ मुस्काता चेहरा"),
    "\U0001f525": ("fire", "आग"),
    # CLDR writes "100 अंक"; Aakash read the digits as "सा" (transcribed), the
    # spoken word सौ comes through as सौ/सॉ on both male voices.
    "\U0001f4af": ("hundred points", "सौ अंक"),
    "\U0001f389": ("party popper", "पार्टी पॉपर"),
    "\U0001f38a": ("confetti ball", "कॉनफ़ेटी बॉल"),
    "\U0001f973": ("partying face", "उत्सवी चेहरा"),
    "\U0001f44d": ("thumbs up", "थंब्स अप"),
    "\U0001f44e": ("thumbs down", "थंब्स डाउन"),
    "\U0001f64f": ("folded hands", "अभिवादन"),
    "\U0001f440": ("eyes", "आँखें"),
    "\U0001f914": ("thinking face", "सोचता हुआ चेहरा"),
    "\U0001f634": ("sleeping face", "सोया हुआ चेहरा"),
    "\U0001f480": ("skull", "खोपड़ी"),
    "\U00002620": ("skull and crossbones", "खतरे या मौत का निशान"),
    "\U0001f635": ("face with crossed-out eyes", "चक्कर खाता चेहरा"),
    "\U0001f644": ("face with rolling eyes", "ऊपर देखती आँखों वाला चेहरा"),
    "\U0001f937": ("person shrugging", "कंधा उचकाता व्यक्ति"),
    "\U0001f44f": ("clapping hands", "हाथ की ताली का चिह्न"),
    "\U0001f64c": ("raising hands", "खुश होकर दोनों हाथ उठाना"),
    "\U00002705": ("check mark button", "सफेद चेक मार्क, सही का चिह्न"),
    "\U0000274c": ("cross mark", "क्रॉस चिह्न"),
    "\U00002b50": ("star", "मध्यम सफ़ेद तारा"),
    "\U00002728": ("sparkles", "चमकदार तारे"),
    "\U0001f60f": ("smirking face", "बनावटी हँसी वाला चेहरा"),
    "\U0001f61c": ("winking face with tongue", "आँख मारते हुए और जीभ बाहर निकालता चेहरा"),
    "\U0001f605": ("grinning face with sweat", "दाँत दिखाता पसीने वाला चेहरा"),
    "\U0001f62c": ("grimacing face", "मुंह बनाता चेहरा"),
}
# Max times the same emoji is spoken in a row. Names are multi-word phrases,
# so the word-level _REPEATED_WORD cap can't catch them; collapse per emoji.
_MAX_EMOJI_REPEAT = 3
_UNKNOWN_EMOJI_WORD = {"en": "emoji", "hi": "emoji"}

_ACRONYMS = {
    "brb": "be right back", "btw": "by the way", "imo": "in my opinion",
    "imho": "in my opinion", "rn": "right now", "irl": "in real life",
    "jk": "just kidding", "gtg": "got to go", "wdym": "what do you mean",
    "iirc": "if I recall correctly", "afaik": "as far as I know",
    "ppl": "people", "rly": "really", "ik": "I know", "ig": "I guess",
    "idk": "I don't know", "nvm": "never mind", "omw": "on my way",
    "tbh": "to be honest", "smh": "shaking my head", "ty": "thank you",
    "np": "no problem", "gg": "good game", "wyd": "what are you doing",
}
_WORD = re.compile(r"\b[a-z]+\b")

_IMAGE = {"png", "jpg", "jpeg", "gif", "webp", "bmp", "svg"}
_VIDEO = {"mp4", "mov", "webm", "mkv", "avi", "m4v"}
_AUDIO = {"mp3", "wav", "ogg", "m4a", "flac"}


def _describe_attachments(attachments: list[discord.Attachment]) -> str:
    if not attachments:
        return ""
    if len(attachments) > 1:
        return "some files"
    ext = attachments[0].filename.rsplit(".", 1)[-1].lower()
    if ext in _IMAGE:
        return "an image"
    if ext in _VIDEO:
        return "a video"
    if ext in _AUDIO:
        return "an audio file"
    return "a file"


def _words(n, language: str, **kw) -> str:
    # Indian English numbering ("fifteen lakh") is what Hinglish speakers say.
    lang = "en_IN" if language == "hi" else "en"
    try:
        return num2words(n, lang=lang, **kw)
    except (NotImplementedError, OverflowError):
        return str(n)


def _month(m: str) -> str:
    i = int(m)
    return _MONTHS[i - 1] if 1 <= i <= 12 else m


def _year_words(y: str, language: str) -> str:
    year = int(y) if len(y) == 4 else 2000 + int(y)
    return _words(year, language, to="year")


def _time_words(hour: str, minute: str, language: str) -> str:
    h = _words(int(hour), language)
    if minute == "00":
        return h
    if minute[0] == "0":
        return f"{h} oh {_words(int(minute[1]), language)}"
    return f"{h} {_words(int(minute), language)}"


def normalize_numbers(text: str, language: str) -> str:
    text = _ISO_DATE.sub(lambda m: f"{int(m.group(3))} {_month(m.group(2))} {_year_words(m.group(1), language)}", text)
    text = _SLASH_DATE.sub(
        lambda m: f"{int(m.group(1))} {_month(m.group(2))}" + (f" {_year_words(m.group(3), language)}" if m.group(3) else ""),
        text,
    )
    text = _TIME.sub(lambda m: _time_words(m.group(1), m.group(2), language), text)
    text = _K_SUFFIX.sub(lambda m: f"{_words(float(m.group(1)) if '.' in m.group(1) else int(m.group(1)), language)} thousand", text)
    text = _YEAR.sub(lambda m: _year_words(m.group(1), language), text)
    text = _BIG_INT.sub(lambda m: _words(int(m.group(0)), language), text)
    return text


def clean_message_text(message: discord.Message, language: str = "en") -> str:
    """Turn raw Discord markup into something worth reading aloud.

    Returns an empty string when nothing speakable is left (e.g. an emoji-only
    message), in which case the caller should skip synthesis entirely.
    """
    expand_acronyms = language != "hi"
    text = message.content
    guild = message.guild
    attachments = list(message.attachments)
    forwarded = False

    # A forwarded message has empty content; the original lives in a snapshot.
    if not text and message.message_snapshots:
        snapshot = message.message_snapshots[0]
        text = snapshot.content or ""
        attachments = attachments or list(snapshot.attachments)
        forwarded = True

    # Spoilers are never read: that would spoil them for the whole voice channel.
    text = _SPOILER.sub(" spoiler ", text)
    text = _CODE_BLOCK.sub(" code block ", text)
    text = _INLINE_CODE.sub(" code snippet ", text)
    text = _STRIKETHROUGH.sub(" ", text)

    had_link = bool(_URL.search(text))
    text = _URL.sub(" ", text)

    text = _HEADER.sub("", text)
    text = _BULLET.sub("", text)
    text = _QUOTE.sub("", text)

    text = _CUSTOM_EMOJI.sub(lambda m: f" {'animated ' if m.group(1) else ''}emoji {m.group(2)} ", text)

    def user_name(match: re.Match) -> str:
        member = guild.get_member(int(match.group(1))) if guild else None
        return f" {member.display_name} " if member else " someone "

    def role_name(match: re.Match) -> str:
        role = guild.get_role(int(match.group(1))) if guild else None
        return f" {role.name} " if role else " a role "

    def channel_name(match: re.Match) -> str:
        channel = guild.get_channel(int(match.group(1))) if guild else None
        return f" {channel.name} " if channel else " a channel "

    text = _USER_MENTION.sub(user_name, text)
    text = _ROLE_MENTION.sub(role_name, text)
    text = _CHANNEL_MENTION.sub(channel_name, text)

    def emoji_word(match: re.Match) -> str:
        run = match.group(0)
        # A run can hold several distinct emoji ("😂🔥") or one plus a joiner/
        # skin-tone modifier ("👍🏽"); resolve each base codepoint we recognise
        # and speak the ones we don't as a neutral "emoji" rather than silence.
        words = []
        prev, streak = None, 0
        for ch in run:
            if ch.isspace() or ch in ("‍", "️") or 0x1F3FB <= ord(ch) <= 0x1F3FF:
                continue  # whitespace, joiner, variation selector, skin-tone modifier
            streak = streak + 1 if ch == prev else 1
            prev = ch
            if streak > _MAX_EMOJI_REPEAT:
                continue
            pair = _EMOJI_WORDS.get(ch)
            words.append(pair[0 if language != "hi" else 1] if pair else _UNKNOWN_EMOJI_WORD[language if language == "hi" else "en"])
        return " " + " ".join(words) + " " if words else " "

    text = _EMOJI_RUN.sub(emoji_word, text)
    text = _MARKDOWN.sub("", text)
    text = _HASHTAG.sub("", text)
    text = _AT.sub(" at ", text)

    for pattern, replacement in _CURRENCY:
        text = pattern.sub(replacement, text)
    text = _PERCENT.sub(r"\1 percent", text)
    text = _THOUSANDS.sub("", text)
    text = normalize_numbers(text, language)

    # "loooooool" -> "loool", "hahahahaha" -> "hahaha", "ha ha ha ha ha" -> "ha ha ha":
    # TTS otherwise stretches these out for tens of seconds.
    text = _REPEATED_CHAR.sub(lambda m: m.group(1) * 3, text)
    text = _REPEATED_CHUNK.sub(lambda m: m.group(1) * 3, text)
    text = _REPEATED_WORD.sub(lambda m: " ".join([m.group(1)] * 3), text)

    if expand_acronyms:
        text = _WORD.sub(lambda m: _ACRONYMS.get(m.group(0), m.group(0)), text)

    # Line breaks become sentence breaks so the model pauses instead of running
    # "first line second line" together.
    lines = [line.strip() for line in text.split("\n")]
    lines = [line if _LINE_END_PUNCT.search(line) else line + "." for line in lines if line]
    text = _WHITESPACE.sub(" ", " ".join(lines)).strip()

    if _ONLY_SYMBOLS.match(text):
        text = ""

    # Announce attachments/links so a bare image post isn't dead silence.
    extras = []
    if had_link:
        extras.append("a link")
    attached = _describe_attachments(attachments)
    if attached:
        extras.append(attached)
    if extras:
        sent = " and ".join(extras)
        text = f"{text} and sent {sent}" if text else f"sent {sent}"

    if forwarded and text:
        text = f"forwarded: {text}"

    return text


def truncate(text: str, limit: int) -> tuple[str, bool]:
    """Cut to `limit` characters on a word boundary where possible."""
    if len(text) <= limit:
        return text, False
    cut = text[:limit]
    spaced = cut.rsplit(" ", 1)[0]
    return (spaced if len(spaced) > limit * 0.6 else cut).strip(), True
