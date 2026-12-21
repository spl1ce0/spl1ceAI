import asyncio
import base64
from dataclasses import dataclass
import datetime
import logging
import os
import re
from typing import Iterable, Optional, Sequence
import uuid

import aiohttp

from cogs.utils.exceptions import GitHubAPIError, GitHubConfigError, GitHubError

logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"
IDEA_REPO = "spl1ce0/spl1ceAI"
IDEA_LABEL = "idea"
IDEA_LABEL_COLOR = "a2eeef"
IDEA_LABEL_DESCRIPTION = "Project ideas captured from Discord"
ISSUE_ASSETS_BRANCH = "issue-assets"
TITLE_MAX_LENGTH = 80
REQUEST_TIMEOUT_SECONDS = 15
MAX_ASSET_BYTES = 4 * 1024 * 1024  # 4 MiB per uploaded screenshot/mockup

LABEL_METADATA: dict[str, tuple[str, str]] = {
    "idea": (IDEA_LABEL_COLOR, IDEA_LABEL_DESCRIPTION),
    "enhancement": ("84b6eb", "New feature or improvement request"),
    "bug": ("d73a4a", "Something isn't working as expected"),
    "ui": ("d4c5f9", "Discord UI cards, interactions, or web dashboard"),
    "ai": ("0e8a16", "AI models, prompts, vision, or context handling"),
    "games": ("fbca04", "Games and economy commands"),
    "community": ("c5def5", "Submitted by a community member via Discord"),
}

_SAFE_FILENAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")


@dataclass(frozen=True)
class GitHubIssue:
    """Represents a newly created GitHub issue."""

    number: int
    title: str
    url: str
    labeled: bool = True
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class UploadedAsset:
    """Represents a permanently hosted image asset uploaded to the issue-assets branch."""

    filename: str
    caption: str
    path: str
    url: str


@dataclass(frozen=True)
class AssetUploadResult:
    """Aggregated outcome of uploading screenshots/mockups for an issue."""

    uploaded: tuple[UploadedAsset, ...] = ()
    failed_count: int = 0
    missing_contents_permission: bool = False


def build_idea_title(text: str, max_length: int = TITLE_MAX_LENGTH) -> str:
    """Normalizes idea text into a single-line issue title trimmed to ~80 chars."""
    single_line = " ".join(text.split())
    if len(single_line) <= max_length:
        return single_line

    truncated = single_line[: max_length - 1]
    if " " in truncated:
        word_boundary = truncated.rsplit(" ", 1)[0]
        if len(word_boundary) >= max_length // 2:
            truncated = word_boundary
    return f"{truncated.rstrip()}…"


def build_idea_body(text: str) -> str:
    """Builds the GitHub issue body containing the full idea text and Discord footer."""
    cleaned = text.strip()
    return f"{cleaned}\n\n---\n_Filed from Discord via `!idea`_"


def _resolve_token(token: Optional[str]) -> str:
    resolved = (token if token is not None else os.getenv("GITHUB_TOKEN", "")).strip()
    if not resolved:
        raise GitHubConfigError(
            "`GITHUB_TOKEN` is not configured. Set a fine-grained PAT with **Issues (Read and write)** "
            f"permission on `{IDEA_REPO}`."
        )
    return resolved


def _build_headers(token: str) -> dict:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "spl1ceAI-bot",
    }


def _sanitize_asset_filename(filename: str) -> str:
    base = os.path.basename((filename or "image.png").strip())
    cleaned = _SAFE_FILENAME_RE.sub("-", base).strip(".-")
    if not cleaned:
        cleaned = "image.png"
    stem, ext = os.path.splitext(cleaned)
    ext = ext.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        ext = ".png"
    stem = (stem or "image")[:48]
    return f"{stem}{ext}"


async def _extract_error_details(resp: aiohttp.ClientResponse) -> tuple[str, list]:
    """Safely extracts a human-readable message and error list from a GitHub error response."""
    try:
        data = await resp.json(content_type=None)
        if isinstance(data, dict):
            msg = data.get("message")
            errors = data.get("errors") if isinstance(data.get("errors"), list) else []
            if msg:
                return str(msg), errors
    except Exception:
        pass

    try:
        text = (await resp.text()).strip()
        if text:
            return text[:200], []
    except Exception:
        pass

    return f"HTTP {resp.status}", []


async def _ensure_label(
    session: aiohttp.ClientSession,
    label_name: str,
    headers: dict,
    timeout: aiohttp.ClientTimeout,
) -> bool:
    """Ensures a label exists on IDEA_REPO; returns False if unavailable."""
    label_url = f"{GITHUB_API_BASE}/repos/{IDEA_REPO}/labels/{label_name}"
    labels_url = f"{GITHUB_API_BASE}/repos/{IDEA_REPO}/labels"

    async with session.get(label_url, headers=headers, timeout=timeout) as resp:
        if resp.status == 200:
            return True
        if resp.status == 401:
            raise GitHubConfigError("GitHub token is invalid or expired (HTTP 401).")
        if resp.status != 404:
            msg, _ = await _extract_error_details(resp)
            logger.warning(
                "Could not verify '%s' label on %s (HTTP %s: %s); proceeding without label.",
                label_name,
                IDEA_REPO,
                resp.status,
                msg,
            )
            return False

    color, description = LABEL_METADATA.get(label_name, (IDEA_LABEL_COLOR, f"Label '{label_name}'"))
    label_payload = {
        "name": label_name,
        "color": color,
        "description": description,
    }
    async with session.post(labels_url, json=label_payload, headers=headers, timeout=timeout) as resp:
        if resp.status == 201:
            return True
        if resp.status == 401:
            raise GitHubConfigError("GitHub token is invalid or expired (HTTP 401).")
        if resp.status == 422:
            msg, errors = await _extract_error_details(resp)
            if any(isinstance(err, dict) and err.get("code") == "already_exists" for err in errors):
                return True
            logger.warning(
                "Could not create '%s' label on %s (HTTP 422: %s); proceeding without label.",
                label_name,
                IDEA_REPO,
                msg,
            )
            return False

        msg, _ = await _extract_error_details(resp)
        logger.warning(
            "Could not create '%s' label on %s (HTTP %s: %s); proceeding without label.",
            label_name,
            IDEA_REPO,
            resp.status,
            msg,
        )
        return False


def _is_label_validation_error(message: str, errors: list) -> bool:
    if "label" in message.lower():
        return True
    return any(
        isinstance(err, dict) and str(err.get("field", "")).lower() in ("label", "labels")
        for err in errors
    )


async def _raise_for_issue_error(resp: aiohttp.ClientResponse, message: str) -> None:
    if resp.status == 401:
        raise GitHubConfigError("GitHub token is invalid or expired (HTTP 401).")
    if resp.status == 403:
        if resp.headers.get("X-RateLimit-Remaining") == "0" or "rate limit" in message.lower():
            raise GitHubAPIError(f"GitHub API rate limit exceeded (HTTP 403): {message}", status=403)
        raise GitHubConfigError(
            f"GitHub token lacks permission to create issues on `{IDEA_REPO}` (HTTP 403): {message}"
        )
    if resp.status == 404:
        raise GitHubAPIError(
            f"Repository `{IDEA_REPO}` was not found or the token does not have access to it (HTTP 404).",
            status=404,
        )
    raise GitHubAPIError(f"GitHub API error (HTTP {resp.status}): {message}", status=resp.status)


def _normalize_labels(labels: Optional[Iterable[str]]) -> list[str]:
    if not labels:
        return []
    seen = set()
    normalized: list[str] = []
    for raw in labels:
        name = str(raw or "").strip().lower()
        if not name or name in seen:
            continue
        seen.add(name)
        normalized.append(name)
    return normalized


async def create_github_issue(
    session: aiohttp.ClientSession,
    *,
    title: str,
    body: str,
    labels: Optional[Sequence[str]] = None,
    token: Optional[str] = None,
) -> GitHubIssue:
    """Creates a GitHub issue on spl1ce0/spl1ceAI with optional labels and graceful label fallback."""
    clean_title = build_idea_title(title)
    clean_body = body.strip()
    if not clean_title:
        raise GitHubError("Issue title cannot be empty.")
    if not clean_body:
        raise GitHubError("Issue body cannot be empty.")

    resolved_token = _resolve_token(token)
    headers = _build_headers(resolved_token)
    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
    issues_url = f"{GITHUB_API_BASE}/repos/{IDEA_REPO}/issues"
    requested_labels = _normalize_labels(labels)

    try:
        applied_labels: list[str] = []
        for label_name in requested_labels:
            if await _ensure_label(session, label_name, headers, timeout):
                applied_labels.append(label_name)

        payload: dict = {"title": clean_title, "body": clean_body}
        if applied_labels:
            payload["labels"] = applied_labels

        async with session.post(issues_url, json=payload, headers=headers, timeout=timeout) as resp:
            if resp.status in (200, 201):
                data = await resp.json(content_type=None)
                issue_url = data.get("html_url") if isinstance(data, dict) else None
                if not issue_url:
                    raise GitHubAPIError("GitHub returned a success response without an issue URL.", status=resp.status)
                return GitHubIssue(
                    number=int(data.get("number", 0)),
                    title=str(data.get("title", clean_title)),
                    url=str(issue_url),
                    labeled=bool(applied_labels),
                    labels=tuple(applied_labels),
                )

            message, errors = await _extract_error_details(resp)

            if resp.status == 422 and applied_labels and _is_label_validation_error(message, errors):
                logger.warning("Retrying issue creation on %s without labels %s.", IDEA_REPO, applied_labels)
                applied_labels = []
            else:
                await _raise_for_issue_error(resp, message)

        # Fallback retry without labels
        retry_payload = {"title": clean_title, "body": clean_body}
        async with session.post(issues_url, json=retry_payload, headers=headers, timeout=timeout) as resp:
            if resp.status in (200, 201):
                data = await resp.json(content_type=None)
                issue_url = data.get("html_url") if isinstance(data, dict) else None
                if not issue_url:
                    raise GitHubAPIError("GitHub returned a success response without an issue URL.", status=resp.status)
                return GitHubIssue(
                    number=int(data.get("number", 0)),
                    title=str(data.get("title", clean_title)),
                    url=str(issue_url),
                    labeled=False,
                    labels=(),
                )
            message, _ = await _extract_error_details(resp)
            await _raise_for_issue_error(resp, message)

    except GitHubError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.error("Network error while calling GitHub API: %s", exc)
        raise GitHubAPIError(f"Could not reach GitHub API: {exc}") from exc


async def create_idea_issue(
    session: aiohttp.ClientSession,
    text: str,
    *,
    token: Optional[str] = None,
) -> GitHubIssue:
    """Files a project idea as a GitHub issue on spl1ce0/spl1ceAI."""
    cleaned = text.strip()
    if not cleaned:
        raise GitHubError("Idea text cannot be empty.")

    return await create_github_issue(
        session,
        title=build_idea_title(cleaned),
        body=build_idea_body(cleaned),
        labels=[IDEA_LABEL],
        token=token,
    )


async def _upload_via_orphan_branch(
    session: aiohttp.ClientSession,
    *,
    asset_path: str,
    b64_content: str,
    branch: str,
    headers: dict,
    timeout: aiohttp.ClientTimeout,
) -> tuple[bool, Optional[int]]:
    """Creates an orphan branch with the initial asset via Git Data API.

    Returns (created_ok, error_status). If the branch raced into existence (422),
    returns (False, 422) so the caller can fall back to the Contents API.
    """
    blobs_url = f"{GITHUB_API_BASE}/repos/{IDEA_REPO}/git/blobs"
    trees_url = f"{GITHUB_API_BASE}/repos/{IDEA_REPO}/git/trees"
    commits_url = f"{GITHUB_API_BASE}/repos/{IDEA_REPO}/git/commits"
    refs_url = f"{GITHUB_API_BASE}/repos/{IDEA_REPO}/git/refs"

    async with session.post(
        blobs_url,
        json={"content": b64_content, "encoding": "base64"},
        headers=headers,
        timeout=timeout,
    ) as resp:
        if resp.status not in (200, 201):
            return False, resp.status
        blob_data = await resp.json(content_type=None)
        blob_sha = blob_data.get("sha") if isinstance(blob_data, dict) else None
        if not blob_sha:
            return False, resp.status

    async with session.post(
        trees_url,
        json={
            "tree": [
                {
                    "path": asset_path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": blob_sha,
                }
            ]
        },
        headers=headers,
        timeout=timeout,
    ) as resp:
        if resp.status not in (200, 201):
            return False, resp.status
        tree_data = await resp.json(content_type=None)
        tree_sha = tree_data.get("sha") if isinstance(tree_data, dict) else None
        if not tree_sha:
            return False, resp.status

    async with session.post(
        commits_url,
        json={
            "message": f"chore(issues): initialize {branch} with {asset_path}",
            "tree": tree_sha,
            "parents": [],
        },
        headers=headers,
        timeout=timeout,
    ) as resp:
        if resp.status not in (200, 201):
            return False, resp.status
        commit_data = await resp.json(content_type=None)
        commit_sha = commit_data.get("sha") if isinstance(commit_data, dict) else None
        if not commit_sha:
            return False, resp.status

    async with session.post(
        refs_url,
        json={"ref": f"refs/heads/{branch}", "sha": commit_sha},
        headers=headers,
        timeout=timeout,
    ) as resp:
        if resp.status in (200, 201):
            return True, None
        return False, resp.status


async def upload_issue_assets(
    session: aiohttp.ClientSession,
    assets: Sequence[dict],
    *,
    token: Optional[str] = None,
    branch: str = ISSUE_ASSETS_BRANCH,
) -> AssetUploadResult:
    """Uploads issue screenshots/mockups to a dedicated orphan branch on IDEA_REPO.

    Each item in `assets` should be a dict with keys:
      - `filename` (str)
      - `data` (bytes)
      - `caption` (optional str)

    Never raises for missing `Contents: Read and write` permission (403); instead sets
    `missing_contents_permission=True` so callers can still create the GitHub issue cleanly.
    """
    if not assets:
        return AssetUploadResult()

    resolved_token = _resolve_token(token)
    headers = _build_headers(resolved_token)
    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)

    month_prefix = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m")
    ref_url = f"{GITHUB_API_BASE}/repos/{IDEA_REPO}/git/ref/heads/{branch}"

    uploaded: list[UploadedAsset] = []
    failed_count = 0
    missing_contents_permission = False
    branch_exists: Optional[bool] = None

    try:
        async with session.get(ref_url, headers=headers, timeout=timeout) as resp:
            if resp.status == 200:
                branch_exists = True
            elif resp.status == 404:
                branch_exists = False
            elif resp.status == 401:
                raise GitHubConfigError("GitHub token is invalid or expired (HTTP 401).")
            elif resp.status == 403:
                return AssetUploadResult(
                    uploaded=(),
                    failed_count=len(assets),
                    missing_contents_permission=True,
                )
            else:
                msg, _ = await _extract_error_details(resp)
                logger.warning("Could not inspect '%s' branch (HTTP %s: %s).", branch, resp.status, msg)
                return AssetUploadResult(uploaded=(), failed_count=len(assets))
    except GitHubError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.warning("Network error checking '%s' branch for issue assets: %s", branch, exc)
        return AssetUploadResult(uploaded=(), failed_count=len(assets))

    for idx, item in enumerate(assets, start=1):
        data = item.get("data")
        if not isinstance(data, (bytes, bytearray)) or not data:
            failed_count += 1
            continue
        if len(data) > MAX_ASSET_BYTES:
            logger.warning("Skipping oversized issue asset %r (%d bytes).", item.get("filename"), len(data))
            failed_count += 1
            continue

        safe_name = _sanitize_asset_filename(item.get("filename") or f"attachment-{idx}.png")
        caption = (item.get("caption") or safe_name).strip()
        asset_path = f"assets/{month_prefix}/{uuid.uuid4().hex[:10]}-{safe_name}"
        b64_content = base64.b64encode(bytes(data)).decode("ascii")
        raw_url = f"https://raw.githubusercontent.com/{IDEA_REPO}/{branch}/{asset_path}"

        try:
            if not branch_exists:
                created_ok, err_status = await _upload_via_orphan_branch(
                    session,
                    asset_path=asset_path,
                    b64_content=b64_content,
                    branch=branch,
                    headers=headers,
                    timeout=timeout,
                )
                if created_ok:
                    branch_exists = True
                    uploaded.append(
                        UploadedAsset(filename=safe_name, caption=caption, path=asset_path, url=raw_url)
                    )
                    continue
                if err_status == 401:
                    raise GitHubConfigError("GitHub token is invalid or expired (HTTP 401).")
                if err_status == 403:
                    missing_contents_permission = True
                    failed_count += len(assets) - idx + 1
                    break
                if err_status == 422:
                    # Branch likely raced into existence; fall through to PUT contents
                    branch_exists = True
                else:
                    logger.warning("Orphan branch upload failed for %s (HTTP %s).", asset_path, err_status)
                    failed_count += 1
                    continue

            contents_url = f"{GITHUB_API_BASE}/repos/{IDEA_REPO}/contents/{asset_path}"
            put_payload = {
                "message": f"chore(issues): add {safe_name}",
                "content": b64_content,
                "branch": branch,
            }
            async with session.put(contents_url, json=put_payload, headers=headers, timeout=timeout) as resp:
                if resp.status in (200, 201):
                    uploaded.append(
                        UploadedAsset(filename=safe_name, caption=caption, path=asset_path, url=raw_url)
                    )
                elif resp.status == 401:
                    raise GitHubConfigError("GitHub token is invalid or expired (HTTP 401).")
                elif resp.status == 403:
                    missing_contents_permission = True
                    failed_count += len(assets) - idx + 1
                    break
                else:
                    msg, _ = await _extract_error_details(resp)
                    logger.warning("Failed to upload issue asset %s (HTTP %s: %s).", asset_path, resp.status, msg)
                    failed_count += 1
        except GitHubError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning("Network error uploading issue asset %s: %s", asset_path, exc)
            failed_count += 1

    return AssetUploadResult(
        uploaded=tuple(uploaded),
        failed_count=failed_count,
        missing_contents_permission=missing_contents_permission,
    )
