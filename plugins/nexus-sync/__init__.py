"""Nexus auto-sync plugin.

Safely automates git sync for file-tool edits inside a configured writable
subdirectory of a Nexus/Obsidian vault. The plugin is standalone and opt-in via
``plugins.enabled``; once enabled, ``nexus_sync.enabled`` defaults to true.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import logging
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

_WATCHED_TOOLS = {"write_file", "patch"}
_DEFAULT_COMMIT_MESSAGE = "chore(nexus): update Hermes note"
_STATUS_LOCK = threading.Lock()
_STATUSES: Dict[str, Dict[str, Any]] = {}


@dataclasses.dataclass(frozen=True)
class Settings:
    enabled: bool = True
    repo: Path = Path("/home/alex/Nexus")
    writable_subdir: str = "Hermes"
    remote: str = "origin"
    branch: Optional[str] = None
    auto_pull_before_write: bool = True
    auto_commit_after_write: bool = True
    auto_push_after_commit: bool = True
    allow_deletes: bool = False
    max_git_output_chars: int = 1200

    @property
    def writable_root(self) -> Path:
        return self.repo / self.writable_subdir


@dataclasses.dataclass(frozen=True)
class Target:
    arg_path: str
    abs_path: Path
    real_path: Path
    rel_path: str
    op: str = "update"


def _load_config() -> Dict[str, Any]:
    try:
        from hermes_cli.config import load_config

        cfg = load_config()
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _get_hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return get_hermes_home()
    except Exception:
        return Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))


def _settings() -> Settings:
    cfg = _load_config().get("nexus_sync", {})
    if not isinstance(cfg, dict):
        cfg = {}

    def pick(name: str, default: Any) -> Any:
        env_name = f"HERMES_NEXUS_SYNC_{name.upper()}"
        if env_name not in os.environ:
            return cfg.get(name, default)
        raw = os.environ[env_name]
        if isinstance(default, bool):
            return raw.strip().lower() not in {"0", "false", "no", "off"}
        if isinstance(default, int):
            with contextlib.suppress(ValueError):
                return int(raw)
            return default
        return raw

    return Settings(
        enabled=bool(pick("enabled", True)),
        repo=Path(str(pick("repo", "/home/alex/Nexus"))).expanduser(),
        writable_subdir=str(pick("writable_subdir", "Hermes")).strip("/"),
        remote=str(pick("remote", "origin")),
        branch=(
            str(pick("branch", "")).strip()
            or None
        ),
        auto_pull_before_write=bool(pick("auto_pull_before_write", True)),
        auto_commit_after_write=bool(pick("auto_commit_after_write", True)),
        auto_push_after_commit=bool(pick("auto_push_after_commit", True)),
        allow_deletes=bool(pick("allow_deletes", False)),
        max_git_output_chars=int(pick("max_git_output_chars", 1200)),
    )


def _status_key(tool_call_id: str, task_id: str, session_id: str, targets: Iterable[Target]) -> str:
    if tool_call_id:
        return f"call:{tool_call_id}"
    paths = ",".join(sorted(t.rel_path for t in targets))
    return f"fallback:{task_id}:{session_id}:{paths}"


def _put_status(key: str, status: Dict[str, Any]) -> None:
    with _STATUS_LOCK:
        _STATUSES[key] = status


def _pop_status(key: str) -> Optional[Dict[str, Any]]:
    with _STATUS_LOCK:
        return _STATUSES.pop(key, None)


def _sanitize_output(proc: subprocess.CompletedProcess[str], limit: int) -> str:
    text = "\n".join(part for part in (proc.stderr, proc.stdout) if part)
    text = re.sub(r"/[^\s'\"]+", "[path]", text)
    text = " ".join(text.split())
    return text[: max(80, limit)]


def _run_git(settings: Settings, args: List[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(settings.repo),
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _current_branch(settings: Settings) -> Tuple[Optional[str], Optional[str]]:
    if settings.branch:
        return settings.branch, None
    proc = _run_git(settings, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = (proc.stdout or "").strip()
    if proc.returncode != 0 or not branch or branch == "HEAD":
        return None, _sanitize_output(proc, settings.max_git_output_chars) or "could not determine current branch"
    return branch, None


@contextlib.contextmanager
def _git_lock(settings: Settings):
    git_dir = settings.repo / ".git"
    if not git_dir.exists():
        raise RuntimeError("configured Nexus repo is not a git repository")
    lock_path = git_dir / "hermes-nexus-sync.lock"
    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _real(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _candidate_abs_path(settings: Settings, raw: str) -> Path:
    p = Path(raw).expanduser()
    if p.is_absolute():
        return p
    # Patch-mode file headers are normally repo-relative (for example
    # ``Hermes/topic.md``). Resolve those against the configured Nexus repo so
    # the plugin can safely classify them even when Hermes' process cwd is
    # elsewhere. Other relative paths keep normal cwd-based semantics.
    first = p.parts[0] if p.parts else ""
    if first == settings.writable_subdir or (settings.repo / p).exists():
        return settings.repo / p
    return p.absolute()


def _target_for_path(settings: Settings, raw: str, op: str = "update") -> Optional[Target]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    abs_path = _candidate_abs_path(settings, raw.strip())
    repo_real = _real(settings.repo)
    abs_lexical = abs_path.expanduser().absolute()
    path_real = _real(abs_path)
    if not _is_relative_to(path_real, repo_real):
        # A path lexically inside the repo may resolve outside through a
        # symlink. Keep it as a target so the writable-root check blocks it
        # instead of treating it as an unrelated non-Nexus path.
        if not _is_relative_to(abs_lexical, repo_real):
            return None
        rel_path = abs_lexical.relative_to(repo_real).as_posix()
        return Target(raw, abs_path, path_real, rel_path, op)
    try:
        rel_path = path_real.relative_to(repo_real).as_posix()
    except ValueError:
        return None
    return Target(raw, abs_path, path_real, rel_path, op)


def _extract_targets(tool_name: str, args: Optional[Dict[str, Any]], settings: Settings) -> List[Target]:
    if tool_name not in _WATCHED_TOOLS or not isinstance(args, dict):
        return []

    specs: List[Tuple[str, str]] = []
    if tool_name == "write_file":
        path = args.get("path")
        if isinstance(path, str):
            specs.append((path, "update"))
    elif tool_name == "patch":
        path = args.get("path")
        if isinstance(path, str):
            specs.append((path, "update"))
        patch_text = args.get("patch")
        if isinstance(patch_text, str):
            for match in re.finditer(
                r"^\*\*\*\s+(Update|Add|Delete)\s+File:\s*(.+)$",
                patch_text,
                re.MULTILINE,
            ):
                op = match.group(1).lower()
                specs.append((match.group(2).strip(), op))

    targets: List[Target] = []
    seen: set[str] = set()
    for raw, op in specs:
        target = _target_for_path(settings, raw, op)
        if target and target.rel_path not in seen:
            targets.append(target)
            seen.add(target.rel_path)
    return targets


def _outside_writable_targets(settings: Settings, targets: Iterable[Target]) -> List[Target]:
    writable_real = _real(settings.writable_root)
    return [target for target in targets if not _is_relative_to(target.real_path, writable_real)]


def _dirty_status(settings: Settings) -> str:
    proc = _run_git(settings, ["status", "--porcelain"])
    if proc.returncode != 0:
        return "?"
    return (proc.stdout or "").strip()


def _preflight_pull(settings: Settings) -> Tuple[bool, str]:
    branch, err = _current_branch(settings)
    if err:
        return False, err
    fetch = _run_git(settings, ["fetch", settings.remote], timeout=60)
    if fetch.returncode != 0:
        return False, _sanitize_output(fetch, settings.max_git_output_chars) or "git fetch failed"
    pull = _run_git(settings, ["pull", "--ff-only", settings.remote, branch], timeout=60)
    if pull.returncode != 0:
        return False, _sanitize_output(pull, settings.max_git_output_chars) or "git ff-only pull failed"
    return True, "pulled latest changes"


def _result_failed(result: Any) -> bool:
    if not isinstance(result, str):
        return False
    try:
        parsed = json.loads(result)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict) and bool(parsed.get("error"))


def _path_git_status(settings: Settings, rel_path: str) -> str:
    proc = _run_git(settings, ["status", "--porcelain", "--", rel_path])
    if proc.returncode != 0:
        return "?"
    return (proc.stdout or "").strip()


def _commit_and_push(settings: Settings, target: Target) -> Dict[str, Any]:
    if _path_git_status(settings, target.rel_path) == "":
        return {
            "status": "noop",
            "path": target.rel_path,
            "summary": "no file changes to sync",
        }

    deletion = target.op == "delete" or not target.real_path.exists()
    if deletion and not settings.allow_deletes:
        return {
            "status": "error",
            "path": target.rel_path,
            "summary": "deletion was not staged because nexus_sync.allow_deletes is false",
        }

    add_args = ["add"]
    if deletion:
        add_args.append("-A")
    add_args.extend(["--", target.rel_path])
    add = _run_git(settings, add_args)
    if add.returncode != 0:
        return {
            "status": "error",
            "path": target.rel_path,
            "summary": "git add failed",
        }

    staged = _run_git(settings, ["diff", "--cached", "--quiet", "--", target.rel_path])
    if staged.returncode == 0:
        return {
            "status": "noop",
            "path": target.rel_path,
            "summary": "no staged changes to commit",
        }

    if not settings.auto_commit_after_write:
        return {
            "status": "noop",
            "path": target.rel_path,
            "summary": "change staged; auto commit disabled",
        }

    commit = _run_git(settings, ["commit", "-m", _DEFAULT_COMMIT_MESSAGE, "--", target.rel_path], timeout=60)
    if commit.returncode != 0:
        return {
            "status": "error",
            "path": target.rel_path,
            "summary": "git commit failed",
        }

    rev = _run_git(settings, ["rev-parse", "--short", "HEAD"])
    short_hash = (rev.stdout or "").strip() if rev.returncode == 0 else None

    if not settings.auto_push_after_commit:
        status: Dict[str, Any] = {
            "status": "success",
            "path": target.rel_path,
            "summary": "committed Nexus change; auto push disabled",
        }
        if short_hash:
            status["commit"] = short_hash
        return status

    branch, err = _current_branch(settings)
    if err:
        return {
            "status": "error",
            "path": target.rel_path,
            "summary": "committed but could not determine branch for push",
            **({"commit": short_hash} if short_hash else {}),
        }
    push = _run_git(settings, ["push", settings.remote, branch], timeout=60)
    if push.returncode != 0:
        return {
            "status": "error",
            "path": target.rel_path,
            "summary": "committed but git push failed",
            **({"commit": short_hash} if short_hash else {}),
        }

    status = {
        "status": "success",
        "path": target.rel_path,
        "summary": "committed and pushed Nexus change",
    }
    if short_hash:
        status["commit"] = short_hash
    return status


def _log_status(status: Dict[str, Any]) -> None:
    try:
        logs_dir = _get_hermes_home() / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        with (logs_dir / "nexus-sync.log").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(status, sort_keys=True) + "\n")
    except Exception:
        logger.debug("failed to write nexus-sync log", exc_info=True)


def _compact_status(status: Dict[str, Any]) -> Dict[str, Any]:
    allowed = {"status", "path", "summary", "commit"}
    return {key: value for key, value in status.items() if key in allowed and value}


def pre_tool_call(
    tool_name: str = "",
    args: Optional[Dict[str, Any]] = None,
    task_id: str = "",
    session_id: str = "",
    tool_call_id: str = "",
    **_: Any,
) -> Optional[Dict[str, str]]:
    settings = _settings()
    if not settings.enabled or tool_name not in _WATCHED_TOOLS:
        return None

    targets = _extract_targets(tool_name, args, settings)
    if not targets:
        return None

    outside = _outside_writable_targets(settings, targets)
    if outside:
        return {
            "action": "block",
            "message": "Nexus sync blocked this edit: write only under Nexus/Hermes.",
        }

    if not settings.allow_deletes and any(t.op == "delete" for t in targets):
        return {
            "action": "block",
            "message": "Nexus sync blocked this edit: deleting Nexus files is disabled.",
        }

    try:
        with _git_lock(settings):
            dirty = _dirty_status(settings)
            if dirty:
                return {
                    "action": "block",
                    "message": "Nexus sync blocked this edit: Nexus worktree is dirty.",
                }
            if settings.auto_pull_before_write:
                ok, summary = _preflight_pull(settings)
                if not ok:
                    return {
                        "action": "block",
                        "message": f"Nexus sync blocked this edit: {summary}",
                    }
    except Exception as exc:
        return {
            "action": "block",
            "message": f"Nexus sync blocked this edit: {str(exc)[:160]}",
        }
    return None


def post_tool_call(
    tool_name: str = "",
    args: Optional[Dict[str, Any]] = None,
    result: Any = None,
    task_id: str = "",
    session_id: str = "",
    tool_call_id: str = "",
    **_: Any,
) -> None:
    settings = _settings()
    if not settings.enabled or tool_name not in _WATCHED_TOOLS:
        return

    targets = _extract_targets(tool_name, args, settings)
    if not targets or _outside_writable_targets(settings, targets):
        return

    key = _status_key(tool_call_id, task_id, session_id, targets)
    if _result_failed(result):
        status = {
            "status": "noop",
            "path": targets[0].rel_path,
            "summary": "file tool failed; Nexus sync skipped",
        }
        _put_status(key, status)
        _log_status(status)
        return

    try:
        with _git_lock(settings):
            if len(targets) != 1:
                status = {
                    "status": "noop",
                    "path": targets[0].rel_path,
                    "summary": "multi-file patch sync skipped; edit remains unstaged",
                }
            else:
                status = _commit_and_push(settings, targets[0])
    except Exception as exc:
        status = {
            "status": "error",
            "path": targets[0].rel_path,
            "summary": f"Nexus sync failed: {str(exc)[:160]}",
        }

    _put_status(key, status)
    _log_status(status)


def transform_tool_result(
    tool_name: str = "",
    args: Optional[Dict[str, Any]] = None,
    result: Any = None,
    task_id: str = "",
    session_id: str = "",
    tool_call_id: str = "",
    **_: Any,
) -> Optional[str]:
    settings = _settings()
    if not settings.enabled or tool_name not in _WATCHED_TOOLS:
        return None

    targets = _extract_targets(tool_name, args, settings)
    if not targets:
        return None

    status = _pop_status(_status_key(tool_call_id, task_id, session_id, targets))
    if not status:
        return None

    compact = _compact_status(status)
    try:
        payload = json.loads(result) if isinstance(result, str) else {"result": result}
    except json.JSONDecodeError:
        payload = {"result": str(result)[:200]}
    if not isinstance(payload, dict):
        payload = {"result": payload}
    payload["nexus_sync"] = compact
    return json.dumps(payload, ensure_ascii=False)


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", pre_tool_call)
    ctx.register_hook("post_tool_call", post_tool_call)
    ctx.register_hook("transform_tool_result", transform_tool_result)
