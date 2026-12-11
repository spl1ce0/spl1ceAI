import asyncio
import datetime
import io
import logging
import re
from dataclasses import dataclass
from typing import Iterable, Literal, Optional

import aiohttp
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from cogs.utils.constants import ErrorMessages

logger = logging.getLogger(__name__)

CANVAS_WIDTH = 1200
CANVAS_HEIGHT = 600
AVATAR_SIZE = 600
TEXT_X = 560
RIGHT_MARGIN = 60
TEXT_MAX_WIDTH = CANVAS_WIDTH - TEXT_X - RIGHT_MARGIN  # 580px
VERTICAL_PADDING = 50
MAX_CONTENT_HEIGHT = CANVAS_HEIGHT - 2 * VERTICAL_PADDING  # 500px

QUOTE_FONT_SIZES = (36, 32, 28, 24, 20, 18)
REPLY_FONT_SIZE = 20
AUTHOR_FONT_SIZE = 26

DISCORD_EMOJI_CDN = "https://cdn.discordapp.com/emojis/{emoji_id}.png?size=96"
TWEMOJI_CDN = "https://cdn.jsdelivr.net/gh/twitter/twemoji@14.0.2/assets/72x72/{codepoint}.png"
MAX_UNIQUE_EMOJIS = 24

_DISCORD_TIMESTAMP_RE = re.compile(r"<t:(-?\d+)(?::[tTdDfFR])?>")

_EMOJI_BASE = (
    r"(?:"
    r"[#*0-9]\ufe0f?\u20e3"
    r"|[\U0001F1E6-\U0001F1FF]{2}"
    r"|(?:[\U0001F300-\U0001FAFF\u2600-\u27BF\u231A-\u231B\u23E9-\u23FA"
    r"\u25AA-\u25AB\u25B6\u25C0\u25FB-\u25FE\u2B05-\u2B07\u2B1B-\u2B1C"
    r"\u2B50\u2B55\u3030\u303D\u3297\u3299]|[\u00A9\u00AE\u2122]\ufe0f)"
    r"(?:\ufe0f|[\U0001F3FB-\U0001F3FF])?"
    r")"
)
_TOKEN_RE = re.compile(
    rf"(?P<discord><a?:(?P<dname>[a-zA-Z0-9_]+):(?P<did>[0-9]+)>)"
    rf"|(?P<unicode>{_EMOJI_BASE}(?:\u200d{_EMOJI_BASE})*)"
)

_FONT_CANDIDATES_REG = (
    "/usr/share/fonts/TTF/LiterationSansNerdFont-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/Library/Fonts/Arial.ttf",
    "C:\\Windows\\Fonts\\arial.ttf",
)

_FONT_CANDIDATES_BOLD = (
    "/usr/share/fonts/TTF/LiterationSansNerdFont-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/Library/Fonts/Arial Bold.ttf",
    "C:\\Windows\\Fonts\\arialbd.ttf",
)

_FONT_CANDIDATES_ITALIC = (
    "/usr/share/fonts/TTF/LiterationSansNerdFont-Italic.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Italic.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Oblique.ttf",
    "/usr/share/fonts/TTF/LiberationSans-Italic.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansOblique.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/Library/Fonts/Arial Italic.ttf",
    "C:\\Windows\\Fonts\\ariali.ttf",
)


@dataclass(frozen=True)
class Token:
    kind: Literal["text", "discord_emoji", "unicode_emoji"]
    value: str
    key: Optional[tuple[str, str]] = None


def unicode_to_twemoji_codepoint(emoji_str: str) -> str:
    """Converts a Unicode emoji grapheme into its Twemoji filename stem."""
    codepoints = [f"{ord(ch):x}" for ch in emoji_str]
    if "200d" not in codepoints:
        codepoints = [cp for cp in codepoints if cp != "fe0f"]
    return "-".join(codepoints)


def tokenize_emojis(text: str) -> list[Token]:
    """Splits text into plain text, Discord custom emoji, and Unicode emoji tokens."""
    if not text:
        return []

    tokens: list[Token] = []
    pos = 0
    for match in _TOKEN_RE.finditer(text):
        start, end = match.span()
        if start > pos:
            tokens.append(Token("text", text[pos:start]))
        if match.group("discord"):
            name = match.group("dname")
            emoji_id = match.group("did")
            tokens.append(Token("discord_emoji", f":{name}:", ("discord", emoji_id)))
        else:
            raw = match.group("unicode")
            codepoint = unicode_to_twemoji_codepoint(raw)
            tokens.append(Token("unicode_emoji", raw, ("twemoji", codepoint)))
        pos = end

    if pos < len(text):
        tokens.append(Token("text", text[pos:]))
    return tokens


def _replace_discord_timestamps(text: str) -> str:
    def _fmt(match: re.Match) -> str:
        try:
            ts = int(match.group(1))
            dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M UTC")
        except (ValueError, OSError, OverflowError):
            return match.group(0)

    return _DISCORD_TIMESTAMP_RE.sub(_fmt, text)


def _extract_embed_text(embeds) -> str:
    for embed in embeds or ():
        parts = []
        title = (getattr(embed, "title", None) or "").strip()
        desc = (getattr(embed, "description", None) or "").strip()
        if title:
            parts.append(title)
        if desc:
            parts.append(desc)
        if parts:
            return "\n".join(parts)
    return ""


def extract_message_text(message) -> str:
    """Extracts readable quote text from a Discord message, handling embeds, stickers, forwards, and attachments."""
    text = (getattr(message, "clean_content", None) or "").strip()
    if text:
        return _replace_discord_timestamps(text)

    # Forwarded message snapshots (discord.py 2.4+)
    snapshots = getattr(message, "message_snapshots", None) or ()
    for snap in snapshots:
        snap_content = (getattr(snap, "content", None) or "").strip()
        if snap_content:
            return _replace_discord_timestamps(snap_content)
        snap_embed_text = _extract_embed_text(getattr(snap, "embeds", None))
        if snap_embed_text:
            return _replace_discord_timestamps(snap_embed_text)
        snap_stickers = getattr(snap, "stickers", None) or ()
        if snap_stickers:
            return f"[Sticker: {snap_stickers[0].name}]"
        if getattr(snap, "attachments", None):
            return ErrorMessages.QUOTE_ATTACHMENT_PLACEHOLDER

    embed_text = _extract_embed_text(getattr(message, "embeds", None))
    if embed_text:
        return _replace_discord_timestamps(embed_text)

    stickers = getattr(message, "stickers", None) or ()
    if stickers:
        return f"[Sticker: {stickers[0].name}]"

    if getattr(message, "attachments", None):
        return ErrorMessages.QUOTE_ATTACHMENT_PLACEHOLDER

    return ErrorMessages.QUOTE_NO_TEXT_PLACEHOLDER


def sanitize_reply_text(text: str) -> str:
    """Collapses newlines and excess whitespace so reply previews stay single-line."""
    return re.sub(r"\s+", " ", text or "").strip()


def _decode_image_rgba(data: bytes) -> Image.Image:
    """Decodes raw image bytes to RGBA via Pillow (intended to run off the event loop)."""
    with Image.open(io.BytesIO(data)) as img:
        return img.convert("RGBA")


async def download_avatar(
    session: Optional[aiohttp.ClientSession],
    url: str,
    *,
    timeout_seconds: float = 6.0,
) -> Image.Image:
    """Downloads a user's avatar image via aiohttp, returning a neutral fallback on error."""
    if session and url:
        try:
            timeout = aiohttp.ClientTimeout(total=timeout_seconds)
            async with session.get(url, timeout=timeout) as response:
                if response.status == 200:
                    data = await response.read()
                    return await asyncio.to_thread(_decode_image_rgba, data)
        except Exception as e:
            logger.warning(f"Failed to download avatar from {url}: {e}")

    return Image.new("RGBA", (AVATAR_SIZE, AVATAR_SIZE), (45, 52, 64, 255))


def _emoji_cdn_url(key: tuple[str, str]) -> str:
    source, identifier = key
    if source == "discord":
        return DISCORD_EMOJI_CDN.format(emoji_id=identifier)
    return TWEMOJI_CDN.format(codepoint=identifier)


async def fetch_emoji_images(
    session: Optional[aiohttp.ClientSession],
    texts: Iterable[str],
    *,
    max_emojis: int = MAX_UNIQUE_EMOJIS,
    timeout_seconds: float = 4.0,
) -> dict[tuple[str, str], Image.Image]:
    """Concurrently prefetches Discord custom emoji and Twemoji PNG assets referenced in texts."""
    if not session:
        return {}

    unique_keys: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for text in texts:
        if not text:
            continue
        for tok in tokenize_emojis(text):
            if tok.key and tok.key not in seen:
                seen.add(tok.key)
                unique_keys.append(tok.key)
                if len(unique_keys) >= max_emojis:
                    break
        if len(unique_keys) >= max_emojis:
            break

    if not unique_keys:
        return {}

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)

    async def _fetch_one(key: tuple[str, str]) -> tuple[tuple[str, str], Optional[Image.Image]]:
        url = _emoji_cdn_url(key)
        try:
            async with session.get(url, timeout=timeout) as response:
                if response.status != 200:
                    return key, None
                data = await response.read()
                return key, await asyncio.to_thread(_decode_image_rgba, data)
        except Exception as e:
            logger.debug(f"Failed to fetch emoji asset {key} from {url}: {e}")
            return key, None

    results = await asyncio.gather(*(_fetch_one(k) for k in unique_keys), return_exceptions=True)
    images: dict[tuple[str, str], Image.Image] = {}
    for res in results:
        if isinstance(res, tuple):
            key, img = res
            if img is not None:
                images[key] = img
    return images


def _load_font(candidates: Iterable[str], size: int) -> ImageFont.ImageFont:
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    logger.warning("No scalable system fonts found. Falling back to default Pillow font.")
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _token_width(
    tok: Token,
    draw: ImageDraw.ImageDraw,
    font: ImageFont.ImageFont,
    font_size: int,
    emoji_images: dict[tuple[str, str], Image.Image],
) -> float:
    if tok.key and tok.key in emoji_images:
        return int(font_size * 1.05) + 2
    return draw.textlength(tok.value, font=font)


def _tokens_width(
    tokens: list[Token],
    draw: ImageDraw.ImageDraw,
    font: ImageFont.ImageFont,
    font_size: int,
    emoji_images: dict[tuple[str, str], Image.Image],
) -> float:
    return sum(_token_width(t, draw, font, font_size, emoji_images) for t in tokens)


def _split_tokens_into_runs(tokens: list[Token]) -> list[list[Token]]:
    """Groups tokens into whitespace-separated runs while preserving inline emojis attached to words."""
    runs: list[list[Token]] = []
    current: list[Token] = []

    for tok in tokens:
        if tok.kind != "text":
            current.append(tok)
            continue

        parts = re.split(r"([ \t]+)", tok.value)
        for part in parts:
            if not part:
                continue
            if part.isspace():
                if current:
                    runs.append(current)
                    current = []
            else:
                current.append(Token("text", part))

    if current:
        runs.append(current)
    return runs


def _break_oversized_run(
    run: list[Token],
    draw: ImageDraw.ImageDraw,
    font: ImageFont.ImageFont,
    font_size: int,
    max_width: float,
    emoji_images: dict[tuple[str, str], Image.Image],
) -> list[list[Token]]:
    """Breaks a single run wider than max_width into multiple lines cleanly."""
    lines: list[list[Token]] = []
    current: list[Token] = []
    current_w = 0.0

    for tok in run:
        tok_w = _token_width(tok, draw, font, font_size, emoji_images)
        if tok.kind != "text" or tok_w <= max_width:
            if current and current_w + tok_w > max_width:
                lines.append(current)
                current = [tok]
                current_w = tok_w
            else:
                current.append(tok)
                current_w += tok_w
            continue

        # Character-by-character split for very long unbroken text (e.g. URLs)
        chunk = ""
        for ch in tok.value:
            ch_w = draw.textlength(chunk + ch, font=font)
            if current_w + ch_w > max_width:
                if chunk:
                    current.append(Token("text", chunk))
                if current:
                    lines.append(current)
                current = []
                current_w = 0.0
                chunk = ch
            else:
                chunk += ch
        if chunk:
            current.append(Token("text", chunk))
            current_w += draw.textlength(chunk, font=font)

    if current:
        lines.append(current)
    return lines


def _wrap_tokens(
    text: str,
    draw: ImageDraw.ImageDraw,
    font: ImageFont.ImageFont,
    font_size: int,
    max_width: float,
    emoji_images: dict[tuple[str, str], Image.Image],
) -> list[list[Token]]:
    """Wraps text into token lines, preserving explicit newlines and breaking long words."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    paragraphs = normalized.split("\n")

    space_tok = Token("text", " ")
    space_w = draw.textlength(" ", font=font)

    all_lines: list[list[Token]] = []
    for para in paragraphs:
        if not para.strip():
            all_lines.append([])
            continue

        runs = _split_tokens_into_runs(tokenize_emojis(para))
        current_line: list[Token] = []
        current_w = 0.0

        for run in runs:
            run_w = _tokens_width(run, draw, font, font_size, emoji_images)

            if not current_line:
                if run_w <= max_width:
                    current_line = list(run)
                    current_w = run_w
                else:
                    broken = _break_oversized_run(run, draw, font, font_size, max_width, emoji_images)
                    all_lines.extend(broken[:-1])
                    current_line = broken[-1]
                    current_w = _tokens_width(current_line, draw, font, font_size, emoji_images)
            elif current_w + space_w + run_w <= max_width:
                current_line.append(space_tok)
                current_line.extend(run)
                current_w += space_w + run_w
            else:
                all_lines.append(current_line)
                if run_w <= max_width:
                    current_line = list(run)
                    current_w = run_w
                else:
                    broken = _break_oversized_run(run, draw, font, font_size, max_width, emoji_images)
                    all_lines.extend(broken[:-1])
                    current_line = broken[-1]
                    current_w = _tokens_width(current_line, draw, font, font_size, emoji_images)

        if current_line:
            all_lines.append(current_line)

    return all_lines or [[]]


def _truncate_tokens(
    tokens: list[Token],
    draw: ImageDraw.ImageDraw,
    font: ImageFont.ImageFont,
    font_size: int,
    max_width: float,
    emoji_images: dict[tuple[str, str], Image.Image],
    *,
    suffix: str = "…",
    force_suffix: bool = False,
) -> list[Token]:
    """Truncates a single line of tokens by pixel width without slicing inside emoji tokens."""
    if not force_suffix and _tokens_width(tokens, draw, font, font_size, emoji_images) <= max_width:
        return tokens

    suffix_tok = Token("text", suffix)
    suffix_w = draw.textlength(suffix, font=font)
    budget = max(0.0, max_width - suffix_w)

    kept: list[Token] = []
    used = 0.0

    for tok in tokens:
        tok_w = _token_width(tok, draw, font, font_size, emoji_images)
        if used + tok_w <= budget:
            kept.append(tok)
            used += tok_w
            continue

        if tok.kind == "text":
            chunk = ""
            for ch in tok.value:
                if used + draw.textlength(chunk + ch, font=font) > budget:
                    break
                chunk += ch
            chunk = chunk.rstrip()
            if chunk:
                kept.append(Token("text", chunk))
        break

    # Strip trailing whitespace token before suffix
    while kept and kept[-1].kind == "text" and not kept[-1].value.strip():
        kept.pop()
    if kept and kept[-1].kind == "text":
        kept[-1] = Token("text", kept[-1].value.rstrip())

    kept.append(suffix_tok)
    return kept


def _draw_reply_arrow(draw: ImageDraw.ImageDraw, x: int, y: int, color: tuple[int, int, int]) -> int:
    """Draws a crisp geometric reply hook arrow so it never depends on font glyph support."""
    mid_y = y + 7
    bottom_y = y + 16
    draw.line([(x + 2, bottom_y), (x + 2, mid_y), (x + 14, mid_y)], fill=color, width=2)
    draw.line([(x + 10, mid_y - 4), (x + 14, mid_y), (x + 10, mid_y + 4)], fill=color, width=2)
    return 22


def _draw_token_line(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    tokens: list[Token],
    x: float,
    y: int,
    font: ImageFont.ImageFont,
    font_size: int,
    fill: tuple[int, int, int],
    emoji_images: dict[tuple[str, str], Image.Image],
) -> None:
    cursor_x = float(x)
    emoji_size = int(font_size * 1.05)

    for tok in tokens:
        if tok.key and tok.key in emoji_images:
            emoji_img = emoji_images[tok.key].resize(
                (emoji_size, emoji_size), Image.Resampling.LANCZOS
            )
            emoji_y = int(y + max(0, (font_size - emoji_size) // 2) + 2)
            canvas.paste(emoji_img, (int(round(cursor_x)), emoji_y), emoji_img)
            cursor_x += emoji_size + 2
        else:
            draw.text((cursor_x, y), tok.value, font=font, fill=fill)
            cursor_x += draw.textlength(tok.value, font=font)


def _prepare_avatar(avatar: Image.Image) -> Image.Image:
    """Composites transparent avatars onto solid black and resizes to AVATAR_SIZE."""
    rgba = avatar.convert("RGBA")
    bg = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
    composited = Image.alpha_composite(bg, rgba).convert("RGB")
    return composited.resize((AVATAR_SIZE, AVATAR_SIZE), Image.Resampling.LANCZOS)


def render_quote_card(
    avatar: Image.Image,
    quote_text: str,
    quote_author: str,
    *,
    reply_author: Optional[str] = None,
    reply_content: Optional[str] = None,
    emoji_images: Optional[dict[tuple[str, str], Image.Image]] = None,
    color: bool = False,
) -> io.BytesIO:
    """Renders a 1200x600 quote card PNG with auto-scaling, inline emojis, and overflow protection."""
    emojis = emoji_images or {}
    canvas = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    # 1. Avatar with smooth horizontal fade into black
    prepared_avatar = _prepare_avatar(avatar)
    fade_start, fade_end = 80, 480
    x_alpha = np.zeros(AVATAR_SIZE, dtype=np.uint8)
    x_alpha[:fade_start] = 255
    x_alpha[fade_start:fade_end] = np.linspace(255, 0, fade_end - fade_start, dtype=np.uint8)
    mask_arr = np.tile(x_alpha, (AVATAR_SIZE, 1))
    mask = Image.fromarray(mask_arr, mode="L")
    canvas.paste(prepared_avatar, (0, 0), mask)

    # 2. Fonts (italic/bold fall back to regular scalable font before Pillow default)
    font_reply = _load_font(_FONT_CANDIDATES_ITALIC + _FONT_CANDIDATES_REG, REPLY_FONT_SIZE)
    font_author = _load_font(_FONT_CANDIDATES_BOLD + _FONT_CANDIDATES_REG, AUTHOR_FONT_SIZE)

    has_reply = bool(reply_author)
    reply_height = 24 if has_reply else 0
    reply_spacing = 16 if has_reply else 0
    author_height = 32
    author_spacing = 24
    fixed_overhead = reply_height + reply_spacing + author_spacing + author_height

    # 3. Auto-scale quote font so text never overflows vertically
    wrapped_text = f"“{quote_text}”"
    chosen_size = QUOTE_FONT_SIZES[-1]
    chosen_font = _load_font(_FONT_CANDIDATES_REG, chosen_size)
    chosen_lines: list[list[Token]] = []
    chosen_line_height = int(chosen_size * 1.32)

    for size in QUOTE_FONT_SIZES:
        font = _load_font(_FONT_CANDIDATES_REG, size)
        line_height = int(size * 1.32)
        lines = _wrap_tokens(wrapped_text, draw, font, size, TEXT_MAX_WIDTH, emojis)
        quote_height = len(lines) * line_height
        chosen_size = size
        chosen_font = font
        chosen_lines = lines
        chosen_line_height = line_height
        if fixed_overhead + quote_height <= MAX_CONTENT_HEIGHT:
            break

    # If still taller than canvas at minimum font size, truncate cleanly with ellipsis
    max_lines = max(1, (MAX_CONTENT_HEIGHT - fixed_overhead) // chosen_line_height)
    if len(chosen_lines) > max_lines:
        chosen_lines = chosen_lines[:max_lines]
        chosen_lines[-1] = _truncate_tokens(
            chosen_lines[-1],
            draw,
            chosen_font,
            chosen_size,
            TEXT_MAX_WIDTH,
            emojis,
            suffix="…”",
            force_suffix=True,
        )

    quote_height = len(chosen_lines) * chosen_line_height
    total_height = fixed_overhead + quote_height
    current_y = max(VERTICAL_PADDING, (CANVAS_HEIGHT - total_height) // 2)

    # 4. Draw reply preview
    if has_reply:
        reply_color = (165, 165, 165)
        arrow_w = _draw_reply_arrow(draw, TEXT_X, current_y, reply_color)
        clean_reply = sanitize_reply_text(reply_content or "")
        reply_prefix = f"@{reply_author}: {clean_reply}" if clean_reply else f"@{reply_author}"
        reply_tokens = _truncate_tokens(
            tokenize_emojis(reply_prefix),
            draw,
            font_reply,
            REPLY_FONT_SIZE,
            TEXT_MAX_WIDTH - arrow_w,
            emojis,
        )
        _draw_token_line(
            canvas,
            draw,
            reply_tokens,
            TEXT_X + arrow_w,
            current_y,
            font_reply,
            REPLY_FONT_SIZE,
            reply_color,
            emojis,
        )
        current_y += reply_height + reply_spacing

    # 5. Draw quote body
    for line in chosen_lines:
        if line:
            _draw_token_line(
                canvas,
                draw,
                line,
                TEXT_X,
                current_y,
                chosen_font,
                chosen_size,
                (255, 255, 255),
                emojis,
            )
        current_y += chosen_line_height

    # 6. Draw author attribution
    current_y += author_spacing
    author_tokens = _truncate_tokens(
        tokenize_emojis(f"— {quote_author}"),
        draw,
        font_author,
        AUTHOR_FONT_SIZE,
        TEXT_MAX_WIDTH,
        emojis,
    )
    _draw_token_line(
        canvas,
        draw,
        author_tokens,
        TEXT_X,
        current_y,
        font_author,
        AUTHOR_FONT_SIZE,
        (225, 225, 225),
        emojis,
    )

    if not color:
        canvas = canvas.convert("L")

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    buf.seek(0)
    return buf
