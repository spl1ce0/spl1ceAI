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
MAX_ACCEPTANCE_CRITERIA = 6
MAX_LIKELY_AREAS = 5
MAX_DRAFT_LABELS = 4
MAX_ISSUE_IMAGES = 4

_VALID_MERMAID_PREFIXES = (
    "flowchart",
    "graph",
    "sequenceDiagram",
    "stateDiagram",
    "classDiagram",
    "erDiagram",
)

REPO_ARCHITECTURE_CONTEXT = """Repository: spl1ce0/spl1ceAI (Python discord.py 2.x bot with Components V2 UI + SQLite via asqlite)
Key cogs & subsystems:
- cogs/ai/ (`AI` cog, `ai.py`, `context.py`, `math_renderer.py`, `models.json`): hosted Gemini failover pipeline, BYOK providers (Gemini/OpenAI/Anthropic/Grok/DeepSeek/GLM), vision, image gen, weekly token quotas, `/ask`, `/summarize`, `/summon`, `/quota`, multi-channel chatbot.
- cogs/games/ (`Games` cog): Blackjack, Connect 4 (MCTS/PvP/matchmaking), `/wallet`, `/daily`.
- cogs/settings.py (`Settings` cog): `/settings` Components V2 UI for prefix, chatbot channels, log channel, reply ping, BYOK keys/models, custom prompt, footer toggles.
- cogs/billing/ (`Billing` cog): `/premium`, Polar.sh webhooks, `cogs/dashboard_api.py` OAuth2 REST API for the web dashboard.
- cogs/analytics/ (`Analytics` cog): owner telemetry dashboard, Matplotlib charts, server/user audit dossiers.
- cogs/tools.py (`Tools` cog): `/ytmp3`, `/avatar`, `/invite`, `/support`.
- cogs/fun.py (`Fun` cog): `/quote` (+ message context menu), `/are_you_alive`, `/sealion`, `/ban`.
- cogs/issues.py (`Issues` cog): interactive `!issue` / `!idea` GitHub issue builder with AI Q&A, screenshot/mockup uploads, and owner DM approval queue.
- cogs/dev.py (`Dev` cog): owner-only `!extensions`, `!update bot`, `!update web`, `!restart`, `!commands`, `!logs`, `!set_premium`, `/inspect`, `/blacklist`, `/givemoney`.
- cogs/help.py (`Help` cog): `/help` interactive command browser.
- cogs/errors.py (`ErrorHandler` cog): global error handler turning custom `BotError` exceptions into Components V2 error cards.
- cogs/utils/: `db.py` (`DatabaseManager`), `cards.py` (Components V2 notification cards), `github.py`, `issue_drafter.py`, `constants.py`, `exceptions.py`.
Conventions: Discord Components V2 (`ui.LayoutView`/`ui.Container`), custom `BotError` exceptions, prefix-only vs hybrid commands, `PRAGMA table_info` SQLite migrations, `unittest` tests in `tests/`."""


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
    """Structured GitHub issue draft produced and refined by AI."""

    title: str
    summary: str
    details: str = ""
    acceptance_criteria: list[str] = field(default_factory=list)
    likely_areas: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=lambda: [IDEA_LABEL])
    questions: list[str] = field(default_factory=list)
    mermaid_diagram: Optional[str] = None
    include_mermaid: bool = True
    mockup_prompt: Optional[str] = None
    ai_generated: bool = True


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


def build_raw_draft(raw_text: str) -> IssueDraft:
    """Creates a minimal non-AI draft directly from the user's raw text."""
    cleaned = raw_text.strip()
    return IssueDraft(
        title=build_idea_title(cleaned),
        summary=cleaned,
        details="",
        acceptance_criteria=[],
        likely_areas=[],
        labels=[IDEA_LABEL],
        questions=[],
        mermaid_diagram=None,
        include_mermaid=False,
        mockup_prompt=None,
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


def _sanitize_labels(raw_labels) -> list[str]:
    allowed = set(LABEL_METADATA.keys()) - {"community"}
    cleaned: list[str] = []
    if isinstance(raw_labels, list):
        for item in raw_labels:
            name = str(item or "").strip().lower()
            if name in allowed and name not in cleaned:
                cleaned.append(name)
            if len(cleaned) >= MAX_DRAFT_LABELS:
                break
    if not cleaned:
        cleaned.append(IDEA_LABEL)
    elif IDEA_LABEL not in cleaned and "bug" not in cleaned:
        cleaned.insert(0, IDEA_LABEL)
    return cleaned[:MAX_DRAFT_LABELS]


def _sanitize_mermaid(raw_diagram) -> Optional[str]:
    if not raw_diagram or not isinstance(raw_diagram, str):
        return None
    text = raw_diagram.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:mermaid)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()
    if not text:
        return None
    first_line = text.splitlines()[0].strip()
    if not any(first_line.startswith(prefix) for prefix in _VALID_MERMAID_PREFIXES):
        return None
    if len(text) > 1500:
        return None
    return text


def _extract_json_object(raw_response: str) -> Optional[dict]:
    if not raw_response:
        return None
    text = raw_response.strip()

    # Try fenced JSON block first
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    candidates = []
    if fenced:
        candidates.append(fenced.group(1))
    candidates.append(text)

    # Also try outermost braces slice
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


def parse_draft_json(raw_response: str, fallback_text: str) -> IssueDraft:
    """Parses the LLM's structured JSON response into an IssueDraft with safe fallbacks."""
    data = _extract_json_object(raw_response)
    if not data:
        logger.warning("IssueDrafter received non-JSON model output; falling back to structured text.")
        cleaned_fallback = (raw_response or fallback_text).strip()
        return IssueDraft(
            title=build_idea_title(fallback_text),
            summary=cleaned_fallback[:1200] or fallback_text.strip(),
            labels=[IDEA_LABEL],
            questions=[],
            ai_generated=True,
        )

    raw_title = str(data.get("title") or "").strip() or fallback_text
    title = build_idea_title(raw_title)
    summary = str(data.get("summary") or "").strip() or fallback_text.strip()
    details = str(data.get("details") or "").strip()
    acceptance_criteria = _clean_string_list(data.get("acceptance_criteria"), MAX_ACCEPTANCE_CRITERIA)
    likely_areas = _clean_string_list(data.get("likely_areas"), MAX_LIKELY_AREAS)
    labels = _sanitize_labels(data.get("labels"))
    questions = _clean_string_list(data.get("questions"), MAX_DRAFT_QUESTIONS)
    mermaid_diagram = _sanitize_mermaid(data.get("mermaid_diagram"))
    mockup_prompt_raw = str(data.get("mockup_prompt") or "").strip()
    mockup_prompt = mockup_prompt_raw[:400] if mockup_prompt_raw else None

    return IssueDraft(
        title=title,
        summary=summary,
        details=details,
        acceptance_criteria=acceptance_criteria,
        likely_areas=likely_areas,
        labels=labels,
        questions=questions,
        mermaid_diagram=mermaid_diagram,
        include_mermaid=bool(mermaid_diagram),
        mockup_prompt=mockup_prompt,
        ai_generated=True,
    )


def render_github_issue_markdown(
    draft: IssueDraft,
    *,
    command_used: str = "issue",
    requester_name: Optional[str] = None,
    guild_name: Optional[str] = None,
    is_owner: bool = True,
    uploaded_assets: Optional[Sequence[UploadedAsset]] = None,
    include_mermaid: Optional[bool] = None,
) -> str:
    """Renders a contributor-ready GitHub issue Markdown body from an IssueDraft."""
    sections: list[str] = []

    if draft.summary:
        sections.append(f"## Summary\n{draft.summary.strip()}")

    if draft.details:
        sections.append(f"## Details & Expected Behavior\n{draft.details.strip()}")

    if draft.acceptance_criteria:
        checklist = "\n".join(f"- [ ] {item}" for item in draft.acceptance_criteria)
        sections.append(f"## Acceptance Criteria\n{checklist}")

    if draft.likely_areas:
        areas = ", ".join(f"`{area}`" for area in draft.likely_areas)
        sections.append(f"## Likely Area\n{areas}")

    show_mermaid = draft.include_mermaid if include_mermaid is None else include_mermaid
    if show_mermaid and draft.mermaid_diagram:
        sections.append(f"## Flow Diagram\n```mermaid\n{draft.mermaid_diagram}\n```")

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


def _build_draft_prompt(
    raw_text: str,
    *,
    conversation_turns: Optional[Sequence[str]] = None,
    current_draft: Optional[IssueDraft] = None,
    has_images: bool = False,
) -> str:
    allowed_labels = ", ".join(sorted(set(LABEL_METADATA.keys()) - {"community"}))
    parts = [
        "You are an expert maintainer assistant for the spl1ceAI Discord bot repository.",
        "Your job is to turn a user's rough Discord message into a clear, actionable GitHub issue that contributors can implement accurately without guessing.",
        "",
        REPO_ARCHITECTURE_CONTEXT,
        "",
        "Return ONLY a single valid JSON object with these exact keys (no prose outside the JSON):",
        '{',
        '  "title": "Concise single-line issue title (<= 75 chars)",',
        '  "summary": "2-3 sentence plain-language overview of the goal or problem.",',
        '  "details": "Clear expected behavior, scope/non-goals, or bug repro details in clean Markdown.",',
        '  "acceptance_criteria": ["Concrete testable requirement 1", "Concrete testable requirement 2"],',
        '  "likely_areas": ["cogs/example.py", "cogs/utils/db.py"],',
        f'  "labels": ["subset of: {allowed_labels}"],',
        '  "questions": ["Up to 3 short, high-impact clarifying questions ONLY for genuine ambiguities; empty list [] once clarified"],',
        '  "mermaid_diagram": "Optional compact Mermaid flowchart/sequenceDiagram WITHOUT backtick fences if a flow diagram clarifies the issue, otherwise null",',
        '  "mockup_prompt": "Optional 1-sentence visual prompt for a Discord UI card/wireframe mockup if this issue changes UI, otherwise null"',
        '}',
        "",
        "Guidelines:",
        "- Keep questions sharp and practical (e.g., prefix-only vs slash, global vs per-server, owner-only vs public, exact edge cases). Do not ask trivial questions.",
        "- If the user already answered earlier questions, incorporate every answer into the updated draft and return [] for questions unless a major ambiguity remains.",
        "- Never invent repo files that don't exist; use the architecture context above.",
    ]
    if has_images:
        parts.append("- Attached images/screenshots are provided; inspect them closely and incorporate what you see into Summary/Details.")

    parts.append("")
    parts.append(f"INITIAL USER REQUEST:\n{raw_text.strip()}")

    if current_draft is not None:
        draft_snapshot = {
            "title": current_draft.title,
            "summary": current_draft.summary,
            "details": current_draft.details,
            "acceptance_criteria": current_draft.acceptance_criteria,
            "likely_areas": current_draft.likely_areas,
            "labels": current_draft.labels,
            "questions": current_draft.questions,
        }
        parts.append(f"\nPREVIOUS DRAFT:\n{json.dumps(draft_snapshot, indent=2)}")

    if conversation_turns:
        formatted_turns = "\n".join(f"- Follow-up {i}: {turn.strip()}" for i, turn in enumerate(conversation_turns, start=1) if turn.strip())
        if formatted_turns:
            parts.append(f"\nUSER FOLLOW-UP ANSWERS / REFINEMENTS:\n{formatted_turns}")

    return "\n".join(parts)


class IssueDrafter:
    """Uses the bot's ModelManager to draft, refine, and visualize GitHub issues."""

    def __init__(self, model_manager):
        self.model_manager = model_manager

    async def draft_issue(
        self,
        raw_text: str,
        *,
        images: Optional[Sequence[IssueImage]] = None,
        conversation_turns: Optional[Sequence[str]] = None,
        current_draft: Optional[IssueDraft] = None,
    ) -> IssueDraft:
        """Calls the hosted AI pipeline to generate or refine an IssueDraft."""
        img_list = [img for img in (images or []) if img.data and img.source != "mockup"]
        prompt = _build_draft_prompt(
            raw_text,
            conversation_turns=conversation_turns,
            current_draft=current_draft,
            has_images=bool(img_list),
        )

        contents: list = [prompt]
        for img in img_list[:MAX_ISSUE_IMAGES]:
            contents.append({"mime_type": img.mime_type, "data": img.data})

        response = await self.model_manager.execute(
            guild_settings={"llm_timeout": 25},
            contents=contents,
        )
        return parse_draft_json(response.text or "", fallback_text=raw_text)

    async def generate_mockup(self, draft: IssueDraft) -> Optional[IssueImage]:
        """Generates a clean Discord UI mockup image using the configured image-gen models."""
        base_prompt = (
            draft.mockup_prompt
            or f"Clean dark-mode Discord bot UI Components V2 card mockup for: {draft.title}. {draft.summary}"
        )
        full_prompt = (
            f"Crisp UI design mockup screenshot of a modern dark-mode Discord bot interface card "
            f"(Discord Components V2 style, clean typography, subtle accent border, readable buttons). "
            f"Feature: {base_prompt}"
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
