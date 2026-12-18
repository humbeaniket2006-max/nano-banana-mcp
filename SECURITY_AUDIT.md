# Security Audit: Nano Banana MCP Server

**Date:** 2026-12-18
**Scope:** `server.py` (stdio and Streamable HTTP modes), `render.yaml`, `.github/workflows/*.yml`, dependencies
**Methods:** threat-model-driven code review, live attack probes against a running server, MCP server checklist, AI system threat model (lethal trifecta), API testing checklist, bandit, pip-audit, and mutation testing of every fix.

## Summary

There were no critical findings, and nothing let an attacker get past the auth token. Four issues were confirmed by live exploitation, plus several hardening gaps. All are fixed and covered by regression tests.

| ID | Severity | Finding | Status |
|---|---|---|---|
| F1 | Medium | SSRF filter bypass through DNS rebinding in `image_urls` | Fixed |
| F2 | Medium | Memory exhaustion: URL downloads fully buffered before the size check | Fixed |
| F3 | Medium | Unconstrained `model` parameter lets a prompt run any Gemini model on your key | Fixed |
| F4 | Medium | No spend or rate limit on image-model calls | Fixed |
| F5 | Low | SSRF filter missed CGNAT range 100.64.0.0/10 | Fixed |
| F6 | Low | Any extensionless file treated as `image/png` (could send `/etc/passwd`, `id_rsa`, `.env` to Gemini) | Fixed |
| F7 | Low | No cap on number of input images or prompt length; not declared in tool schema | Fixed |
| F8 | Low | Auth middleware forwarded non-HTTP (websocket) scopes without auth | Fixed |
| F9 | Low | Path-token comparison not constant-time | Fixed |
| F10 | Low | Unbounded disk use in remote mode | Fixed |
| F11 | Info | Image model's text reply returned to Claude unlabelled | Fixed |
| F12 | Info | uvicorn access log would record the `/mcp/<token>` URL | Fixed (before audit) |

## Findings

**F1. DNS rebinding SSRF (Medium).** `load_image_url` resolved the host to check it was public, then httpx resolved it again to connect. A hostname that returns a public IP on the first lookup and `127.0.0.1` on the second passed the check. *Proof:* the probe server on 127.0.0.1 received `GET /admin`. *Fix:* resolve once, require every address to be public, connect to that pinned IP with the original `Host` header and TLS SNI (certificate still verified against the hostname), `trust_env=False`. *Retest:* the internal server receives zero requests. Test: `test_dns_rebinding_never_reaches_internal_server`.

**F2. Download memory exhaustion (Medium).** The full response was read into memory before the 15 MB check. An 80 MB body peaked at 168 MB, so a few hundred MB would kill Render's 512 MB free instance. *Fix:* reject on `Content-Length`, then stream with a hard cap. *Retest:* peak 17 MB. Test: `test_url_streamed_size_capped_without_memory_blowup`.

**F3. Arbitrary model execution (Medium).** `model` accepted any string and passed it to Gemini, so a prompt injection or token holder could call any model your key can reach. *Fix:* allowlist (flash, pro, the default, plus `NANO_BANANA_ALLOWED_MODELS`). Tests: `test_unlisted_models_refused`.

**F4. No spend limit (Medium).** Anyone with the token, or a looping agent, could run unlimited paid generations. *Fix:* rolling per-hour cap (`NANO_BANANA_MAX_PER_HOUR`, default 60 in remote mode). The cap is global, so header tricks like `X-Forwarded-For` cannot reset it. Test: `test_rate_limit`.

**F5 to F11** are hardening fixes; each has a named test in `tests/`.

## What was tested and held

- **Auth (16 bypass variants):** missing, wrong, truncated or extended tokens, lowercase `bearer`, `Basic`, double space, query-string token, `//mcp`, `/MCP`, `/health/../mcp`. All 401. Unknown paths also return 401, so routes can't be discovered without the token.
- **Path traversal (remote):** `/etc/passwd`, `../../`, `..`, `/proc/self/environ`, `~/.ssh/id_rsa`. All refused; only files in the output folder are readable.
- **SSRF:** `file://`, `ftp://`, `gopher://`, loopback, private, link-local, cloud metadata `169.254.169.254`, IPv6 loopback, IPv4-mapped IPv6, decimal-encoded IP, multicast, redirects (not followed). All refused.
- **HTTP surface:** no CORS headers for foreign origins; PUT/DELETE/PATCH return 405; method override headers ignored; malformed JSON returns a JSON-RPC error with no stack trace; request bodies over 4 MB return 413; upstream errors don't leak the API key.
- **Availability:** `/health` answers in under 1 s while a slow generation runs, so keep-alive pings and Render health checks don't fail during use.
- **Startup guards:** HTTP mode refuses to start with a missing or short token.

## MCP-specific review

| Tool | Authority used | Enforced where | Worst-case invocation | Gate |
|---|---|---|---|---|
| `generate_image` | Your Gemini key | Server: token, model allowlist, prompt length, rate limit | 60 paid generations/hour | Rate limit |
| `edit_image` | Your Gemini key + outbound HTTP | Server: above + path confinement, SSRF guard, size cap, input cap, optional host allowlist | Fetch of an attacker-chosen public URL | Optional `NANO_BANANA_URL_ALLOWLIST` |
| `list_generated_images` | Read output folder | Server | Lists file names this server created | Read-only |

- **Descriptions:** reviewed for model-directed instructions; none found. A test keeps it that way.
- **Schemas:** enums for aspect ratio and resolution; length limits on strings; `maxItems: 14` on image lists; bounded `limit`. Limits are also enforced in code, not only in the schema.
- **No resources or prompts** are exposed, so there is no resource-poisoning surface.
- **No token passthrough:** the client's token is never forwarded anywhere.

## AI threat model (lethal trifecta)

- **Private data:** local mode can read image files on your machine; remote mode only reads its own outputs.
- **Untrusted content:** Claude may be reading web pages or documents when it calls these tools; `image_urls` content and Gemini's text reply are untrusted (the reply is now labelled as such).
- **External communication:** `image_urls` makes an outbound GET to a model-chosen URL. A prompt injection could put data in that URL's query string.

The trifecta can close through `image_urls`, but the added risk is small in practice: Claude usually already has web fetch tools that can do the same thing. To break that leg completely, set `NANO_BANANA_URL_ALLOWLIST` to the image hosts you actually use.

## Remaining risks (accepted or out of scope)

1. **Static bearer token, not OAuth.** Fine for a single-user personal server. The MCP spec's OAuth resource-server model matters once several people use it. You rotate the token by changing `MCP_AUTH_TOKEN` on Render; there is no per-session revocation.
2. **Token in URL** (`/mcp/<token>`) for connectors that can't send headers. URLs end up in browser history and some proxy logs. Prefer the Bearer header where the client supports it.
3. **Local mode trusts the local user**, as stdio servers do: `save_dir` can write image files anywhere you can write, and any image file you can read can be sent to Gemini (and so to Google).
4. **Rate limit is per process and in memory.** It resets when Render restarts the instance.
5. **Supply chain:** dependencies use version ranges, not a lockfile, and GitHub Actions are pinned to tags, not commit SHAs. The weekly pip-audit run catches new CVEs; for stricter control, add a lockfile (`uv lock`) and SHA-pin `actions/checkout` and `actions/setup-python`.
6. **Not tested here:** a live Gemini call, a real Render deploy, and TLS on Render's edge (Render terminates TLS).

## Coverage

| Component | Depth | Notes |
|---|---|---|
| `TokenAuth` middleware | Full trace + live probes | Every branch tested |
| `load_image_url` | Full trace + live exploitation | Rebinding, size, scheme, redirect, IP classes |
| `load_image_part` | Full trace | Remote confinement and local file-type checks |
| `run_model` / tools | Full trace | Gemini mocked; config, thought-part skipping, errors |
| `render.yaml`, workflows | Manual review | Secrets via `sync: false` and repo secrets; `permissions` minimal |
| Dependencies | pip-audit | No known CVEs on 2026-12-18 |

**Verification of the tests themselves:** each fix was reverted one at a time; every reversion made the suite fail. The only check without an automated test is F12 (access log), which needs the real uvicorn entry point.
