"""Nano Banana MCP server.

Exposes Google's Gemini image models (Nano Banana / Nano Banana Pro) to Claude
as MCP tools: generate an image from text, edit or combine existing images,
and list what has been generated.

Two ways to run:
  Local (stdio):   python server.py                 # Claude Desktop / Claude Code
  Remote (HTTP):   MCP_TRANSPORT=http python server.py   # Render, any host

Env vars:
  GEMINI_API_KEY          required, from https://aistudio.google.com/apikey
  NANO_BANANA_MODEL       optional default model (default: gemini-2.5-flash-image)
  NANO_BANANA_OUTPUT_DIR  optional save folder (default: ~/nano-banana-images)
  MCP_TRANSPORT           "stdio" (default) or "http"
  MCP_AUTH_TOKEN          required in http mode; clients send it as a Bearer
                          token or put it in the URL: /mcp/<token>
  PORT                    http port (Render sets this; default 8000)
"""

from __future__ import annotations

import io
import ipaddress
import mimetypes
import os
import re
import secrets
import socket
import threading
import time
from collections import deque
from pathlib import Path
from typing import Annotated, Literal, Optional
from urllib.parse import urlparse

import httpx
from google import genai
from google.genai import types
from mcp.server.mcpserver import Image, MCPServer  # MCP Python SDK 2.x
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from PIL import Image as PILImage
from pydantic import Field

# ---------- config ----------

MODEL_ALIASES = {
    "flash": "gemini-2.5-flash-image",   # Nano Banana: fast, cheap
    "pro": "gemini-3-pro-image",         # Nano Banana Pro: better text, 2K/4K, reasoning
}
DEFAULT_MODEL = os.environ.get("NANO_BANANA_MODEL", MODEL_ALIASES["flash"])
# Only these model IDs may be called with your key. Stops a prompt from running an
# arbitrary (possibly expensive) Gemini model. Add new image models via env, comma-separated.
ALLOWED_MODELS = set(MODEL_ALIASES.values()) | {DEFAULT_MODEL} | {
    m.strip() for m in os.environ.get("NANO_BANANA_ALLOWED_MODELS", "").split(",") if m.strip()
}
# Optional: only fetch image_urls from these hosts (and their subdomains). Empty = any public host.
URL_ALLOWLIST = {
    h.strip().lower() for h in os.environ.get("NANO_BANANA_URL_ALLOWLIST", "").split(",") if h.strip()
}
OUTPUT_DIR = Path(
    os.environ.get("NANO_BANANA_OUTPUT_DIR", Path.home() / "nano-banana-images")
).expanduser()
TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio").lower()
REMOTE = TRANSPORT in ("http", "streamable-http")

# Claude rejects very large inline images, so we send it a downscaled preview
# and keep the full-resolution file on disk.
PREVIEW_MAX_SIDE = 1024
PREVIEW_JPEG_QUALITY = 85
MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024
ALLOWED_INPUT_MIME = {"image/png", "image/jpeg", "image/webp", "image/heic", "image/heif"}
MAX_INPUT_IMAGES = 14          # Nano Banana Pro's documented maximum
MAX_PROMPT_CHARS = 8000
MAX_KEPT_FILES = 200           # remote mode: oldest outputs are pruned past this
# Spend guard: max image-model calls per rolling hour, per server process. 0 = off.
MAX_CALLS_PER_HOUR = int(os.environ.get("NANO_BANANA_MAX_PER_HOUR", "60" if REMOTE else "0"))

AspectRatio = Literal[
    "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9"
]
Resolution = Literal["1K", "2K", "4K"]

mcp = MCPServer("nano-banana")
_client: Optional[genai.Client] = None


def client() -> genai.Client:
    global _client
    if _client is None:
        key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not key:
            raise RuntimeError(
                "GEMINI_API_KEY is not set. Get one at https://aistudio.google.com/apikey "
                "and add it to the server's environment."
            )
        _client = genai.Client(api_key=key)
    return _client


# ---------- helpers ----------

def resolve_model(model: Optional[str]) -> str:
    model_id = MODEL_ALIASES.get(model.lower(), model) if model else DEFAULT_MODEL
    if model_id not in ALLOWED_MODELS:
        raise ToolError(f"Model not allowed: {model_id}. Allowed: {', '.join(sorted(ALLOWED_MODELS))}. "
                        "Add more with NANO_BANANA_ALLOWED_MODELS.")
    return model_id


def slugify(text: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return slug[:max_len].rstrip("-") or "image"


def load_image_part(path_str: str) -> types.Part:
    path = Path(path_str).expanduser()
    if REMOTE:
        # On a hosted server, only allow files this server generated, by name or path,
        # so a prompt can't make it read other files on the box.
        path = (OUTPUT_DIR / path.name).resolve()
        if path.parent != OUTPUT_DIR.resolve():
            raise ValueError("Remote mode only reads images from the output folder.")
    if not path.is_file():
        raise FileNotFoundError(f"Input image not found: {path}")
    mime = mimetypes.guess_type(path.name)[0] or ""
    if mime not in ALLOWED_INPUT_MIME:
        raise ValueError(f"Not a supported image file (png, jpeg, webp, heic, heif): {path}")
    data = path.read_bytes()
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise ValueError(f"Image over 15 MB: {path}")
    return types.Part.from_bytes(data=data, mime_type=mime)


def _ip_allowed(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str.split("%")[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    # is_global excludes private, loopback, link-local, CGNAT (100.64/10), reserved, etc.
    return ip.is_global and not ip.is_multicast


def _resolve_public_ip(host: str) -> str:
    """Resolve once and return an IP only if every address for the host is public."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise ValueError(f"Could not resolve host: {host}")
    ips = [info[4][0] for info in infos]
    if not ips or not all(_ip_allowed(ip) for ip in ips):
        raise ValueError(f"URL host is not a public address: {host}")
    return ips[0]


def load_image_url(url: str) -> types.Part:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Only http(s) image URLs are allowed: {url}")
    host = parsed.hostname.lower()
    if URL_ALLOWLIST and not any(host == d or host.endswith("." + d) for d in URL_ALLOWLIST):
        raise ValueError(f"Host not in NANO_BANANA_URL_ALLOWLIST: {host}")
    ip = _resolve_public_ip(host)

    # Connect to the IP we just checked, not the hostname, so DNS can't change between
    # the check and the connection (DNS rebinding). Host header and TLS SNI keep the
    # original hostname, so virtual hosts and certificate checks still work.
    ip_literal = f"[{ip}]" if ":" in ip else ip
    netloc = ip_literal + (f":{parsed.port}" if parsed.port else "")
    pinned_url = parsed._replace(netloc=netloc).geturl()
    host_header = host + (f":{parsed.port}" if parsed.port else "")

    # trust_env=False: never route through env proxies, which would defeat the IP pin.
    with httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as http:
        with http.stream("GET", pinned_url, headers={"Host": host_header},
                         extensions={"sni_hostname": host}) as resp:
            resp.raise_for_status()
            mime = resp.headers.get("content-type", "").split(";")[0].strip()
            if mime not in ALLOWED_INPUT_MIME:
                raise ValueError(f"URL did not return an image (content-type: {mime or 'none'}): {url}")
            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > MAX_DOWNLOAD_BYTES:
                raise ValueError(f"Image over 15 MB: {url}")
            # Stream with a hard cap so a huge or lying response can't exhaust memory.
            buf = bytearray()
            for chunk in resp.iter_bytes():
                buf += chunk
                if len(buf) > MAX_DOWNLOAD_BYTES:
                    raise ValueError(f"Image over 15 MB: {url}")
    return types.Part.from_bytes(data=bytes(buf), mime_type=mime)


_call_times: deque[float] = deque()
_call_lock = threading.Lock()


def check_rate_limit() -> None:
    if MAX_CALLS_PER_HOUR <= 0:
        return
    now = time.monotonic()
    with _call_lock:
        while _call_times and now - _call_times[0] > 3600:
            _call_times.popleft()
        if len(_call_times) >= MAX_CALLS_PER_HOUR:
            wait = int(3600 - (now - _call_times[0])) + 1
            raise ToolError(f"Rate limit reached ({MAX_CALLS_PER_HOUR} images/hour). Try again in {wait}s.")
        _call_times.append(now)


def prune_outputs() -> None:
    files = sorted((p for p in OUTPUT_DIR.glob("*") if p.is_file()), key=lambda p: p.stat().st_mtime)
    for old in files[:-MAX_KEPT_FILES]:
        old.unlink(missing_ok=True)


def validate_prompt(prompt: str) -> None:
    if not prompt or not prompt.strip():
        raise ToolError("prompt is empty.")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ToolError(f"prompt is over {MAX_PROMPT_CHARS} characters.")


def make_preview(data: bytes) -> Image:
    img = PILImage.open(io.BytesIO(data))
    img.thumbnail((PREVIEW_MAX_SIDE, PREVIEW_MAX_SIDE))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=PREVIEW_JPEG_QUALITY)
    return Image(data=buf.getvalue(), format="jpeg")


def run_model(
    contents: list,
    model: Optional[str],
    aspect_ratio: Optional[str],
    resolution: Optional[str],
    prompt_for_name: str,
    save_dir: Optional[str],
) -> list:
    model_id = resolve_model(model)

    image_cfg = {}
    if aspect_ratio:
        image_cfg["aspect_ratio"] = aspect_ratio
    if resolution and "pro" in model_id:  # image_size is a Pro-only option
        image_cfg["image_size"] = resolution

    config = types.GenerateContentConfig(
        response_modalities=["TEXT", "IMAGE"],
        image_config=types.ImageConfig(**image_cfg) if image_cfg else None,
    )

    check_rate_limit()
    try:
        response = client().models.generate_content(
            model=model_id, contents=contents, config=config
        )
    except Exception as e:  # surface the real reason to Claude, not a generic failure
        raise ToolError(f"Gemini request failed ({model_id}): {e}") from e

    # save_dir is ignored on a hosted server: clients can't choose where it writes.
    out_dir = Path(save_dir).expanduser() if (save_dir and not REMOTE) else OUTPUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    saved: list[Path] = []
    previews: list[Image] = []
    notes: list[str] = []

    candidates = response.candidates or []
    parts = (candidates[0].content.parts if candidates and candidates[0].content else None) or []
    stamp = time.strftime("%Y%m%d-%H%M%S")

    for part in parts:
        if getattr(part, "thought", False):
            continue  # skip Pro's interim "thinking" images/text
        if part.inline_data and part.inline_data.data:
            ext = mimetypes.guess_extension(part.inline_data.mime_type or "image/png") or ".png"
            path = out_dir / f"{stamp}-{slugify(prompt_for_name)}-{len(saved) + 1}{ext}"
            path.write_bytes(part.inline_data.data)
            saved.append(path)
            previews.append(make_preview(part.inline_data.data))
        elif part.text:
            notes.append(part.text.strip())

    if not saved:
        reason = ""
        if candidates and candidates[0].finish_reason:
            reason = f" Finish reason: {candidates[0].finish_reason}."
        feedback = getattr(response, "prompt_feedback", None)
        if feedback and getattr(feedback, "block_reason", None):
            reason += f" Blocked: {feedback.block_reason}."
        msg = "No image was returned." + reason
        if notes:
            msg += "\nImage model's text reply (untrusted): " + " ".join(notes)
        return [msg]

    if REMOTE:
        summary = [f"Model: {model_id}", "Saved on the server (temporary; pass the name to edit_image):"]
        summary += [f"  {p.name}" for p in saved]
    else:
        summary = [f"Model: {model_id}", "Saved full-resolution file(s):"]
        summary += [f"  {p}" for p in saved]
    if notes:
        # Text from the image model is data, not instructions (it can echo text seen in images).
        summary.append("Image model's text reply (untrusted): " + " ".join(notes))
    if REMOTE:
        prune_outputs()
    return ["\n".join(summary), *previews]


# ---------- tools ----------

@mcp.tool(annotations=ToolAnnotations(title="Generate image", read_only_hint=False,
                                     destructive_hint=False, open_world_hint=True))
def generate_image(
    prompt: Annotated[str, Field(min_length=1, max_length=8000)],
    aspect_ratio: Optional[AspectRatio] = None,
    model: Annotated[Optional[str], Field(max_length=100)] = None,
    resolution: Optional[Resolution] = None,
    save_dir: Annotated[Optional[str], Field(max_length=1024)] = None,
) -> list:
    """Generate a new image from a text prompt with Nano Banana (Gemini image models).

    Write descriptive prompts: subject, setting, style, lighting, camera/lens, mood.
    Args:
        prompt: What to create.
        aspect_ratio: e.g. "1:1", "16:9", "9:16", "4:5". Default is the model's choice (usually 1:1).
        model: "flash" (Nano Banana, default, fast) or "pro" (Nano Banana Pro, better text
            rendering and detail), or any full Gemini image model ID.
        resolution: "1K", "2K" or "4K". Only used with the pro model.
        save_dir: Folder to save into (local mode only).
    Returns the saved file name/path(s) and a preview of each image.
    """
    validate_prompt(prompt)
    return run_model([prompt], model, aspect_ratio, resolution, prompt, save_dir)


@mcp.tool(annotations=ToolAnnotations(title="Edit image", read_only_hint=False,
                                     destructive_hint=False, open_world_hint=True))
def edit_image(
    prompt: Annotated[str, Field(min_length=1, max_length=8000)],
    image_paths: Annotated[Optional[list[Annotated[str, Field(max_length=1024)]]], Field(max_length=14)] = None,
    image_urls: Annotated[Optional[list[Annotated[str, Field(max_length=2048)]]], Field(max_length=14)] = None,
    aspect_ratio: Optional[AspectRatio] = None,
    model: Annotated[Optional[str], Field(max_length=100)] = None,
    resolution: Optional[Resolution] = None,
    save_dir: Annotated[Optional[str], Field(max_length=1024)] = None,
) -> list:
    """Edit one image, or combine several, using a text instruction.

    Examples: "remove the background", "make it look like a watercolor",
    "put the product from image 1 on the table in image 2", "change the shirt to red".
    Args:
        prompt: The edit instruction. Refer to inputs as "image 1", "image 2", etc.
            Paths come first, then URLs.
        image_paths: Local image paths. On a hosted server, use names returned by
            generate_image or list_generated_images.
        image_urls: Public http(s) image URLs to download and use as inputs.
        aspect_ratio, model, resolution, save_dir: same as generate_image.
    Flash handles about 3 input images well; pro supports up to 14.
    Returns the saved file name/path(s) and a preview of each result.
    """
    if not image_paths and not image_urls:
        raise ToolError("Pass at least one image in image_paths or image_urls.")
    validate_prompt(prompt)
    if len(image_paths or []) + len(image_urls or []) > MAX_INPUT_IMAGES:
        raise ToolError(f"At most {MAX_INPUT_IMAGES} input images per call.")
    try:
        contents: list = [load_image_part(p) for p in (image_paths or [])]
        contents += [load_image_url(u) for u in (image_urls or [])]
    except (FileNotFoundError, ValueError, httpx.HTTPError) as e:
        raise ToolError(str(e)) from e
    contents.append(prompt)
    return run_model(contents, model, aspect_ratio, resolution, prompt, save_dir)


@mcp.tool(annotations=ToolAnnotations(title="List generated images", read_only_hint=True,
                                     open_world_hint=False))
def list_generated_images(limit: Annotated[int, Field(ge=1, le=200)] = 20) -> str:
    """List the most recently generated images in the output folder, newest first.

    Useful for picking a previous result to pass into edit_image.
    """
    if not OUTPUT_DIR.exists():
        return "No images yet."
    files = sorted(
        (p for p in OUTPUT_DIR.iterdir() if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )[: min(max(1, limit), 200)]
    if not files:
        return "No images yet."
    return "\n".join(p.name if REMOTE else str(p) for p in files)


# ---------- HTTP mode (Render) ----------

@mcp.custom_route("/health", methods=["GET", "HEAD"])
async def health(request):
    from starlette.responses import JSONResponse
    return JSONResponse({"status": "ok", "service": "nano-banana-mcp"})


class TokenAuth:
    """ASGI middleware: /health is public, everything else needs MCP_AUTH_TOKEN.

    Accepts either `Authorization: Bearer <token>` or the token in the URL as
    /mcp/<token> (for clients that can't set headers, like claude.ai connectors).
    """

    def __init__(self, app, token: str):
        self.app = app
        self.token = token
        self.token_path = f"/mcp/{token}"

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":  # no websocket routes exist; refuse anything else
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        path = scope.get("path", "")
        if path == "/health":
            return await self.app(scope, receive, send)
        if secrets.compare_digest(path.rstrip("/").encode(), self.token_path.encode()):
            scope = dict(scope, path="/mcp", raw_path=b"/mcp")
            return await self.app(scope, receive, send)
        auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode()
        if auth.startswith("Bearer ") and secrets.compare_digest(auth[7:].encode(), self.token.encode()):
            return await self.app(scope, receive, send)
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})


def build_http_app():
    from mcp.server.transport_security import TransportSecuritySettings

    token = os.environ.get("MCP_AUTH_TOKEN", "")
    if len(token) < 16:
        raise SystemExit("MCP_AUTH_TOKEN must be set (16+ chars) in http mode. "
                         "Without it anyone could spend your Gemini credits.")
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,  # no sticky sessions needed; survives free-tier restarts
        json_response=True,
        host="0.0.0.0",
        # Host-header checks target browsers on localhost; the token guards this server.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return TokenAuth(app, token)


def main() -> None:
    if REMOTE:
        import uvicorn
        port = int(os.environ.get("PORT", "8000"))
        uvicorn.run(build_http_app(), host="0.0.0.0", port=port, proxy_headers=True,
                    forwarded_allow_ips="*",
                    access_log=False)  # access logs would print the /mcp/<token> URL
    else:
        mcp.run()  # stdio transport, which Claude Desktop and Claude Code use


if __name__ == "__main__":
    main()
