# Claude-Mem Persistent Memory for Open WebUI

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)

Single-file 1-click Open WebUI **Filter Function** connecting Open WebUI chats to your local [Claude-Mem](https://github.com/thedotmack/claude-mem) worker (`http://127.0.0.1:37777`) for automatic 3-step progressive memory recall in `inlet()` and opt-in turn capture in `outlet()`.

- **Author:** [`ajsai47`](https://github.com/ajsai47)
- **Repository:** `https://github.com/ajsai47/open-webui-claude-mem`
- **Claude-Mem Homepage:** [`https://github.com/thedotmack/claude-mem`](https://github.com/thedotmack/claude-mem)
- **Transport Support:** Local Claude-Mem HTTP worker (`http://127.0.0.1:37777`, shipped with `claude-mem@17.18.1` / `npx -y claude-mem@17.18.1 mcp`). For hosted Streamable-HTTP MCP clients, Claude-Mem also provides `https://cmem.ai/api/mcp` (OAuth 2.1 PKCE + RFC 7591 DCR at `https://cmem.ai/oauth/register`; no static API keys and no browser CORS headers yet — this filter runs server-side in Open WebUI Python against your local worker).

---

## Why Claude-Mem for Open WebUI Users

1. **Adoption proof:** [`https://github.com/thedotmack/claude-mem`](https://github.com/thedotmack/claude-mem) (Apache-2.0, **124k+ GitHub stars**) is the most widely adopted open-source persistent memory layer for AI agents.
2. **Concrete user value:** 3-step progressive disclosure recall (`search` -> `timeline` -> `get_observations`, mapped to `GET /api/search?format=json` -> `GET /api/timeline` -> `POST /api/observations/batch` with `countAccess: false`) avoids context bloat, tracks multi-revision decision updates across sessions, enforces strict per-project isolation, and requires zero API key for local SQLite/FTS5 MCP reads.
3. **Sealed held-out benchmark proof** (`gemini-2.5-flash`, `seed=20261222`, 4 unseen workspaces × 64 notes = 256 notes, 72 unseen questions):
   - **Claude-Mem Hybrid ranked #1 overall at 60/72 (83.3%)** — **87.5% Ret@k**, **12/12 prior-decision recall**, **12/12 workspace isolation**
   - vs. **56/72** Mem0 vector-only proxy
   - vs. **55/72** Cherry Studio memory proxy
   - vs. **45/72** static monorepo markdown file
   - vs. **12/72** 5-turn sliding window
   - *Proxy-baseline caveat: the Mem0 and Cherry Studio baselines in that sealed evaluation are proxy reconstructions evaluated on the identical corpus rather than live external vendor SaaS runs.*

---

## Features

- **1-Click Open WebUI Import:** Zero extra pip dependencies (`httpx` and `pydantic` are already built into Open WebUI).
- **3-Step Progressive Recall (`inlet`):**
  1. **Index discovery:** `GET /api/search?format=json` (with `POST /api/context/semantic` `format="index"` fallback when search yields zero hits and query length `>= 3`).
  2. **Chronological context:** `GET /api/timeline` around the top anchor ID.
  3. **Full observation details:** `POST /api/observations/batch` (`countAccess: false`) bounded by `max_detail_observations` and `max_context_chars`.
- **Opt-In Turn Capture (`outlet`):** Disabled by default (`Valves.enable_save = False`, `UserValves.enable_save = "inherit"`). When enabled, saves turns via `POST /api/memory/save` with deterministic `sourceFingerprint` deduplication and **strips all `<!-- CLAUDE_MEM_CONTEXT_START -->...<!-- CLAUDE_MEM_CONTEXT_END -->` blocks** so recalled context is never recursively re-saved.
- **Strict Per-Project Isolation:** Non-empty `Valves.project` required (defaults to `"open-webui"`). Empty project values fail closed (recall and save skipped). `Valves.allow_user_project_override` defaults to `False` so `UserValves.project` cannot cross project boundaries unless an admin explicitly opts in.
- **Multimodal & Responses-API Safe:** Safely handles `str`, `list` of multimodal content parts (ignoring images/audio without crashing), `None`, and `output` message blocks.
- **Token Auth & Graceful Offline Fallback:** Supports optional `CLAUDE_MEM_LOCAL_API_TOKEN` via `X-Claude-Mem-Token` and `Authorization: Bearer` headers (never sends browser `Origin` headers). Any worker timeout, `401`, `5xx`, or connection error degrades cleanly so chat never breaks.

---

## 1-Click Installation

1. Ensure Claude-Mem (`claude-mem@17.18.1`) is installed and its local worker is listening on `http://127.0.0.1:37777` (Node `^20.19.0 || >=22.12.0` + Bun `>=1.2.16`):
   ```sh
   npx -y claude-mem@17.18.1 mcp
   ```
2. In Open WebUI, open **Admin Panel > Settings > Functions > +** (or click **Get -> Import to Open WebUI** from the Community Hub listing).
3. Paste `claude_mem_filter.py` (or import from URL) and click **Save**.
4. Toggle the function **On**, then open **⋯ > Global** if you want persistent memory active across all models (or attach it to specific models under **Workspace > Models**).
5. Open **Valves** (gear icon) to set `project` (default `"open-webui"`), `worker_url` (`http://127.0.0.1:37777`), optional `local_api_token`, and opt-in `enable_save` if desired.

---

## 30-Second Proof Test

Verify end-to-end recall, per-project isolation, and offline resilience in under 30 seconds against a running local worker (`http://127.0.0.1:37777`):

1. **Check worker health and seed one isolated memory:**
   ```sh
   curl -fsS http://127.0.0.1:37777/api/health
   curl -fsS -X POST http://127.0.0.1:37777/api/memory/save \
     -H 'Content-Type: application/json' \
     -d '{"project":"open-webui","title":"Blue-green rollout rule","text":"Always keep blue-green rollback scripts tested in staging before production cutover."}'
   ```
2. **Ask Open WebUI in a fresh chat:**
   > `"What is our production cutover rule for blue-green rollouts?"`
3. **Observe:**
   - The filter emits `Claude-Mem: recalled 1 observation(s) [open-webui]` and injects the `<!-- CLAUDE_MEM_CONTEXT_START -->` memory block into the system prompt.
   - Changing `Valves.project` to `"other-project"` or `""` immediately isolates / skips the `"open-webui"` memory.
   - Stopping the worker (`Ctrl+C`) leaves chat working normally with zero errors.

---

## Valves Reference

| Valve | Scope | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `enabled` | Admin | `True` | Master switch for the filter |
| `priority` | Admin | `0` | Open WebUI filter execution order |
| `worker_url` | Admin | `http://127.0.0.1:37777` | Local Claude-Mem HTTP worker base URL |
| `local_api_token` | Admin | `""` | Optional `CLAUDE_MEM_LOCAL_API_TOKEN` (`password` input) |
| `project` | Admin | `"open-webui"` | Required project slug; empty string fails closed |
| `allow_user_project_override` | Admin | `False` | Keep `False` to block `UserValves.project` overrides |
| `enable_recall` | Admin | `True` | Automatic 3-step progressive recall in `inlet()` |
| `enable_save` | Admin | `False` | Opt-in turn capture in `outlet()` (off by default) |
| `allow_user_save_override` | Admin | `True` | Allow per-user opt-in/out via `UserValves.enable_save` |
| `skip_background_tasks` | Admin | `True` | Skip Open WebUI title/tag background tasks |
| `use_semantic_fallback` | Admin | `True` | Fallback to `POST /api/context/semantic` (`format=index`) when query >= 3 chars |
| `include_timeline` | Admin | `True` | Fetch `GET /api/timeline` context around top hit |
| `min_query_chars` | Admin | `3` | Minimum query length to trigger recall |
| `max_index_results` | Admin | `8` | Max Step 1 search hits |
| `max_detail_observations` | Admin | `3` | Max Step 3 full observations (`countAccess=false`) |
| `timeline_depth` | Admin | `2` | Timeline `depth_before` and `depth_after` |
| `max_context_chars` | Admin | `4000` | Max characters injected into system prompt |
| `max_save_chars` | Admin | `4000` | Max characters saved per turn in `outlet()` |
| `timeout_seconds` | Admin | `3.0` | HTTP request timeout in seconds |
| `show_status` | Admin | `True` | Emit Open WebUI status indicators |

---

## Development & Tests

```sh
uv venv --clear .venv
uv pip install --python .venv/bin/python pytest ruff httpx pydantic
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/pytest -v
```
