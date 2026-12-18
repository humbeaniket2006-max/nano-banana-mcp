"""Security tests: SSRF, path traversal, input limits, rate limiting."""

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import server


# ---------- SSRF: address filter ----------

@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1",   # loopback + private
    "169.254.169.254",                                      # cloud metadata
    "100.64.0.1",                                           # CGNAT / shared
    "0.0.0.0", "::", "::1", "fe80::1", "fc00::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1",                  # IPv4-mapped IPv6
    "224.0.0.1",                                            # multicast
])
def test_non_public_ips_blocked(ip):
    assert server._ip_allowed(ip) is False


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "2606:4700::1111"])
def test_public_ips_allowed(ip):
    assert server._ip_allowed(ip) is True


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com/a.png", "gopher://x", "javascript:alert(1)",
    "http:///nohost", "http://localhost/a.png", "http://127.0.0.1/a.png",
    "http://169.254.169.254/latest/meta-data/", "http://[::1]/a.png",
    "http://2130706433/a.png",  # 127.0.0.1 as a decimal integer
])
def test_bad_urls_rejected(url):
    with pytest.raises(ValueError):
        server.load_image_url(url)


def test_dns_rebinding_never_reaches_internal_server(monkeypatch, local_http):
    """Resolver says public on the check; if the code resolved again it would hit 127.0.0.1."""
    import socket
    real = socket.getaddrinfo
    calls = {"n": 0}

    def fake(host, *a, **k):
        if host == "rebind.test":
            calls["n"] += 1
            ip = "203.0.113.10" if calls["n"] == 1 else "127.0.0.1"  # TEST-NET-3, then loopback
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]
        return real(host, *a, **k)

    monkeypatch.setattr(server, "_ip_allowed", lambda ip: ip == "203.0.113.10")
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    port = local_http.url.rsplit(":", 1)[1]
    with pytest.raises(Exception):
        server.load_image_url(f"http://rebind.test:{port}/admin")
    assert local_http.hits == [], "internal server must not receive any request"
    assert calls["n"] == 1, "host must be resolved exactly once"


def _pin_to_local(monkeypatch):
    monkeypatch.setattr(server, "_resolve_public_ip", lambda host: "127.0.0.1")


def test_url_download_ok_and_keeps_host_header(monkeypatch, local_http):
    _pin_to_local(monkeypatch)
    port = local_http.url.rsplit(":", 1)[1]
    part = server.load_image_url(f"http://img.test:{port}/a.png")
    assert part.inline_data.mime_type == "image/png"
    assert local_http.hits[0][1] == f"img.test:{port}"


def test_url_non_image_rejected(monkeypatch, local_http):
    _pin_to_local(monkeypatch)
    local_http.ctype = "text/html"
    with pytest.raises(ValueError, match="did not return an image"):
        server.load_image_url(local_http.url + "/x")


def test_url_declared_size_rejected(monkeypatch, local_http):
    _pin_to_local(monkeypatch)
    local_http.length = 100 * 1024 * 1024
    with pytest.raises(ValueError, match="over 15 MB"):
        server.load_image_url(local_http.url + "/x")


def test_url_streamed_size_capped_without_memory_blowup(monkeypatch, local_http):
    import tracemalloc
    _pin_to_local(monkeypatch)
    local_http.chunks = 60  # 60 MB, no content-length
    tracemalloc.start()
    with pytest.raises(ValueError, match="over 15 MB"):
        server.load_image_url(local_http.url + "/x")
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 40 * 1024 * 1024


def test_url_redirects_not_followed(monkeypatch, local_http):
    import httpx
    _pin_to_local(monkeypatch)
    local_http.status = 302
    with pytest.raises(httpx.HTTPStatusError):
        server.load_image_url(local_http.url + "/x")


# ---------- path traversal (remote mode) ----------

@pytest.mark.parametrize("path", [
    "/etc/passwd", "../../etc/passwd", "..", "/proc/self/environ", "~/.ssh/id_rsa",
    "/etc/hostname",
])
def test_remote_reads_only_output_dir(path):
    server.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with pytest.raises((FileNotFoundError, ValueError)):
        server.load_image_part(path)


def test_remote_reads_generated_file_by_name():
    server.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    from conftest import png_bytes
    (server.OUTPUT_DIR / "mine.png").write_bytes(png_bytes())
    assert server.load_image_part("mine.png").inline_data.mime_type == "image/png"
    assert server.load_image_part("/anything/else/mine.png").inline_data.mime_type == "image/png"


def test_remote_ignores_save_dir(tmp_path, fake_gemini):
    evil = tmp_path / "evil"
    server.generate_image("cat", save_dir=str(evil))
    assert not evil.exists()
    assert any(server.OUTPUT_DIR.iterdir())


# ---------- input limits, rate limit, disk ----------

def test_prompt_limits():
    with pytest.raises(ToolError):
        server.generate_image("   ")
    with pytest.raises(ToolError):
        server.generate_image("x" * (server.MAX_PROMPT_CHARS + 1))


def test_too_many_input_images(fake_gemini):
    with pytest.raises(ToolError, match="At most"):
        server.edit_image("x", image_paths=["a.png"] * 15)
    assert fake_gemini.calls == []


def test_rate_limit(monkeypatch, fake_gemini):
    monkeypatch.setattr(server, "MAX_CALLS_PER_HOUR", 2)
    server.generate_image("a")
    server.generate_image("b")
    with pytest.raises(ToolError, match="Rate limit"):
        server.generate_image("c")
    assert len(fake_gemini.calls) == 2


def test_outputs_pruned(monkeypatch):
    monkeypatch.setattr(server, "MAX_KEPT_FILES", 3)
    for i in range(5):
        server.generate_image(f"img {i}")
    assert len(list(server.OUTPUT_DIR.iterdir())) == 3


def test_model_text_marked_untrusted():
    out = server.generate_image("cat")
    assert "(untrusted)" in out[0]


def test_local_mode_rejects_non_image_files(monkeypatch, tmp_path):
    """Even locally, a prompt-injected path to a secret file must not be sent to Gemini."""
    monkeypatch.setattr(server, "REMOTE", False)
    for name in ("id_rsa", ".env", "notes.txt", "secrets.json"):
        f = tmp_path / name
        f.write_text("secret")
        with pytest.raises(ValueError, match="Not a supported image"):
            server.load_image_part(str(f))


# ---------- model allowlist, URL allowlist ----------

@pytest.mark.parametrize("model", ["gemini-2.5-pro", "gemini-3-ultra-expensive", "../x", "FLASHX"])
def test_unlisted_models_refused(model, fake_gemini):
    with pytest.raises(ToolError, match="Model not allowed"):
        server.generate_image("x", model=model)
    assert fake_gemini.calls == []


@pytest.mark.parametrize("alias,expected", [("flash", "gemini-2.5-flash-image"), ("PRO", "gemini-3-pro-image")])
def test_model_aliases(alias, expected):
    assert server.resolve_model(alias) == expected


def test_url_allowlist(monkeypatch, local_http):
    monkeypatch.setattr(server, "URL_ALLOWLIST", {"images.example.com"})
    with pytest.raises(ValueError, match="ALLOWLIST"):
        server.load_image_url("https://evil.example/?d=secret")
    with pytest.raises(ValueError, match="ALLOWLIST"):
        server.load_image_url("https://images.example.com.evil.net/a.png")
    monkeypatch.setattr(server, "_resolve_public_ip", lambda h: "127.0.0.1")
    port = local_http.url.rsplit(":", 1)[1]
    assert server.load_image_url(f"http://cdn.images.example.com:{port}/a.png")


# ---------- tool definitions (MCP description review) ----------

def test_tool_descriptions_have_no_model_directed_instructions():
    import asyncio, re
    risky = re.compile(r"\b(ignore|always call|never call|you must|do not tell|instead of|system prompt)\b", re.I)
    for tool in asyncio.run(server.mcp.list_tools()):
        assert not risky.search(tool.description or ""), tool.name


def test_schemas_are_constrained():
    import asyncio
    tools = {t.name: t.input_schema["properties"] for t in asyncio.run(server.mcp.list_tools())}
    assert tools["generate_image"]["prompt"]["maxLength"] == 8000
    assert tools["edit_image"]["image_urls"]["anyOf"][0]["maxItems"] == 14
    assert tools["list_generated_images"]["limit"]["maximum"] == 200
    assert "enum" in str(tools["generate_image"]["aspect_ratio"])
