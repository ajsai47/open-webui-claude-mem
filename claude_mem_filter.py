"""
title: Claude-Mem Persistent Memory
author: ajsai47
author_url: https://github.com/ajsai47
funding_url: https://github.com/thedotmack/claude-mem
version: 0.1.0
license: Apache-2.0
description: Progressive memory recall & opt-in turn save via Claude-Mem worker.
requirements:
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator

log = logging.getLogger(__name__)

MEMORY_BLOCK_START = "<!-- CLAUDE_MEM_CONTEXT_START -->"
MEMORY_BLOCK_END = "<!-- CLAUDE_MEM_CONTEXT_END -->"
_MEMORY_MARKER_RE = re.compile(
    r"<!--\s*CLAUDE_MEM_CONTEXT_(START|END)\s*-->",
)
_SEMANTIC_ID_RE = re.compile(r"#(\d+)\b")


def _coerce_tri_state(value: Any) -> str:
    if value is None:
        return "inherit"
    if isinstance(value, bool):
        return "enabled" if value else "disabled"
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("inherit", "enabled", "disabled"):
            return normalized
        if normalized in ("true", "1", "yes", "on"):
            return "enabled"
        if normalized in ("false", "0", "no", "off"):
            return "disabled"
    return "inherit"


def _strip_memory_blocks(text: str) -> str:
    if not text:
        return ""
    spans: list[tuple[int, int]] = []
    open_stack: list[tuple[int, int]] = []
    for match in _MEMORY_MARKER_RE.finditer(text):
        if match.group(1) == "START":
            open_stack.append((match.start(), match.end()))
        elif open_stack:
            start_pos, _ = open_stack.pop()
            spans.append((start_pos, match.end()))
        else:
            spans.append((match.start(), match.end()))
    spans.extend(open_stack)

    if spans:
        spans.sort()
        merged: list[tuple[int, int]] = []
        for start_pos, end_pos in spans:
            if merged and start_pos <= merged[-1][1]:
                if end_pos > merged[-1][1]:
                    merged[-1] = (merged[-1][0], end_pos)
            else:
                merged.append((start_pos, end_pos))

        parts: list[str] = []
        cursor = 0
        for start_pos, end_pos in merged:
            if cursor < start_pos:
                parts.append(text[cursor:start_pos])
            cursor = end_pos
        if cursor < len(text):
            parts.append(text[cursor:])
        cleaned = "".join(parts)
    else:
        cleaned = text

    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _extract_content_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                if item:
                    parts.append(item)
            elif isinstance(item, dict):
                part_type = item.get("type")
                if part_type in (None, "text", "input_text", "output_text"):
                    text_val = item.get("text")
                    if isinstance(text_val, str) and text_val:
                        parts.append(text_val)
        return "\n".join(parts)
    return ""


def _extract_output_text(output: Any) -> str:
    if not isinstance(output, list):
        return ""
    parts: list[str] = []
    for item in output:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "message":
            content = item.get("content")
            extracted = _extract_content_text(content)
            if extracted:
                parts.append(extracted)
    return "\n".join(parts)


def _extract_message_text(message: dict[str, Any]) -> str:
    text = _extract_content_text(message.get("content"))
    if not text and "output" in message:
        text = _extract_output_text(message.get("output"))
    return _strip_memory_blocks(text)


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3].rstrip() + "..."


class Filter:
    class Valves(BaseModel):
        enabled: bool = Field(
            default=True,
            description="Enable Claude-Mem persistent memory filter globally.",
        )
        priority: int = Field(
            default=0,
            description="Filter priority order (lower values run earlier).",
        )
        worker_url: str = Field(
            default="http://127.0.0.1:37777",
            description="Local Claude-Mem HTTP worker base URL.",
        )
        local_api_token: str = Field(
            default="",
            json_schema_extra={"input": {"type": "password"}},
            description="Optional CLAUDE_MEM_LOCAL_API_TOKEN for worker auth.",
        )
        project: str = Field(
            default="open-webui",
            description=(
                "Non-empty project slug for strict isolation. "
                "Skips recall/save if empty."
            ),
        )
        allow_user_project_override: bool = Field(
            default=False,
            description=(
                "Allow UserValves.project to override Valves.project "
                "(keep False for strict isolation)."
            ),
        )
        enable_recall: bool = Field(
            default=True,
            description="Run 3-step progressive memory recall in inlet().",
        )
        enable_save: bool = Field(
            default=False,
            description="Opt-in turn capture in outlet() via /api/memory/save.",
        )
        allow_user_save_override: bool = Field(
            default=True,
            description="Allow users to toggle capture via UserValves.enable_save.",
        )
        skip_background_tasks: bool = Field(
            default=True,
            description="Skip recall and save for Open WebUI background tasks.",
        )
        use_semantic_fallback: bool = Field(
            default=True,
            description=(
                "Fall back to POST /api/context/semantic on zero search hits "
                "when query >= 3 chars."
            ),
        )
        include_timeline: bool = Field(
            default=True,
            description="Fetch Step 2 context via GET /api/timeline.",
        )
        min_query_chars: int = Field(
            default=3,
            ge=1,
            le=64,
            description="Minimum query length required to run inlet() recall.",
        )
        max_index_results: int = Field(
            default=8,
            ge=1,
            le=25,
            description="Max Step 1 index results fetched from GET /api/search.",
        )
        max_detail_observations: int = Field(
            default=3,
            ge=1,
            le=10,
            description="Max Step 3 full observations from /observations/batch.",
        )
        timeline_depth: int = Field(
            default=2,
            ge=0,
            le=10,
            description="Step 2 depth_before and depth_after around anchor ID.",
        )
        max_context_chars: int = Field(
            default=4000,
            ge=500,
            le=16000,
            description="Max character length of injected memory context block.",
        )
        max_save_chars: int = Field(
            default=4000,
            ge=500,
            le=16000,
            description="Max character length of turn text saved in outlet().",
        )
        timeout_seconds: float = Field(
            default=3.0,
            ge=0.5,
            le=30.0,
            description="HTTP request timeout (seconds) for worker calls.",
        )
        show_status: bool = Field(
            default=True,
            description="Emit concise status lines via __event_emitter__.",
        )

    class UserValves(BaseModel):
        project: str = Field(
            default="",
            description=(
                "Optional per-user project override (active only when "
                "allow_user_project_override is True)."
            ),
        )
        enable_recall: Literal["inherit", "enabled", "disabled"] = Field(
            default="inherit",
            description="Per-user inlet() recall: inherit, enabled, or disabled.",
        )
        enable_save: Literal["inherit", "enabled", "disabled"] = Field(
            default="inherit",
            description="Per-user outlet() capture: inherit, enabled, or disabled.",
        )
        show_status: Literal["inherit", "enabled", "disabled"] = Field(
            default="inherit",
            description="Per-user status indicator setting.",
        )

        @field_validator("enable_recall", "enable_save", "show_status", mode="before")
        @classmethod
        def _normalize_tri_state(cls, value: Any) -> str:
            return _coerce_tri_state(value)

    def __init__(self) -> None:
        self.valves = self.Valves()
        self._http_transport: httpx.AsyncBaseTransport | None = None

    def _resolve_user_valves(self, user: dict[str, Any] | None) -> Filter.UserValves:
        if not isinstance(user, dict):
            return self.UserValves()
        raw = user.get("valves")
        if isinstance(raw, self.UserValves):
            return raw
        if isinstance(raw, BaseModel):
            try:
                return self.UserValves(**raw.model_dump())
            except (ValidationError, TypeError, ValueError):
                return self.UserValves()
        if isinstance(raw, dict):
            try:
                return self.UserValves(**raw)
            except (ValidationError, TypeError, ValueError):
                return self.UserValves()
        return self.UserValves()

    @staticmethod
    def _resolve_toggle(
        admin_default: bool, user_setting: str, allow_override: bool = True
    ) -> bool:
        if not allow_override or user_setting == "inherit":
            return bool(admin_default)
        return user_setting == "enabled"

    def _resolve_project(self, user_valves: Filter.UserValves) -> str:
        admin_project = (self.valves.project or "").strip()
        if self.valves.allow_user_project_override:
            user_project = (user_valves.project or "").strip()
            if user_project:
                return user_project
        return admin_project

    def _normalized_worker_url(self) -> str:
        url = (self.valves.worker_url or "").strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            return ""
        return url

    def _build_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "claude-mem-open-webui/0.1.0",
        }
        token = (self.valves.local_api_token or "").strip()
        if token:
            headers["X-Claude-Mem-Token"] = token
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _new_client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": float(self.valves.timeout_seconds),
            "follow_redirects": False,
        }
        if self._http_transport is not None:
            kwargs["transport"] = self._http_transport
        return httpx.AsyncClient(**kwargs)

    @staticmethod
    async def _emit_status(
        emitter: Callable[[dict[str, Any]], Awaitable[None]] | None,
        enabled: bool,
        description: str,
        done: bool = True,
    ) -> None:
        if not enabled or not callable(emitter):
            return
        try:
            await emitter(
                {"type": "status", "data": {"description": description, "done": done}}
            )
        except (RuntimeError, TypeError, ValueError, OSError) as exc:
            log.debug("Failed to emit Open WebUI status event: %s", exc)

    @staticmethod
    def _is_background_task(metadata: dict[str, Any] | None) -> bool:
        if not isinstance(metadata, dict):
            return False
        return bool(metadata.get("task") or metadata.get("internal"))

    @staticmethod
    def _latest_user_query(messages: list[Any]) -> str:
        for message in reversed(messages):
            if not isinstance(message, dict):
                continue
            if message.get("role") == "user":
                text = _extract_message_text(message).strip()
                if text:
                    return text
        return ""

    @staticmethod
    def _filter_observations_by_project(
        observations: Any, project: str
    ) -> list[dict[str, Any]]:
        if not isinstance(observations, list):
            return []
        matched: list[dict[str, Any]] = []
        for item in observations:
            if not isinstance(item, dict):
                continue
            obs_project = item.get("project")
            if obs_project not in (None, "", project):
                continue
            matched.append(item)
        return matched

    @staticmethod
    def _extract_observation_ids(
        observations: list[dict[str, Any]], limit: int
    ) -> list[int]:
        ids: list[int] = []
        seen: set[int] = set()
        for item in observations:
            raw_id = item.get("id")
            try:
                obs_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if obs_id <= 0 or obs_id in seen:
                continue
            seen.add(obs_id)
            ids.append(obs_id)
            if len(ids) >= limit:
                break
        return ids

    @staticmethod
    def _format_memory_block(
        project: str,
        observations: list[dict[str, Any]],
        timeline_text: str,
        semantic_index_text: str,
        max_chars: int,
    ) -> str:
        sections: list[str] = [
            f"[Claude-Mem Persistent Memory | project: {project}]",
            "Use relevant recalled facts below only when helpful for the request.",
        ]

        if observations:
            obs_lines: list[str] = ["Recalled observations:"]
            for obs in observations:
                obs_id = obs.get("id")
                title = str(obs.get("title") or "Untitled observation").strip()
                subtitle = str(obs.get("subtitle") or "").strip()
                created_at = str(obs.get("created_at") or "").strip()
                header = f"- #{obs_id} {title}" if obs_id is not None else f"- {title}"
                if subtitle:
                    header += f" — {subtitle}"
                if created_at:
                    header += f" ({created_at})"
                obs_lines.append(header)

                facts = obs.get("facts")
                if isinstance(facts, list):
                    fact_strs = [str(f).strip() for f in facts if str(f).strip()]
                    if fact_strs:
                        obs_lines.append(f"  Facts: {'; '.join(fact_strs[:5])}")
                elif isinstance(facts, str) and facts.strip():
                    obs_lines.append(f"  Facts: {facts.strip()}")

                narrative = str(obs.get("narrative") or "").strip()
                if narrative:
                    obs_lines.append(f"  Detail: {_truncate_text(narrative, 450)}")

                files_modified = obs.get("files_modified")
                if isinstance(files_modified, list) and files_modified:
                    files_str = ", ".join(str(f) for f in files_modified[:5] if f)
                    if files_str:
                        obs_lines.append(f"  Files modified: {files_str}")
            sections.append("\n".join(obs_lines))
        elif semantic_index_text.strip():
            sections.append(f"Semantic memory index:\n{semantic_index_text.strip()}")

        if timeline_text.strip():
            truncated_tl = _truncate_text(timeline_text.strip(), 1000)
            sections.append(f"Timeline context:\n{truncated_tl}")

        inner = _MEMORY_MARKER_RE.sub("", "\n\n".join(sections))
        wrapper_overhead = len(MEMORY_BLOCK_START) + len(MEMORY_BLOCK_END) + 2
        allowed_inner = max(64, max_chars - wrapper_overhead)
        inner = _truncate_text(inner, allowed_inner)
        return f"{MEMORY_BLOCK_START}\n{inner}\n{MEMORY_BLOCK_END}"

    @staticmethod
    def _inject_memory_block(messages: list[Any], memory_block: str) -> list[Any]:
        cleaned_messages: list[Any] = []
        system_idx: int | None = None

        for msg in messages:
            if not isinstance(msg, dict):
                cleaned_messages.append(msg)
                continue
            updated = dict(msg)
            if updated.get("role") == "system":
                content = updated.get("content")
                if isinstance(content, str):
                    updated["content"] = _strip_memory_blocks(content)
                elif isinstance(content, list):
                    new_parts: list[Any] = []
                    for part in content:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            stripped = _strip_memory_blocks(part["text"])
                            if stripped:
                                new_part = dict(part)
                                new_part["text"] = stripped
                                new_parts.append(new_part)
                        elif isinstance(part, str):
                            stripped = _strip_memory_blocks(part)
                            if stripped:
                                new_parts.append(stripped)
                        else:
                            new_parts.append(part)
                    updated["content"] = new_parts
                if system_idx is None:
                    system_idx = len(cleaned_messages)
            cleaned_messages.append(updated)

        if system_idx is not None:
            sys_msg = dict(cleaned_messages[system_idx])
            existing = sys_msg.get("content")
            if existing is None:
                sys_msg["content"] = memory_block
            elif isinstance(existing, str):
                sys_msg["content"] = (
                    f"{existing}\n\n{memory_block}"
                    if existing.strip()
                    else memory_block
                )
            elif isinstance(existing, list):
                sys_msg["content"] = [*existing, {"type": "text", "text": memory_block}]
            else:
                sys_msg["content"] = memory_block
            cleaned_messages[system_idx] = sys_msg
        else:
            cleaned_messages.insert(0, {"role": "system", "content": memory_block})

        return cleaned_messages

    @staticmethod
    def _extract_latest_turn(messages: list[Any]) -> tuple[str, str]:
        assistant_idx: int | None = None
        assistant_text = ""

        for idx in range(len(messages) - 1, -1, -1):
            msg = messages[idx]
            if not isinstance(msg, dict):
                continue
            if msg.get("role") == "assistant":
                extracted = _extract_message_text(msg)
                if extracted:
                    assistant_idx = idx
                    assistant_text = extracted
                    break

        if assistant_idx is None or not assistant_text:
            return "", ""

        user_text = ""
        for idx in range(assistant_idx - 1, -1, -1):
            msg = messages[idx]
            if not isinstance(msg, dict):
                continue
            if msg.get("role") == "user":
                extracted = _extract_message_text(msg)
                if extracted:
                    user_text = extracted
                    break

        return user_text, assistant_text

    async def _progressive_recall(
        self,
        worker_url: str,
        project: str,
        query: str,
    ) -> tuple[list[dict[str, Any]], str, str]:
        headers = self._build_headers()
        observations: list[dict[str, Any]] = []
        selected_ids: list[int] = []
        semantic_index_text = ""
        timeline_text = ""

        max_index = max(1, int(self.valves.max_index_results))
        max_detail = min(max_index, max(1, int(self.valves.max_detail_observations)))

        async with self._new_client() as client:
            # Step 1: Index discovery via GET /api/search?format=json
            try:
                search_resp = await client.get(
                    f"{worker_url}/api/search",
                    params={
                        "query": query,
                        "project": project,
                        "type": "observations",
                        "limit": max_index,
                        "format": "json",
                    },
                    headers=headers,
                )
                if search_resp.status_code == 200:
                    payload = search_resp.json()
                    if isinstance(payload, dict):
                        observations = self._filter_observations_by_project(
                            payload.get("observations"), project
                        )
                        selected_ids = self._extract_observation_ids(
                            observations, max_detail
                        )
                elif search_resp.status_code in (401, 403):
                    log.warning(
                        "Claude-Mem /api/search rejected request with HTTP %s",
                        search_resp.status_code,
                    )
                    return [], "", ""
                else:
                    log.debug(
                        "Claude-Mem /api/search returned HTTP %s",
                        search_resp.status_code,
                    )
            except (httpx.HTTPError, ValueError) as exc:
                log.debug("Claude-Mem /api/search failed (offline fallback): %s", exc)
                return [], "", ""

            # Step 1b: Semantic fallback on zero hits when query >= 3 chars
            if (
                not selected_ids
                and self.valves.use_semantic_fallback
                and len(query) >= 3
            ):
                try:
                    sem_resp = await client.post(
                        f"{worker_url}/api/context/semantic",
                        json={
                            "q": query,
                            "project": project,
                            "limit": max_index,
                            "format": "index",
                        },
                        headers=headers,
                    )
                    if sem_resp.status_code == 200:
                        sem_payload = sem_resp.json()
                        if isinstance(sem_payload, dict):
                            raw_ctx = str(sem_payload.get("context") or "").strip()
                            raw_count = int(sem_payload.get("count") or 0)
                            if raw_ctx and raw_count > 0:
                                semantic_index_text = raw_ctx
                                parsed_ids: list[int] = []
                                seen_ids: set[int] = set()
                                for match in _SEMANTIC_ID_RE.findall(raw_ctx):
                                    obs_id = int(match)
                                    if obs_id > 0 and obs_id not in seen_ids:
                                        seen_ids.add(obs_id)
                                        parsed_ids.append(obs_id)
                                        if len(parsed_ids) >= max_detail:
                                            break
                                selected_ids = parsed_ids
                except (httpx.HTTPError, ValueError, TypeError) as exc:
                    log.debug("Claude-Mem /api/context/semantic failed: %s", exc)

            if not selected_ids:
                return [], "", semantic_index_text

            # Step 2: Timeline around anchor ID (anchor only, never query)
            if self.valves.include_timeline and int(self.valves.timeline_depth) > 0:
                depth = int(self.valves.timeline_depth)
                try:
                    tl_resp = await client.get(
                        f"{worker_url}/api/timeline",
                        params={
                            "anchor": selected_ids[0],
                            "depth_before": depth,
                            "depth_after": depth,
                            "project": project,
                        },
                        headers=headers,
                    )
                    if tl_resp.status_code == 200:
                        tl_payload = tl_resp.json()
                        if isinstance(tl_payload, dict) and not tl_payload.get(
                            "isError"
                        ):
                            content_items = tl_payload.get("content")
                            if isinstance(content_items, list):
                                text_chunks = [
                                    str(item.get("text") or "").strip()
                                    for item in content_items
                                    if isinstance(item, dict)
                                    and item.get("type") == "text"
                                ]
                                timeline_text = "\n".join(c for c in text_chunks if c)
                except (httpx.HTTPError, ValueError) as exc:
                    log.debug("Claude-Mem /api/timeline failed: %s", exc)

            # Step 3: Batch full observations with countAccess=false
            try:
                batch_resp = await client.post(
                    f"{worker_url}/api/observations/batch",
                    json={
                        "ids": selected_ids,
                        "project": project,
                        "countAccess": False,
                        "limit": len(selected_ids),
                    },
                    headers=headers,
                )
                if batch_resp.status_code == 200:
                    batch_payload = batch_resp.json()
                    detailed = self._filter_observations_by_project(
                        batch_payload, project
                    )
                    if detailed:
                        observations = detailed
            except (httpx.HTTPError, ValueError) as exc:
                log.debug(
                    "Claude-Mem /api/observations/batch failed (index fallback): %s",
                    exc,
                )

        return observations[:max_detail], timeline_text, semantic_index_text

    async def _check_health(self) -> dict[str, Any]:
        worker_url = self._normalized_worker_url()
        if not worker_url:
            return {"status": "invalid_url"}
        try:
            async with self._new_client() as client:
                resp = await client.get(
                    f"{worker_url}/api/health", headers={"Accept": "application/json"}
                )
                if resp.status_code == 200:
                    data = resp.json()
                    return data if isinstance(data, dict) else {"status": "ok"}
                return {"status": "unhealthy", "http_status": resp.status_code}
        except (httpx.HTTPError, ValueError) as exc:
            return {"status": "offline", "error": str(exc)}

    async def inlet(
        self,
        body: dict[str, Any],
        __user__: dict[str, Any] | None = None,
        __event_emitter__: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        __metadata__: dict[str, Any] | None = None,
        __model__: dict[str, Any] | None = None,
        __chat_id__: str | None = None,
        __message_id__: str | None = None,
        __id__: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(body, dict) or not self.valves.enabled:
            return body
        if self.valves.skip_background_tasks and self._is_background_task(__metadata__):
            return body

        try:
            user_valves = self._resolve_user_valves(__user__)
            if not self._resolve_toggle(
                self.valves.enable_recall, user_valves.enable_recall
            ):
                return body

            project = self._resolve_project(user_valves)
            worker_url = self._normalized_worker_url()
            if not project or not worker_url:
                return body

            messages = body.get("messages")
            if not isinstance(messages, list) or not messages:
                return body

            query = self._latest_user_query(messages)
            if len(query) < max(1, int(self.valves.min_query_chars)):
                return body

            show_status = self._resolve_toggle(
                self.valves.show_status, user_valves.show_status
            )
            await self._emit_status(
                __event_emitter__,
                show_status,
                "Recalling Claude-Mem context...",
                done=False,
            )

            (
                observations,
                timeline_text,
                semantic_index_text,
            ) = await self._progressive_recall(
                worker_url=worker_url,
                project=project,
                query=query,
            )

            if not observations and not semantic_index_text:
                await self._emit_status(
                    __event_emitter__,
                    show_status,
                    "Claude-Mem: no matching memories",
                    done=True,
                )
                return body

            memory_block = self._format_memory_block(
                project=project,
                observations=observations,
                timeline_text=timeline_text,
                semantic_index_text=semantic_index_text,
                max_chars=int(self.valves.max_context_chars),
            )
            body["messages"] = self._inject_memory_block(messages, memory_block)
            count = len(observations) if observations else 1
            await self._emit_status(
                __event_emitter__,
                show_status,
                f"Claude-Mem: recalled {count} observation(s) [{project}]",
                done=True,
            )
        except (
            httpx.HTTPError,
            ValidationError,
            TypeError,
            ValueError,
            KeyError,
            AttributeError,
            RuntimeError,
            OSError,
        ) as exc:
            log.warning("Claude-Mem inlet() graceful fallback: %s", exc)

        return body

    async def outlet(
        self,
        body: dict[str, Any],
        __user__: dict[str, Any] | None = None,
        __event_emitter__: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        __metadata__: dict[str, Any] | None = None,
        __model__: dict[str, Any] | None = None,
        __id__: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(body, dict) or not self.valves.enabled:
            return body
        if self.valves.skip_background_tasks and self._is_background_task(__metadata__):
            return body

        try:
            user_valves = self._resolve_user_valves(__user__)
            if not self._resolve_toggle(
                self.valves.enable_save,
                user_valves.enable_save,
                allow_override=self.valves.allow_user_save_override,
            ):
                return body

            project = self._resolve_project(user_valves)
            worker_url = self._normalized_worker_url()
            if not project or not worker_url:
                return body

            messages = body.get("messages")
            if not isinstance(messages, list) or not messages:
                return body

            user_text, assistant_text = self._extract_latest_turn(messages)
            if not assistant_text:
                return body

            if user_text:
                turn_body = f"User: {user_text}\n\nAssistant: {assistant_text}"
                title_seed = user_text
            else:
                turn_body = f"Assistant: {assistant_text}"
                title_seed = assistant_text

            turn_body = _truncate_text(turn_body, int(self.valves.max_save_chars))
            title_line = (
                title_seed.splitlines()[0].strip() if title_seed else "Open WebUI turn"
            )
            turn_title = _truncate_text(title_line or "Open WebUI turn", 80)

            meta = __metadata__ if isinstance(__metadata__, dict) else {}
            chat_id = str(body.get("chat_id") or meta.get("chat_id") or "")
            message_id = str(body.get("id") or meta.get("message_id") or "")
            model_id = str(body.get("model") or meta.get("model_id") or "")

            fingerprint_input = (
                f"{project}|{chat_id}|{message_id}|{user_text}|{assistant_text}"
            )
            source_fingerprint = hashlib.sha256(
                fingerprint_input.encode("utf-8")
            ).hexdigest()[:32]

            payload: dict[str, Any] = {
                "text": turn_body,
                "title": turn_title,
                "project": project,
                "metadata": {
                    "source": "open-webui",
                    "model": model_id,
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "sourceFingerprint": source_fingerprint,
                },
            }

            async with self._new_client() as client:
                resp = await client.post(
                    f"{worker_url}/api/memory/save",
                    json=payload,
                    headers=self._build_headers(),
                )
                if resp.status_code == 200:
                    show_status = self._resolve_toggle(
                        self.valves.show_status, user_valves.show_status
                    )
                    await self._emit_status(
                        __event_emitter__,
                        show_status,
                        f"Claude-Mem: saved turn to [{project}]",
                        done=True,
                    )
                else:
                    log.debug(
                        "Claude-Mem /api/memory/save returned HTTP %s", resp.status_code
                    )
        except (
            httpx.HTTPError,
            ValidationError,
            TypeError,
            ValueError,
            KeyError,
            AttributeError,
            RuntimeError,
            OSError,
        ) as exc:
            log.warning("Claude-Mem outlet() graceful fallback: %s", exc)

        return body
