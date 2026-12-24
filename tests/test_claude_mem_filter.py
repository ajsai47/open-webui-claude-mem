from __future__ import annotations

import asyncio
import inspect
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import claude_mem_filter  # noqa: E402
from claude_mem_filter import (  # noqa: E402
    MEMORY_BLOCK_END,
    MEMORY_BLOCK_START,
    Filter,
)


def _extract_frontmatter(source_text: str) -> dict[str, str]:
    lines = source_text.splitlines()
    assert lines[0].strip() == '"""'
    pattern = re.compile(r"^\s*([a-z_]+):\s*(.*)\s*$", re.IGNORECASE)
    meta: dict[str, str] = {}
    for line in lines[1:]:
        if '"""' in line:
            break
        match = pattern.match(line)
        if match:
            meta[match.group(1).strip()] = match.group(2).strip()
    return meta


def test_frontmatter_and_open_webui_contract() -> None:
    src = (REPO_ROOT / "claude_mem_filter.py").read_text(encoding="utf-8")
    meta = _extract_frontmatter(src)
    for key in (
        "title",
        "author",
        "author_url",
        "funding_url",
        "version",
        "license",
        "description",
        "requirements",
    ):
        assert key in meta, f"missing frontmatter key: {key}"

    assert meta["author"] == "ajsai47"
    assert meta["funding_url"] == "https://github.com/thedotmack/claude-mem"
    assert meta["license"] == "Apache-2.0"
    assert meta["requirements"] == ""

    flt = Filter()
    assert isinstance(flt.valves, Filter.Valves)
    assert flt.valves.worker_url == "http://127.0.0.1:37777"
    assert flt.valves.project == "open-webui"
    assert flt.valves.allow_user_project_override is False
    assert flt.valves.enable_save is False

    assert inspect.iscoroutinefunction(flt.inlet)
    assert inspect.iscoroutinefunction(flt.outlet)
    inlet_params = inspect.signature(flt.inlet).parameters
    outlet_params = inspect.signature(flt.outlet).parameters
    for p in ("body", "__user__", "__event_emitter__", "__metadata__"):
        assert p in inlet_params
        assert p in outlet_params


def test_inlet_progressive_recall_3_step_and_headers() -> None:
    calls: list[tuple[str, str, dict[str, str], Any]] = []
    emitted: list[dict[str, Any]] = []

    async def emitter(event: dict[str, Any]) -> None:
        emitted.append(event)

    def handler(request: httpx.Request) -> httpx.Response:
        headers = {k.lower(): v for k, v in request.headers.items()}
        body_data = (
            json.loads(request.content.decode("utf-8")) if request.content else None
        )
        calls.append((request.method, request.url.path, headers, body_data))

        if request.url.path == "/api/search":
            assert request.url.params["format"] == "json"
            assert request.url.params["project"] == "alpha-proj"
            assert request.url.params["query"] == "database migration rollback"
            return httpx.Response(
                200,
                json={
                    "observations": [
                        {
                            "id": 42,
                            "title": "Migration rollback strategy",
                            "subtitle": "Use explicit down scripts",
                            "project": "alpha-proj",
                            "created_at": "2026-12-20T10:00:00Z",
                        },
                        {
                            "id": 99,
                            "title": "Leak from another project",
                            "project": "other-proj",
                        },
                    ],
                    "totalResults": 2,
                },
            )
        if request.url.path == "/api/timeline":
            assert request.url.params["anchor"] == "42"
            assert "query" not in request.url.params
            assert request.url.params["project"] == "alpha-proj"
            return httpx.Response(
                200,
                json={
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "#41 Prep schema -> #42 Rollback rule -> #43 Verified"
                            ),
                        }
                    ]
                },
            )
        if request.url.path == "/api/observations/batch":
            assert body_data["ids"] == [42]
            assert body_data["project"] == "alpha-proj"
            assert body_data["countAccess"] is False
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 42,
                        "title": "Migration rollback strategy",
                        "subtitle": "Use explicit down scripts",
                        "facts": ["Always pair up/down SQL scripts"],
                        "narrative": (
                            "Decided to require explicit down migrations in CI."
                        ),
                        "files_modified": ["migrations/0171_down.sql"],
                        "project": "alpha-proj",
                        "created_at": "2026-12-20T10:00:00Z",
                    }
                ],
            )
        return httpx.Response(404)

    flt = Filter()
    flt.valves.project = "alpha-proj"
    flt.valves.local_api_token = "secret-tok-123"
    flt._http_transport = httpx.MockTransport(handler)

    body = {"messages": [{"role": "user", "content": "database migration rollback"}]}
    result = asyncio.run(
        flt.inlet(body, __user__={"id": "u1"}, __event_emitter__=emitter)
    )

    assert [c[1] for c in calls] == [
        "/api/search",
        "/api/timeline",
        "/api/observations/batch",
    ]
    for _, _, hdrs, _ in calls:
        assert hdrs["x-claude-mem-token"] == "secret-tok-123"
        assert hdrs["authorization"] == "Bearer secret-tok-123"
        assert "origin" not in hdrs
        assert "referer" not in hdrs

    sys_msg = result["messages"][0]
    assert sys_msg["role"] == "system"
    assert MEMORY_BLOCK_START in sys_msg["content"]
    assert MEMORY_BLOCK_END in sys_msg["content"]
    assert "Migration rollback strategy" in sys_msg["content"]
    assert "Timeline context:" in sys_msg["content"]
    assert "Leak from another project" not in sys_msg["content"]
    assert emitted and emitted[-1]["data"]["done"] is True


def test_inlet_replaces_stale_block_in_existing_system_message() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/search":
            return httpx.Response(
                200,
                json={
                    "observations": [
                        {"id": 7, "title": "Fresh memory", "project": "open-webui"}
                    ]
                },
            )
        if request.url.path == "/api/timeline":
            return httpx.Response(200, json={"content": []})
        if request.url.path == "/api/observations/batch":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 7,
                        "title": "Fresh memory",
                        "narrative": "Updated fact",
                        "project": "open-webui",
                    }
                ],
            )
        return httpx.Response(404)

    flt = Filter()
    flt._http_transport = httpx.MockTransport(handler)

    stale = (
        f"Base system prompt.\n\n{MEMORY_BLOCK_START}\nStale memory\n{MEMORY_BLOCK_END}"
    )
    body = {
        "messages": [
            {"role": "system", "content": stale},
            {"role": "user", "content": "What changed recently?"},
        ]
    }
    res = asyncio.run(flt.inlet(body))
    sys_content = res["messages"][0]["content"]
    assert sys_content.startswith("Base system prompt.")
    assert "Stale memory" not in sys_content
    assert sys_content.count(MEMORY_BLOCK_START) == 1
    assert "Fresh memory" in sys_content


def test_inlet_semantic_fallback_and_short_query_handling() -> None:
    called_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called_paths.append(request.url.path)
        if request.url.path == "/api/search":
            return httpx.Response(200, json={"observations": [], "totalResults": 0})
        if request.url.path == "/api/context/semantic":
            payload = json.loads(request.content.decode("utf-8"))
            assert payload["format"] == "index"
            assert len(payload["q"]) >= 3
            return httpx.Response(
                200,
                json={"context": "#15 Semantic hit — cached index", "count": 1},
            )
        if request.url.path == "/api/timeline":
            return httpx.Response(200, json={"content": []})
        if request.url.path == "/api/observations/batch":
            body_data = json.loads(request.content.decode("utf-8"))
            assert body_data["ids"] == [15]
            assert body_data["countAccess"] is False
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 15,
                        "title": "Semantic hit",
                        "narrative": "Semantic details",
                        "project": "open-webui",
                    }
                ],
            )
        return httpx.Response(404)

    flt = Filter()
    flt._http_transport = httpx.MockTransport(handler)

    # < 3 char query skips HTTP calls completely by default
    short_body = {"messages": [{"role": "user", "content": "hi"}]}
    res_short = asyncio.run(flt.inlet(short_body))
    assert res_short == short_body
    assert called_paths == []

    # Skip /api/context/semantic for < 3 chars even if min_query_chars=1
    flt.valves.min_query_chars = 1
    res_two = asyncio.run(flt.inlet({"messages": [{"role": "user", "content": "ok"}]}))
    assert called_paths == ["/api/search"]
    assert len(res_two["messages"]) == 1

    # >= 3 chars triggers semantic fallback -> timeline -> batch
    called_paths.clear()
    res_long = asyncio.run(
        flt.inlet({"messages": [{"role": "user", "content": "semantic query"}]})
    )
    assert called_paths == [
        "/api/search",
        "/api/context/semantic",
        "/api/timeline",
        "/api/observations/batch",
    ]
    assert "Semantic hit" in res_long["messages"][0]["content"]


def test_strict_project_isolation_and_override_gating() -> None:
    seen_projects: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/search":
            seen_projects.append(request.url.params.get("project", ""))
            return httpx.Response(200, json={"observations": []})
        if request.url.path == "/api/memory/save":
            payload = json.loads(request.content.decode("utf-8"))
            seen_projects.append(payload.get("project", ""))
            return httpx.Response(200, json={"success": True, "id": 1})
        return httpx.Response(404)

    flt = Filter()
    flt.valves.use_semantic_fallback = False
    flt.valves.enable_save = True
    flt._http_transport = httpx.MockTransport(handler)

    # Empty project fails closed (no recall, no save)
    flt.valves.project = "   "
    asyncio.run(
        flt.inlet({"messages": [{"role": "user", "content": "test isolation"}]})
    )
    asyncio.run(
        flt.outlet(
            {
                "messages": [
                    {"role": "user", "content": "test isolation"},
                    {"role": "assistant", "content": "done"},
                ]
            }
        )
    )
    assert seen_projects == []

    # UserValves.project cannot override when allow_user_project_override is False
    flt.valves.project = "admin-proj"
    flt.valves.allow_user_project_override = False
    user_obj = {"id": "u1", "valves": Filter.UserValves(project="evil-other-proj")}
    asyncio.run(
        flt.inlet(
            {"messages": [{"role": "user", "content": "test isolation"}]},
            __user__=user_obj,
        )
    )
    asyncio.run(
        flt.outlet(
            {
                "messages": [
                    {"role": "user", "content": "test isolation"},
                    {"role": "assistant", "content": "done"},
                ]
            },
            __user__=user_obj,
        )
    )
    assert seen_projects == ["admin-proj", "admin-proj"]

    # When allow_user_project_override is True, UserValves.project applies
    seen_projects.clear()
    flt.valves.allow_user_project_override = True
    user_opt = {"id": "u2", "valves": Filter.UserValves(project="user-team-proj")}
    asyncio.run(
        flt.inlet(
            {"messages": [{"role": "user", "content": "test isolation"}]},
            __user__=user_opt,
        )
    )
    assert seen_projects == ["user-team-proj"]


def test_outlet_opt_in_save_and_strips_injected_memory_blocks() -> None:
    saved_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/memory/save":
            saved_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200, json={"success": True, "id": 101, "project": "open-webui"}
            )
        return httpx.Response(404)

    flt = Filter()
    flt._http_transport = httpx.MockTransport(handler)

    turn_body = {
        "chat_id": "chat-1",
        "id": "msg-2",
        "model": "gpt-4.1",
        "messages": [
            {
                "role": "system",
                "content": (
                    f"System prompt\n\n{MEMORY_BLOCK_START}\n"
                    f"Secret recalled stuff\n{MEMORY_BLOCK_END}"
                ),
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"Summarize deployment\n"
                            f"{MEMORY_BLOCK_START}\nLeaky block\n{MEMORY_BLOCK_END}"
                        ),
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,AAA"},
                    },
                ],
            },
            {
                "role": "assistant",
                "content": (
                    f"{MEMORY_BLOCK_START}\nEchoed recall\n{MEMORY_BLOCK_END}\n"
                    "Use blue-green deploy."
                ),
            },
        ],
    }

    # Off by default -> zero saves
    asyncio.run(flt.outlet(turn_body))
    assert saved_payloads == []

    # Opt-in via UserValves (also tests bool coercion on UserValves.enable_save)
    user_opt_in = {"id": "u1", "valves": Filter.UserValves(enable_save=True)}
    res = asyncio.run(flt.outlet(turn_body, __user__=user_opt_in))

    assert len(saved_payloads) == 1
    saved = saved_payloads[0]
    assert set(saved.keys()) == {"text", "title", "project", "metadata"}
    assert saved["project"] == "open-webui"
    assert "Secret recalled stuff" not in saved["text"]
    assert "Leaky block" not in saved["text"]
    assert "Echoed recall" not in saved["text"]
    assert MEMORY_BLOCK_START not in saved["text"]
    assert "Summarize deployment" in saved["text"]
    assert "Use blue-green deploy." in saved["text"]
    assert saved["metadata"]["sourceFingerprint"]
    # Ensure outlet did not mutate caller's body["messages"]
    assert MEMORY_BLOCK_START in res["messages"][0]["content"]


def test_multimodal_content_none_and_responses_output_handling() -> None:
    saved_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/search":
            assert request.url.params["query"] == "Describe architecture"
            return httpx.Response(200, json={"observations": []})
        if request.url.path == "/api/memory/save":
            saved_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"success": True, "id": 55})
        return httpx.Response(404)

    flt = Filter()
    flt.valves.use_semantic_fallback = False
    flt.valves.enable_save = True
    flt._http_transport = httpx.MockTransport(handler)

    # Multimodal user content + None content earlier in history
    inlet_body = {
        "messages": [
            {"role": "assistant", "content": None},
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,XYZ"},
                    },
                    {"type": "text", "text": "Describe architecture"},
                ],
            },
        ]
    }
    res = asyncio.run(flt.inlet(inlet_body))
    assert res["messages"][1]["content"][1]["text"] == "Describe architecture"

    # Responses API style output list when content is None
    outlet_body = {
        "messages": [
            {"role": "user", "content": None},
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "Describe architecture"}],
            },
            {
                "role": "assistant",
                "content": None,
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": "Three-tier worker design."}
                        ],
                    }
                ],
            },
        ]
    }
    asyncio.run(flt.outlet(outlet_body))
    assert len(saved_payloads) == 1
    assert "Describe architecture" in saved_payloads[0]["text"]
    assert "Three-tier worker design." in saved_payloads[0]["text"]


def test_offline_5xx_401_and_background_task_fallback() -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/search":
            return httpx.Response(503, json={"error": "Service Unavailable"})
        if request.url.path == "/api/memory/save":
            return httpx.Response(401, json={"error": "Unauthorized"})
        return httpx.Response(500)

    flt = Filter()
    flt.valves.enable_save = True
    flt._http_transport = httpx.MockTransport(failing_handler)

    body = {"messages": [{"role": "user", "content": "check resilience"}]}
    assert asyncio.run(flt.inlet(body)) == body
    assert (
        asyncio.run(
            flt.outlet(
                {
                    "messages": [
                        {"role": "user", "content": "check resilience"},
                        {"role": "assistant", "content": "ok"},
                    ]
                }
            )
        )["messages"][1]["content"]
        == "ok"
    )

    # Connection error / unreachable port never raises
    flt_offline = Filter()
    flt_offline.valves.worker_url = "http://127.0.0.1:9"
    flt_offline.valves.timeout_seconds = 0.5
    flt_offline.valves.enable_save = True
    assert asyncio.run(
        flt_offline.inlet({"messages": [{"role": "user", "content": "offline test"}]})
    )
    assert asyncio.run(
        flt_offline.outlet(
            {
                "messages": [
                    {"role": "user", "content": "offline test"},
                    {"role": "assistant", "content": "reply"},
                ]
            }
        )
    )

    # Background tasks skipped cleanly
    task_body = {"messages": [{"role": "user", "content": "Generate chat title"}]}
    assert (
        asyncio.run(flt.inlet(task_body, __metadata__={"task": "title_generation"}))
        == task_body
    )


def test_real_loopback_http_server_smoke() -> None:
    class MockWorkerHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.startswith("/api/search"):
                body = json.dumps(
                    {
                        "observations": [
                            {
                                "id": 3,
                                "title": "Loopback note",
                                "project": "loopback-proj",
                            },
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/api/timeline"):
                body = json.dumps(
                    {"content": [{"type": "text", "text": "tl-ok"}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if self.path == "/api/observations/batch":
                body = json.dumps(
                    [
                        {
                            "id": 3,
                            "title": "Loopback note",
                            "narrative": "Verified over TCP",
                            "project": "loopback-proj",
                        }
                    ]
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), MockWorkerHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        flt = claude_mem_filter.Filter()
        flt.valves.worker_url = f"http://127.0.0.1:{port}"
        flt.valves.project = "loopback-proj"
        res = asyncio.run(
            flt.inlet({"messages": [{"role": "user", "content": "loopback check"}]})
        )
        assert "Verified over TCP" in res["messages"][0]["content"]
    finally:
        server.shutdown()
        server.server_close()


def test_user_save_override_blocked_truncation_and_health() -> None:
    saved_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal saved_calls
        if request.url.path == "/api/health":
            return httpx.Response(200, json={"status": "ok", "version": "17.20.4"})
        if request.url.path == "/api/memory/save":
            saved_calls += 1
            return httpx.Response(200, json={"success": True, "id": 1})
        return httpx.Response(404)

    flt = Filter()
    flt.valves.enable_save = False
    flt.valves.allow_user_save_override = False
    flt._http_transport = httpx.MockTransport(handler)

    health = asyncio.run(flt._check_health())
    assert health["status"] == "ok"

    user_opt = {"id": "u1", "valves": Filter.UserValves(enable_save=True)}
    asyncio.run(
        flt.outlet(
            {
                "messages": [
                    {"role": "user", "content": "hello world"},
                    {"role": "assistant", "content": "hi there"},
                ]
            },
            __user__=user_opt,
        )
    )
    assert saved_calls == 0

    block = Filter._format_memory_block(
        project="open-webui",
        observations=[{"id": 1, "title": "Long note", "narrative": "x" * 2000}],
        timeline_text="t" * 2000,
        semantic_index_text="",
        max_chars=500,
    )
    assert len(block) <= 500
    assert block.startswith(MEMORY_BLOCK_START)
    assert block.endswith(MEMORY_BLOCK_END)

    multimodal_sys = flt._inject_memory_block(
        [
            {"role": "system", "content": [{"type": "text", "text": "Be concise."}]},
            {"role": "user", "content": "hello"},
        ],
        block,
    )
    assert isinstance(multimodal_sys[0]["content"], list)
    assert multimodal_sys[0]["content"][-1]["text"] == block


def test_nested_memory_blocks_stripped_in_inlet_and_outlet() -> None:
    saved_payloads: list[dict[str, Any]] = []
    seen_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/search":
            seen_queries.append(request.url.params["query"])
            return httpx.Response(
                200,
                json={
                    "observations": [
                        {"id": 19, "title": "Clean recall", "project": "open-webui"}
                    ]
                },
            )
        if request.url.path == "/api/timeline":
            return httpx.Response(200, json={"content": []})
        if request.url.path == "/api/observations/batch":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 19,
                        "title": "Clean recall",
                        "narrative": (
                            f"Nested {MEMORY_BLOCK_START} inner "
                            f"{MEMORY_BLOCK_END} safe detail"
                        ),
                        "project": "open-webui",
                    }
                ],
            )
        if request.url.path == "/api/memory/save":
            saved_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"success": True, "id": 20})
        return httpx.Response(404)

    flt = Filter()
    flt.valves.enable_save = True
    flt._http_transport = httpx.MockTransport(handler)

    nested_user = (
        f"Before {MEMORY_BLOCK_START} outer1 {MEMORY_BLOCK_START} innerSecret "
        f"{MEMORY_BLOCK_END} outerSecret {MEMORY_BLOCK_END} After"
    )
    nested_system = (
        f"Base sys\n{MEMORY_BLOCK_START} staleOuter {MEMORY_BLOCK_START} "
        f"staleInner {MEMORY_BLOCK_END} staleTail {MEMORY_BLOCK_END}"
    )

    inlet_res = asyncio.run(
        flt.inlet(
            {
                "messages": [
                    {"role": "system", "content": nested_system},
                    {"role": "user", "content": nested_user},
                ]
            }
        )
    )
    assert seen_queries == ["Before  After"]
    sys_out = inlet_res["messages"][0]["content"]
    assert sys_out.startswith("Base sys")
    assert "staleOuter" not in sys_out
    assert "staleInner" not in sys_out
    assert "staleTail" not in sys_out
    assert sys_out.count(MEMORY_BLOCK_START) == 1
    assert sys_out.count(MEMORY_BLOCK_END) == 1
    assert "safe detail" in sys_out

    outlet_res = asyncio.run(
        flt.outlet(
            {
                "messages": [
                    {"role": "system", "content": sys_out},
                    {"role": "user", "content": nested_user},
                    {
                        "role": "assistant",
                        "content": (
                            f"Reply {MEMORY_BLOCK_START} a "
                            f"{MEMORY_BLOCK_START} b {MEMORY_BLOCK_END} c "
                            f"{MEMORY_BLOCK_END} {MEMORY_BLOCK_END} end"
                        ),
                    },
                ]
            }
        )
    )
    assert len(saved_payloads) == 1
    saved_text = saved_payloads[0]["text"]
    assert saved_text == "User: Before  After\n\nAssistant: Reply   end"
    for forbidden in (
        "outer1",
        "innerSecret",
        "outerSecret",
        "staleOuter",
        MEMORY_BLOCK_START,
        MEMORY_BLOCK_END,
    ):
        assert forbidden not in saved_text
    assert outlet_res["messages"][0]["content"] == sys_out
