"""Shared input budgeting, independent of Discord and provider SDKs."""

import re

MAX_CONTEXT_TOKENS = 8192
REQUEST_OVERHEAD_TOKENS = 256
IMAGE_TOKENS = 1024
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


def limit_contents(contents: list, budget: int, priority_image_count: int | None = None) -> list:
    """Prioritize the question, direct images (capped with history), history, then remaining attachments."""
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

    # 1. Reserve space for direct/priority images before chat history so busy
    #    channels cannot drop attached images, while capping image share when
    #    history is present so images cannot wipe out conversation context.
    has_history = bool(history_entries)
    priority_image_cap = (budget // 2) if has_history else budget
    priority_image_spent = 0
    priority_images_seen = 0
    for idx, item in enumerate(items):
        if isinstance(item, str):
            continue
        if priority_image_count is not None and priority_images_seen >= priority_image_count:
            break
        priority_images_seen += 1
        has_other_unkept = (len(kept) + 1) < len(items)
        reserve = _OMISSION_RESERVE_TOKENS if has_other_unkept else 0
        if (
            priority_image_spent + IMAGE_TOKENS <= priority_image_cap
            and budget - IMAGE_TOKENS >= reserve
        ):
            kept[idx] = item
            budget -= IMAGE_TOKENS
            priority_image_spent += IMAGE_TOKENS

    # 2. Fit recent conversation history before text files and overflow attachments.
    if history_entries is not None:
        has_remaining_items = len(kept) < len(items)
        reserve = _OMISSION_RESERVE_TOKENS if has_remaining_items else 0
        question_tokens = estimate_tokens(question)
        history_budget = max(0, budget - reserve)
        prompt = fit_prompt(question, history_entries, question_tokens + history_budget)
        budget -= max(0, estimate_tokens(prompt) - question_tokens)

    # 3. Fit remaining attachments (text files, history/overflow images) in order.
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
        elif budget - IMAGE_TOKENS >= (reserve if (has_more or omitted > 0) else 0):
            kept[idx] = item
            budget -= IMAGE_TOKENS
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