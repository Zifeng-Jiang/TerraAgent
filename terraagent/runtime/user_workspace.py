"""TerraAgent workspace path layout helpers.

TerraAgent uses coordinated paths that must not be collapsed into one Path:

- user_workspace_root: .../users/uid_{sender_id}/
- session_root:        .../sessions/{chat_id}/
- session state files: .../sessions/{chat_id}/history/* (internal + model deny)

Model tools use session_root as CWD; session state under history/ is internal-only.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

from terraagent.utils.helpers import ensure_dir

_SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_ENCODED_EXTERNAL_ID_PREFIX = "taid_"
_SESSION_SUBDIRS = ("data", "assets", "work", "tool_results", "tmp", "history")
_WORKSPACE = "/workspace"
_WORKSPACE_SESSIONS = "/workspace/sessions"
_WORKSPACE_USER_SKILLS = "/workspace/skills"
_WORKSPACE_PUBLIC = "/workspace/public"
_WORKSPACE_PUBLIC_DATASETS = "/workspace/public/datasets"
_WORKSPACE_PUBLIC_SKILLS = "/workspace/public/skills"
_HISTORY_DIR = "history"
_AGENT_JSONL = "agent.jsonl"
_TRANSCRIPT_JSONL = "transcript.jsonl"
_CONSOLIDATOR_JSONL = "history.jsonl"
_CONSOLIDATOR_CURSOR = ".cursor"


class TerraAgentPathError(ValueError):
    """Raised when a TerraAgent path violates Phase 1 boundaries."""


@dataclass(frozen=True, slots=True)
class TerraAgentPathLayout:
    """Resolved host and sandbox paths for one TerraAgent sender/chat pair."""

    data_root: Path
    public_datasets_root: Path
    sender_id: str
    chat_id: str
    sender_component: str
    chat_component: str
    session_key: str
    user_workspace_root: Path
    session_root: Path

    @property
    def session_history_dir(self) -> Path:
        return self.session_root / _HISTORY_DIR

    @property
    def session_store_path(self) -> Path:
        """Agent session JSONL (TerraAgentSessionManager primary store)."""
        return self.session_history_dir / _AGENT_JSONL

    @property
    def session_transcript_path(self) -> Path:
        return self.session_history_dir / _TRANSCRIPT_JSONL

    @property
    def history_file(self) -> Path:
        """TerraAgentSessionConsolidator archive JSONL."""
        return self.session_history_dir / _CONSOLIDATOR_JSONL

    @property
    def consolidator_cursor_path(self) -> Path:
        return self.session_history_dir / _CONSOLIDATOR_CURSOR

    @property
    def tool_results_dir(self) -> Path:
        return self.session_root / "tool_results"

    @property
    def user_skills_dir(self) -> Path:
        return self.user_workspace_root / "skills"

    @property
    def public_root(self) -> Path:
        """Host root of the shared public tree (parent of public datasets)."""
        return self.public_datasets_root.parent

    @property
    def public_skills_dir(self) -> Path:
        """Host directory for shared, read-only public skills."""
        return self.public_root / "skills"

    @property
    def sandbox_user_skills_dir(self) -> str:
        return _WORKSPACE_USER_SKILLS

    @property
    def sandbox_public_skills_dir(self) -> str:
        return _WORKSPACE_PUBLIC_SKILLS

    @property
    def sandbox_user_workspace(self) -> str:
        return _WORKSPACE

    @property
    def sandbox_session_root(self) -> str:
        return f"{_WORKSPACE_SESSIONS}/{self.chat_component}"

    @property
    def sandbox_session_history_dir(self) -> str:
        return f"{self.sandbox_session_root}/{_HISTORY_DIR}"

    @property
    def sandbox_session_store_path(self) -> str:
        return f"{self.sandbox_session_history_dir}/{_AGENT_JSONL}"

    @property
    def sandbox_session_transcript_path(self) -> str:
        return f"{self.sandbox_session_history_dir}/{_TRANSCRIPT_JSONL}"

    @property
    def sandbox_history_file(self) -> str:
        return f"{self.sandbox_session_history_dir}/{_CONSOLIDATOR_JSONL}"

    @property
    def sandbox_consolidator_cursor_path(self) -> str:
        return f"{self.sandbox_session_history_dir}/{_CONSOLIDATOR_CURSOR}"

    @property
    def sandbox_tool_results_dir(self) -> str:
        return f"{self.sandbox_session_root}/tool_results"

def workspace_layout_prompt_lines(layout: TerraAgentPathLayout) -> list[str]:
    """LLM-facing sandbox path guide for system prompt assembly."""
    session = layout.sandbox_session_root
    return [
        f"Your TerraAgent session workspace (default tool CWD) is at: `{session}/`",
        "",
        "### Public datasets (shared, read-only)",
        f"- Root: `{_WORKSPACE_PUBLIC_DATASETS}/`",
        "- Team-shared EO/RS datasets live here (top-level folders such as "
        "`hormuz/`, `mangrove/`, `mining/`).",
        "- When the user mentions a dataset or site name without a path, locate it with "
        "`glob` (e.g. `mining/**/*<name>*`) or one `list_dir(recursive=true)` overview "
        "(default depth 3) before assuming files are missing — avoid descending one level "
        "at a time with repeated `list_dir` calls.",
        "- You cannot write to public datasets.",
        "",
        "### Private session data (read-write, this chat only)",
        f"- Session root: `{session}/`",
        "- `data/` — user uploads and inputs for this chat",
        "- `work/` — scratch scripts and intermediate files",
        "- `assets/` — maps, charts, and deliverables",
        "- `tmp/` — temporary files",
        "- Empty `data/` or `work/` does **not** mean no data exists; check public datasets too.",
        "",
        "### Skills",
        f"- `{_WORKSPACE_USER_SKILLS}/` — user skills (read-write, shared across your chats)",
        f"- `{_WORKSPACE_PUBLIC_SKILLS}/` — shared platform skills (read-only); the Skills "
        "list shows each skill's exact `SKILL.md` path. Match the task to a skill and "
        "`read_file` it before improvising.",
        "",
        "### Internal (not available via model tools)",
        "- `history/` and `tool_results/` under the session root.",
    ]


def session_key_for_chat(chat_id: str) -> str:
    return f"websocket:{chat_id}"


def safe_component(value: str, *, label: str) -> str:
    value = str(value or "").strip()
    if not value or value in {".", ".."} or not _SAFE_COMPONENT_RE.fullmatch(value):
        raise TerraAgentPathError(f"invalid {label}: {value!r}")
    return value


def external_id_path_component(value: str, *, label: str) -> str:
    """Map a trusted channel identifier to one stable filesystem component.

    Channel-native identifiers (for example Matrix ``!room:server`` IDs) are
    not paths. Safe legacy identifiers stay unchanged so existing TerraAgent
    data remains in place; unsafe, overlong, or reserved-prefix identifiers
    get a deterministic collision-resistant component.
    """
    raw = str(value or "").strip()
    if not raw:
        raise TerraAgentPathError(f"invalid {label}: {raw!r}")
    if _SAFE_COMPONENT_RE.fullmatch(raw) and not raw.startswith(
        _ENCODED_EXTERNAL_ID_PREFIX
    ):
        return raw
    digest = sha256(raw.encode("utf-8")).hexdigest()
    return f"{_ENCODED_EXTERNAL_ID_PREFIX}{digest}"


def sender_dir_name(sender_id: str) -> str:
    return f"uid_{external_id_path_component(sender_id, label='sender_id')}"


def resolve_terraagent_paths(
    *,
    data_root: Path,
    public_datasets_root: Path | None,
    sender_id: str,
    chat_id: str,
    session_key: str | None = None,
    create: bool = True,
) -> TerraAgentPathLayout:
    """Resolve TerraAgent Phase 1 host paths from sender_id and chat_id."""

    sender = str(sender_id or "").strip()
    chat = str(chat_id or "").strip()
    sender_component = external_id_path_component(sender, label="sender_id")
    chat_component = external_id_path_component(chat, label="chat_id")
    effective_session_key = session_key or session_key_for_chat(chat)
    root = Path(data_root).expanduser()
    public_root = (
        Path(public_datasets_root).expanduser()
        if public_datasets_root is not None
        else root / "public" / "datasets"
    )
    user_root = root / "users" / sender_dir_name(sender)
    sessions_dir = user_root / "sessions"
    session_root = sessions_dir / chat_component
    layout = TerraAgentPathLayout(
        data_root=root,
        public_datasets_root=public_root,
        sender_id=sender,
        chat_id=chat,
        sender_component=sender_component,
        chat_component=chat_component,
        session_key=effective_session_key,
        user_workspace_root=user_root,
        session_root=session_root,
    )
    if create:
        ensure_terraagent_layout(layout)
    return layout


def ensure_terraagent_layout(layout: TerraAgentPathLayout) -> None:
    ensure_dir(layout.user_workspace_root / "sessions")
    ensure_dir(layout.user_skills_dir)
    ensure_dir(layout.session_history_dir)
    for name in _SESSION_SUBDIRS:
        if name == _HISTORY_DIR:
            continue
        ensure_dir(layout.session_root / name)
    ensure_dir(layout.public_datasets_root)


def _normalize_sandbox_path(path: str, layout: TerraAgentPathLayout) -> str:
    raw = str(path or ".").replace("\\", "/").strip()
    if not raw:
        raw = "."
    if raw.startswith("~"):
        raise TerraAgentPathError("home paths are not available inside TerraAgent sandbox")
    if not raw.startswith("/"):
        if (
            raw == "skills"
            or raw.startswith("skills/")
            or raw == "public"
            or raw.startswith("public/")
        ):
            raw = posixpath.join(_WORKSPACE, raw)
        else:
            raw = posixpath.join(layout.sandbox_session_root, raw)
    normalized = posixpath.normpath(raw)
    if normalized == ".":
        normalized = layout.sandbox_session_root
    if not normalized.startswith(_WORKSPACE + "/") and normalized != _WORKSPACE:
        raise TerraAgentPathError("path must be inside /workspace")
    return normalized


def _relative_under(path: str, root: str) -> str | None:
    if path == root:
        return ""
    prefix = root.rstrip("/") + "/"
    if path.startswith(prefix):
        return path[len(prefix):]
    return None


def _is_under_history_tree(path: str, layout: TerraAgentPathLayout) -> bool:
    history_root = layout.sandbox_session_history_dir
    return path == history_root or path.startswith(history_root + "/")


def _is_model_denylisted(path: str, layout: TerraAgentPathLayout) -> bool:
    return _is_under_history_tree(path, layout)


def assert_internal_history_path(sandbox_path: str, layout: TerraAgentPathLayout) -> None:
    """Internal session-state I/O must stay under the current chat history/ tree."""
    normalized = sandbox_path.replace("\\", "/").strip()
    if not _is_under_history_tree(normalized, layout):
        raise TerraAgentPathError(
            "internal session state I/O is limited to the current chat history/ directory"
        )


def assert_internal_skills_read_path(sandbox_path: str, layout: TerraAgentPathLayout) -> None:
    """Gateway internal reads of user/bundled skills under /workspace/skills/."""
    normalized = sandbox_path.replace("\\", "/").strip()
    skills_root = layout.sandbox_user_skills_dir
    if normalized == skills_root or normalized.startswith(skills_root + "/"):
        return
    raise TerraAgentPathError("internal skills read is limited to /workspace/skills/")


def _is_user_session_history_file(path: str) -> bool:
    """Any chat's history/ file under /workspace/sessions/{chat_id}/history/ (same user bind)."""
    prefix = "/workspace/sessions/"
    if not path.startswith(prefix):
        return False
    parts = path[len(prefix) :].split("/")
    if len(parts) < 3 or parts[1] != "history":
        return False
    try:
        safe_component(parts[0], label="chat_id")
    except TerraAgentPathError:
        return False
    return True


def assert_internal_read_text_path(sandbox_path: str, layout: TerraAgentPathLayout) -> None:
    """Trusted internal read_text: session history/, tool_results/, or user skills/."""
    normalized = sandbox_path.replace("\\", "/").strip()
    if _is_under_history_tree(normalized, layout):
        return
    if _is_user_session_history_file(normalized):
        return
    tool_prefix = f"{layout.sandbox_session_root}/tool_results"
    if normalized == tool_prefix or normalized.startswith(tool_prefix + "/"):
        return
    skills_root = layout.sandbox_user_skills_dir
    if normalized == skills_root or normalized.startswith(skills_root + "/"):
        return
    public_skills_root = layout.sandbox_public_skills_dir
    if normalized == public_skills_root or normalized.startswith(public_skills_root + "/"):
        return
    raise TerraAgentPathError(
        "internal read_text is limited to history/, tool_results/, "
        "/workspace/skills/, and /workspace/public/skills/"
    )


def assert_internal_write_text_path(sandbox_path: str, layout: TerraAgentPathLayout) -> None:
    """Trusted internal write: same-user session history/ or current tool_results/."""
    normalized = sandbox_path.replace("\\", "/").strip()
    if _is_under_history_tree(normalized, layout) or _is_user_session_history_file(normalized):
        return
    tool_prefix = f"{layout.sandbox_session_root}/tool_results"
    if normalized == tool_prefix or normalized.startswith(tool_prefix + "/"):
        return
    raise TerraAgentPathError(
        "internal write_text_atomic is limited to history/ and tool_results/ under the current chat"
    )


def assert_internal_gateway_media_path(
    sandbox_path: str,
    layout: TerraAgentPathLayout,
    *,
    access: Literal["read", "write"],
) -> None:
    """Gateway media I/O: current-session data/** or assets/** only."""
    normalized = sandbox_path.replace("\\", "/").strip()
    data_prefix = f"{layout.sandbox_session_root}/data"
    assets_prefix = f"{layout.sandbox_session_root}/assets"
    if access == "write":
        if normalized == data_prefix or normalized.startswith(data_prefix + "/"):
            return
        if normalized == assets_prefix or normalized.startswith(assets_prefix + "/"):
            return
        raise TerraAgentPathError(
            "internal gateway media write is limited to session data/ and assets/"
        )
    if normalized == data_prefix or normalized.startswith(data_prefix + "/"):
        return
    if normalized == assets_prefix or normalized.startswith(assets_prefix + "/"):
        return
    raise TerraAgentPathError(
        "internal gateway media read is limited to session data/ and assets/"
    )


def resolve_model_sandbox_path(
    path: str,
    layout: TerraAgentPathLayout,
    *,
    access: Literal["read", "write"] = "read",
    enforce_current_chat_id_only: bool = True,
) -> ResolvedSandboxPath:
    """Resolve an LLM-supplied sandbox path and enforce Phase 1 boundaries."""

    sandbox_path = _normalize_sandbox_path(path, layout)
    if _is_model_denylisted(sandbox_path, layout):
        raise TerraAgentPathError("path is internal TerraAgent session state and is not available to model tools")

    public_rel = _relative_under(sandbox_path, _WORKSPACE_PUBLIC)
    if public_rel is not None:
        if access == "write":
            raise TerraAgentPathError("public tree is read-only")
        return ResolvedSandboxPath(
            sandbox_path=sandbox_path,
            host_path=layout.public_root / public_rel if public_rel else layout.public_root,
            read_only=True,
        )

    user_skills_rel = _relative_under(sandbox_path, _WORKSPACE_USER_SKILLS)
    if user_skills_rel is not None:
        return ResolvedSandboxPath(
            sandbox_path=sandbox_path,
            host_path=layout.user_skills_dir / user_skills_rel,
            read_only=access == "read",
        )

    session_rel = _relative_under(sandbox_path, layout.sandbox_session_root)
    if session_rel is not None:
        return ResolvedSandboxPath(
            sandbox_path=sandbox_path,
            host_path=layout.session_root / session_rel,
            read_only=False,
        )

    if enforce_current_chat_id_only and sandbox_path.startswith(_WORKSPACE_SESSIONS + "/"):
        raise TerraAgentPathError("Phase 1 only allows model tools to access the current chat_id session root")
    raise TerraAgentPathError("path is outside the TerraAgent session sandbox")


@dataclass(frozen=True, slots=True)
class ResolvedSandboxPath:
    """A model path resolved to the canonical sandbox and host views."""

    sandbox_path: str
    host_path: Path
    read_only: bool = False
