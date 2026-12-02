"""MCP surface: ten stable tools; capabilities live behind a git repository."""

from __future__ import annotations

import base64
import hmac
import json
import logging
import shutil
import time
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from fastmcp import Context, FastMCP
from fastmcp.server.auth import AccessToken, TokenVerifier

from . import __version__, core, scaffold, versioning
from . import staging as staging_service
from .contract import CONTRACT
from .core import (
    SCAFFOLD_KINDS,
    CapError,
    cap_path,
    caps_dir,
    env_status,
    execute,
    git_timeout,
    install_timeout,
    keep_tags,
    load_capability,
    load_capability_at,
    log_max_bytes,
    log_tail_bytes,
    run_timeout,
    sandbox_mode,
    serve_boot_timeout,
    state_dir,
    tag_lock_path,
    test_timeout,
    tree_hash,
    try_file_lock,
)
from .core import list_capabilities as discover

log = logging.getLogger("capforge")

RUNTIME_TRANSPORT = "http"
TOOL_NAMES = [
    "get_contract",
    "list_capabilities",
    "get_capability",
    "scaffold_capability",
    "run_capability",
    "serve_capability",
    "staging",
    "delete_capability",
    "rollback_capability",
    "list_tags",
]


class _McpTokenVerifier(TokenVerifier):
    """Constant-time bearer check for the HTTP MCP listener.

    The token is read once at import; the CLI refuses to start HTTP without
    one. It is never part of a capability environment.
    """

    def __init__(self, token: str) -> None:
        super().__init__()
        self._token = token

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token or not hmac.compare_digest(token.encode(), self._token.encode()):
            return None
        return AccessToken(token=token, client_id="capforge", scopes=[])


_mcp_token = core.mcp_token()
mcp = FastMCP(
    "capforge",
    instructions=(
        "Git-authored capabilities. Scaffold a uv project, clone its repository, edit, "
        "push, and poll staging(latest). The pipeline tests and promotes on green."
    ),
    auth=_McpTokenVerifier(_mcp_token) if _mcp_token else None,
)


def _fail(message: str) -> dict[str, Any]:
    return {"ok": False, "error": message}


def _cap_or_error(name: str):
    try:
        return load_capability(name), None
    except CapError as exc:
        return None, _fail(str(exc))


def _git_url(name: str) -> str:
    from . import web

    return f"{web.public_base()}/git/{name}.git"


def _env_caps(cap) -> list:
    """Draft and active declarations, so status survives a draft-only edit."""
    caps = [cap]
    state = versioning.read_state(cap.name)
    tag = (state.get("active") or {}).get("tag")
    if tag:
        source = versioning.version_path(cap.name, tag)
        if source.is_dir():
            active = load_capability_at(cap.name, source)
            if not active.error:
                caps.append(active)
    return caps


def _compact_env(env: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only what the operator must set: name, required, configured. No values."""
    return [
        {"name": e.get("name"), "required": e.get("required"), "configured": e.get("configured")}
        for e in env
    ]


def _compact_shares(shares: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Declared vs approved shares for one capability."""
    return [
        {key: s.get(key) for key in ("name", "requested", "access", "state")} for s in shares
    ]


def _compact_pending_delete(pending: Any) -> dict[str, Any] | None:
    """Only when set: requested_at and reason (the actor is not useful to the model)."""
    if not isinstance(pending, dict):
        return None
    return {"requested_at": pending.get("requested_at"), "reason": pending.get("reason") or ""}


def _request_headers(ctx: Context | None) -> Mapping[str, str]:
    """MCP request headers, or an empty mapping outside an HTTP call."""
    if ctx is None:
        return {}
    try:
        request_context = getattr(ctx, "request_context", None)
        request = getattr(request_context, "request", None)
        if request is None:
            return {}
        return request.headers
    except Exception:
        return {}


def _actor(ctx: Context | None) -> dict[str, Any]:
    headers = _request_headers(ctx)
    mapping = {
        "id": "x-openwebui-user-id",
        "email": "x-openwebui-user-email",
        "name": "x-openwebui-user-name",
        "role": "x-openwebui-user-role",
        "chat_id": "x-openwebui-chat-id",
        "message_id": "x-openwebui-message-id",
    }
    return {
        key: str(value)[:300]
        for key, header in mapping.items()
        if (value := headers.get(header))
    }


def _decode_identity(raw: str) -> dict[str, Any] | None:
    """Decode a client-supplied x-capforge-user; bad input is ignored, never raised."""
    try:
        padded = raw + "=" * (-len(raw) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, UnicodeError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    identity: dict[str, Any] = {}
    for key in ("sub", "email", "name", "provider"):
        value = payload.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            identity[key] = str(value).strip()[:300]
    groups = payload.get("groups")
    if isinstance(groups, list):
        identity["groups"] = [str(item).strip()[:300] for item in groups if str(item).strip()][
            :100
        ]
    return identity or None


def _mcp_identity(ctx: Context | None) -> dict[str, Any] | None:
    """Caller identity for a CLI run, in the shape `oidc.identity_header` serialises.

    Adopted only when the MCP client asserts it: the web proxy's x-capforge-* values
    follow a verified OIDC session, this path has no such guarantee. Advisory metadata,
    never an authorization decision.
    """
    headers = _request_headers(ctx)
    identity: dict[str, Any] | None = None
    raw = headers.get("x-capforge-user")
    if isinstance(raw, str) and 0 < len(raw) <= 4096:
        identity = _decode_identity(raw)
    if identity is None:
        keyed = {
            "sub": headers.get("x-openwebui-user-id"),
            "email": headers.get("x-openwebui-user-email"),
            "name": headers.get("x-openwebui-user-name"),
        }
        values = {key: str(value).strip()[:300] for key, value in keyed.items() if value}
        if values:
            identity = {**values, "groups": [], "provider": "openwebui"}
    if identity is None:
        return None
    if not identity.get("email"):
        email = headers.get("x-capforge-user-email")
        if email:
            identity["email"] = str(email).strip()[:300]
    return identity


@mcp.tool
def get_contract() -> dict:
    """Read this first: the git clone/push loop, the uv project contract, limits and paths."""
    from . import web

    return {
        "ok": True,
        "version": __version__,
        "caps_dir": str(caps_dir()),
        "state_dir": str(state_dir()),
        "caps_owner": "server; not shared with the terminal",
        "tools": TOOL_NAMES,
        "keep_tags": keep_tags(),
        "limits": {
            "run_timeout_s": run_timeout(),
            "test_timeout_s": test_timeout(),
            "install_timeout_s": install_timeout(),
            "git_timeout_s": git_timeout(),
            "serve_boot_timeout_s": serve_boot_timeout(),
            "log_max_bytes": log_max_bytes(),
            "log_tail_bytes": log_tail_bytes(),
            "sandbox": sandbox_mode(),
        },
        "web": {
            "host": web.web_host(),
            "port": web.web_port(),
            "ui": f"{web.public_base()}/ui/",
            "api": f"{web.public_base()}/api/",
            "git": f"{web.public_base()}/git/<name>.git",
            "cap": f"{web.public_base()}/cap/<name>/",
        },
        "mcp": {
            "transport": RUNTIME_TRANSPORT,
            "auth": "bearer" if core.mcp_token() else "stdio-or-unconfigured",
        },
        "loop": (
            "scaffold_capability -> staging(action='token') -> git clone -> edit/uv add/uv lock "
            "-> commit -> git push -> staging(action='wait'); promotion is automatic on green."
        ),
        "contract": CONTRACT,
    }


@mcp.tool
def list_capabilities() -> dict:
    """List capabilities, their active tag, draft state and repository URL."""
    out = []
    for cap in discover():
        state = versioning.read_state(cap.name)
        active = state.get("active") or {}
        caps_for = _env_caps(cap)
        out.append(
            {
                "name": cap.name,
                "description": cap.description,
                "modes": list(cap.modes),
                "data": cap.data,
                "active": active.get("tag"),
                "draft_ready": cap.draft_ready,
                "draft_error": cap.error,
                "draft_changed": bool(
                    active.get("content_hash")
                    and cap.draft_ready
                    and active["content_hash"] != tree_hash(cap.path)
                ),
                "tags": len(state.get("tags") or []),
                "git_url": _git_url(cap.name),
                "pending_delete": _compact_pending_delete(state.get("pending_delete")),
                "shares": _compact_shares(core.share_status(cap.name, caps_for)),
            }
        )
    return {"ok": True, "count": len(out), "capabilities": out}


@mcp.tool
def get_capability(name: str) -> dict:
    """Full detail for one capability: the materialised draft, active tag, repo and data mode."""
    cap, err = _cap_or_error(name)
    if err:
        return err
    state = versioning.read_state(cap.name)
    caps_for = _env_caps(cap)
    return {
        "ok": True,
        "name": cap.name,
        "git_url": _git_url(cap.name),
        "description": cap.description,
        "modes": list(cap.modes),
        "data": cap.data,
        "cli_entrypoint": cap.cli_entrypoint,
        "web_entrypoint": cap.web_entrypoint,
        "env": _compact_env(env_status(cap.name, caps_for)),
        "shares": _compact_shares(core.share_status(cap.name, caps_for)),
        "draft_ready": cap.draft_ready,
        "draft_error": cap.error,
        "pending_delete": _compact_pending_delete(state.get("pending_delete")),
        "skill_md": (cap.path / "SKILL.md").read_text(encoding="utf-8", errors="replace")
        if (cap.path / "SKILL.md").is_file()
        else None,
        "active": (state.get("active") or {}).get("tag"),
        "tags": [t.get("tag") for t in state.get("tags") or []],
    }


@mcp.tool
def scaffold_capability(name: str, description: str, kind: str = "cli") -> dict:
    """Create a uv base project, publish `main` in a new bare repo, and materialise the draft.
    `kind="both"` scaffolds both a CLI and a web entrypoint. The model then mints a token
    with staging(action='token') and clones the repository."""
    kind = str(kind).strip().lower() or "cli"
    if kind not in SCAFFOLD_KINDS:
        return _fail(f"kind must be one of {list(SCAFFOLD_KINDS)}, got {kind!r}")
    try:
        if core.pending_delete(cap_path(name).name) is not None:
            return _fail(
                f"{name!r} is pending deletion; an operator must purge or cancel it first"
            )
    except CapError as exc:
        return _fail(str(exc))
    try:
        result = scaffold.create(name, description, kind)
    except CapError as exc:
        return _fail(str(exc))
    except OSError as exc:
        return _fail(f"Could not scaffold {name!r}: {exc}")
    result["ok"] = True
    result["next"] = (
        "Call staging(name, action='token'), then clone git_url with Basic auth and GIT_PAGER=cat "
        "so output is not paged. Edit, uv add/uv lock, commit, push HEAD:main, then wait for "
        "the pipeline with staging(name, action='wait'). The scaffold includes "
        "tests/test_scaffold.py; keep or replace it."
    )
    return result


def test_capability(name: str, args: dict | None = None) -> dict:
    """Internal/operator helper (not an MCP tool): test the server draft."""
    cap, err = _cap_or_error(name)
    if err:
        return err
    if core.pending_delete(cap.name) is not None:
        return _fail(f"{name!r} is pending deletion; an operator must purge or cancel it first")
    if not cap.draft_ready:
        return _fail(f"Draft is not runnable: {cap.error}")
    from .core import run_tests

    try:
        tests = run_tests(cap, cap.path)
    except CapError as exc:
        return _fail(f"Tests could not run: {exc}")
    payload: dict[str, Any] = {"ok": tests.ok, "tests": tests.as_dict()}
    if args is not None:
        run = execute(cap, cap.path, args, tag=None)
        payload["run"] = run.as_dict()
        payload["ok"] = bool(payload["ok"] and run.ok)
    return payload


def promote_capability(
    name: str,
    tag: str | None = None,
    note: str = "",
    skip_tests: bool = False,
    force: bool = False,
) -> dict:
    """Internal/operator helper (not an MCP tool): test the server draft and promote."""
    cap, err = _cap_or_error(name)
    if err:
        return err
    if core.pending_delete(cap.name) is not None:
        return _fail(f"{name!r} is pending deletion; an operator must purge or cancel it first")
    if not cap.draft_ready:
        return _fail(f"Draft is not runnable: {cap.error}")
    if not skip_tests:
        from .core import run_tests

        try:
            tests = run_tests(cap, cap.path)
        except CapError as exc:
            return _fail(f"Tests could not run: {exc}")
        if not tests.ok:
            return {
                "ok": False,
                "error": "Tests failed; promotion refused.",
                "exit_code": tests.exit_code,
                "stdout": tests.stdout[-3000:],
                "stderr": tests.stderr[-3000:],
            }
    try:
        result = versioning.promote(cap.name, tag, note=note, force=force)
    except CapError as exc:
        return _fail(str(exc))
    result["ok"] = True
    result["tests_skipped"] = skip_tests
    return result


@mcp.tool
def run_capability(
    name: str, args: dict | None = None, ctx: Context | None = None
) -> dict:
    """Execute the active tag (or the scaffold draft before the first promotion)."""
    try:
        path = cap_path(name)
    except CapError as exc:
        return _fail(str(exc))
    if not path.is_dir():
        return _fail(f"No capability named {name!r} in {caps_dir()}; scaffold it first.")
    if core.pending_delete(name) is not None:
        return _fail(f"{name!r} is pending deletion; an operator must purge or cancel it first")

    state = versioning.read_state(name)
    active = state.get("active") or {}
    tag = active.get("tag")
    if tag:
        source = versioning.version_path(name, tag)
        if not source.is_dir():
            return _fail(
                f"Active tag {tag!r} is recorded but its files are gone. Roll back or push again."
            )
        source_cap = load_capability_at(name, source)
        if source_cap.error:
            return _fail(f"Active tag {tag!r} is not runnable: {source_cap.error}")
        mode = "active"
    else:
        source_cap = load_capability(name)
        if not source_cap.draft_ready:
            return _fail(
                f"{name!r} has never been promoted and the draft is not runnable "
                f"({source_cap.error}). Push a green commit first."
            )
        source, tag, mode = source_cap.path, None, "draft"

    try:
        result = execute(source_cap, source, args or {}, tag=tag, actor=_mcp_identity(ctx))
    except CapError as exc:
        return _fail(str(exc))

    out = result.as_dict(compact=True)
    out["version"] = tag or "draft"
    out["mode"] = mode
    if mode == "draft":
        out["warning"] = "Running the unpromoted scaffold draft; push a green commit to promote."
        if source_cap.env:
            out["env_warning"] = (
                "Draft runs use placeholder values for declared env; promote, then set real "
                "values in the console."
            )
    return out


@mcp.tool
def serve_capability(
    name: str, action: str = "status", tail: int | None = None, show_logs: bool = False
) -> dict:
    """Start, stop, restart, inspect or read logs for the ACTIVE tag's web entrypoint.
    Pass show_logs=True to include the served log tail on status."""
    if RUNTIME_TRANSPORT == "stdio":
        return _fail(
            "web serving requires HTTP transport: run `capforge serve` without "
            "--transport stdio (the web listener is skipped in stdio mode)."
        )
    action = str(action).strip().lower() or "status"
    if action not in ("start", "stop", "restart", "status", "logs"):
        return _fail(f"action must be one of start, stop, restart, status, logs; got {action!r}")
    if action in {"start", "restart"} and core.pending_delete(name) is not None:
        return _fail(f"{name!r} is pending deletion; an operator must purge or cancel it first")
    try:
        from . import web

        result = web.logs(name, tail) if action == "logs" else getattr(web, action)(name)
    except CapError as exc:
        return _fail(str(exc))
    result["ok"] = True
    result["action"] = action
    if action == "start" and result.get("status") == "running":
        result.setdefault(
            "hint",
            "Restart after the next promotion to move the instance to the new tag.",
        )
    if action != "logs":
        result.pop("name", None)
        result.pop("pid", None)
        result.pop("port", None)
        if "endpoints" in result:
            result["endpoints"] = [
                [f"{e['method']} {e['path']}", e.get("summary") or ""] for e in result["endpoints"]
            ]
        if not show_logs:
            result.pop("log_tail", None)
    return result


WAIT_DEFAULT_S = 60
WAIT_MIN_S = 1
WAIT_MAX_S = 300


def _staging_latest_payload(name: str, tail: int | None) -> dict[str, Any]:
    """Pipeline state plus bounded log tail, with credential fields stripped."""
    data = staging_service.latest(name)
    log = staging_service.read_log(name, "pipeline", tail if tail is not None else 2000)
    data["log_tail"] = log["text"]
    data["log_bytes"] = log["bytes"]
    data["log_truncated"] = log["truncated"]
    data.pop("actor", None)
    data.pop("auth_method", None)
    data.pop("basic_username", None)
    data.pop("name", None)
    git_source = data.get("git_source") or {}
    data["git_source"] = {
        "ref": git_source.get("ref"),
        "subject": git_source.get("subject"),
    }
    data.update({"ok": True, "git_url": _git_url(name)})
    return data


@mcp.tool
def staging(
    name: str,
    action: str = "latest",
    kind: str = "pipeline",
    tail: int | None = None,
    timeout_s: int | None = None,
    ctx: Context | None = None,
) -> dict:
    """Git credentials and push feedback. action='token' mints one short-lived token for
    clone and push; action='latest' returns the pipeline state, tag and log tail;
    action='wait' blocks until the pipeline is terminal or timeout_s (default 60,
    clamped to 1..300) elapses, returning the same payload plus timed_out;
    action='logs' returns the bounded pipeline or scaffold log."""
    action = str(action).strip().lower() or "latest"
    try:
        cap_path(name)
        if action == "token":
            minted = staging_service.mint(name, _actor(ctx))
            minted["ok"] = True
            minted["git_url"] = _git_url(name)
            user = minted.get("basic_username") or "git"
            minted["hint"] = (
                f"Use Basic auth only: username {user!r}, password the token. "
                "GIT_PAGER=cat git -c credential.helper='!f() { echo "
                "username=$BASIC_USERNAME; echo password=$TOKEN; }; f' clone "
                "\"$GIT_URL\""
            )
            return minted
        if action == "latest":
            return _staging_latest_payload(name, tail)
        if action == "wait":
            raw = int(timeout_s) if timeout_s is not None else WAIT_DEFAULT_S
            budget = max(WAIT_MIN_S, min(raw, WAIT_MAX_S))
            start = time.monotonic()
            data = _staging_latest_payload(name, tail)
            if "state" not in data:
                data.update(
                    {
                        "action": "wait",
                        "timed_out": False,
                        "waited_s": 0,
                        "hint": "No push pipeline yet. Push to main first, then wait.",
                    }
                )
                return data
            while (
                data.get("state") not in staging_service.TERMINAL_STATES
                and time.monotonic() < start + budget
            ):
                time.sleep(1.0)
                data = _staging_latest_payload(name, tail)
            data["action"] = "wait"
            data["waited_s"] = int(time.monotonic() - start)
            if data.get("state") not in staging_service.TERMINAL_STATES:
                data["timed_out"] = True
                data["hint"] = "Still running; call staging(name, action='wait') again."
            else:
                data["timed_out"] = False
            return data
        if action == "logs":
            data = staging_service.read_log(name, kind, tail)
            data.update({"ok": True, "name": name, "kind": kind})
            return data
        return _fail(f"action must be one of token, latest, wait, logs; got {action!r}")
    except CapError as exc:
        return _fail(str(exc))


def _delete_targets(name: str) -> list[Path]:
    root = core.cap_path(name)
    state = state_dir()
    return [
        root,
        state / "versions" / name,
        state / "venvs" / name,
        state / "data" / name,
        state / "logs" / name,
        state / "git" / f"{name}.git",
        state / "served" / name,
        state / "secrets" / f"{name}.json",
        state / "state" / f"{name}.json",
        state / "staging" / f"{name}.json",
    ]


def _delete_exists(name: str, targets: list[Path]) -> bool:
    from . import staging as staging_service

    return (
        any(path.exists() for path in targets)
        or bool(staging_service.read_state(name))
        or bool(core.approved_shares(name))
    )


def _pipeline_busy(name: str) -> bool:
    from . import staging as staging_service

    current = staging_service.reconcile(name)
    return bool(
        current.get("state") and current.get("state") not in staging_service.TERMINAL_STATES
    )


@mcp.tool
def delete_capability(
    name: str, confirm: str, ctx: Context | None = None
) -> dict:
    """Request deletion of a capability. `confirm` must equal `name`.

    The instance is stopped and outstanding git tokens are revoked, but no files
    are removed: an operator must purge in the console or with `capforge delete`.
    Refuses while a push or pipeline is running. A second request is idempotent.
    """
    from . import staging as staging_service

    try:
        validated = cap_path(name).name
    except CapError as exc:
        return _fail(str(exc))
    if confirm != validated:
        return _fail("confirm must equal the capability name exactly")
    targets = _delete_targets(validated)
    if not _delete_exists(validated, targets):
        return {
            "ok": True,
            "pending": False,
            "deleted": False,
            "name": validated,
            "reason": "not found",
            "shares_revoked": 0,
        }
    if _pipeline_busy(validated):
        return _fail("a push pipeline is in progress; wait for it to finish")

    push = state_dir() / "locks" / f"{validated}-git-push.lock"
    pipeline = state_dir() / "locks" / f"{validated}-pipeline.lock"
    stopped = False
    stop_error: str | None = None
    revoked = 0
    with try_file_lock(push) as push_ok:
        if not push_ok:
            return _fail("a push is in progress; try again after it finishes")
        with try_file_lock(pipeline) as pipeline_ok:
            if not pipeline_ok:
                return _fail("a pipeline is in progress; try again after it finishes")
            try:
                pending, created = core.mark_pending_delete(
                    validated, _actor(ctx), reason="model request"
                )
            except (CapError, OSError) as exc:
                return _fail(f"Could not mark {validated!r} for deletion: {exc}")
            try:
                from . import web

                stopped = bool(web.stop(validated).get("status") == "stopped")
            except Exception as exc:  # a broken child must not undo the request
                stop_error = str(exc)
                log.warning("could not stop cap=%s for pending deletion: %s", validated, exc)
            try:
                revoked = staging_service.revoke_tokens(validated)
            except OSError as exc:
                log.warning("could not revoke tokens cap=%s: %s", validated, exc)

    log.info(
        "delete-request cap=%s already=%s stopped=%s tokens_revoked=%d",
        validated,
        not created,
        stopped,
        revoked,
    )
    result: dict[str, Any] = {
        "ok": True,
        "pending": True,
        "deleted": False,
        "already": not created,
        "name": validated,
        "requested_at": pending["requested_at"],
        "stopped": stopped,
        "tokens_revoked": revoked,
        "hint": (
            "An operator must purge this capability in the console or with "
            f"`capforge delete {validated}`; cancelling is also possible."
        ),
    }
    if stop_error is not None:
        result["stop_error"] = stop_error
    return result


def purge_capability(name: str, confirm: str) -> dict:
    """Operator-only destructive delete. The console and CLI are the only callers."""
    from . import staging as staging_service

    try:
        validated = cap_path(name).name
    except CapError as exc:
        return _fail(str(exc))
    if confirm != validated:
        return _fail("confirm must equal the capability name exactly")
    targets = _delete_targets(validated)
    if not _delete_exists(validated, targets):
        return {
            "ok": True,
            "pending": False,
            "deleted": False,
            "name": validated,
            "reason": "not found",
            "shares_revoked": 0,
        }
    if _pipeline_busy(validated):
        return _fail("a push pipeline is in progress; wait for it to finish")

    push = state_dir() / "locks" / f"{validated}-git-push.lock"
    pipeline = state_dir() / "locks" / f"{validated}-pipeline.lock"
    stopped = False
    revoked = 0
    lock_files: list[Path] = []
    with try_file_lock(push) as push_ok:
        if not push_ok:
            return _fail("a push is in progress; try again after it finishes")
        with try_file_lock(pipeline) as pipeline_ok:
            if not pipeline_ok:
                return _fail("a pipeline is in progress; try again after it finishes")
            # Lock ordering matches `versioning._prune`: cap_lock, then tag
            # locks. A run holding a shared tag lock makes purge wait.
            with core.cap_lock(validated):
                state = core.read_state(validated)
                active_tag = (state.get("active") or {}).get("tag")
                tags = ["draft"]
                if active_tag and active_tag != "draft":
                    tags.append(str(active_tag))
                with ExitStack() as stack:
                    for tag in tags:
                        free = stack.enter_context(
                            try_file_lock(tag_lock_path(validated, tag))
                        )
                        if not free:
                            return _fail(
                                "a capability run is in progress; try again after it finishes"
                            )
                    try:
                        core.mark_pending_delete(
                            validated,
                            {"id": "operator"},
                            reason="operator purge",
                            locked=True,
                        )
                    except (CapError, OSError) as exc:
                        return _fail(f"Could not mark {validated!r} for purge: {exc}")
                    from . import web

                    try:
                        stopped = bool(web.forget_locked(validated).get("stopped"))
                    except Exception as exc:  # do not remove files under a live child
                        return _fail(
                            f"Could not stop the served instance for {validated!r}: {exc}"
                        )
                    revoked = core.revoke_all_grants(validated)
                    staging_service.forget(validated)
                    staging_service.cleanup_backups(validated)
                    for target in targets:
                        if target.is_dir():
                            shutil.rmtree(target, ignore_errors=True)
                        else:
                            target.unlink(missing_ok=True)
                    staging_root = core.cap_path(validated).parent / ".staging"
                    for leftover in staging_root.glob(f"{validated}-*"):
                        shutil.rmtree(leftover, ignore_errors=True)
                    lock_files = [
                        lock
                        for lock in (state_dir() / "locks").glob(f"{validated}*.lock")
                        if lock.name != f"{validated}.lock"
                    ]
    # Tag/run/push locks are released before their files are removed; the
    # capability cap_lock file is left in place.
    for lock in lock_files:
        try:
            lock.unlink(missing_ok=True)
        except OSError:
            pass
    log.info(
        "purge cap=%s stopped=%s deleted=true shares_revoked=%d",
        validated,
        stopped,
        revoked,
    )
    return {
        "ok": True,
        "pending": False,
        "deleted": True,
        "name": validated,
        "stopped": stopped,
        "shares_revoked": revoked,
    }


def cancel_delete(name: str) -> dict:
    """Operator-only: clear a pending deletion without touching capability files."""
    try:
        validated = cap_path(name).name
    except CapError as exc:
        return _fail(str(exc))
    try:
        cancelled = core.clear_pending_delete(validated)
    except (CapError, OSError) as exc:
        return _fail(f"Could not cancel deletion for {validated!r}: {exc}")
    log.info("delete-cancel cap=%s cancelled=%s", validated, cancelled)
    return {"ok": True, "pending": False, "cancelled": cancelled, "name": validated}


@mcp.tool
def rollback_capability(name: str, tag: str) -> dict:
    """Make an older tag active again. Does not touch the draft or the repository."""
    try:
        validated = cap_path(name).name
        if core.pending_delete(validated) is not None:
            return _fail(
                f"{name!r} is pending deletion; an operator must purge or cancel it first"
            )
        result = versioning.rollback(validated, tag)
    except CapError as exc:
        return _fail(str(exc))
    result["ok"] = True
    return result


@mcp.tool
def list_tags(name: str, diff_against_active: bool = False) -> dict:
    """Tags for a capability, newest last, with the active one marked."""
    cap, err = _cap_or_error(name)
    if err:
        return err
    payload = versioning.list_tags(cap.name)
    payload["ok"] = True
    if diff_against_active:
        try:
            payload["diff"] = versioning.diff_against_active(cap.name)
        except CapError as exc:
            payload["diff"] = f"(unavailable: {exc})"
    return payload


if __name__ == "__main__":
    mcp.run()
