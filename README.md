# Nano Banana MCP

An MCP server that lets Claude generate and edit images with Google's Gemini image models (Nano Banana and Nano Banana Pro).

## Tools

| Tool | What it does |
|---|---|
| `generate_image` | Text to image. Options: `aspect_ratio`, `model` (`flash` or `pro`), `resolution` (1K/2K/4K, pro only), `save_dir` |
| `edit_image` | Edit one image or combine several with a text instruction (`image_paths` + `prompt`) |
| `list_generated_images` | Lists recent outputs so Claude can pick one to edit further |

Every result is saved at full resolution to disk. Claude gets the file path plus a 1024px preview so it can see the image in chat.

## Setup

1. Get an API key at https://aistudio.google.com/apikey (image models need billing enabled on the Google project).
2. Install [uv](https://docs.astral.sh/uv/): `curl -LsSf https://astral.sh/uv/install.sh | sh` (Windows: `powershell -c "irm https://astral.sh/uv/install.ps1 | iex"`).
3. Put this folder somewhere permanent, for example `~/mcp/nano-banana-mcp`.
4. Test it: `cd ~/mcp/nano-banana-mcp && GEMINI_API_KEY=your_key uv run mcp dev server.py` opens the MCP Inspector so you can call the tools by hand.

## Connect to Claude Desktop

Open Settings > Developer > Edit Config, and add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "nano-banana": {
      "command": "uv",
      "args": ["--directory", "/ABSOLUTE/PATH/TO/nano-banana-mcp", "run", "server.py"],
      "env": {
        "GEMINI_API_KEY": "your_key_here",
        "NANO_BANANA_OUTPUT_DIR": "/ABSOLUTE/PATH/TO/images"
      }
    }
  }
}
```

Restart Claude Desktop fully. If `uv` is not found, use its full path (`which uv` on macOS/Linux, `where uv` on Windows).

## Connect to Claude Code

```bash
claude mcp add nano-banana \
  -e GEMINI_API_KEY=your_key_here \
  -- uv --directory /ABSOLUTE/PATH/TO/nano-banana-mcp run server.py
```

## Deploy to Render (free tier)

The same `server.py` runs as a remote MCP server over HTTP when `MCP_TRANSPORT=http`.

1. Push this folder to a GitHub repo (private is fine).
2. Make an auth token: `openssl rand -hex 32`. Keep it; this is the password to your server.
3. Render dashboard > **New > Blueprint** > pick the repo > **Apply**. Enter `GEMINI_API_KEY` and `MCP_AUTH_TOKEN` when asked.
4. Check it: `curl https://<your-service>.onrender.com/health` should return `{"status":"ok",...}`.

Endpoints:

| Path | Auth | Use |
|---|---|---|
| `/health` | none | Health checks and keep-alive pings |
| `/mcp` | `Authorization: Bearer <token>` | Clients that can send headers (Claude Code) |
| `/mcp/<token>` | token in URL | Clients that can't (claude.ai / Claude Desktop custom connectors) |

**Claude Code:**

```bash
claude mcp add --transport http nano-banana https://<your-service>.onrender.com/mcp \
  --header "Authorization: Bearer <token>"
```

**claude.ai or Claude Desktop:** Settings > Connectors > Add custom connector, URL `https://<your-service>.onrender.com/mcp/<token>`. Treat that URL like a password.

### Keep it awake

Render's free tier spins a service down after 15 minutes with no traffic, and the next request waits about a minute while it boots. `.github/workflows/keep-alive.yml` pings `/health` every 10 minutes to prevent that.

Setup: repo **Settings > Secrets and variables > Actions > New repository secret**, name `RENDER_HEALTH_URL`, value `https://<your-service>.onrender.com/health`. Run it once by hand from the **Actions** tab to confirm it goes green.

Notes:
- Render gives 750 free instance hours per month per workspace. One always-on service uses about 744, so this is the only free service you can keep awake 24/7.
- GitHub runs scheduled workflows late under load, sometimes by 10+ minutes, so an occasional cold start can still slip through.
- GitHub turns off scheduled workflows in a public repo after 60 days with no commits. Push something, or re-enable it in the Actions tab.

### Remote mode differences

- Disk on Render's free tier is wiped on every restart or spin-down. Claude still gets the preview in chat, but download anything you want to keep.
- `edit_image` reads only files this server generated (by name from `list_generated_images`) plus public `image_urls`. It refuses other server paths and private-network URLs.
- `save_dir` is ignored.

## Example prompts in Claude

- "Generate a 16:9 hero image of a cold brew coffee bottle on a marble counter, morning light, shallow depth of field."
- "Use pro at 2K to make a poster that says INHAUS COLD BREW in bold serif type."
- "Take the last image you made and make the background deep green."
- "Combine /path/logo.png and /path/bottle.jpg: put the logo on the bottle label."

## Config

| Env var | Default | Notes |
|---|---|---|
| `GEMINI_API_KEY` | required | `GOOGLE_API_KEY` also works |
| `NANO_BANANA_MODEL` | `gemini-2.5-flash-image` | Set to `gemini-3-pro-image` to make Pro the default |
| `NANO_BANANA_OUTPUT_DIR` | `~/nano-banana-images` | Where files are saved |
| `MCP_TRANSPORT` | `stdio` | `http` for remote hosting |
| `MCP_AUTH_TOKEN` | none | Required in http mode, 16+ chars |
| `PORT` | `8000` | Render sets this |
| `NANO_BANANA_ALLOWED_MODELS` | none | Extra model IDs to allow, comma-separated. Only flash, pro and the default model are allowed otherwise |
| `NANO_BANANA_MAX_PER_HOUR` | `60` remote, off local | Max image-model calls per rolling hour |
| `NANO_BANANA_URL_ALLOWLIST` | none (any public host) | Only fetch `image_urls` from these domains, comma-separated |

Model IDs change. If Google ships a new image model, pass its full ID as `model` or set `NANO_BANANA_MODEL`. No code change needed.

## Troubleshooting

- **"No image was returned"**: the prompt was likely blocked by safety filters, or the model answered with text only. The tool returns the reason and any text from the model.
- **Tools don't show up**: check the Desktop logs (`~/Library/Logs/Claude/mcp*.log` on macOS, `%APPDATA%\Claude\logs` on Windows). The usual cause is a relative path or `uv` not on PATH.
- **429 / quota errors**: image models have no free tier on most accounts. Enable billing on the Google project.

## Tests and security

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest                      # 97 tests; Gemini is mocked, no API key or credits used
bandit -q -r server.py --skip B104    # static scan
pip-audit -r requirements.txt         # known CVEs in dependencies
```

`.github/workflows/tests.yml` runs all three on every push and weekly. See `SECURITY_AUDIT.md` for the audit, findings and remaining risks.
