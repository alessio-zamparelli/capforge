# NEXT: Contract in `initialize` instructions (+ optional MCP resources)

Status: **planned, not implemented.** Companion to the implemented `staging(action='wait')`
(this file's loop example already uses `wait`).

## Problem

The model's orientation today has two layers:

- `FastMCP("capforge", instructions="Git-authored capabilities. Scaffold a uv project, clone
  its repository, edit, push, and poll staging(latest). The pipeline tests and promotes on
  green.")` — a 2-sentence string returned by `initialize`; Open WebUI puts it into the
  conversation **system prompt** (static text, so provider prompt-cached).
- The full contract — `CONTRACT` in `contract.py`, ~10.5 KB, roughly 2,600 tokens — sits behind
  the `get_contract()` tool, whose docstring says "Read this first". **Every conversation pays
  one tool round-trip + ~2.6k tokens before doing anything**, even conversations that only need
  `list_capabilities` + `run_capability`. And when the model skips the call, it improvises the
  loop.

## The trade-off that decides the design

The full `CONTRACT` must **not** go into `instructions`: it would cost ~2,600 tokens of system
prompt in *every message of every conversation* (cached, but still a bigger first fill for
trivial chats). The split is therefore:

- **Always in context (`instructions`):** the *loop* — what the model needs to navigate
  regardless of task. ~120 tokens, static, cached.
- **On demand (`get_contract`):** the *authoring details* — project layout, `deploy.py` grammar,
  `Env`, `SHARES`, LLM gateway, `AUTH`, process contract, rules — pulled only when the model is
  actually writing/editing capability code. Plus runtime-specific data that can never be static
  (paths, limits, web base URLs, `keep_tags`).

## Change 1 — compact loop in `instructions`

New module constant in `server.py`:

```python
INSTRUCTIONS = (
    "capforge: git-authored Python capabilities (uv projects, Python 3.14), exposed as MCP tools.\n"
    "Authoring loop: scaffold_capability -> staging(name, action='token') -> git clone, edit,\n"
    "uv add/uv lock, commit, git push origin HEAD:main -> staging(name, action='wait') until the\n"
    "state is 'promoted' (automatic promotion on green; read log_tail on 'failed').\n"
    "Then run_capability(name, args) for CLI, or serve_capability(name, action='start') for web.\n"
    "Before writing or editing capability code, read the full contract with get_contract()."
)
mcp = FastMCP("capforge", instructions=INSTRUCTIONS, auth=...)
```

### Before / after

**Before** — `initialize` result, then the first turn of every conversation:

```json
"result": { "serverInfo": {"name": "capforge", "version": "0.8.1"},
            "instructions": "Git-authored capabilities. Scaffold a uv project, clone its repository, edit, push, and poll staging(latest). The pipeline tests and promotes on green." }
```
```
turn 1: tools/call get_contract  →  ~2,600-token result (loop + all authoring details)
```

**After** — the loop is in the system prompt from message one, no ritual call:

```json
"result": { "serverInfo": {"name": "capforge", "version": "0.8.1"},
            "instructions": "capforge: git-authored Python capabilities (uv projects, Python 3.14), exposed as MCP tools. Authoring loop: scaffold_capability -> staging(name, action='token') -> ... -> staging(name, action='wait') until the state is 'promoted' ..." }
```
```
turn 1 (run a cap):  tools/call run_capability     → no contract call at all
turn 1 (authoring):  tools/call get_contract first  → same ~2,600-token result, pulled when needed
```

### Token accounting per conversation

| | Before | After |
|---|---|---|
| System prompt (static, cached) | ~110 tokens | ~230 tokens |
| Before first real action | 1 tool call, ~2,600-token result | 0 (unless authoring) |
| Authoring conversation | ~2,600 once | ~2,600 once (pulled when needed) |

## Change 2 — `get_contract` docstring (batched cache invalidation)

From "Read this first: the git clone/push loop, the uv project contract, limits and paths."
to something like: "Full capability contract and runtime limits (layout, deploy.py, Env,
shares, LLM, auth); call it before writing or editing capability code." The tool, its ten-tool
slot and its signature are unchanged; it still returns the runtime-specific payload
(`caps_dir`, `state_dir`, limits, web URLs, `CONTRACT`).

## Change 3 (optional) — MCP resources

FastMCP 4.2.4 supports resources; they are a separate MCP primitive and never appear in
`tools/list`, so **zero prompt-cache impact**:

```python
@mcp.resource("capforge://contract", name="contract", description="Full capability contract")
def contract_resource() -> str:
    return CONTRACT

@mcp.resource(
    "capforge://caps/{name}/skill.md", name="skill_md", description="SKILL.md of one capability"
)
def skill_resource(name: str) -> str:
    cap, err = _cap_or_error(name)
    if cap is None:
        return f"error: {err['error']}"
    path = cap.path / "SKILL.md"
    return path.read_text(encoding="utf-8") if path.is_file() else ""
```

**Honest caveat:** Open WebUI does not surface resources/prompts to the model — only tools.
For the target deployment the real win is changes 1+2; resources are for standard MCP clients
(Claude Code/Desktop) that can list and read them. Ship only if that reach is wanted; verify the
exact 4.2.4 decorator signature/parameterized-URI support during implementation.

## Ripple updates

- `contract.py` `CONTRACT`: the loop block already says `wait`; no change needed. The "Rules"
  section stays tool-facing.
- `README.md`: MCP section — mention that the loop is in the server instructions and
  `get_contract` carries the detailed contract.
- `AGENTS.md` (repo) + `AGENTS.md.example` + `docs/ARCHITECTURE.md`: one-line wording updates.
- `tools/mcp_probe.py`: after `initialize`, assert the new `instructions` substring (e.g.
  `staging(name, action='wait')`) so the probe pins it.

## Tests

- `tests/test_units.py`: assert `mcp`'s instructions (or the `INSTRUCTIONS` constant) contain the
  loop markers; assert `get_contract` still returns `CONTRACT` verbatim.
- If resources ship: a unit test that reads `capforge://contract` through FastMCP's resource
  API returns `CONTRACT`; parameterized `skill_md` returns the draft's `SKILL.md` and errors
  cleanly for an unknown name.

## One-time costs / risks

- Changing `instructions` rewrites the system prompt once for existing Open WebUI conversations
  (harmless; next message re-caches).
- The `get_contract` docstring change is a one-time provider prompt-cache invalidation — batch
  it with any other description change into one release.
- No tool-list change: names, count (ten) and signatures are untouched; only one description
  string moves.
