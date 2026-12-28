"""Shared input budgeting, independent of Discord and provider SDKs."""

import math
import re
from typing import NamedTuple

MAX_CONTEXT_TOKENS = 8192
REQUEST_OVERHEAD_TOKENS = 256
IMAGE_TOKENS = 1024
AUDIO_TOKENS_PER_SECOND = 32
MIN_AUDIO_TOKENS = 256
DEFAULT_AUDIO_TOKENS = 1024
MAX_AUDIO_DURATION_SECONDS = 180
BYTES_PER_TOKEN = 3
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_AUDIO_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_TEXT_ATTACHMENT_BYTES = 256 * 1024
MAX_TOTAL_ATTACHMENT_BYTES = 16 * 1024 * 1024
MAX_ATTACHMENTS = 8
TRUNCATION_MARKER = "\n[Context truncated to fit token limit]\n"
_OMISSION_RESERVE_TOKENS = 16
_MIN_HISTORY_RESERVE_FOR_AUDIO = 1024
_MP3_SYNC_SCAN_LIMIT = 64 * 1024
_HISTORY_MESSAGE_SPLIT_RE = re.compile(r"\n(?=\[(?:User: |You \())")

_MPEG1_L3_BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_MPEG2_L3_BITRATES = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
_MPEG_SAMPLE_RATES = {
    3: (44100, 48000, 32000),  # MPEG 1
    2: (22050, 24000, 16000),  # MPEG 2
    0: (11025, 12000, 8000),   # MPEG 2.5
}


class MP3Info(NamedTuple):
    duration_seconds: float
    bitrate_kbps: int
    sample_rate: int


def is_audio_item(item) -> bool:
    if isinstance(item, dict):
        if item.get("type") == "audio":
            return True
        mime = str(item.get("mime_type", "")).lower()
        return mime.startswith("audio/")
    inline_data = getattr(item, "inline_data", None)
    if inline_data is not None:
        mime = str(getattr(inline_data, "mime_type", "") or "").lower()
        return mime.startswith("audio/")
    return False


def estimate_audio_tokens(duration_seconds: float) -> int:
    if duration_seconds <= 0:
        return MIN_AUDIO_TOKENS
    return max(MIN_AUDIO_TOKENS, int(math.ceil(duration_seconds * AUDIO_TOKENS_PER_SECOND)))


def estimate_item_tokens(item) -> int:
    if isinstance(item, str):
        return estimate_tokens(item)
    if is_audio_item(item):
        if isinstance(item, dict):
            est = item.get("estimated_tokens")
            if isinstance(est, int) and est > 0:
                return est
            dur = item.get("duration_seconds")
            if isinstance(dur, (int, float)) and dur >= 0:
                return estimate_audio_tokens(float(dur))
        return DEFAULT_AUDIO_TOKENS
    return IMAGE_TOKENS


def _parse_mp3_frame_header(data: bytes, pos: int):
    """Parses a 4-byte MPEG Layer III frame header at pos, or returns None."""
    if pos < 0 or pos + 4 > len(data):
        return None
    b0, b1, b2, b3 = data[pos], data[pos + 1], data[pos + 2], data[pos + 3]
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        return None
    version = (b1 >> 3) & 0x03
    layer = (b1 >> 1) & 0x03
    if version == 1 or layer != 1:  # reserved version or non-Layer-III
        return None
    bitrate_idx = (b2 >> 4) & 0x0F
    sr_idx = (b2 >> 2) & 0x03
    if bitrate_idx == 0 or bitrate_idx == 15 or sr_idx == 3:
        return None
    padding = (b2 >> 1) & 0x01
    channel_mode = (b3 >> 6) & 0x03
    bitrate_table = _MPEG1_L3_BITRATES if version == 3 else _MPEG2_L3_BITRATES
    bitrate_kbps = bitrate_table[bitrate_idx]
    sample_rate = _MPEG_SAMPLE_RATES[version][sr_idx]
    if bitrate_kbps <= 0 or sample_rate <= 0:
        return None
    if version == 3:
        frame_size = (144 * bitrate_kbps * 1000 // sample_rate) + padding
        samples_per_frame = 1152
    else:
        frame_size = (72 * bitrate_kbps * 1000 // sample_rate) + padding
        samples_per_frame = 576
    if frame_size < 4:
        return None
    return version, layer, bitrate_kbps, sample_rate, channel_mode, frame_size, samples_per_frame


def inspect_mp3(data: bytes) -> MP3Info:
    """Validates MP3 bytes and estimates duration in pure Python. Raises ValueError if invalid."""
    if not data or len(data) < 4:
        raise ValueError("Audio file is empty or unreadable.")

    offset = 0
    # Skip one or more leading ID3v2 metadata tags.
    for _ in range(4):
        if data[offset:offset + 3] != b"ID3":
            break
        if len(data) - offset < 10:
            raise ValueError("Corrupted MP3: truncated ID3v2 header.")
        size_bytes = data[offset + 6:offset + 10]
        if any(b >= 0x80 for b in size_bytes):
            raise ValueError("Corrupted MP3: invalid ID3v2 header size.")
        tag_size = (
            (size_bytes[0] << 21)
            | (size_bytes[1] << 14)
            | (size_bytes[2] << 7)
            | size_bytes[3]
        )
        footer_size = 10 if (data[offset + 5] & 0x10) else 0
        offset += 10 + tag_size + footer_size
        if offset >= len(data):
            raise ValueError("Corrupted MP3: file contains no audio frames.")

    audio_end = len(data)
    if audio_end - offset > 128 and data[-128:-125] == b"TAG":
        audio_end -= 128

    scan_limit = min(audio_end - 4, offset + _MP3_SYNC_SCAN_LIMIT)
    pos = offset
    while pos <= scan_limit:
        if data[pos] != 0xFF:
            pos = data.find(b"\xff", pos + 1, scan_limit + 1)
            if pos == -1:
                break
        parsed = _parse_mp3_frame_header(data, pos)
        if parsed is not None:
            version, layer, bitrate_kbps, sample_rate, channel_mode, frame_size, samples_per_frame = parsed
            next_pos = pos + frame_size
            if next_pos <= audio_end:
                valid_frame = False
                if next_pos + 4 <= audio_end:
                    nxt = _parse_mp3_frame_header(data, next_pos)
                    if nxt is not None and nxt[0] == version and nxt[1] == layer:
                        valid_frame = True
                else:
                    # Single-frame clip ending right at audio_end (allowing up to 3 trailing pad bytes).
                    valid_frame = (audio_end - next_pos) < 4

                if valid_frame:
                    duration = None
                    # Check Xing / Info VBR header inside frame 0.
                    if version == 3:
                        side_info = 17 if channel_mode == 3 else 32
                    else:
                        side_info = 9 if channel_mode == 3 else 17
                    xing_pos = pos + 4 + side_info
                    if xing_pos + 12 <= next_pos and data[xing_pos:xing_pos + 4] in (b"Xing", b"Info"):
                        flags = int.from_bytes(data[xing_pos + 4:xing_pos + 8], "big")
                        if flags & 0x01:
                            total_frames = int.from_bytes(data[xing_pos + 8:xing_pos + 12], "big")
                            if total_frames > 0:
                                duration = (total_frames * samples_per_frame) / float(sample_rate)
                    # Check Fraunhofer VBRI header at offset 36 inside frame 0.
                    vbri_pos = pos + 36
                    if duration is None and vbri_pos + 18 <= next_pos and data[vbri_pos:vbri_pos + 4] == b"VBRI":
                        total_frames = int.from_bytes(data[vbri_pos + 14:vbri_pos + 18], "big")
                        if total_frames > 0:
                            duration = (total_frames * samples_per_frame) / float(sample_rate)

                    if duration is None:
                        # Walk MPEG frames for exact duration on both CBR and headerless VBR files.
                        walk_pos = pos
                        walked_duration = 0.0
                        walked_frames = 0
                        while walk_pos + 4 <= audio_end:
                            f_parsed = _parse_mp3_frame_header(data, walk_pos)
                            if f_parsed is None or f_parsed[0] != version or f_parsed[1] != layer:
                                break
                            f_sr = f_parsed[3]
                            f_size = f_parsed[5]
                            f_spf = f_parsed[6]
                            if walk_pos + f_size > audio_end:
                                break
                            walked_duration += f_spf / float(f_sr)
                            walked_frames += 1
                            walk_pos += f_size
                        if walked_frames > 0 and (audio_end - walk_pos) < max(frame_size, 128):
                            duration = walked_duration
                        else:
                            audio_bytes = max(frame_size, audio_end - pos)
                            duration = (audio_bytes * 8.0) / (bitrate_kbps * 1000.0)

                    return MP3Info(
                        duration_seconds=duration,
                        bitrate_kbps=bitrate_kbps,
                        sample_rate=sample_rate,
                    )
        pos += 1

    raise ValueError("File is corrupted or not a valid MP3 audio file.")


def inspect_ogg(data: bytes, *, hint_duration: float | None = None) -> MP3Info:
    """Validates OGG (Opus/Vorbis) audio bytes and estimates duration in pure Python."""
    if not data or len(data) < 28 or data[:4] != b"OggS" or data[4] != 0:
        raise ValueError("File is corrupted or not a valid OGG audio file.")

    n_seg = data[26]
    payload_start = 27 + n_seg
    if payload_start > len(data):
        raise ValueError("Corrupted OGG: truncated page header.")
    payload_len = sum(data[27:payload_start])
    if payload_start + payload_len > len(data):
        raise ValueError("Corrupted OGG: truncated page payload.")

    bos = data[payload_start:payload_start + payload_len]
    pre_skip = 0
    if bos.startswith(b"OpusHead") and len(bos) >= 19:
        # RFC 7845: Opus granule position always uses a 48 kHz clock.
        sample_rate = 48000
        pre_skip = int.from_bytes(bos[10:12], "little")
    elif bos.startswith(b"\x01vorbis") and len(bos) >= 16:
        sample_rate = int.from_bytes(bos[12:16], "little")
        if sample_rate <= 0:
            raise ValueError("Corrupted OGG: invalid Vorbis sample rate.")
    else:
        raise ValueError("Corrupted or unsupported OGG audio stream.")

    duration = None
    search_end = len(data)
    while search_end >= 28:
        page_pos = data.rfind(b"OggS", 0, search_end)
        if page_pos == -1:
            break
        if (
            page_pos + 27 <= len(data)
            and data[page_pos + 4] == 0
            and (data[page_pos + 5] & 0xF8) == 0
        ):
            seg_count = data[page_pos + 26]
            if page_pos + 27 + seg_count <= len(data):
                granule = int.from_bytes(data[page_pos + 6:page_pos + 14], "little", signed=True)
                if granule >= 0:
                    duration = max(0.0, (granule - pre_skip) / float(sample_rate))
                    break
        search_end = page_pos

    if duration is None:
        if isinstance(hint_duration, (int, float)) and hint_duration > 0:
            duration = float(hint_duration)
        else:
            duration = 0.0

    bitrate_kbps = int((len(data) * 8) / (duration * 1000.0)) if duration > 0 else 0
    return MP3Info(
        duration_seconds=duration,
        bitrate_kbps=bitrate_kbps,
        sample_rate=sample_rate,
    )


def inspect_audio(data: bytes, mime_type: str = "audio/mpeg", *, hint_duration: float | None = None) -> MP3Info:
    """Validates MP3 or OGG audio bytes and returns duration/rate metadata."""
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if mime in ("audio/ogg", "audio/opus", "application/ogg"):
        return inspect_ogg(data, hint_duration=hint_duration)
    return inspect_mp3(data)


def estimate_tokens(text: str) -> int:
    # Conservative tokenizer-independent estimate: ~3 UTF-8 bytes per token
    # (English averages ~4 bytes/token, code ~2.5-3, CJK/emoji 1.5-3).
    utf8_len = len(text.encode("utf-8"))
    return (utf8_len + BYTES_PER_TOKEN - 1) // BYTES_PER_TOKEN


def truncate_text(text: str, budget: int) -> str:
    if budget <= 0:
        return ""
    if estimate_tokens(text) <= budget:
        return text
    marker = TRUNCATION_MARKER if budget >= estimate_tokens(TRUNCATION_MARKER) else ""
    allowed_bytes = (budget - estimate_tokens(marker)) * BYTES_PER_TOKEN
    prefix = text.encode("utf-8")[:allowed_bytes].decode("utf-8", errors="ignore")
    return prefix + marker


def fit_prompt(prompt: str, history_lines: list[str], budget: int) -> str:
    """Keep the question, then a contiguous suffix of whole history messages."""
    prompt = truncate_text(prompt, budget)
    remaining = budget - estimate_tokens(prompt)
    opening = "<conversation_history>\n"
    closing = "\n</conversation_history>\n\n"
    remaining -= estimate_tokens(opening + closing)
    kept = []
    for line in reversed(history_lines):
        cost = estimate_tokens(line) + (1 if kept else 0)
        if cost > remaining:
            break
        kept.append(line)
        remaining -= cost
    if not kept:
        return prompt
    return opening + "\n".join(reversed(kept)) + closing + prompt


def limit_contents(contents: list, budget: int, priority_image_count: int | None = None) -> list:
    """Prioritize the question, direct media (capped with history), history, then remaining attachments."""
    if budget <= 0:
        return []
    items = list(contents)
    prompt = None
    question = None
    history_entries = None
    if items and isinstance(items[-1], str):
        prompt = items.pop()
        # Re-budget prepared history without cutting off the current question
        # or splitting multi-line history messages mid-message.
        opening = "<conversation_history>\n"
        separator = "\n</conversation_history>\n\n"
        if prompt.startswith(opening) and separator in prompt:
            history, raw_question = prompt[len(opening):].rsplit(separator, 1)
            history_entries = _HISTORY_MESSAGE_SPLIT_RE.split(history) if history else []
            question = truncate_text(raw_question, budget)
            budget -= estimate_tokens(question)
        else:
            prompt = truncate_text(prompt, budget)
            budget -= estimate_tokens(prompt)

    kept: dict[int, object] = {}
    omitted = 0

    # 1. Reserve space for direct/priority media before chat history so busy
    #    channels cannot drop attached images/audio, while capping media share
    #    when history is present so attachments cannot wipe out conversation context.
    has_history = bool(history_entries)
    priority_media_cap = (budget // 2) if has_history else budget
    priority_media_spent = 0
    priority_media_seen = 0
    for idx, item in enumerate(items):
        if isinstance(item, str):
            continue
        if priority_image_count is not None and priority_media_seen >= priority_image_count:
            break
        priority_media_seen += 1
        item_cost = estimate_item_tokens(item)
        has_other_unkept = (len(kept) + 1) < len(items)
        reserve = _OMISSION_RESERVE_TOKENS if has_other_unkept else 0
        effective_cap = priority_media_cap
        if has_history and priority_media_spent == 0 and is_audio_item(item):
            effective_cap = max(priority_media_cap, budget - _MIN_HISTORY_RESERVE_FOR_AUDIO)
        if (
            priority_media_spent + item_cost <= effective_cap
            and budget - item_cost >= reserve
        ):
            kept[idx] = item
            budget -= item_cost
            priority_media_spent += item_cost

    # 2. Fit recent conversation history before text files and overflow attachments.
    if history_entries is not None:
        has_remaining_items = len(kept) < len(items)
        reserve = _OMISSION_RESERVE_TOKENS if has_remaining_items else 0
        question_tokens = estimate_tokens(question)
        history_budget = max(0, budget - reserve)
        prompt = fit_prompt(question, history_entries, question_tokens + history_budget)
        budget -= max(0, estimate_tokens(prompt) - question_tokens)

    # 3. Fit remaining attachments (text files, history/overflow media) in order.
    remaining_indices = [idx for idx in range(len(items)) if idx not in kept]
    for pos, idx in enumerate(remaining_indices):
        item = items[idx]
        has_more = pos < len(remaining_indices) - 1
        reserve = _OMISSION_RESERVE_TOKENS if (has_more or omitted > 0) else 0
        if isinstance(item, str):
            item_tokens = estimate_tokens(item)
            if item_tokens <= budget - (reserve if omitted > 0 else 0):
                kept[idx] = item
                budget -= item_tokens
            elif budget > reserve:
                fitted = truncate_text(item, budget - reserve)
                if fitted:
                    kept[idx] = fitted
                    budget -= estimate_tokens(fitted)
                else:
                    omitted += 1
            else:
                omitted += 1
        else:
            item_cost = estimate_item_tokens(item)
            if budget - item_cost >= (reserve if (has_more or omitted > 0) else 0):
                kept[idx] = item
                budget -= item_cost
            else:
                omitted += 1

    result = [kept[idx] for idx in range(len(items)) if idx in kept]
    if omitted > 0:
        note = f"[{omitted} attachment(s) omitted to fit token limit]\n"
        if estimate_tokens(note) <= budget:
            result.append(note)
            budget -= estimate_tokens(note)
    if prompt is not None:
        result.append(prompt)
    return result