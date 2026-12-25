import base64
from dataclasses import dataclass, field
import json
import logging
import re
from typing import Iterable, Optional, Sequence

from cogs.utils.github import (
    IDEA_LABEL,
    LABEL_METADATA,
    UploadedAsset,
    build_idea_title,
)

logger = logging.getLogger(__name__)

MAX_DRAFT_QUESTIONS = 3
MAX_BEHAVIOR_POINTS = 6
MAX_DRAFT_LABELS = 3
MAX_ISSUE_IMAGES = 4

PRODUCT_OVERVIEW = (
    "spl1ceAI is a Discord bot with AI chat (text, vision, image generation), "
    "server settings, mini-games (Blackjack, Connect 4, economy), utility commands "
    "(YouTube-to-MP3, quote cards, avatar/invite/support), and a companion web dashboard."
)

_MOCKUP_REQUEST_RE = re.compile(
    r"\b(?:generate|create|make|add|draw|show)\b.*\b(?:mockup|mock-up|wireframe|visual|image)\b",
    re.IGNORECASE,
)


@dataclass
class IssueImage:
    """Represents a screenshot or AI-generated mockup attached to an issue draft."""

    filename: str
    mime_type: str
    data: bytes
    source: str = "attachment"  # "attachment" or "mockup"
    caption: str = ""


@dataclass
class IssueDraft:
    """Concise, behavior-focused GitHub issue draft."""

    title: str
    summary: str
    expected_behavior: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=lambda: [IDEA_LABEL])
    issue_type: str = "idea"  # "idea" or "bug"
    ai_generated: bool = True


@dataclass
class IssueTurnResult:
    """Result of one collaborative AI turn: either ask clarifying questions or present a coherent draft."""

    needs_clarification: bool
    understanding: str
    questions: list[str]
    draft: IssueDraft
    input_tokens: int = 0
    output_tokens: int = 0
    model_name: str = ""
    provider: str = ""
    estimated_cost: float = 0.0


def is_mockup_request(text: str) -> bool:
    """Returns True when a user reply explicitly asks the bot to generate a visual mockup."""
    return bool(_MOCKUP_REQUEST_RE.search(text or ""))


def serialize_issue_images(images: Sequence[IssueImage]) -> str:
    """Serializes issue images to JSON with base64 payloads for SQLite persistence."""
    payload = []
    for img in images[:MAX_ISSUE_IMAGES]:
        if not img.data:
            continue
        payload.append(
            {
                "filename": img.filename,
                "mime_type": img.mime_type,
                "source": img.source,
                "caption": img.caption,
                "b64": base64.b64encode(img.data).decode("ascii"),
            }
        )
    return json.dumps(payload)


def deserialize_issue_images(raw_json: Optional[str]) -> list[IssueImage]:
    """Deserializes issue images from SQLite JSON back into IssueImage objects."""
    if not raw_json:
        return []
    try:
        items = json.loads(raw_json)
    except Exception:
        return []
    if not isinstance(items, list):
        return []

    images: list[IssueImage] = []
    for item in items[:MAX_ISSUE_IMAGES]:
        if not isinstance(item, dict) or not item.get("b64"):
            continue
        try:
            data = base64.b64decode(item["b64"])
        except Exception:
            continue
        if not data:
            continue
        images.append(
            IssueImage(
                filename=str(item.get("filename") or "attachment.png"),
                mime_type=str(item.get("mime_type") or "image/png"),
                data=data,
                source=str(item.get("source") or "attachment"),
                caption=str(item.get("caption") or ""),
            )
        )
    return images


def build_raw_draft(raw_text: str, *, issue_type: str = "idea") -> IssueDraft:
    """Creates a minimal non-AI draft directly from the user's raw text."""
    cleaned = raw_text.strip()
    labels = ["bug"] if issue_type == "bug" else [IDEA_LABEL]
    return IssueDraft(
        title=build_idea_title(cleaned),
        summary=cleaned,
        expected_behavior=[],
        labels=labels,
        issue_type=issue_type,
        ai_generated=False,
    )


def _clean_string_list(value, limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    seen = set()
    for item in value:
        text = str(item or "").strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= limit:
            break
    return out


def _sanitize_labels(raw_labels, *, issue_type: str = "idea") -> list[str]:
    allowed = set(LABEL_METADATA.keys()) - {"community"}
    cleaned: list[str] = []
    if isinstance(raw_labels, list):
        for item in raw_labels:
            name = str(item or "").strip().lower()
            if name in allowed and name not in cleaned:
                cleaned.append(name)
            if len(cleaned) >= MAX_DRAFT_LABELS:
                break

    default_label = "bug" if issue_type == "bug" else IDEA_LABEL
    if not cleaned:
        cleaned.append(default_label)
    elif issue_type == "bug" and "bug" not in cleaned:
        cleaned.insert(0, "bug")
    elif issue_type != "bug" and IDEA_LABEL not in cleaned and "bug" not in cleaned:
        cleaned.insert(0, IDEA_LABEL)
    return cleaned[:MAX_DRAFT_LABELS]


def _extract_json_object(raw_response: str) -> Optional[dict]:
    if not raw_response:
        return None
    text = raw_response.strip()

    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    candidates = []
    if fenced:
        candidates.append(fenced.group(1))
    candidates.append(text)

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            continue
    return None


def parse_turn_json(
    raw_response: str,
    fallback_text: str,
    *,
    issue_type: str = "idea",
    force_draft: bool = False,
) -> IssueTurnResult:
    """Parses the LLM JSON output into an IssueTurnResult (clarify vs ready draft)."""
    data = _extract_json_object(raw_response)
    if not data:
        logger.warning("IssueDrafter received non-JSON model output; falling back to concise draft.")
        cleaned_fallback = (raw_response or fallback_text).strip()
        draft = IssueDraft(
            title=build_idea_title(fallback_text),
            summary=cleaned_fallback[:500] or fallback_text.strip(),
            expected_behavior=[],
            labels=_sanitize_labels([], issue_type=issue_type),
            issue_type=issue_type,
            ai_generated=True,
        )
        return IssueTurnResult(
            needs_clarification=False,
            understanding="",
            questions=[],
            draft=draft,
        )

    draft_data = data.get("draft") if isinstance(data.get("draft"), dict) else data
    raw_title = str(draft_data.get("title") or "").strip() or fallback_text
    title = build_idea_title(raw_title)
    summary = str(draft_data.get("summary") or "").strip() or fallback_text.strip()
    expected_behavior = _clean_string_list(
        draft_data.get("expected_behavior") or draft_data.get("acceptance_criteria"),
        MAX_BEHAVIOR_POINTS,
    )
    labels = _sanitize_labels(draft_data.get("labels"), issue_type=issue_type)
    questions = _clean_string_list(data.get("questions"), MAX_DRAFT_QUESTIONS)
    understanding = str(data.get("understanding") or "").strip()

    needs_clarification = bool(data.get("needs_clarification")) and bool(questions) and not force_draft

    draft = IssueDraft(
        title=title,
        summary=summary,
        expected_behavior=expected_behavior,
        labels=labels,
        issue_type=issue_type,
        ai_generated=True,
    )
    return IssueTurnResult(
        needs_clarification=needs_clarification,
        understanding=understanding,
        questions=[] if force_draft else questions,
        draft=draft,
    )


def render_github_issue_markdown(
    draft: IssueDraft,
    *,
    command_used: str = "issue",
    requester_name: Optional[str] = None,
    guild_name: Optional[str] = None,
    is_owner: bool = True,
    uploaded_assets: Optional[Sequence[UploadedAsset]] = None,
) -> str:
    """Renders a concise, value-dense GitHub issue Markdown body from an IssueDraft."""
    sections: list[str] = []

    if draft.summary:
        sections.append(draft.summary.strip())

    if draft.expected_behavior:
        heading = "## Expected Behavior"
        bullets = "\n".join(f"- {item}" for item in draft.expected_behavior)
        sections.append(f"{heading}\n{bullets}")

    if uploaded_assets:
        img_lines = []
        for asset in uploaded_assets:
            alt = (asset.caption or asset.filename).replace("]", "").replace("[", "")
            img_lines.append(f"![{alt}]({asset.url})")
        sections.append("## Visuals & Attachments\n" + "\n\n".join(img_lines))

    cmd_label = f"!{command_used.lstrip('!')}"
    if is_owner:
        footer = f"_Filed from Discord via `{cmd_label}`_"
    else:
        who = requester_name or "community member"
        origin = f" in **{guild_name}**" if guild_name else ""
        footer = f"_Submitted from Discord via `{cmd_label}` by **{who}**{origin} (approved by owner)_"

    body = "\n\n".join(sections).strip()
    return f"{body}\n\n---\n{footer}"


def _build_turn_prompt(
    raw_text: str,
    *,
    issue_type: str = "idea",
    conversation_turns: Optional[Sequence[str]] = None,
    current_draft: Optional[IssueDraft] = None,
    has_images: bool = False,
    force_draft: bool = False,
) -> str:
    allowed_labels = ", ".join(sorted(set(LABEL_METADATA.keys()) - {"community"}))
    kind_hint = "Bug Report" if issue_type == "bug" else "Feature / Idea"

    parts = [
        "You are helping a user write a tight, value-dense GitHub issue for the spl1ceAI Discord bot.",
        PRODUCT_OVERVIEW,
        "",
        "Your goal is to pinpoint the INTENDED BEHAVIOR with the user — NOT internal code or file paths.",
        "- If the request is vague or ambiguous (for example 'support for mp3 files' without saying where or how MP3s should be handled), set \"needs_clarification\": true and ask 2-3 crisp, direct questions (each <= 95 characters so it fits cleanly in a Discord modal) about the intended user-facing behavior.",
        "- Do NOT ask fluff or trivia questions. Only ask what is genuinely needed to make the issue coherent.",
        "- Once the user answers (or if the initial request is already clear and specific), set \"needs_clarification\": false and produce a tight, value-dense draft.",
        "- Keep the draft concise and high-signal: a crisp title, a 1-2 sentence summary, and a short bullet list of concrete expected behavior. No filler prose, no guessed file paths.",
        "",
        "Return ONLY a single valid JSON object with these exact keys (no prose outside the JSON):",
        "{",
        '  "needs_clarification": true or false,',
        '  "understanding": "1 short sentence confirming what you understood so far",',
        '  "questions": ["Up to 3 short behavioral questions if needs_clarification is true, otherwise []"],',
        '  "draft": {',
        '    "title": "Concise single-line issue title (<= 75 chars)",',
        '    "summary": "1-2 short, value-dense sentences describing the goal or bug.",',
        '    "expected_behavior": ["Concrete behavior bullet 1", "Concrete behavior bullet 2"],',
        f'    "labels": ["1-3 labels from: {allowed_labels}"]',
        "  }",
        "}",
    ]

    if force_draft:
        parts.append("")
        parts.append(
            "IMPORTANT: The user chose to draft now. You MUST set \"needs_clarification\": false, "
            "\"questions\": [], and produce the best concise draft from what you have."
        )

    if has_images:
        parts.append("- Attached screenshots are provided; inspect them and use what you see.")

    parts.append("")
    parts.append(f"ISSUE TYPE: {kind_hint}")
    parts.append(f"USER REQUEST:\n{raw_text.strip()}")

    if current_draft is not None:
        snapshot = {
            "title": current_draft.title,
            "summary": current_draft.summary,
            "expected_behavior": current_draft.expected_behavior,
            "labels": current_draft.labels,
        }
        parts.append(f"\nCURRENT DRAFT:\n{json.dumps(snapshot, indent=2)}")

    if conversation_turns:
        formatted = "\n".join(
            f"- User reply {i}: {turn.strip()}"
            for i, turn in enumerate(conversation_turns, start=1)
            if turn.strip()
        )
        if formatted:
            parts.append(f"\nCONVERSATION SO FAR:\n{formatted}")

    return "\n".join(parts)


class IssueDrafter:
    """Uses the bot's ModelManager to clarify and draft concise, behavior-focused GitHub issues."""

    def __init__(self, model_manager):
        self.model_manager = model_manager

    async def process_turn(
        self,
        raw_text: str,
        *,
        issue_type: str = "idea",
        images: Optional[Sequence[IssueImage]] = None,
        conversation_turns: Optional[Sequence[str]] = None,
        current_draft: Optional[IssueDraft] = None,
        force_draft: bool = False,
        guild_settings: Optional[dict] = None,
    ) -> IssueTurnResult:
        """Runs one collaborative turn: returns either clarifying questions or a ready draft."""
        img_list = [img for img in (images or []) if img.data and img.source != "mockup"]
        prompt = _build_turn_prompt(
            raw_text,
            issue_type=issue_type,
            conversation_turns=conversation_turns,
            current_draft=current_draft,
            has_images=bool(img_list),
            force_draft=force_draft,
        )

        contents: list = [prompt]
        for img in img_list[:MAX_ISSUE_IMAGES]:
            contents.append({"mime_type": img.mime_type, "data": img.data})

        # Preserve guild BYOK/tier settings while stripping server custom_prompt so JSON output stays valid
        effective_settings = dict(guild_settings or {})
        effective_settings["custom_prompt"] = None
        effective_settings["llm_timeout"] = max(25, int(effective_settings.get("llm_timeout") or 25))

        response = await self.model_manager.execute(
            guild_settings=effective_settings,
            contents=contents,
        )
        result = parse_turn_json(
            response.text or "",
            fallback_text=raw_text,
            issue_type=issue_type,
            force_draft=force_draft,
        )
        usage_meta = getattr(response, "usage_metadata", None)
        if usage_meta is not None:
            result.input_tokens = int(getattr(usage_meta, "prompt_token_count", 0) or 0)
            result.output_tokens = int(getattr(usage_meta, "candidates_token_count", 0) or 0)
        result.model_name = str(getattr(response, "model_name", "") or "")
        result.provider = str(getattr(response, "provider", "") or "")
        result.estimated_cost = float(getattr(response, "estimated_cost", 0.0) or 0.0)
        return result

    async def generate_mockup(self, draft: IssueDraft) -> Optional[IssueImage]:
        """Generates a clean Discord UI mockup image on request using configured image-gen models."""
        behavior_summary = "; ".join(draft.expected_behavior[:3])
        full_prompt = (
            f"Clean dark-mode Discord bot interface mockup (Discord Components V2 style, "
            f"clean typography, neutral dark card, readable buttons). "
            f"Feature: {draft.title}. {draft.summary}"
            + (f" Key behavior: {behavior_summary}" if behavior_summary else "")
        )

        candidates: Iterable[str] = list(getattr(self.model_manager, "pipeline", []) or [])
        models = getattr(self.model_manager, "models", {}) or {}
        seen = set()
        ordered_models = []
        for name in candidates:
            if name in models and name not in seen:
                seen.add(name)
                ordered_models.append(models[name])
        for name, model in models.items():
            if name not in seen:
                ordered_models.append(model)

        for model in ordered_models:
            gen_fn = getattr(model, "_generate_image", None)
            if not callable(gen_fn):
                continue
            try:
                img_bytes, filename = await gen_fn(full_prompt)
                if img_bytes:
                    return IssueImage(
                        filename=filename or "ai_mockup.png",
                        mime_type="image/png",
                        data=img_bytes,
                        source="mockup",
                        caption=f"AI-generated UI mockup for {draft.title}",
                    )
            except Exception as exc:
                logger.warning("Mockup generation failed on model %s: %s", getattr(model, "name", "?"), exc)

        return None
