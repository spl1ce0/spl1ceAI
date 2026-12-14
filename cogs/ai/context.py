"""Shared input budgeting, independent of Discord and provider SDKs."""

import re

MAX_CONTEXT_TOKENS = 8192
REQUEST_OVERHEAD_TOKENS = 256
IMAGE_TOKENS = 2048
BYTES_PER_TOKEN = 3
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_TEXT_ATTACHMENT_BYTES = 256 * 1024
MAX_TOTAL_ATTACHMENT_BYTES = 16 * 1024 * 1024
MAX_ATTACHMENTS = 8
TRUNCATION_MARKER = "\n[Context truncated to fit token limit]\n"
_OMISSION_RESERVE_TOKENS = 16
_HISTORY_MESSAGE_SPLIT_RE = re.compile(r"\n(?=\[(?:User: |You \())")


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


def limit_contents(contents: list, budget: int) -> list:
    """Prioritize the final prompt, then attachments in their original order."""
    if budget <= 0:
        return []
    items = list(contents)
    prompt = None
    if items and isinstance(items[-1], str):
        prompt = items.pop()
        # Re-budget prepared history without cutting off the current question
        # or splitting multi-line history messages mid-message.
        opening = "<conversation_history>\n"
        separator = "\n</conversation_history>\n\n"
        if prompt.startswith(opening) and separator in prompt:
            history, question = prompt[len(opening):].rsplit(separator, 1)
            history_entries = _HISTORY_MESSAGE_SPLIT_RE.split(history) if history else []
            prompt = fit_prompt(question, history_entries, budget)
        else:
            prompt = truncate_text(prompt, budget)
        budget -= estimate_tokens(prompt)
    result = []
    omitted = 0
    for idx, item in enumerate(items):
        has_more = idx < len(items) - 1
        reserve = _OMISSION_RESERVE_TOKENS if (has_more or omitted > 0) else 0
        if isinstance(item, str):
            item_tokens = estimate_tokens(item)
            if item_tokens <= budget - (reserve if omitted > 0 else 0):
                result.append(item)
                budget -= item_tokens
            elif budget > reserve:
                fitted = truncate_text(item, budget - reserve)
                if fitted:
                    result.append(fitted)
                    budget -= estimate_tokens(fitted)
                else:
                    omitted += 1
            else:
                omitted += 1
        elif budget >= IMAGE_TOKENS:
            result.append(item)
            budget -= IMAGE_TOKENS
        else:
            omitted += 1
    if omitted > 0:
        note = f"[{omitted} attachment(s) omitted to fit token limit]\n"
        if estimate_tokens(note) <= budget:
            result.append(note)
            budget -= estimate_tokens(note)
    if prompt is not None:
        result.append(prompt)
    return result