"""API tests over real HTTP: auth matrix, health, MCP protocol, tool behaviour."""

import asyncio

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

import server
from conftest import TOKEN

BAD_TOKEN = "x" * len(TOKEN)


def run(coro):
    return asyncio.run(coro)


async def _session_call(base, fn, url_suffix="/mcp", headers=None):
    hc = httpx.AsyncClient(headers=headers or {"Authorization": f"Bearer {TOKEN}"}, timeout=30)
    async with streamable_http_client(base + url_suffix, http_client=hc) as st:
        async with ClientSession(st[0], st[1]) as s:
            await s.initialize()
            return await fn(s)


# ---------- health + auth ----------

def test_health_public(http_server):
    for method in ("GET", "HEAD"):
        r = httpx.request(method, http_server + "/health")
        assert r.status_code == 200
    assert httpx.get(http_server + "/health").json()["status"] == "ok"


@pytest.mark.parametrize("path,headers", [
    ("/mcp", {}),
    ("/mcp", {"Authorization": f"Bearer {BAD_TOKEN}"}),
    ("/mcp", {"Authorization": f"bearer {TOKEN}"}),
    ("/mcp", {"Authorization": f"Basic {TOKEN}"}),
    ("/mcp", {"Authorization": f"Bearer  {TOKEN}"}),
    ("/mcp", {"Authorization": f"Bearer {TOKEN[:-1]}"}),
    ("/mcp", {"X-Token": TOKEN}),
    (f"/mcp?token={TOKEN}", {}),
    (f"/mcp/{BAD_TOKEN}", {}),
    (f"/mcp/{TOKEN}x", {}),
    (f"/mcp/{TOKEN[:-1]}", {}),
    (f"//mcp/{TOKEN}", {}),
    (f"/MCP/{TOKEN}", {}),
    (f"/health/../mcp", {}),
    ("/", {}),
    ("/docs", {}),
])
def test_unauthorized_requests_get_401(http_server, path, headers):
    r = httpx.post(http_server + path, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    assert "tools" not in r.text


def test_middleware_blocks_websocket_scope():
    """Call the auth middleware directly so the result doesn't depend on uvicorn's websocket support."""
    called, sent = [], []

    async def app(scope, receive, send):
        called.append(scope["type"])

    async def send(msg):
        sent.append(msg)

    mw = server.TokenAuth(app, TOKEN)
    run(mw({"type": "websocket", "path": "/mcp", "headers": []}, None, send))
    assert called == [] and sent[0]["type"] == "websocket.close"
    run(mw({"type": "lifespan"}, None, send))
    assert called == ["lifespan"]


def test_bearer_and_path_token_both_work(http_server):
    names = lambda s: s.list_tools()
    for suffix, headers in [("/mcp", None), (f"/mcp/{TOKEN}", {})]:
        tools = run(_session_call(http_server, names, suffix, headers))
        assert {t.name for t in tools.tools} == {"generate_image", "edit_image", "list_generated_images"}


def test_tool_annotations(http_server):
    tools = {t.name: t for t in run(_session_call(http_server, lambda s: s.list_tools())).tools}
    assert tools["list_generated_images"].annotations.read_only_hint is True
    assert tools["generate_image"].annotations.open_world_hint is True


def test_health_responsive_during_slow_generation(http_server, fake_gemini, monkeypatch):
    import time
    orig = fake_gemini.generate_content

    def slow(**kw):
        time.sleep(3)
        return orig(**kw)
    monkeypatch.setattr(fake_gemini, "generate_content", slow)

    async def go():
        task = asyncio.create_task(_session_call(http_server, lambda s: s.call_tool("generate_image", {"prompt": "x"})))
        await asyncio.sleep(1)
        t = time.monotonic()
        async with httpx.AsyncClient() as c:
            r = await c.get(http_server + "/health")
        elapsed = time.monotonic() - t
        await task
        return r.status_code, elapsed
    status, elapsed = run(go())
    assert status == 200 and elapsed < 1


# ---------- tools over MCP ----------

def test_generate_returns_path_and_preview(http_server, fake_gemini):
    res = run(_session_call(http_server, lambda s: s.call_tool(
        "generate_image", {"prompt": "a cat", "aspect_ratio": "16:9", "model": "pro", "resolution": "2K"})))
    assert not res.is_error
    text, image = res.content[0], res.content[1]
    assert "gemini-3-pro-image" in text.text and ".png" in text.text
    assert "/" not in text.text.split("\n")[2].strip(), "remote mode must not leak server paths"
    assert image.type == "image" and image.mime_type == "image/jpeg"
    cfg = fake_gemini.calls[0].config.image_config
    assert cfg.aspect_ratio == "16:9" and cfg.image_size == "2K"
    assert len(res.content) == 2, "thought images must be skipped"


def test_flash_ignores_resolution(http_server, fake_gemini):
    run(_session_call(http_server, lambda s: s.call_tool("generate_image", {"prompt": "x", "resolution": "4K"})))
    cfg = fake_gemini.calls[0].config.image_config
    assert cfg is None or cfg.image_size is None


def test_preview_is_downscaled():
    from PIL import Image
    import io
    out = server.generate_image("big")
    img = Image.open(io.BytesIO(out[1].data))
    assert max(img.size) <= server.PREVIEW_MAX_SIDE


def test_invalid_aspect_ratio_rejected(http_server, fake_gemini):
    res = run(_session_call(http_server, lambda s: s.call_tool("generate_image", {"prompt": "x", "aspect_ratio": "7:3"})))
    assert res.is_error and fake_gemini.calls == []


def test_missing_prompt_rejected(http_server, fake_gemini):
    res = run(_session_call(http_server, lambda s: s.call_tool("generate_image", {})))
    assert res.is_error and fake_gemini.calls == []


def test_blocked_prompt_explained(http_server, fake_gemini):
    fake_gemini.mode = "blocked"
    res = run(_session_call(http_server, lambda s: s.call_tool("generate_image", {"prompt": "x"})))
    assert "No image was returned" in res.content[0].text and "SAFETY" in res.content[0].text


def test_upstream_error_surfaced(http_server, fake_gemini):
    fake_gemini.mode = "raise"
    res = run(_session_call(http_server, lambda s: s.call_tool("generate_image", {"prompt": "x"})))
    assert res.is_error and "upstream 500" in res.content[0].text
    assert "test-key" not in res.content[0].text


def test_edit_roundtrip(http_server, fake_gemini):
    async def flow(s):
        first = await s.call_tool("generate_image", {"prompt": "red square"})
        name = first.content[0].text.split("\n")[2].strip()
        listed = await s.call_tool("list_generated_images", {})
        assert name in listed.content[0].text
        return await s.call_tool("edit_image", {"prompt": "make it blue", "image_paths": [name]})
    res = run(_session_call(http_server, flow))
    assert not res.is_error
    assert fake_gemini.calls[-1].contents[-1] == "make it blue"
    assert fake_gemini.calls[-1].contents[0].inline_data.mime_type == "image/png"


def test_edit_requires_input(http_server):
    res = run(_session_call(http_server, lambda s: s.call_tool("edit_image", {"prompt": "x"})))
    assert res.is_error and "at least one image" in res.content[0].text


def test_edit_private_url_refused_over_mcp(http_server, fake_gemini):
    res = run(_session_call(http_server, lambda s: s.call_tool(
        "edit_image", {"prompt": "x", "image_urls": ["http://169.254.169.254/latest/meta-data/"]})))
    assert res.is_error and "not a public address" in res.content[0].text
    assert fake_gemini.calls == []


def test_oversized_request_body_rejected(http_server):
    r = httpx.post(http_server + "/mcp", headers={"Authorization": f"Bearer {TOKEN}",
                   "content-type": "application/json", "accept": "application/json, text/event-stream"},
                   content=b'{"x":"' + b"a" * (5 * 1024 * 1024) + b'"}')
    assert r.status_code == 413


# ---------- startup guards ----------

def test_http_mode_refuses_weak_token(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "short")
    with pytest.raises(SystemExit):
        server.build_http_app()
    monkeypatch.delenv("MCP_AUTH_TOKEN")
    with pytest.raises(SystemExit):
        server.build_http_app()


def test_local_mode_save_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "REMOTE", False)
    target = tmp_path / "mine"
    out = server.generate_image("cat", save_dir=str(target))
    assert str(target) in out[0] and len(list(target.iterdir())) == 1


# ---------- HTTP surface (API testing checklist) ----------

def test_no_cors_for_foreign_origin(http_server):
    r = httpx.options(http_server + "/mcp", headers={"Origin": "https://evil.example",
                      "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH"])
def test_other_methods_not_allowed(http_server, method):
    r = httpx.request(method, http_server + "/mcp", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 405


def test_unknown_paths_hidden_without_token(http_server):
    for path in ("/admin", "/docs", "/openapi.json", "/.env", "/swagger.json"):
        assert httpx.get(http_server + path).status_code == 401


def test_malformed_json_no_stack_trace(http_server):
    r = httpx.post(http_server + "/mcp", headers={"Authorization": f"Bearer {TOKEN}",
                   "content-type": "application/json", "accept": "application/json, text/event-stream"},
                   content=b"{bad")
    assert "Traceback" not in r.text and 'File "' not in r.text


def test_schema_rejects_oversized_prompt_over_mcp(http_server, fake_gemini):
    res = run(_session_call(http_server, lambda s: s.call_tool("generate_image", {"prompt": "x" * 8001})))
    assert res.is_error and fake_gemini.calls == []
