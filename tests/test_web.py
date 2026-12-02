"""Slow web lifecycle tests: real venvs, real uvicorn children, real proxies.

Covers the contract that matters for kind: web: promote gates on a boot probe,
serve runs the active tag (never the draft), restart moves to the new tag,
prune stops a pinned instance without deadlocking, a call leaves no processes
behind it (double-fork daemon included), and the console API gates on the token.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.slow


@pytest.fixture()
def env(monkeypatch):
    root = Path(tempfile.mkdtemp(prefix="capforge-web-"))
    monkeypatch.setenv("CAPFORGE_CAPS_DIR", str(root / "caps"))
    monkeypatch.setenv("CAPFORGE_STATE_DIR", str(root / "state"))
    monkeypatch.setenv("CAPFORGE_KEEP_TAGS", "3")
    monkeypatch.setenv("CAPFORGE_RUN_TIMEOUT", "60")
    monkeypatch.setenv("CAPFORGE_TEST_TIMEOUT", "180")
    monkeypatch.setenv("CAPFORGE_SERVE_BOOT_TIMEOUT", "20")
    # A real port value keeps serving enabled, but nothing binds it: HTTP
    # assertions drive web.asgi_app() in-process through httpx.ASGITransport.
    monkeypatch.setenv("CAPFORGE_WEB_PORT", "18999")
    monkeypatch.delenv("CAPFORGE_WEB_TOKEN", raising=False)
    monkeypatch.setenv("CAPFORGE_WEB_UI", "0")
    (root / "caps").mkdir(parents=True)
    import importlib

    from capforge import core, server, versioning, web

    core.set_subreaper()
    importlib.reload(core)
    importlib.reload(versioning)
    importlib.reload(web)
    importlib.reload(server)
    core.set_subreaper()
    yield root, server, web, core
    web.shutdown()
    shutil.rmtree(root, ignore_errors=True)


def _web_cap_source(name: str, extra: str = "") -> str:
    return (
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n\n\n"
        "@app.get(\"/\")\n"
        "def index() -> dict:\n"
        f"    return {{\"service\": \"{name}\"}}\n\n\n"
        '@app.get("/health")\n'
        "def health() -> dict:\n"
        '    return {"healthy": True}\n'
        + extra
    )


def _make_web_cap(env, name: str, *, tag: str = "v1", extra: str = "") -> None:
    _, server, _, core = env
    made = server.scaffold_capability(name, f"{name} web service.", kind="web")
    assert made["ok"], made
    app_py = core.cap_path(name) / "app.py"
    app_py.write_text(_web_cap_source(name, extra), encoding="utf-8")
    tested = server.test_capability(name)
    assert tested["ok"], tested
    promo = server.promote_capability(name, tag=tag)
    assert promo["ok"], promo


def _make_hybrid_cap(env, name: str, *, tag: str = "v1") -> None:
    _, server, _, core = env
    made = server.scaffold_capability(name, f"{name} hybrid service.", kind="both")
    assert made["ok"], made
    root = core.cap_path(name)
    (root / "app.py").write_text(_web_cap_source(name), encoding="utf-8")
    tested = server.test_capability(name)
    assert tested["ok"], tested
    promo = server.promote_capability(name, tag=tag)
    assert promo["ok"], promo


def _asgi_get(web, path: str) -> tuple[int, str]:
    """GET through the console ASGI app in-process (no listener is bound)."""
    import anyio
    import httpx

    async def run() -> tuple[int, str]:
        transport = httpx.ASGITransport(app=web.asgi_app(), client=("127.0.0.1", 41000))
        async with httpx.AsyncClient(transport=transport, base_url="http://probe") as client:
            resp = await client.get(path)
            return resp.status_code, resp.text

    return anyio.run(run)


def test_web_lifecycle_proxy_and_restart(env):
    root, server, web, _core = env
    _make_web_cap(env, "websvc")
    started = server.serve_capability("websvc", action="start")
    assert started["ok"], started
    assert started["status"] == "running"
    assert started["url"].endswith("/cap/websvc/")
    assert {e[0] for e in started["endpoints"]} == {"GET /", "GET /health"}

    code, body = _asgi_get(web, "/cap/websvc/health")
    assert code == 200 and '"healthy":true' in body.replace(" ", ""), body
    assert web._registry_record("websvc")["desired"] == "start"

    # A draft edit must not affect the running instance (pinned to the tag).
    app_py = _core.cap_path("websvc") / "app.py"
    app_py.write_text("raise SystemExit(1)\n", encoding="utf-8")
    status = server.serve_capability("websvc", action="status")
    assert status["status"] == "running"

    # Promote v2, then restart moves the instance to the new tag.
    app_py.write_text(
        _web_cap_source(
            "websvc",
            '@app.get("/v2")\ndef v2() -> dict:\n    return {"v": 2}\n',
        ),
        encoding="utf-8",
    )
    assert server.test_capability("websvc")["ok"]
    assert server.promote_capability("websvc", tag="v2")["ok"]
    status = server.serve_capability("websvc", action="status")
    assert status["status"] == "running" and status["version"] == "v1" and status["stale"]
    restarted = server.serve_capability("websvc", action="restart")
    assert restarted["ok"], restarted
    assert restarted["version"] == "v2"

    stopped = server.serve_capability("websvc", action="stop")
    assert stopped["status"] == "stopped"
    assert web._registry_record("websvc")["desired"] == "stop"
    assert web._INSTANCES == {}


def test_hybrid_runs_cli_and_serves_web(env):
    _, server, web, _core = env
    _make_hybrid_cap(env, "hybrid")
    started = server.serve_capability("hybrid", action="start")
    assert started["ok"], started
    assert started["status"] == "running"
    assert started["url"].endswith("/cap/hybrid/")
    code, body = _asgi_get(web, "/cap/hybrid/health")
    assert code == 200 and '"healthy":true' in body.replace(" ", ""), body

    run = server.run_capability("hybrid", {"text": "xy"})
    assert run["ok"], run
    assert run["result"] == {"text": "xy", "length": 2}

    stopped = server.serve_capability("hybrid", action="stop")
    assert stopped["status"] == "stopped"


def test_delete_capability_stops_served_child(env):
    root, server, web, _core = env
    _make_web_cap(env, "deleted")
    started = server.serve_capability("deleted", action="start")
    assert started["status"] == "running"
    result = server.delete_capability("deleted", "deleted")
    assert result["ok"] and result["pending"] is True, result
    assert server.get_capability("deleted")["ok"] is True
    assert server.get_capability("deleted")["pending_delete"] is not None
    assert "deleted" not in web._INSTANCES
    assert web._registry_record("deleted")["desired"] == "stop"
    assert (root / "caps" / "deleted").exists()

    purged = server.purge_capability("deleted", "deleted")
    assert purged["ok"] and purged["deleted"] is True
    assert server.get_capability("deleted")["ok"] is False
    assert web._registry_record("deleted") is None
    assert not (root / "caps" / "deleted").exists()


def test_restore_skips_a_pending_capability(env):
    root, server, web, _core = env
    _make_web_cap(env, "pendingcap")
    assert server.serve_capability("pendingcap", action="start")["status"] == "running"
    assert server.delete_capability("pendingcap", "pendingcap")["pending"] is True

    # Simulate a crash between marking pending and recording desired=stop.
    record = web._registry_record("pendingcap")
    record["desired"] = "start"
    web._persist_record("pendingcap", record)
    assert web.restore() == 0
    assert "pendingcap" not in web._INSTANCES
    assert web._registry_record("pendingcap")["desired"] == "stop"

    assert server.purge_capability("pendingcap", "pendingcap")["deleted"] is True
    assert not (root / "caps" / "pendingcap").exists()


def test_serve_refuses_draft_and_cli(env):
    _, server, _, _ = env
    # A CLI capability is refused even after promotion: kind is a tag property.
    assert server.scaffold_capability("plaincli", "A cli cap.")["ok"]
    assert server.test_capability("plaincli")["ok"]
    assert server.promote_capability("plaincli", tag="v1")["ok"]
    refused = server.serve_capability("plaincli", action="start")
    assert refused["ok"] is False and "does not serve web" in refused["error"], refused

    made = server.scaffold_capability("webdraft", "Draft web.", kind="web")
    assert made["ok"]
    refused = server.serve_capability("webdraft", action="start")
    assert refused["ok"] is False and "Promote" in refused["error"], refused


def test_boot_probe_blocks_promotion_of_dead_app(env):
    _, server, _, core = env
    made = server.scaffold_capability("deadweb", "Fails at boot.", kind="web")
    assert made["ok"]
    app_py = core.cap_path("deadweb") / "app.py"
    app_py.write_text("import nonexistent_module_xyz\napp = None\n", encoding="utf-8")
    (core.cap_path("deadweb") / "tests" / "test_scaffold.py").unlink()
    tested = server.test_capability("deadweb")
    assert tested["ok"] is False
    assert "boot" in str(tested.get("tests", {}).get("stderr", "")).lower()
    promo = server.promote_capability("deadweb", tag="v1")
    assert promo["ok"] is False


def test_stop_kills_whole_process_group(env):
    root, server, web, core = env
    # The child spawns an extra process inside its own group; stopping the
    # instance must kill both.
    extra = (
        "import subprocess, sys, time\n"
        "_child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
    )
    _make_web_cap(env, "groupkill", extra=extra)
    started = server.serve_capability("groupkill", action="start")
    assert started["status"] == "running"
    pid = web._registry_record("groupkill")["pid"]
    children = _descendants(pid)
    assert children, "expected the web child to have spawned a grandchild"
    stopped = server.serve_capability("groupkill", action="stop")
    assert stopped["status"] == "stopped"
    assert _descendants(pid) == set()
    for child in children:
        assert not _alive(child), f"grandchild {child} survived the stop"


def test_call_leaves_no_daemon_behind(env):
    """Double-forked daemon escape is adopted by the subreaper and swept."""
    root, server, _, core = env
    assert server.scaffold_capability("daemon", "Spawns a daemon.")["ok"]
    main = core.cap_path("daemon") / "main.py"
    main.write_text(
        "import json, os, sys\n"
        "if os.fork() > 0:\n"
        "    sys.exit(0)\n"  # parent exits; the middle process double-forks
        "if os.fork() > 0:\n"
        "    os._exit(0)\n"
        "os.setsid()\n"
        "null = os.open(os.devnull, os.O_RDWR)\n"
        "os.dup2(null, 0); os.dup2(null, 1); os.dup2(null, 2)\n"
        "if null > 2: os.close(null)\n"
        "import time\n"
        "time.sleep(600)\n",
        encoding="utf-8",
    )
    before = set(_direct_children(os.getpid()))
    result = server.run_capability("daemon", {})
    assert result["ok"], result
    # execute() sweeps after the call itself; another sweep must find nothing,
    # and the adopted daemon must be gone.
    assert core.sweep_stray_children() == []
    after = set(_direct_children(os.getpid())) - before
    assert not after, f"stray processes survived: {after}"


def test_owned_web_children_survive_sweeps(env):
    _, server, web, core = env
    _make_web_cap(env, "ownedsvc")
    started = server.serve_capability("ownedsvc", action="start")
    assert started["status"] == "running"
    pid = web._registry_record("ownedsvc")["pid"]
    assert pid in set(_direct_children(os.getpid()))
    for _ in range(3):
        assert core.sweep_stray_children() == [], "the sweep killed an owned instance"
    assert server.serve_capability("ownedsvc", action="status")["status"] == "running"


def test_prune_stops_pinned_instance_without_deadlock(env, monkeypatch):
    _, server, web, core = env
    # keep=1 makes a single new tag push v1 out of the window; _prune never
    # drops the active tag, so v1 is still the victim.
    monkeypatch.setenv("CAPFORGE_KEEP_TAGS", "1")
    _make_web_cap(env, "pruned")
    started = server.serve_capability("pruned", action="start")
    assert started["status"] == "running"
    # The instance stays pinned to v1 because there is no restart, so pruning
    # v1 must stop it. prune runs while holding cap_lock(name); stop_pinned
    # must not reacquire it.
    app_py = core.cap_path("pruned") / "app.py"
    app_py.write_text(
        _web_cap_source(
            "pruned",
            '@app.get("/v2")\ndef v2() -> dict:\n    return {"tag": "v2"}\n',
        ),
        encoding="utf-8",
    )
    assert server.test_capability("pruned")["ok"]
    promo = server.promote_capability("pruned", tag="v2")
    assert promo["ok"] and promo.get("promoted") is not False, promo
    assert promo["pruned"] == ["v1"], promo
    status = server.serve_capability("pruned", action="status")
    assert status["status"] == "stopped", status
    assert web._INSTANCES == {}
    assert web._registry_record("pruned")["desired"] == "stop"


def test_restore_respawns_desired_start(env, monkeypatch):
    _, server, web, _core = env
    _make_web_cap(env, "restore")
    started = server.serve_capability("restore", action="start")
    assert started["status"] == "running"
    web.shutdown()  # simulates a server restart: children die, registry keeps desired=start
    assert web._INSTANCES == {}
    assert web._registry_record("restore")["desired"] == "start"
    restored = web.restore()
    assert restored == 1
    status = server.serve_capability("restore", action="status")
    assert status["status"] == "running"
    server.serve_capability("restore", action="stop")


def test_restore_marks_missing_version_stop(env):
    _, server, web, _core = env
    web._persist_record(
        "ghost", {"name": "ghost", "tag": "v1", "desired": "start", "packages": []}
    )
    assert web.restore() == 0
    assert web._registry_record("ghost")["desired"] == "stop"


def test_console_control_round_trip(env, monkeypatch):
    root, server, web, _core = env
    monkeypatch.setenv("CAPFORGE_WEB_TOKEN", "round-trip-token")
    _make_web_cap(env, "consolecap")
    import anyio
    import httpx

    async def run() -> None:
        app = web.asgi_app()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 41000))
        async with httpx.AsyncClient(transport=transport, base_url="http://x") as client:
            assert (await client.get("/api/caps")).status_code == 401
            login = await client.post("/api/login", json={"token": "round-trip-token"})
            assert login.status_code == 200
            caps = (await client.get("/api/caps")).json()["caps"]
            entry = next(c for c in caps if c["name"] == "consolecap")
            assert entry["kind"] == "web" and entry["served"] is None
            start = await client.post(
                "/api/caps/consolecap/start", headers={"x-csrf": "1"}
            )
            assert start.status_code == 200 and start.json()["status"] == "running", start.text
            caps = (await client.get("/api/caps")).json()["caps"]
            entry = next(c for c in caps if c["name"] == "consolecap")
            assert entry["served"]["status"] == "running"
            assert entry["served"]["endpoints"], "openapi endpoints should be listed"
            stop = await client.post("/api/caps/consolecap/stop", headers={"x-csrf": "1"})
            assert stop.status_code == 200 and stop.json()["status"] == "stopped"
            restart = await client.post("/api/caps/consolecap/restart", headers={"x-csrf": "1"})
            assert restart.status_code == 200 and restart.json()["status"] == "running"
            unknown = await client.post("/api/caps/consolecap/pause", headers={"x-csrf": "1"})
            assert unknown.status_code == 404

    anyio.run(run)
    server.serve_capability("consolecap", action="stop")


def test_console_detail_logs_rollback_and_delete(env, monkeypatch):
    _, server, web, core = env
    monkeypatch.setenv("CAPFORGE_WEB_TOKEN", "ops-token")
    assert server.scaffold_capability("ops", "An operator cap.")["ok"]
    from capforge import versioning

    versioning.promote("ops", tag="v1")
    main = core.cap_path("ops") / "main.py"
    main.write_text(main.read_text(encoding="utf-8") + "\n# v2\n", encoding="utf-8")
    versioning.promote("ops", tag="v2")

    import anyio
    import httpx

    async def run() -> None:
        transport = httpx.ASGITransport(app=web.asgi_app(), client=("127.0.0.1", 41000))
        async with httpx.AsyncClient(transport=transport, base_url="http://x") as client:
            login = await client.post("/api/login", json={"token": "ops-token"})
            assert login.status_code == 200
            headers = {
                "x-csrf": "1",
                "cookie": f"capforge_session={login.cookies['capforge_session']}",
            }
            detail = await client.get("/api/caps/ops", headers=headers)
            assert detail.status_code == 200, detail.text
            body = detail.json()
            assert body["active"] == "v2"
            assert [tag["tag"] for tag in body["tags"]] == ["v1", "v2"]
            assert body["pipeline"]["state"] is None

            logs = await client.get("/api/caps/ops/logs?kind=pipeline", headers=headers)
            assert logs.status_code == 200, logs.text
            assert logs.json()["kind"] == "pipeline"

            bad = await client.post(
                "/api/caps/ops/rollback", headers=headers, json={"tag": "nope"}
            )
            assert bad.status_code == 400
            rollback = await client.post(
                "/api/caps/ops/rollback", headers=headers, json={"tag": "v1"}
            )
            assert rollback.status_code == 200, rollback.text
            assert versioning.read_state("ops")["active"]["tag"] == "v1"

            wrong = await client.post(
                "/api/caps/ops/delete", headers=headers, json={"confirm": "wrong"}
            )
            assert wrong.status_code == 400
            deleted = await client.post(
                "/api/caps/ops/delete", headers=headers, json={"confirm": "ops"}
            )
            assert deleted.status_code == 200, deleted.text
            assert server.get_capability("ops")["ok"] is False

    anyio.run(run)


def test_console_json_index_and_disabled_console(env, monkeypatch):
    _, server, web, _core = env
    _make_web_cap(env, "indexcap")
    server.serve_capability("indexcap", action="start")
    import anyio
    import httpx

    async def run() -> None:
        app = web.asgi_app()  # no token: console disabled, proxy unaffected
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 41000))
        async with httpx.AsyncClient(transport=transport, base_url="http://x") as client:
            index = await client.get("/")
            assert index.status_code == 200
            body = index.json()
            assert body["service"] == "capforge" and body["ui"] is False
            assert body["capabilities"] == [
                {
                    "name": "indexcap",
                    "status": "running",
                    "url": body["capabilities"][0]["url"],
                    "version": "v1",
                }
            ]
            assert (await client.get("/cap/indexcap/health")).status_code == 200
            assert (await client.post("/api/login", json={"token": "x"})).status_code == 403

    anyio.run(run)
    server.serve_capability("indexcap", action="stop")


def test_proxy_passes_through_methods_and_headers(env):
    root, server, web, _core = env
    extra = (
        "from fastapi import Request, Response\n\n\n"
        '@app.post("/echo")\n'
        "async def echo(request: Request) -> dict:\n"
        "    body = await request.json()\n"
        "    return {\n"
        '        "echo": body,\n'
        '        "marker": request.headers.get("x-marker"),\n'
        '        "cookie": request.headers.get("cookie"),\n'
        '        "authorization": request.headers.get("authorization"),\n'
        '        "version": request.headers.get("x-capforge-version"),\n'
        "    }\n\n\n"
        '@app.get("/setcookie")\n'
        "def setcookie() -> Response:\n"
        '    response = Response("ok")\n'
        '    response.set_cookie("evil", "1")\n'
        "    return response\n"
    )
    _make_web_cap(env, "echocap", extra=extra)
    started = server.serve_capability("echocap", action="start")
    assert started["status"] == "running"
    import anyio
    import httpx

    async def run() -> None:
        app = web.asgi_app()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 41000))
        async with httpx.AsyncClient(transport=transport, base_url="http://x") as client:
            big = "x" * (33 * 1024 * 1024)
            too_big = await client.post("/cap/echocap/echo", content=big.encode())
            assert too_big.status_code == 413
            client.cookies.set("capforge_session", "should-not-forward")
            ok = await client.post(
                "/cap/echocap/echo",
                json={"a": 1},
                headers={
                    "x-marker": "yes",
                    "authorization": "Bearer should-not-forward",
                    "x-capforge-version": "spoofed",
                },
            )
            client.cookies.clear()
            assert ok.status_code == 200, ok.text
            assert ok.json() == {
                "echo": {"a": 1},
                "marker": "yes",
                "cookie": None,
                "authorization": None,
                "version": "v1",
            }
            set_cookie = await client.get("/cap/echocap/setcookie")
            assert set_cookie.status_code == 200
            assert "set-cookie" not in {key.lower() for key in set_cookie.headers}
            not_found = await client.get("/cap/echocap/nope")
            assert not_found.status_code == 404
            docs = await client.get("/cap/echocap/docs")
            assert docs.status_code == 200, docs.text
            assert "/cap/echocap/openapi.json" in docs.text

    anyio.run(run)
    server.serve_capability("echocap", action="stop")


def test_proxy_cache_headers(env):
    root, server, web, _core = env
    extra = (
        "from fastapi import Response\n"
        "_HITS = [0]\n\n\n"
        '@app.get("/page")\n'
        "def page() -> Response:\n"
        '    return Response("<html>silent</html>", media_type="text/html")\n\n\n'
        '@app.get("/paged")\n'
        "def paged() -> Response:\n"
        '    response = Response("<html>owned</html>", media_type="text/html")\n'
        '    response.headers["cache-control"] = "max-age=31536000"\n'
        '    response.headers["etag"] = "\\"cap-page-1\\""\n'
        "    return response\n\n\n"
        '@app.get("/style")\n'
        "def style() -> Response:\n"
        "    _HITS[0] += 1\n"
        '    return Response("body{}", media_type="text/css")\n\n\n'
        '@app.post("/style")\n'
        "def style_post() -> Response:\n"
        '    return Response("body{}", media_type="text/css")\n\n\n'
        '@app.get("/data.json")\n'
        "def data() -> Response:\n"
        '    return Response("{}", media_type="application/json")\n\n\n'
        '@app.get("/wstyle")\n'
        "def wstyle() -> Response:\n"
        '    response = Response("body{}", media_type="text/css")\n'
        '    response.headers["etag"] = "\\"abc\\""\n'
        "    return response\n\n\n"
        '@app.get("/ageonly")\n'
        "def ageonly() -> Response:\n"
        '    response = Response("body{}", media_type="text/css")\n'
        '    response.headers["cache-control"] = "public, max-age=300"\n'
        "    return response\n\n\n"
        '@app.get("/hits")\n'
        "def hits() -> dict:\n"
        '    return {"hits": _HITS[0]}\n'
    )
    _make_web_cap(env, "cachecap", extra=extra)
    started = server.serve_capability("cachecap", action="start")
    assert started["status"] == "running"
    import anyio
    import httpx

    async def run() -> None:
        app = web.asgi_app()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 41000))
        async with httpx.AsyncClient(transport=transport, base_url="http://x") as client:
            # Silent HTML: the proxy adds no-cache, and no etag.
            page = await client.get("/cap/cachecap/page")
            assert page.status_code == 200
            assert page.headers["cache-control"] == "no-cache"
            assert "etag" not in page.headers
            assert "last-modified" not in page.headers
            # Cap-owned HTML headers pass through byte-identical (cap authority).
            paged = await client.get("/cap/cachecap/paged")
            assert paged.status_code == 200
            assert paged.headers["cache-control"] == "max-age=31536000"
            assert paged.headers["etag"] == '"cap-page-1"'
            # Silent css: tag-keyed surrogate etag + must-revalidate.
            style = await client.get("/cap/cachecap/style")
            assert style.status_code == 200
            assert style.headers["etag"] == '"cachecap-v1"'
            assert style.headers["cache-control"] == "public, max-age=0, must-revalidate"
            # Revalidation short-circuits without touching the child.
            hits_before = (await client.get("/cap/cachecap/hits")).json()["hits"]
            reval = await client.get(
                "/cap/cachecap/style", headers={"if-none-match": '"cachecap-v1"'}
            )
            assert reval.status_code == 304
            assert reval.text == ""
            assert reval.headers["etag"] == '"cachecap-v1"'
            hits_after = (await client.get("/cap/cachecap/hits")).json()["hits"]
            assert hits_after == hits_before
            # A stale etag is forwarded, not short-circuited.
            stale = await client.get(
                "/cap/cachecap/style", headers={"if-none-match": '"cachecap-v0"'}
            )
            assert stale.status_code == 200
            assert stale.headers["etag"] == '"cachecap-v1"'
            # Silent JSON: behavior unchanged, no cache headers added.
            data = await client.get("/cap/cachecap/data.json")
            assert data.status_code == 200
            assert "cache-control" not in data.headers
            assert "etag" not in data.headers
            # A cap etag passes through; no proxy etag is added alongside.
            wstyle = await client.get("/cap/cachecap/wstyle")
            assert wstyle.status_code == 200
            assert wstyle.headers["etag"] == '"abc"'
            assert "cache-control" not in wstyle.headers
            # A cap cache policy without an etag gets no etag from the proxy.
            ageonly = await client.get("/cap/cachecap/ageonly")
            assert ageonly.status_code == 200
            assert ageonly.headers["cache-control"] == "public, max-age=300"
            assert "etag" not in ageonly.headers
            # POST responses get no surrogate headers (GET/HEAD only).
            posted = await client.post("/cap/cachecap/style")
            assert posted.status_code == 200
            assert "etag" not in posted.headers
            assert "cache-control" not in posted.headers

    anyio.run(run)
    server.serve_capability("cachecap", action="stop")


def test_proxy_cache_invalidates_on_version_change(env):
    root, server, web, _core = env
    extra = (
        "from fastapi import Response\n\n\n"
        '@app.get("/style")\n'
        "def style() -> Response:\n"
        '    return Response("body{}", media_type="text/css")\n'
    )
    _make_web_cap(env, "vercap", extra=extra)
    started = server.serve_capability("vercap", action="start")
    assert started["status"] == "running"
    import anyio
    import httpx

    def http_get(path: str, headers: dict | None = None) -> httpx.Response:
        # A fresh app per loop: asgi_app() owns an httpx.AsyncClient bound to it.
        async def run() -> httpx.Response:
            transport = httpx.ASGITransport(app=web.asgi_app(), client=("127.0.0.1", 41000))
            async with httpx.AsyncClient(transport=transport, base_url="http://x") as client:
                return await client.get(path, headers=headers or {})

        return anyio.run(run)

    first = http_get("/cap/vercap/style")
    assert first.status_code == 200
    assert first.headers["etag"] == '"vercap-v1"'
    reval = http_get("/cap/vercap/style", {"if-none-match": '"vercap-v1"'})
    assert reval.status_code == 304

    # Promote v2 and restart: the running tag changes, so the old etag is stale.
    app_py = _core.cap_path("vercap") / "app.py"
    app_py.write_text(
        _web_cap_source(
            "vercap",
            "from fastapi import Response\n\n\n"
            '@app.get("/style")\n'
            "def style() -> Response:\n"
            '    return Response("body-v2{}", media_type="text/css")\n',
        ),
        encoding="utf-8",
    )
    assert server.test_capability("vercap")["ok"]
    assert server.promote_capability("vercap", tag="v2")["ok"]
    restarted = server.serve_capability("vercap", action="restart")
    assert restarted["ok"] and restarted["version"] == "v2"

    stale = http_get("/cap/vercap/style", {"if-none-match": '"vercap-v1"'})
    assert stale.status_code == 200
    assert stale.headers["etag"] == '"vercap-v2"'
    assert "body-v2" in stale.text

    server.serve_capability("vercap", action="stop")


def test_env_change_restarts_running_web_cap(env, monkeypatch):
    root, server, web, core = env
    made = server.scaffold_capability("envweb", "Reads an operator env value.", kind="web")
    assert made["ok"], made
    cap = root / "caps" / "envweb"
    (cap / "app.py").write_text(
        _web_cap_source(
            "envweb",
            "import os\n\n\n"
            '@app.get("/key")\n'
            "def key() -> dict:\n"
            '    return {"key": os.environ.get("DEMO_KEY")}\n',
        ),
        encoding="utf-8",
    )
    deploy = cap / "deploy.py"
    deploy.write_text(
        deploy.read_text(encoding="utf-8").replace("# API_KEY: str", "DEMO_KEY: str"),
        encoding="utf-8",
    )
    core.set_cap_env("envweb", "DEMO_KEY", "one")

    assert server.test_capability("envweb")["ok"]
    assert server.promote_capability("envweb", tag="v1")["ok"]
    started = server.serve_capability("envweb", action="start")
    assert started["status"] == "running"
    code, body = _asgi_get(web, "/cap/envweb/key")
    assert code == 200 and '"key":"one"' in body.replace(" ", ""), body

    monkeypatch.setenv("CAPFORGE_WEB_TOKEN", "round-trip-token")
    import anyio
    import httpx

    async def run() -> None:
        transport = httpx.ASGITransport(app=web.asgi_app(), client=("127.0.0.1", 41000))
        async with httpx.AsyncClient(transport=transport, base_url="http://x") as client:
            login = await client.post("/api/login", json={"token": "round-trip-token"})
            assert login.status_code == 200
            headers = {"X-CSRF": "1", "cookie": f"capforge_session={login.cookies['capforge_session']}"}
            saved = await client.post(
                "/api/caps/envweb/env",
                headers=headers,
                json={"name": "DEMO_KEY", "value": "two"},
            )
            assert saved.status_code == 200, saved.text
            assert saved.json()["restarted"] is True, saved.text
            assert "two" not in saved.text

    anyio.run(run)
    code, body = _asgi_get(web, "/cap/envweb/key")
    assert code == 200 and '"key":"two"' in body.replace(" ", ""), body
    server.serve_capability("envweb", action="stop")


def test_env_api_validates_declared_types(env, monkeypatch):
    _, server, web, core = env
    made = server.scaffold_capability("typedenv", "Typed env.", kind="web")
    assert made["ok"], made
    deploy = core.cap_path("typedenv") / "deploy.py"
    deploy.write_text(
        deploy.read_text(encoding="utf-8").replace(
            "# API_KEY: str", "TIMEOUT: int = 30\n    DEBUG: bool"
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("CAPFORGE_WEB_TOKEN", "typed-token")
    import anyio
    import httpx

    async def run() -> None:
        transport = httpx.ASGITransport(app=web.asgi_app(), client=("127.0.0.1", 41001))
        async with httpx.AsyncClient(transport=transport, base_url="http://x") as client:
            login = await client.post("/api/login", json={"token": "typed-token"})
            assert login.status_code == 200
            headers = {
                "X-CSRF": "1",
                "cookie": f"capforge_session={login.cookies['capforge_session']}",
            }
            for key, value in (("TIMEOUT", "soon"), ("DEBUG", "maybe")):
                bad = await client.post(
                    "/api/caps/typedenv/env",
                    headers=headers,
                    json={"name": key, "value": value},
                )
                assert bad.status_code == 400, bad.text
            saved = await client.post(
                "/api/caps/typedenv/env",
                headers=headers,
                json={"name": "DEBUG", "value": "yes"},
            )
            assert saved.status_code == 200, saved.text
            items = {item["name"]: item for item in saved.json()["env"]}
            assert items["DEBUG"]["type"] == "bool"
            assert items["DEBUG"]["configured"] is True
            assert items["TIMEOUT"]["type"] == "int"
            assert items["TIMEOUT"]["required"] is False

    anyio.run(run)


def test_served_venv_survives_venv_gc(env):
    _, server, web, core = env
    _make_web_cap(env, "vengc")
    started = server.serve_capability("vengc", action="start")
    assert started["status"] == "running"
    # Change the draft's packages so a promote creates a NEW requirement set,
    # then promote twice to trigger pruning + venv GC of the old set.
    skill = core.cap_path("vengc") / "SKILL.md"
    skill.write_text(
        skill.read_text(encoding="utf-8").replace(
            "packages: [fastapi, uvicorn, httpx]",
            "packages: [fastapi, uvicorn, httpx, six]",
        ),
        encoding="utf-8",
    )
    assert server.test_capability("vengc")["ok"]
    assert server.promote_capability("vengc", tag="v2")["ok"]
    status = server.serve_capability("vengc", action="status")
    assert status["status"] == "running"  # old venv must still exist for the child
    server.serve_capability("vengc", action="stop")


def test_corrupt_registry_is_quarantined_and_serving_survives(env):
    _, server, web, _core = env
    _make_web_cap(env, "corrupt")
    started = server.serve_capability("corrupt", action="start")
    assert started["status"] == "running"
    registry = web._registry_file()
    registry.write_text("{broken", encoding="utf-8")
    assert web.read_registry() == {}
    status = server.serve_capability("corrupt", action="status")
    assert status["status"] == "running"  # in-memory instance unaffected
    server.serve_capability("corrupt", action="stop")


def test_log_rotation(env):
    _, server, web, _core = env
    _make_web_cap(env, "chatty")
    started = server.serve_capability("chatty", action="start")
    assert started["status"] == "running"
    log_file = web._log_path("chatty", "v1")
    log_file.write_bytes(b"x" * (web.MAX_LOG_BYTES + 1))
    web._truncate_log_if_huge(log_file)
    assert log_file.stat().st_size <= web.MAX_LOG_TAIL
    web._rotate_log(log_file)
    assert not log_file.exists() or log_file.stat().st_size <= web.MAX_LOG_TAIL
    server.serve_capability("chatty", action="stop")


# ------------------------------------------------------------------ helpers


def _direct_children(pid: int) -> set[int]:
    out: set[int] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        close = stat.rfind(")")
        fields = stat[close + 2 :].split()
        if len(fields) >= 2 and fields[1] == str(pid):
            out.add(int(entry.name))
    return out


def _descendants(pid: int) -> set[int]:
    seen: set[int] = set()
    frontier = {pid}
    while frontier:
        children = {c for p in frontier for c in _direct_children(p)} - seen
        seen |= children
        frontier = children
    seen.discard(pid)
    return seen


def _alive(pid: int) -> bool:
    """True only for a live (non-zombie) process; kill(0) also matches zombies."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    close = stat.rfind(")")
    if close == -1:
        return False
    fields = stat[close + 2 :].split()
    return bool(fields) and fields[0] != "Z"


def test_share_approval_gates_web_start_and_revoke_restarts(env):
    root, server, web, core = env
    made = server.scaffold_capability("shared_web", "Web service with a share.", kind="web")
    assert made["ok"], made
    cap = core.cap_path("shared_web")
    (cap / "app.py").write_text(
        _web_cap_source(
            "shared_web",
            "import json\n"
            "import os\n"
            "from fastapi import APIRouter\n"
            "router = APIRouter()\n"
            "@router.get('/shares')\n"
            "def shares() -> dict:\n"
            "    return json.loads(os.environ.get('CAPFORGE_SHARES', '{}'))\n"
            "app.include_router(router)\n",
        ),
        encoding="utf-8",
    )
    with (cap / "deploy.py").open("a", encoding="utf-8") as handle:
        handle.write('\nSHARES = {"webdata": "ro"}\n')
    assert server.test_capability("shared_web")["ok"]
    assert server.promote_capability("shared_web", tag="v1")["ok"]

    pending = server.serve_capability("shared_web", action="start")
    assert pending["ok"] is False
    assert "not approved" in pending["error"]

    core.create_share("webdata", "web share")
    core.set_share_grant("shared_web", "webdata", "ro")
    started = server.serve_capability("shared_web", action="start")
    assert started["ok"] and started["status"] == "running", started
    code, body = _asgi_get(web, "/cap/shared_web/shares")
    assert code == 200
    assert '"webdata"' in body
    assert core.share_path("webdata").as_posix() in body
    assert '"access":"ro"' in body.replace(" ", "")

    core.revoke_share_grant("shared_web", "webdata")
    restart = web._restart_after_share("shared_web")
    assert restart["restarted"] is False
    assert "not approved" in restart["restart_error"]
    assert web._status_of("shared_web")["status"] == "stopped"
