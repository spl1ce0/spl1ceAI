"""Shared input budgeting, independent of Discord and provider SDKs."""

MAX_CONTEXT_TOKENS = 8192
REQUEST_OVERHEAD_TOKENS = 256
IMAGE_TOKENS = 2048
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_TEXT_ATTACHMENT_BYTES = 256 * 1024
MAX_TOTAL_ATTACHMENT_BYTES = 16 * 1024 * 1024
MAX_ATTACHMENTS = 8
TRUNCATION_MARKER = "\n[Context truncated to fit token limit]\n"


def estimate_tokens(text: str) -> int:
    # One token per UTF-8 byte deliberately overestimates ordinary text across
    # providers, unlike chars/4, which undercounts code, CJK, and emoji.
    return len(text.encode("utf-8"))


def truncate_text(text: str, budget: int) -> str:
    if budget <= 0:
        return ""
    if estimate_tokens(text) <= budget:
        return text
    marker = TRUNCATION_MARKER if budget >= estimate_tokens(TRUNCATION_MARKER) else ""
    prefix = text.encode("utf-8")[:budget - estimate_tokens(marker)].decode("utf-8", errors="ignore")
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
        # Re-budget prepared history without cutting off the current question.
        opening = "<conversation_history>\n"
        separator = "\n</conversation_history>\n\n"
        if prompt.startswith(opening) and separator in prompt:
            history, question = prompt[len(opening):].split(separator, 1)
            prompt = fit_prompt(question, history.split("\n"), budget)
        else:
            prompt = truncate_text(prompt, budget)
        budget -= estimate_tokens(prompt)
    result = []
    for item in items:
        if isinstance(item, str):
            fitted = truncate_text(item, budget)
            if fitted:
                result.append(fitted)
                budget -= estimate_tokens(fitted)
        elif budget >= IMAGE_TOKENS:
            result.append(item)
            budget -= IMAGE_TOKENS
    if prompt is not None:
        result.append(prompt)
    return result