"""Shared fixtures. Gemini is always mocked: tests never call Google or spend credits."""

import io
import os
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

TOKEN = "t0k3n-" + "a" * 32
OUT_DIR = Path(os.environ.get("TMPDIR", "/tmp")) / f"nb-test-{os.getpid()}"

# Server reads these at import time, so set them before importing it.
os.environ.update(
    MCP_TRANSPORT="http",
    MCP_AUTH_TOKEN=TOKEN,
    GEMINI_API_KEY="test-key",
    NANO_BANANA_OUTPUT_DIR=str(OUT_DIR),
    NANO_BANANA_MAX_PER_HOUR="1000",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


def png_bytes(w=64, h=64, color=(200, 100, 50)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


class FakeModels:
    """Stands in for client.models. Set .mode to control what comes back."""

    def __init__(self):
        self.mode = "image"
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append(NS(model=model, contents=contents, config=config))
        if self.mode == "raise":
            raise RuntimeError("upstream 500")
        if self.mode == "blocked":
            return NS(candidates=[], prompt_feedback=NS(block_reason="SAFETY"))
        parts = [NS(thought=False, inline_data=None, text="Here you go")]
        if self.mode == "image":
            parts.insert(0, NS(thought=True, inline_data=NS(data=b"thinking", mime_type="image/png"), text=None))
            parts.append(NS(thought=False, inline_data=NS(data=png_bytes(2048, 1152), mime_type="image/png"), text=None))
        return NS(candidates=[NS(content=NS(parts=parts), finish_reason="STOP")], prompt_feedback=None)


@pytest.fixture(autouse=True)
def fake_gemini(monkeypatch, tmp_path):
    models = FakeModels()
    monkeypatch.setattr(server, "_client", NS(models=models))
    monkeypatch.setattr(server, "OUTPUT_DIR", tmp_path / "out")
    server._call_times.clear()
    return models


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def http_server():
    """The real HTTP app (auth middleware + MCP) on a random local port."""
    import uvicorn
    port = free_port()
    config = uvicorn.Config(server.build_http_app(), host="127.0.0.1", port=port, log_level="error")
    srv = uvicorn.Server(config)
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    t.join(timeout=5)


@pytest.fixture
def local_http():
    """Tiny local HTTP server whose responses a test can script."""
    import http.server

    state = NS(status=200, ctype="image/png", body=png_bytes(), hits=[], chunks=None, length=None)

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            state.hits.append((self.path, self.headers.get("Host")))
            self.send_response(state.status)
            self.send_header("content-type", state.ctype)
            if state.length is not None:
                self.send_header("content-length", str(state.length))
            self.end_headers()
            try:
                if state.chunks:
                    for _ in range(state.chunks):
                        self.wfile.write(b"0" * 1024 * 1024)
                else:
                    self.wfile.write(state.body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield state
    srv.shutdown()
