"""The contract the model reads before writing a capability, and the scaffolds it starts from."""

from __future__ import annotations

CONTRACT = """\
# Capability contract (git-authored)

Capabilities are uv projects in a git repository. The server owns the caps directory; you do not
have a shared filesystem mount. Work in a clone.

    scaffold_capability(name, description)
    staging(name, action="token")      # short-lived clone/push token + git_url
    git clone <git_url>                # your workspace
    edit, uv add, uv lock, commit
    git push origin HEAD:main
    staging(name, action="wait")       # block until promoted | failed (timeout_s optional)
    staging(name, action="logs")       # bounded pipeline/test log

The pipeline tests the pushed tree in a state-owned uv environment. Only a green push is swapped
into the server draft and promoted. There is no manual promote/test/install tool.

The `name` of a new capability is lowercase, starts with a letter and uses only letters, digits
and `_` — never `-` or `.` — at most 64 characters (`demo_app`, never `demo-app` or `2-demo`).

`delete_capability(name, confirm)` only requests deletion: it stops the served instance and revokes
git tokens, but an operator must purge the capability in the console or with `capforge delete`.

## Project layout

    <name>/
        SKILL.md            name, description and instructions; no deployment fields;
                            <= 8192 bytes, frontmatter description <= 2000 chars
        deploy.py           deployment descriptor: KIND, CLI_ENTRYPOINT, WEB_ENTRYPOINT,
                            APP, DATA, SHARES, LLM, AUTH and Env
        pyproject.toml      dependencies; requires-python = ">=3.14,<3.15"
        uv.lock             committed; `uv sync --frozen` is the only install path
        .python-version     3.14
        main.py | app.py    CLI entrypoint (`CLI_ENTRYPOINT`) and/or ASGI app
                            (`WEB_ENTRYPOINT`, `APP`)
        tests/              pytest; the dev group also has pytest-cov
        AGENTS.md           the loop, for the model

Add dependencies with `uv add` in the clone and commit the updated `uv.lock`. `uv sync` runs with
`--no-dev` for production and the `dev` group for tests. `requires-python` is fixed at 3.14.

## deploy.py

`deploy.py` is the machine-readable deployment descriptor. Capforge parses it statically (it never
imports capability code), so keep the assignments literal:

    KIND = ["cli"]                 # "cli", "web", or ["cli", "web"]
    CLI_ENTRYPOINT = "main.py"     # required when KIND includes "cli"
    WEB_ENTRYPOINT = "app.py"      # required when KIND includes "web"
    DATA = "version"               # "version" or "shared"
    APP = "app"                    # web only; the ASGI object
    SHARES = {                     # cross-capability volumes; approval required
        "datasets": "ro",          # read-only
        "cache": "rw",             # read-write
    }
    LLM = False                    # True to call the hub's model gateway
    AUTH = {"provider": "corp"}    # web only; operator-configured OIDC provider

`KIND` lists the surfaces the capability exposes. A CLI capability has
`CLI_ENTRYPOINT`, a web capability has `WEB_ENTRYPOINT` and `APP`, and a hybrid
lists both modes and declares both entrypoints. `KIND` and the declared
entrypoints must agree. `ENTRYPOINT` was renamed: use `CLI_ENTRYPOINT` or
`WEB_ENTRYPOINT`.

`DATA = "shared"` is durable data owned by this capability. `SHARES` is different: it requests
access to operator-owned folders that other capabilities may also use. See "Shared folders".

Environment variables are fields of a pydantic model:

    from pydantic import BaseModel, Field

    class Env(BaseModel):
        API_KEY: str = Field(min_length=1, description="Weather API key")
        TIMEOUT_SECONDS: int = 30

Annotate fields with `str`, `int`, `float` or `bool`; other annotations are treated as `str`.
`SecretStr`, `HttpUrl`, `AnyUrl` and `EmailStr` are stored as strings. A field without a default
is required. `Field(...)` may declare `description`, `min_length`, `max_length`, `ge` and `le`.

## Process contract

The CLI entrypoint is executed as a fresh subprocess, once per call:

    <venv>/bin/python main.py

* stdin  : one JSON object with the call arguments. Never argv. The environment is
           filtered; only fields declared in `deploy.py` receive operator-set values.
* stdout : one JSON value; the whole output or the last non-empty line.
* stderr : diagnostics, shown on failure.
* exit 0 : success; any other code is a failure.

Return `{"error": "..."}` for a handled failure the model should read. Raise only for bugs.

## Testing

`tests/` runs with pytest before promotion. pytest-cov only traces the pytest process, so a raw
`python main.py` subprocess is not measured. Test `handle()` directly and execute the real
entrypoint in-process with `runpy.run_path(..., run_name="__main__")` and patched stdin/stdout;
that covers `main.py`, including its `__main__` guard. Keep one subprocess test for the
stdin/stdout/exit-code contract, and keep module-level code free of side effects because it runs
again under `runpy`. Modules imported by the tests (including `deploy.py`) are measured normally.

## Environment

Declare every variable your code reads as a field of `Env` in `deploy.py`:

    class Env(BaseModel):
        WEATHER_API_KEY: str
        TIMEOUT_SECONDS: int = 30

The operator sets the values in the console (`/ui/`). You cannot read or write them and
must never commit them. Declarations are per capability and shared across tags. Only
declared names are injected, and only into the active tag; a required value that is missing
makes `run_capability`/`serve_capability` fail with the names. Fields with a default are
optional. Tests and the web boot probe receive the declared default, or a type-shaped
placeholder (`capforge-test-placeholder`, `0`, `0.0`, `false`), so never require a real secret
at import time or in a test.

Caller identity for a CLI run:

* `CAPFORGE_CAP` and `CAPFORGE_VERSION` (the active tag, or `draft`) are always set.
* `CAPFORGE_USER` is base64url JSON `{sub,email,name,groups,provider}`, the same value the web
  proxy sends as `x-capforge-user`. It is set only when the MCP caller supplies identity headers
  (Open WebUI sends `x-openwebui-user-*`).
* `CAPFORGE_USER_EMAIL` is the caller's email when known. Decode `CAPFORGE_USER` with
  `json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))`.

These values are asserted by the caller: treat them as attribution, never as authorization.
Tests and the boot probe never receive them.

## Shared folders

`SHARES` in `deploy.py` requests named cross-capability folders:

    SHARES = {"datasets": "ro", "cache": "rw"}

* `ro` is read-only, `rw` allows create, update and delete. The hub enforces this with Landlock.
* A declaration is a request, not a permission. The operator approves, changes or revokes grants
  in the console at `/ui/`; you cannot approve your own access.
* If a declared folder is not approved, or is approved with access that differs from the request,
  `run_capability`/`serve_capability` fail closed with a pending-approval error. Ask the operator.
* Approved folders are exposed as one JSON environment variable:

      CAPFORGE_SHARES={"datasets":{"path":"/.../shares/datasets","access":"ro"}}

  Parse it, read `path` and `access`, and honour the access mode. Paths are stable across tags.
* Tests and the web boot probe get fresh empty temporary directories, never production shared
  data. Do not require pre-existing content at import time.
* Shared folders are unversioned and not synchronized by the hub. Use `flock`, SQLite or another
  explicit lock when concurrent CLI calls or a served web child can race. Backups are the
  operator's responsibility.
* `DATA = "shared"` is separate: it is this capability's own `CAPFORGE_SHARED_DATA_DIR`. Other
  capabilities cannot see it.

## Models (LLM)

Set `LLM = True` to call a language model. The hub runs a gateway; you never receive a provider
key or choose the model. The operator picks the model in the console, and every run receives:

    CAPFORGE_LLM_BASE_URL=http://127.0.0.1:<port>/v1
    CAPFORGE_LLM_TOKEN=<short-lived capability token>
    CAPFORGE_LLM_MODEL=<the operator's choice>
    CAPFORGE_LLM_PROVIDER=<provider id>
    CAPFORGE_LLM_API=openai

Use an OpenAI-compatible client pointed at `CAPFORGE_LLM_BASE_URL` with
`api_key=CAPFORGE_LLM_TOKEN`. Only `/v1/chat/completions`, `/v1/responses` and `/v1/models` are
proxied. The gateway forces `model` to the operator's selection and rejects a different one; do not
hard-code a model or ask the user to choose one. Tests and the boot probe receive placeholder
values, so guard any real call behind an explicit runtime check.

## Authentication (web)

`AUTH` gates a served capability behind an OIDC provider the operator configured in the console:

    AUTH = {
        "provider": "corp",                  # required; provider id from the console
        "allow_emails": ["a@example.com"],   # optional; any match grants access
        "allow_domains": ["example.com"],    # optional
        "allow_groups": ["engineering"],     # optional; from the groups claim
        "public_paths": ["/health"],         # optional; unauthenticated paths
    }

`AUTH = "corp"` is shorthand for `{"provider": "corp"}`. With no allow list, any identity the
provider verifies is accepted. The hub terminates the flow at `/cap/<name>/__auth/login`, keeps a
signed session cookie scoped to the capability, and forwards the identity to your app:

    X-Capforge-User: <base64url JSON {sub,email,name,groups,provider}>
    X-Capforge-User-Email: <email>

Trust these headers only behind the hub; client-supplied `X-Capforge-*` values are stripped. Your
app must not implement its own login, and must not assume a cookie survives the proxy.

## Rules

1. Validate every argument. It came from a language model.
2. No network by default; declare a real need in SKILL.md.
3. Write runtime files only under `CAPFORGE_DATA_DIR` (per version), `CAPFORGE_SHARED_DATA_DIR`
   when `DATA = "shared"`, or an approved `CAPFORGE_SHARES` folder. The code tree is read-only.
   `DATA = "shared"` and `SHARES` are unversioned; the capability owns concurrency, migrations
   and backup.
4. Credentials are operator-managed. Declare fields in `Env`; never commit a value or invent
   one. The environment is filtered otherwise; index settings are visible only to uv.
5. Be fast. Calls time out (CAPFORGE_RUN_TIMEOUT, default 120s).
6. Be deterministic. Same args plus the same data directory should give the same result.
7. Leave nothing running. A resident service lists `"web"` in `KIND` and is served with
   `serve_capability`.
8. Filesystem access is confined by Landlock: own code/venv/system read, own data read/write,
   approved share folders only, everything else denied. Network/CPU/memory are not confined.

## Web capabilities

A `KIND` that includes `"web"` turns the project into a long-lived HTTP service. Put `fastapi`,
`uvicorn` and `httpx` in `[project].dependencies`; `uvicorn` is required. `WEB_ENTRYPOINT = "app.py"`
names the ASGI module; `APP` selects the object (default `app`). After promotion,
`serve_capability` boots the active tag at `/cap/<name>/`; a promotion does not restart it until
`restart`. A hybrid (`KIND = ["cli", "web"]`) still exposes both surfaces: `run_capability` uses
`CLI_ENTRYPOINT`, `serve_capability` uses `WEB_ENTRYPOINT`.

The server boots the app with uvicorn `--root-path /cap/<name>` and exports
`CAPFORGE_ROOT_PATH`. Do not pass `root_path=` to `FastAPI(...)`; it is deprecated. Use
`CAPFORGE_ROOT_PATH` if the code needs the prefix to build absolute links.

## Versioning

The pushed tree is tested before the draft swap. A green tree is snapshotted into an immutable tag,
the active pointer moves, and old tags beyond CAPFORGE_KEEP_TAGS (default 5) are pruned with their
per-version data and unused venvs. `rollback_capability` moves the pointer without touching the
draft or the repository. Promotion is automatic; operator recovery is `capforge promote`/`test`.

"""

AGENTS_TEMPLATE = """\
# __CAPABILITY__

This repository is the source for one capforge capability. The server owns the capability
directory; you work in a clone, commit, and push. There is no shared terminal mount.

## The loop

1. `get_contract()` once.
2. `list_capabilities()` for names, active tags and repository URLs.
3. `scaffold_capability(name, description)`; pass `kind="web"` or `kind="both"` for an HTTP service.
4. `staging(name, action="token")` returns a short-lived token, `git_url`, `basic_username` and
   `auth: "basic"`.
5. Clone the repository and work in that clone. Use Basic auth with username `basic_username` and
   the token as the password. `git --no-pager` or `GIT_PAGER=cat` avoids the pager.
6. Edit the uv project; add dependencies with `uv add`, then `uv lock`; commit.
7. `git push origin HEAD:main`.
8. `staging(name, action="wait")` blocks until the pipeline is terminal (re-call on timeout);
   read `log_tail` in its result, or `staging(name, action="logs")` for more, on failure.
9. On `promoted`, call `run_capability(name, args)` or `serve_capability(name, action="start")`.

Promotion is automatic on a green pipeline. `install_packages`, `test_capability` and
`promote_capability` are not MCP tools. `capforge promote`/`test` are operator recovery commands.

## Layout

    SKILL.md            name, description and instructions; no deployment fields;
                        <= 8192 bytes, frontmatter description <= 2000 chars
    deploy.py           deployment descriptor: KIND, CLI_ENTRYPOINT, WEB_ENTRYPOINT,
                        APP, DATA, SHARES, LLM, AUTH and Env
    pyproject.toml      requires-python = ">=3.14,<3.15"; dependencies
    uv.lock             committed; uv sync --frozen is the only install path
    .python-version     3.14
    main.py | app.py    CLI entrypoint and/or ASGI app
    tests/              pytest; dev group also has pytest-cov
    AGENTS.md           this file

## deploy.py

`deploy.py` is the machine-readable contract. Capforge parses it statically, so keep the
assignments literal:

    KIND = ["cli"]                 # "cli", "web", or ["cli", "web"]
    CLI_ENTRYPOINT = "main.py"     # required when KIND includes "cli"
    WEB_ENTRYPOINT = "app.py"      # required when KIND includes "web"
    DATA = "version"               # "version" or "shared"
    APP = "app"                    # web only; the ASGI object
    SHARES = {                     # cross-capability volumes; approval required
        "datasets": "ro",          # read-only
        "cache": "rw",             # read-write
    }
    LLM = False                    # True to call the hub's model gateway
    AUTH = {"provider": "corp"}    # web only; operator-configured OIDC provider

`KIND` lists the surfaces the capability exposes. A CLI capability has
`CLI_ENTRYPOINT`, a web capability has `WEB_ENTRYPOINT` and `APP`, and a hybrid
lists both modes and declares both entrypoints. `KIND` and the declared
entrypoints must agree. `ENTRYPOINT` was renamed: use `CLI_ENTRYPOINT` or
`WEB_ENTRYPOINT`.

`DATA = "shared"` is durable data owned by this capability. `SHARES` is different: it requests
access to operator-owned folders that other capabilities may also use. See "Shared folders".

Environment variables are fields of a pydantic model:

    from pydantic import BaseModel, Field

    class Env(BaseModel):
        API_KEY: str = Field(min_length=1, description="Weather API key")
        TIMEOUT_SECONDS: int = 30

Capforge reads field names, types and defaults; it never imports deploy.py. Annotate with
`str`, `int`, `float` or `bool`; other annotations are treated as `str`. A field without a default
is required. The operator sets values in the console (`/ui/`); you cannot read or write them and
must never commit them.

## Process contract (CLI)

- stdin: one JSON object with the call arguments. Never argv.
- stdout: one JSON value; the whole output or its last non-empty line.
- stderr: diagnostics, shown to the caller on failure.
- exit 0: success; any other exit is a failure.
- Return `{"error": "..."}` for a handled failure the model should read; raise only for bugs.

## Caller identity

A CLI run sees who called it when the MCP client forwards identity headers:

- `CAPFORGE_CAP` and `CAPFORGE_VERSION` (the active tag, or `draft`) are always set.
- `CAPFORGE_USER` is base64url JSON `{sub,email,name,groups,provider}`, the same value the web
  proxy sends as `x-capforge-user`. It appears only when the caller supplies identity (Open WebUI
  sends `x-openwebui-user-*`).
- `CAPFORGE_USER_EMAIL` is the caller's email when known. Decode `CAPFORGE_USER` with
  `json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))`.

These values are asserted by the caller, not verified by capforge: use them for attribution or
personalisation, never for authorization. Tests and the boot probe never receive them.

## Web

`KIND` including `"web"` requires `uvicorn` in `[project].dependencies` and an ASGI object
(`WEB_ENTRYPOINT = "app.py"`, `APP = "app"`). After promotion,
`serve_capability(name, action="start")` exposes it at `/cap/<name>/`. A later promotion does not
restart it; use `restart`. Validate every request: anyone who can reach the proxy is a caller.
A hybrid also keeps the CLI contract on `CLI_ENTRYPOINT`.

The server boots uvicorn with `--root-path /cap/<name>` and exports `CAPFORGE_ROOT_PATH`. Do not
pass `root_path=` to `FastAPI(...)`; it is deprecated. Read the env value if code needs the
prefix for absolute links.

## Data

Write runtime files only under `CAPFORGE_DATA_DIR` (per version). Set `DATA = "shared"` in
`deploy.py` for a stable `CAPFORGE_SHARED_DATA_DIR` across tags. It is unversioned; you own
concurrency, schema migrations and backup expectations. Never write beside `main.py`/`app.py`;
the tag is an immutable snapshot and the draft is derived.

## Shared folders

`SHARES = {"datasets": "ro", "cache": "rw"}` requests operator-owned folders shared with other
capabilities. `ro` is read-only; `rw` permits writes and deletes. The operator approves or revokes
each grant in the console (`/ui/`); you cannot approve your own access. An unapproved or mismatched
grant fails the run/serve closed. Approved folders arrive as JSON in `CAPFORGE_SHARES`:

    {"datasets": {"path": "/.../shares/datasets", "access": "ro"}}

Use the `path` and honour `access`. Tests and the boot probe receive empty temporary directories,
not production data. Shared folders are unversioned and unsynchronized: use `flock`/SQLite when
concurrent calls can race, and let the operator handle backups.

`DATA = "shared"` is separate: it is this capability's own `CAPFORGE_SHARED_DATA_DIR`.

## Models (LLM)

Set `LLM = True` to call a language model. The hub runs the gateway; you never receive a provider
key and never choose the model. Every run gets `CAPFORGE_LLM_BASE_URL`, `CAPFORGE_LLM_TOKEN`,
`CAPFORGE_LLM_MODEL`, `CAPFORGE_LLM_PROVIDER` and `CAPFORGE_LLM_API=openai`. Point an
OpenAI-compatible client at the base URL and use the token as the API key. The gateway forwards
`/v1/chat/completions`, `/v1/responses` and `/v1/models`, forces the operator-selected model and
rejects a different `model` value. Do not hard-code a model. Tests and the boot probe receive
placeholder values.

## Authentication (web)

`AUTH = {"provider": "corp"}` gates a served capability behind an operator-configured OIDC
provider. Optional `allow_emails`, `allow_domains`, `allow_groups` restrict access (any match
grants it), and `public_paths` lists unauthenticated paths such as `/health`. `AUTH = "corp"` is
shorthand. The hub runs the flow at `/cap/<name>/__auth/login` and forwards the identity as
`X-Capforge-User` (base64url JSON) and `X-Capforge-User-Email`. Client-supplied `X-Capforge-*`
headers are stripped, so trust these only behind the hub. Do not implement your own login.

## Testing

`tests/` runs with pytest before promotion. pytest-cov only traces the pytest process, so a raw
`python main.py` subprocess is not measured. Test `handle()` directly and execute the real
entrypoint in-process with `runpy.run_path(..., run_name="__main__")` plus patched stdin/stdout
to cover `main.py` and its `__main__` guard. Keep one subprocess test for the OS-level contract,
and keep module-level code free of side effects (it runs again under `runpy`).

Tests and the web boot probe receive non-secret placeholders: the declared default, or
`capforge-test-placeholder`, `0`, `0.0` or `false` by type. Never require a real secret at import
time.

## Versioning

A green push is snapshotted into an immutable tag and made active. Older tags are pruned beyond
the keep limit, with their per-version data and unused venvs. `rollback_capability` moves the
pointer without touching the draft or repository. The push pipeline is the only promotion path.

## Rules

- Validate every argument; it came from a language model.
- No network by default; declare a real need in `SKILL.md`.
- Be fast: calls time out (default 120s).
- Be deterministic for `DATA = "version"`: same args plus the same data, same result.
- Leave nothing running; a resident service lists `"web"` in `KIND` and is served with
  `serve_capability`.
- Keep `SKILL.md` under 8192 bytes and its frontmatter `description` under 2000 characters; a
  push over either limit fails with the measured size.
- Landlock confines filesystem access to your code/venv, system libraries, your data dirs and
  approved share folders; network/CPU/memory are not confined.
"""
