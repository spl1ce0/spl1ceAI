import base64
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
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

DEFAULT_CONTEXT_MAX_CHARS = 10000
VISION_CONTEXT_MAX_CHARS = 5800

PRODUCT_OVERVIEW = (
    "spl1ceAI is a Discord bot with AI chat (text, vision, image generation, weekly quotas, BYOK), "
    "server settings (/settings), mini-games (Blackjack, Connect 4, wallet/daily economy), utility commands "
    "(/ytmp3, /quote, /avatar, /invite, /support), interactive !issue/!idea GitHub drafting, "
    "owner analytics/dev tooling, and a companion web dashboard."
)

_REPO_ROOT = Path(__file__).resolve().parents[2]

_SUBSYSTEM_READMES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "AI Subsystem",
        "cogs/ai/README.md",
        (
            "ai", "chat", "chatbot", "ask", "summarize", "summon", "quota", "token",
            "vision", "image", "byok", "model", "gemini", "grok", "openai", "claude",
            "deepseek", "glm", "prompt", "context", "attachment", "file", "mp3",
            "audio", "voice", "pdf", "video", "math", "latex", "mention", "reply",
            "failover", "search", "channel", "thread",
        ),
    ),
    (
        "Games & Economy",
        "cogs/games/README.md",
        (
            "game", "blackjack", "bj", "casino", "connect", "c4", "wallet", "bal",
            "balance", "daily", "coin", "money", "bet", "economy", "leaderboard",
            "streak", "table", "mcts", "pvp",
        ),
    ),
    (
        "Billing, Premium & Dashboard",
        "cogs/billing/README.md",
        (
            "premium", "billing", "polar", "subscribe", "plan", "upgrade", "checkout",
            "portal", "webhook", "dashboard", "website", "oauth", "login", "cookie",
            "price", "tier", "subscription",
        ),
    ),
    (
        "Analytics & Telemetry",
        "cogs/analytics/README.md",
        (
            "analytics", "telemetry", "chart", "stats", "inspect", "dossier",
            "audit", "uptime", "heatmap", "latency", "error", "vps", "cpu", "ram",
        ),
    ),
    (
        "Utilities, Settings & Database",
        "cogs/utils/README.md",
        (
            "db", "database", "sqlite", "setting", "config", "prefix", "log",
            "quote", "card", "blacklist", "github", "issue", "idea", "pending",
            "welcome", "ytmp3", "avatar", "help",
        ),
    ),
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


def _read_readme_trimmed(path: Path, *, max_chars: int, strip_dev_guidelines: bool = False) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not text:
        return ""
    if strip_dev_guidelines:
        marker = "## 💡 Developer Guidelines"
        idx = text.find(marker)
        if idx != -1:
            text = text[:idx].rstrip()
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def build_product_context(
    query_text: str,
    *,
    max_chars: int = DEFAULT_CONTEXT_MAX_CHARS,
    repo_root: Optional[Path] = None,
) -> str:
    """Builds live product context from the repo's README docs, tailored to the user's request.

    Always includes the command/cog overview from `cogs/README.md` plus up to 2 relevant
    subsystem READMEs matched by keywords, capped to `max_chars` so it stays well within
    the model context token budget.
    """
    root = repo_root or _REPO_ROOT
    tokens = set(re.findall(r"[a-z0-9_]+", (query_text or "").lower()))

    sections: list[str] = []
    remaining = max(500, int(max_chars))

    cogs_readme = _read_readme_trimmed(
        root / "cogs" / "README.md",
        max_chars=min(remaining, 4200),
        strip_dev_guidelines=True,
    )
    if cogs_readme:
        block = f"=== CURRENT COMMANDS & FEATURES (cogs/README.md) ===\n{cogs_readme}"
        sections.append(block)
        remaining -= len(block)

    # Score subsystem READMEs by keyword overlap with the user's topic + conversation
    scored: list[tuple[int, str, str]] = []
    for title, rel_path, keywords in _SUBSYSTEM_READMES:
        score = sum(1 for kw in keywords if kw in tokens)
        if score > 0:
            scored.append((score, title, rel_path))
    scored.sort(key=lambda item: item[0], reverse=True)

    if scored:
        for _, title, rel_path in scored[:2]:
            if remaining < 600:
                break
            content = _read_readme_trimmed(
                root / rel_path,
                max_chars=min(remaining - 80, 5600),
                strip_dev_guidelines=True,
            )
            if content:
                block = f"=== {title.upper()} ({rel_path}) ===\n{content}"
                sections.append(block)
                remaining -= len(block)
    elif remaining >= 800:
        # Fallback to top-level README feature overview when no specific subsystem matched
        top_readme = _read_readme_trimmed(root / "README.md", max_chars=min(remaining - 80, 2600))
        if top_readme:
            sections.append(f"=== PROJECT OVERVIEW (README.md) ===\n{top_readme}")

    if not sections:
        return PRODUCT_OVERVIEW
    return "\n\n".join(sections)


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


def _build_system_instruction(
    product_context: str,
    *,
    has_images: bool = False,
    force_draft: bool = False,
) -> str:
    allowed_labels = ", ".join(sorted(set(LABEL_METADATA.keys()) - {"community"}))
    parts = [
        "You are a sharp, senior product maintainer for the spl1ceAI Discord bot.",
        "Your job is to collaborate with the user to produce a concise, value-dense GitHub issue describing the intended user-facing behavior.",
        "",
        "HOW SPL1CEAI CURRENTLY WORKS (read this carefully before asking any questions):",
        product_context,
        "",
        "RULES FOR CLARIFYING QUESTIONS:",
        "- Ground every question in how spl1ceAI ACTUALLY works above. NEVER ask clueless questions about things already defined in the docs (e.g. do not ask if a documented command/feature exists, what UI framework is used, or generic boilerplate).",
        "- Only set \"needs_clarification\": true when there is a genuine, non-obvious product decision that changes what the user wants (e.g., which existing command or trigger should handle it, Free vs Premium/BYOK gating, global vs per-server scope, or key edge-case behavior).",
        "- Ask at most 2-3 crisp, direct questions (each <= 95 characters so it fits cleanly in a Discord modal label).",
        "- If the request is already clear and actionable given how spl1ceAI works, set \"needs_clarification\": false and draft directly — never invent filler questions.",
        "",
        "RULES FOR THE DRAFT:",
        "- Focus on intended user-facing behavior, NOT internal code structure or file paths.",
        "- Keep it value-dense: a crisp title, a 1-2 sentence summary, and concrete expected behavior bullets. Zero fluff.",
        "",
        "OUTPUT FORMAT — Return ONLY a single valid JSON object with these exact keys (no markdown prose outside the JSON):",
        "{",
        '  "needs_clarification": true or false,',
        '  "understanding": "1 short sentence confirming what you understood so far",',
        '  "questions": ["Up to 3 short behavioral questions (<= 95 chars each) if needs_clarification is true, otherwise []"],',
        '  "draft": {',
        '    "title": "Concise single-line issue title (<= 75 chars)",',
        '    "summary": "1-2 short, value-dense sentences describing the goal or bug.",',
        '    "expected_behavior": ["Concrete behavior bullet 1", "Concrete behavior bullet 2"],',
        f'    "labels": ["1-3 labels from: {allowed_labels}"]',
        "  }",
        "}",
    ]
    if has_images:
        parts.append("- Attached screenshots are provided; inspect them closely and incorporate what you see.")
    if force_draft:
        parts.append(
            "- IMPORTANT: Finalize now. You MUST set \"needs_clarification\": false, \"questions\": [], "
            "and produce the best concise draft from what you have."
        )
    return "\n".join(parts)


def _build_user_turn_content(
    raw_text: str,
    *,
    issue_type: str = "idea",
    conversation_turns: Optional[Sequence[str]] = None,
    current_draft: Optional[IssueDraft] = None,
) -> str:
    kind_hint = "Bug Report" if issue_type == "bug" else "Feature / Idea"
    parts = [
        f"ISSUE TYPE: {kind_hint}",
        f"USER REQUEST:\n{raw_text.strip()}",
    ]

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
            parts.append(f"\nUSER ANSWERS / FOLLOW-UPS:\n{formatted}")

    return "\n".join(parts)


class IssueDrafter:
    """Uses the bot's ModelManager to clarify and draft concise, behavior-focused GitHub issues."""

    def __init__(self, model_manager, *, repo_root: Optional[Path] = None):
        self.model_manager = model_manager
        self.repo_root = repo_root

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
        """Runs one collaborative turn using live README product context and a clean maintainer system prompt."""
        img_list = [img for img in (images or []) if img.data and img.source != "mockup"]
        combined_query = " ".join([raw_text or "", *(conversation_turns or [])])
        context_cap = VISION_CONTEXT_MAX_CHARS if img_list else DEFAULT_CONTEXT_MAX_CHARS
        product_context = build_product_context(
            combined_query,
            max_chars=context_cap,
            repo_root=self.repo_root,
        )
        system_instruction = _build_system_instruction(
            product_context,
            has_images=bool(img_list),
            force_draft=force_draft,
        )
        user_content = _build_user_turn_content(
            raw_text,
            issue_type=issue_type,
            conversation_turns=conversation_turns,
            current_draft=current_draft,
        )

        contents: list = [user_content]
        for img in img_list[:MAX_ISSUE_IMAGES]:
            contents.append({"mime_type": img.mime_type, "data": img.data})

        # Preserve guild BYOK/tier settings while overriding the Discord chatbot persona
        effective_settings = dict(guild_settings or {})
        effective_settings["custom_prompt"] = None
        effective_settings["llm_timeout"] = max(25, int(effective_settings.get("llm_timeout") or 25))

        response = await self.model_manager.execute(
            guild_settings=effective_settings,
            contents=contents,
            system_instruction_override=system_instruction,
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
