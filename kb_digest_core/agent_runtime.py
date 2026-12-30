"""Pluggable agent runtimes & pure-stdlib MCP stdio bridge for `kb_digest_core`.

All runtimes share ONE `ToolRegistry`, ONE `_UnixJSONToolBridge`, and ONE set of
deterministic KB guards — zero duplicated validation/safety logic across runtimes:
  - `pi`        : `pi --mode rpc --no-builtin-tools -e bridge.mjs` (native tool calling)
  - `openai`    : Pure-stdlib OpenAI Chat Completions native `tools` loop
  - `claude`    : `claude -p --tools "" --strict-mcp-config` over stdio MCP bridge
  - `codex`     : `codex exec --ephemeral --ignore-user-config -s read-only` over stdio MCP bridge
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Protocol

from .common import Deferred, Failed, redact
from .config import (
    LLMConfig,
    VALID_AGENT_RUNTIMES,
    ensure_node_in_path,
    resolve_claude_bin,
    resolve_codex_bin,
    resolve_pi_bin,
)
from .llm import (
    ConfiguredLLMClient,
    LLMClient,
    LLMResult,
    USAGE_KEYS,
    _UnixJSONToolBridge,
    _call_claude_cli,
    _call_codex_cli,
    _call_openai_compat,
    _call_pi_rpc,
    _record_stage_usage,
)
from .tool_protocol import ToolCall, ToolExecutionResult, ToolLoopBudgets, ToolRegistry

ToolExecutor = Callable[[str, dict[str, Any]], dict[str, Any]]
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
_OPENAI_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_OPENAI_MAX_RETRIES = 2


def _add_usage_dict(acc: dict[str, int] | None, usage: dict[str, int] | None) -> None:
    if acc is None or not isinstance(usage, dict):
        return
    for k in USAGE_KEYS:
        try:
            acc[k] += int(usage.get(k, 0) or 0)
        except (TypeError, ValueError):
            pass


def _parse_retry_after(headers: Any) -> float | None:
    if headers is None:
        return None
    raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    if raw is None:
        return None
    try:
        val = float(str(raw).strip())
        return val if val >= 0 else None
    except (TypeError, ValueError):
        return None


def _normalize_tool_images(images: Any) -> list[dict[str, Any]]:
    """Convert tool-returned image descriptors into OpenAI `image_url` content parts."""
    if not isinstance(images, list) or not images:
        return []
    parts: list[dict[str, Any]] = []
    for item in images:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            b64 = str(item.get("data_b64") or "").strip()
            if not b64:
                continue
            mime = str(item.get("mime_type") or "image/png").strip() or "image/png"
            url = f"data:{mime};base64,{b64}"
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def _openai_post_json(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    *,
    timeout: float,
    stage: str,
    deadline_mono: float,
    max_retries: int = _OPENAI_MAX_RETRIES,
) -> dict[str, Any]:
    """POST JSON to an OpenAI-compatible endpoint with 429/5xx & transient transport backoff."""
    encoded = json.dumps(body).encode("utf-8")
    for attempt in range(max_retries + 1):
        rem = deadline_mono - time.monotonic()
        if rem <= 1.0:
            raise Failed(f"{stage}:openai-deadline")
        eff_timeout = max(1.0, min(float(timeout), rem))
        req = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                raw_body = resp.read(8 * 1024 * 1024 + 1)
                if len(raw_body) > 8 * 1024 * 1024:
                    raise Failed(f"{stage}:openai-response-too-large")
                return json.loads(raw_body.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_snip = ""
            try:
                err_snip = redact(exc.read(300).decode("utf-8", "replace").strip())[:200]
            except Exception:  # noqa: BLE001
                pass
            if exc.code in _OPENAI_RETRY_STATUSES and attempt < max_retries:
                rem_after = deadline_mono - time.monotonic()
                ra = _parse_retry_after(getattr(exc, "headers", None))
                delay = ra if ra is not None else (0.5 * (2 ** attempt))
                if rem_after > delay + 1.0:
                    exc.close()
                    time.sleep(delay)
                    continue
            exc.close()
            detail = f":{err_snip}" if err_snip else ""
            raise Failed(f"{stage}:openai-http-{exc.code}{detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < max_retries:
                rem_after = deadline_mono - time.monotonic()
                delay = 0.5 * (2 ** attempt)
                if rem_after > delay + 1.0:
                    time.sleep(delay)
                    continue
            raise Failed(f"{stage}:openai-transport:{type(exc).__name__}") from None
    raise Failed(f"{stage}:openai-retries-exhausted")


@dataclass
class AgentRuntimeRun:
    runtime: str
    turns: int
    tool_calls: int
    usage: dict[str, int] = field(default_factory=lambda: {k: 0 for k in USAGE_KEYS})
    final_text: str = ""
    aborted: bool = False
    stop_reason: str = ""
    error_retries: int = 0
    schema_repairs: int = 0


class AgentRuntime(Protocol):
    name: str
    native_tools: bool

    def is_available(self) -> bool:
        ...

    def run_tool_session(
        self,
        *,
        stage: str,
        system_prompt: str,
        initial_message: str,
        tool_schemas: list[dict[str, Any]],
        tool_executor: ToolExecutor,
        max_turns: int = 12,
        deadline_seconds: float = 600.0,
    ) -> AgentRuntimeRun:
        ...

    def complete_json(
        self,
        stage: str,
        system_prompt: str,
        user_message: str,
        *,
        retries: int = 1,
    ) -> LLMResult:
        ...


def _is_exec_available(path_str: str) -> bool:
    if not path_str:
        return False
    if os.path.sep in path_str or (os.path.altsep and os.path.altsep in path_str):
        return os.path.isfile(path_str) and os.access(path_str, os.X_OK)
    return bool(shutil.which(path_str))


def _write_private_json(path: str, payload: dict[str, Any]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)


def _repo_pythonpath() -> str:
    repo_parent = str(Path(__file__).resolve().parents[1])
    cur = os.environ.get("PYTHONPATH", "").strip()
    if not cur:
        return repo_parent
    parts = cur.split(os.pathsep)
    if repo_parent in parts:
        return cur
    return os.pathsep.join([repo_parent, cur])


def _zero_usage() -> dict[str, int]:
    return {k: 0 for k in USAGE_KEYS}


def _add_int_usage(dst: dict[str, int], src: dict[str, Any] | None) -> None:
    if not isinstance(src, dict):
        return
    for k in USAGE_KEYS:
        v = src.get(k)
        if type(v) is int and v >= 0:
            dst[k] += v


def _call_unix_bridge(sock_path: str, token: str, name: str, params: dict[str, Any]) -> dict[str, Any]:
    req = json.dumps({"token": token, "name": name, "params": params}, ensure_ascii=False) + "\n"
    if sock_path.startswith("tcp://"):
        hp = sock_path[len("tcp://") :]
        host, _, port_s = hp.rpartition(":")
        sock_cm = socket.create_connection((host or "127.0.0.1", int(port_s)), timeout=30.0)
    else:
        sock_cm = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    with sock_cm as sock:
        if not sock_path.startswith("tcp://"):
            sock.connect(sock_path)
        sock.sendall(req.encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if b"\n" in chunk:
                break
    raw = b"".join(chunks).split(b"\n", 1)[0]
    if not raw:
        return {"ok": False, "text": f"TOOL ERROR ({name}): empty bridge reply", "isError": True}
    return json.loads(raw.decode("utf-8", errors="replace"))


class _StdioMCPServer:
    """Pure-stdlib JSON-RPC 2.0 MCP server supporting BOTH newline-delimited and Content-Length framing."""

    def __init__(
        self,
        tools: list[dict[str, Any]],
        dispatch_fn: ToolExecutor,
        *,
        server_name: str = "kb-digest-core",
        server_version: str = "0.2.0",
    ):
        self._tools = [
            {
                "name": str(t.get("name") or ""),
                "description": str(t.get("description") or ""),
                "inputSchema": t.get("parameters") or t.get("inputSchema") or {"type": "object", "properties": {}},
            }
            for t in tools
            if isinstance(t, dict) and t.get("name")
        ]
        self._dispatch_fn = dispatch_fn
        self._server_name = server_name
        self._server_version = server_version

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        has_id = "id" in msg and msg.get("id") is not None
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # Notifications carry no id and expect no reply.
        if not has_id:
            return None

        if method == "initialize":
            proto = str(params.get("protocolVersion") or "2024-11-05")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": self._server_name, "version": self._server_version},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self._tools}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            raw_args = params.get("arguments")
            if raw_args is None:
                tool_args: dict[str, Any] = {}
            elif isinstance(raw_args, dict):
                tool_args = raw_args
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"TOOL ERROR ({tool_name}): arguments must be an object"}],
                        "isError": True,
                    },
                }
            try:
                out = self._dispatch_fn(tool_name, tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(out.get("text") or "")}],
                        "isError": bool(out.get("isError", False)),
                    },
                }
            except Exception as exc:  # noqa: BLE001
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"TOOL ERROR ({tool_name}): {type(exc).__name__}: {exc}"}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve(self, inp: BinaryIO, out: BinaryIO) -> None:
        while True:
            line = inp.readline()
            if not line:
                return
            stripped = line.strip()
            if not stripped:
                continue

            if stripped.lower().startswith(b"content-length:"):
                try:
                    length = int(stripped.split(b":", 1)[1].strip())
                except ValueError:
                    continue
                while True:
                    hdr = inp.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                body = inp.read(length)
                if not body:
                    return
                framing = "lsp"
            else:
                body = stripped
                framing = "line"

            try:
                msg = json.loads(body.decode("utf-8"))
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue

            reply = self.handle_message(msg)
            if reply is None:
                continue
            encoded = json.dumps(reply, ensure_ascii=False).encode("utf-8")
            if framing == "lsp":
                out.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded)
            else:
                out.write(encoded + b"\n")
            out.flush()


def run_stdio_mcp_bridge(cfg_path: str) -> int:
    cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
    sock_path = str(cfg["socketPath"])
    token = str(cfg["token"])
    tools = list(cfg.get("tools") or [])

    def _dispatch(name: str, params: dict[str, Any]) -> dict[str, Any]:
        return _call_unix_bridge(sock_path, token, name, params)

    server = _StdioMCPServer(tools, _dispatch)
    server.serve(sys.stdin.buffer, sys.stdout.buffer)
    return 0


class PiNativeAgentRuntime:
    """Native tool-calling runtime powered by `pi --mode rpc --no-builtin-tools -e bridge.mjs`."""

    name = "pi"
    native_tools = True

    def __init__(self, llm: ConfiguredLLMClient):
        self._llm = llm

    def is_available(self) -> bool:
        return _is_exec_available(resolve_pi_bin(self._llm.config.pi_bin))

    def run_tool_session(
        self,
        *,
        stage: str,
        system_prompt: str,
        initial_message: str,
        tool_schemas: list[dict[str, Any]],
        tool_executor: ToolExecutor,
        max_turns: int = 12,
        deadline_seconds: float = 600.0,
    ) -> AgentRuntimeRun:
        res = self._llm.run_native_tool_loop(
            stage=stage,
            system_prompt=system_prompt,
            initial_message=initial_message,
            tool_schemas=tool_schemas,
            tool_executor=tool_executor,
            max_turns=max_turns,
            deadline_seconds=deadline_seconds,
        )
        return AgentRuntimeRun(
            runtime=self.name,
            turns=int(res.get("turns") or 0),
            tool_calls=int(res.get("tool_calls") or 0),
            usage=dict(res.get("usage") or _zero_usage()),
            final_text=str(res.get("final_text") or ""),
            aborted=bool(res.get("aborted")),
            stop_reason=str(res.get("last_stop_reason") or ""),
            error_retries=int(res.get("error_retries") or 0),
        )

    def complete_json(
        self,
        stage: str,
        system_prompt: str,
        user_message: str,
        *,
        retries: int = 1,
    ) -> LLMResult:
        cfg = self._llm.config
        spec = cfg.for_stage(stage, model_override=self._llm.model_override, backend_override="pi-rpc")
        t0 = time.time()
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            try:
                data, usage = _call_pi_rpc(cfg, spec, system_prompt, user_message)
                _record_stage_usage(self._llm.stage_calls, self._llm.stage_usage, stage, usage)
                return LLMResult(data=data, usage=usage, elapsed=round(time.time() - t0, 2), backend=spec.backend, model=spec.model, thinking=spec.thinking)
            except (Failed, OSError, ValueError) as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise Failed(f"{stage}:{last_err}") from None
        raise Failed(f"{stage}:{last_err}")


class _LegacyNativeClientRuntime:
    """Adapter for custom/mock `LLMClient` objects implementing `supports_native_tool_loop` + `run_native_tool_loop`."""

    name = "native-client"
    native_tools = True

    def __init__(self, llm: Any):
        self._llm = llm

    def is_available(self) -> bool:
        return True

    def run_tool_session(
        self,
        *,
        stage: str,
        system_prompt: str,
        initial_message: str,
        tool_schemas: list[dict[str, Any]],
        tool_executor: ToolExecutor,
        max_turns: int = 12,
        deadline_seconds: float = 600.0,
    ) -> AgentRuntimeRun:
        res = self._llm.run_native_tool_loop(
            stage=stage,
            system_prompt=system_prompt,
            initial_message=initial_message,
            tool_schemas=tool_schemas,
            tool_executor=tool_executor,
            max_turns=max_turns,
            deadline_seconds=deadline_seconds,
        )
        return AgentRuntimeRun(
            runtime=self.name,
            turns=int(res.get("turns") or 0),
            tool_calls=int(res.get("tool_calls") or 0),
            usage=dict(res.get("usage") or _zero_usage()),
            final_text=str(res.get("final_text") or ""),
            aborted=bool(res.get("aborted")),
            stop_reason=str(res.get("last_stop_reason") or ""),
            error_retries=int(res.get("error_retries") or 0),
        )

    def complete_json(
        self,
        stage: str,
        system_prompt: str,
        user_message: str,
        *,
        retries: int = 1,
    ) -> LLMResult:
        return self._llm.complete_json(stage, system_prompt, user_message, retries=retries)


class OpenAINativeAgentRuntime:
    """Pure-stdlib OpenAI Chat Completions native `tools` loop (zero third-party deps)."""

    name = "openai"
    native_tools = True

    def __init__(self, llm: ConfiguredLLMClient):
        self._llm = llm

    def is_available(self) -> bool:
        cfg = self._llm.config
        if os.environ.get(cfg.openai_api_key_env, "").strip():
            return True
        base = cfg.openai_base_url.rstrip("/")
        return bool(base and base != DEFAULT_OPENAI_BASE_URL)

    def _build_request(self, stage: str, system_prompt: str, initial_message: str, tool_schemas: list[dict[str, Any]]):
        cfg = self._llm.config
        spec = cfg.for_stage(stage, model_override=self._llm.model_override, backend_override="openai-compat")
        api_key = os.environ.get(cfg.openai_api_key_env, "").strip()
        base = cfg.openai_base_url.rstrip("/")
        url = f"{base}/chat/completions"
        headers = {"Content-Type": "application/json", **cfg.extra_headers}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        tools_payload = [
            {
                "type": "function",
                "function": {
                    "name": str(ts.get("name") or ""),
                    "description": str(ts.get("description") or ""),
                    "parameters": ts.get("parameters") or {"type": "object", "properties": {}},
                },
            }
            for ts in tool_schemas
        ]
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": initial_message},
        ]
        return cfg, spec, url, headers, tools_payload, messages

    def _turn_body(self, cfg: LLMConfig, spec: Any, messages: list[dict[str, Any]], tools_payload: list[dict[str, Any]]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": spec.model,
            "messages": messages,
            "tools": tools_payload,
            "tool_choice": "auto",
        }
        if cfg.openai_send_reasoning_effort and spec.thinking != "off":
            effort_map = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "high"}
            body["reasoning_effort"] = effort_map.get(spec.thinking, "low")
        return body

    def _record_openai_turn(self, stage: str, payload: dict[str, Any], total_usage: dict[str, int]) -> tuple[dict[str, Any], str]:
        choices = payload.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise Failed(f"{stage}:openai-empty-choices")
        choice = choices[0]
        msg = choice.get("message") or {}
        stop_reason = str(choice.get("finish_reason") or "")
        u = payload.get("usage") or {}
        prompt_details = u.get("prompt_tokens_details") or {}
        turn_usage = {
            "input": int(u.get("prompt_tokens") or 0),
            "output": int(u.get("completion_tokens") or 0),
            "cacheRead": int(prompt_details.get("cached_tokens") or 0),
            "cacheWrite": 0,
        }
        _add_int_usage(total_usage, turn_usage)
        _record_stage_usage(self._llm.stage_calls, self._llm.stage_usage, stage, turn_usage)
        return msg, stop_reason

    def run_tool_session(
        self,
        *,
        stage: str,
        system_prompt: str,
        initial_message: str,
        tool_schemas: list[dict[str, Any]],
        tool_executor: ToolExecutor,
        max_turns: int = 12,
        deadline_seconds: float = 600.0,
    ) -> AgentRuntimeRun:
        cfg, spec, url, headers, tools_payload, messages = self._build_request(stage, system_prompt, initial_message, tool_schemas)
        deadline_mono = time.monotonic() + max(5.0, float(deadline_seconds))
        total_usage = _zero_usage()
        turns = 0
        tool_calls_count = 0
        schema_repairs = 0
        final_text = ""
        aborted = False
        stop_reason = ""

        for _ in range(max(1, int(max_turns))):
            rem = deadline_mono - time.monotonic()
            if rem <= 1.0:
                aborted = True
                stop_reason = "deadline"
                break
            body = self._turn_body(cfg, spec, messages, tools_payload)
            payload = _openai_post_json(
                url, body, headers, timeout=float(spec.timeout), stage=stage, deadline_mono=deadline_mono
            )
            msg, stop_reason = self._record_openai_turn(stage, payload, total_usage)
            turns += 1

            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                final_text = content.strip()
            raw_tcs = msg.get("tool_calls") or []
            if not raw_tcs:
                break

            assistant_entry: dict[str, Any] = {"role": "assistant", "tool_calls": raw_tcs}
            if content is not None:
                assistant_entry["content"] = content
            messages.append(assistant_entry)

            terminated = False
            pending_visuals: list[dict[str, Any]] = []
            for tc in raw_tcs:
                if not isinstance(tc, dict):
                    continue
                tc_id = str(tc.get("id") or f"call_{tool_calls_count + 1}")
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                fn_name = str(fn.get("name") or "")
                raw_args = fn.get("arguments")
                tool_calls_count += 1
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    if parsed_args is None:
                        parsed_args = {}
                    if not isinstance(parsed_args, dict):
                        raise ValueError("arguments must be a JSON object")
                except ValueError as exc:
                    schema_repairs += 1
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": f"SCHEMA ERROR ({fn_name}): invalid JSON arguments ({exc}); retry with a valid JSON object.",
                    })
                    continue

                out = tool_executor(fn_name, parsed_args)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": str(out.get("text") or ""),
                })
                img_parts = _normalize_tool_images(out.get("images"))
                if img_parts:
                    pending_visuals.append({
                        "role": "user",
                        "content": [{"type": "text", "text": f"[Visual observation from tool {fn_name}]"}, *img_parts],
                    })
                if out.get("terminate"):
                    terminated = True
                    break

            if not terminated and pending_visuals:
                messages.extend(pending_visuals)
            if terminated:
                break

        return AgentRuntimeRun(
            runtime=self.name,
            turns=turns,
            tool_calls=tool_calls_count,
            usage=total_usage,
            final_text=final_text,
            aborted=aborted,
            stop_reason=stop_reason,
            schema_repairs=schema_repairs,
        )

    async def arun_tool_session(
        self,
        *,
        stage: str,
        system_prompt: str,
        initial_message: str,
        tool_schemas: list[dict[str, Any]],
        tool_executor: Callable[[str, dict[str, Any]], Any],
        max_turns: int = 12,
        deadline_seconds: float = 600.0,
    ) -> AgentRuntimeRun:
        cfg, spec, url, headers, tools_payload, messages = self._build_request(stage, system_prompt, initial_message, tool_schemas)
        deadline_mono = time.monotonic() + max(5.0, float(deadline_seconds))
        total_usage = _zero_usage()
        turns = 0
        tool_calls_count = 0
        schema_repairs = 0
        final_text = ""
        aborted = False
        stop_reason = ""

        for _ in range(max(1, int(max_turns))):
            rem = deadline_mono - time.monotonic()
            if rem <= 1.0:
                aborted = True
                stop_reason = "deadline"
                break
            body = self._turn_body(cfg, spec, messages, tools_payload)
            payload = await asyncio.to_thread(
                _openai_post_json,
                url,
                body,
                headers,
                timeout=float(spec.timeout),
                stage=stage,
                deadline_mono=deadline_mono,
            )
            msg, stop_reason = self._record_openai_turn(stage, payload, total_usage)
            turns += 1

            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                final_text = content.strip()
            raw_tcs = msg.get("tool_calls") or []
            if not raw_tcs:
                break

            assistant_entry: dict[str, Any] = {"role": "assistant", "tool_calls": raw_tcs}
            if content is not None:
                assistant_entry["content"] = content
            messages.append(assistant_entry)

            terminated = False
            pending_visuals: list[dict[str, Any]] = []
            for tc in raw_tcs:
                if not isinstance(tc, dict):
                    continue
                tc_id = str(tc.get("id") or f"call_{tool_calls_count + 1}")
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                fn_name = str(fn.get("name") or "")
                raw_args = fn.get("arguments")
                tool_calls_count += 1
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    if parsed_args is None:
                        parsed_args = {}
                    if not isinstance(parsed_args, dict):
                        raise ValueError("arguments must be a JSON object")
                except ValueError as exc:
                    schema_repairs += 1
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": f"SCHEMA ERROR ({fn_name}): invalid JSON arguments ({exc}); retry with a valid JSON object.",
                    })
                    continue

                maybe_out = tool_executor(fn_name, parsed_args)
                out = await maybe_out if inspect.isawaitable(maybe_out) else maybe_out
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": str(out.get("text") or ""),
                })
                img_parts = _normalize_tool_images(out.get("images"))
                if img_parts:
                    pending_visuals.append({
                        "role": "user",
                        "content": [{"type": "text", "text": f"[Visual observation from tool {fn_name}]"}, *img_parts],
                    })
                if out.get("terminate"):
                    terminated = True
                    break

            if not terminated and pending_visuals:
                messages.extend(pending_visuals)
            if terminated:
                break

        return AgentRuntimeRun(
            runtime=self.name,
            turns=turns,
            tool_calls=tool_calls_count,
            usage=total_usage,
            final_text=final_text,
            aborted=aborted,
            stop_reason=stop_reason,
            schema_repairs=schema_repairs,
        )

    def complete_json(
        self,
        stage: str,
        system_prompt: str,
        user_message: str,
        *,
        retries: int = 1,
    ) -> LLMResult:
        cfg = self._llm.config
        spec = cfg.for_stage(stage, model_override=self._llm.model_override, backend_override="openai-compat")
        t0 = time.time()
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            try:
                data, usage = _call_openai_compat(cfg, spec, system_prompt, user_message)
                _record_stage_usage(self._llm.stage_calls, self._llm.stage_usage, stage, usage)
                return LLMResult(data=data, usage=usage, elapsed=round(time.time() - t0, 2), backend=spec.backend, model=spec.model, thinking=spec.thinking)
            except (Failed, OSError, ValueError) as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                raise Failed(f"{stage}:{last_err}") from None
        raise Failed(f"{stage}:{last_err}")

    async def acomplete_json(
        self,
        stage: str,
        system_prompt: str,
        user_message: str,
        *,
        retries: int = 1,
    ) -> LLMResult:
        return await asyncio.to_thread(self.complete_json, stage, system_prompt, user_message, retries=retries)


class ClaudeCodeAgentRuntime:
    """Isolated Claude Code CLI runtime bridged exclusively to `kb_digest_core` tools via stdio MCP."""

    name = "claude"
    native_tools = True

    def __init__(self, llm: ConfiguredLLMClient):
        self._llm = llm

    def is_available(self) -> bool:
        return _is_exec_available(resolve_claude_bin(self._llm.config.claude_bin))

    def run_tool_session(
        self,
        *,
        stage: str,
        system_prompt: str,
        initial_message: str,
        tool_schemas: list[dict[str, Any]],
        tool_executor: ToolExecutor,
        max_turns: int = 12,
        deadline_seconds: float = 600.0,
    ) -> AgentRuntimeRun:
        cfg = self._llm.config
        spec = cfg.for_stage(stage, model_override=self._llm.model_override, backend_override="claude-cli")
        claude_bin = resolve_claude_bin(cfg.claude_bin)
        if not _is_exec_available(claude_bin):
            raise Deferred("agent-runtime-unavailable:claude")

        tool_calls_count = 0
        terminated_flag = False

        def _counting_exec(name: str, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal tool_calls_count, terminated_flag
            tool_calls_count += 1
            out = tool_executor(name, params)
            if out.get("terminate"):
                terminated_flag = True
            return out

        bridge = _UnixJSONToolBridge(_counting_exec)
        py_path = _repo_pythonpath()
        try:
            bridge_cfg_path = os.path.join(bridge.sock_dir, "mcp_bridge_cfg.json")
            mcp_cfg_path = os.path.join(bridge.sock_dir, "mcp_config.json")
            _write_private_json(bridge_cfg_path, {
                "socketPath": bridge.sock_path,
                "token": bridge.token,
                "tools": tool_schemas,
            })
            _write_private_json(mcp_cfg_path, {
                "mcpServers": {
                    "kb_digest": {
                        "command": sys.executable,
                        "args": ["-B", "-m", "kb_digest_core.agent_runtime", "--mcp-bridge", bridge_cfg_path],
                        "env": {"PYTHONPATH": py_path},
                    }
                }
            })
            allowed_mcp = ",".join(
                f"mcp__kb_digest__{t['name']}"
                for t in tool_schemas
                if isinstance(t, dict) and t.get("name")
            )
            args = [
                claude_bin,
                "-p",
                "--no-session-persistence",
                "--output-format", "json",
                "--tools", "",
                "--strict-mcp-config",
                "--mcp-config", mcp_cfg_path,
                "--setting-sources", "",
                "--permission-mode", "dontAsk",
                "--system-prompt", system_prompt,
                "--model", spec.model,
            ]
            if allowed_mcp:
                args.extend(["--allowedTools", allowed_mcp])
            if spec.thinking in ("low", "medium", "high", "xhigh"):
                args.extend(["--effort", spec.thinking])
            env = {**ensure_node_in_path(), "PYTHONPATH": py_path}
            with tempfile.TemporaryDirectory(prefix="kbd-claude-") as empty_cwd:
                try:
                    proc = subprocess.run(
                        args,
                        input=initial_message.encode("utf-8"),
                        capture_output=True,
                        timeout=max(5.0, float(deadline_seconds)),
                        cwd=empty_cwd,
                        env=env,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    raise Failed(f"{stage}:claude-runtime-timeout") from None
                except OSError as exc:
                    raise Failed(f"{stage}:claude-runtime-exec:{type(exc).__name__}") from None
        finally:
            bridge.close()

        if proc.returncode != 0 and not terminated_flag:
            err_raw = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip()
            err_snip = redact(err_raw)[:240]
            detail = f":{err_snip}" if err_snip else ""
            raise Failed(f"{stage}:claude-runtime-exit-{proc.returncode}{detail}")

        usage = _zero_usage()
        turns = 0
        final_text = ""
        stdout_text = proc.stdout.decode("utf-8", "replace").strip()
        if stdout_text:
            try:
                outer = json.loads(stdout_text)
            except ValueError:
                outer = None
            if isinstance(outer, dict):
                final_text = str(outer.get("result") or "")
                turns = int(outer.get("num_turns") or 0)
                u = outer.get("usage") if isinstance(outer.get("usage"), dict) else {}
                usage = {
                    "input": int(u.get("input_tokens") or 0),
                    "output": int(u.get("output_tokens") or 0),
                    "cacheRead": int(u.get("cache_read_input_tokens") or 0),
                    "cacheWrite": int(u.get("cache_creation_input_tokens") or 0),
                }
        _record_stage_usage(self._llm.stage_calls, self._llm.stage_usage, stage, usage)
        return AgentRuntimeRun(
            runtime=self.name,
            turns=turns or (1 if tool_calls_count or final_text else 0),
            tool_calls=tool_calls_count,
            usage=usage,
            final_text=final_text,
            stop_reason="finish" if terminated_flag else "stop",
        )

    def complete_json(
        self,
        stage: str,
        system_prompt: str,
        user_message: str,
        *,
        retries: int = 1,
    ) -> LLMResult:
        cfg = self._llm.config
        spec = cfg.for_stage(stage, model_override=self._llm.model_override, backend_override="claude-cli")
        t0 = time.time()
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            try:
                data, usage = _call_claude_cli(cfg, spec, system_prompt, user_message)
                _record_stage_usage(self._llm.stage_calls, self._llm.stage_usage, stage, usage)
                return LLMResult(data=data, usage=usage, elapsed=round(time.time() - t0, 2), backend=spec.backend, model=spec.model, thinking=spec.thinking)
            except (Failed, OSError, ValueError) as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise Failed(f"{stage}:{last_err}") from None
        raise Failed(f"{stage}:{last_err}")


class CodexCLIAgentRuntime:
    """Isolated Codex CLI runtime bridged exclusively to `kb_digest_core` tools via stdio MCP."""

    name = "codex"
    native_tools = True

    def __init__(self, llm: ConfiguredLLMClient):
        self._llm = llm

    def is_available(self) -> bool:
        return _is_exec_available(resolve_codex_bin(self._llm.config.codex_bin))

    def run_tool_session(
        self,
        *,
        stage: str,
        system_prompt: str,
        initial_message: str,
        tool_schemas: list[dict[str, Any]],
        tool_executor: ToolExecutor,
        max_turns: int = 12,
        deadline_seconds: float = 600.0,
    ) -> AgentRuntimeRun:
        del max_turns  # Codex exec does not expose a native --max-turns flag; deadline & tool guards bound execution
        cfg = self._llm.config
        raw = cfg.stages.get(stage) or {}
        model = (self._llm.model_override or raw.get("model") or cfg.default_model or "").strip()
        codex_bin = resolve_codex_bin(cfg.codex_bin)
        if not _is_exec_available(codex_bin):
            raise Deferred("agent-runtime-unavailable:codex")

        tool_calls_count = 0
        terminated_flag = False

        def _counting_exec(name: str, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal tool_calls_count, terminated_flag
            tool_calls_count += 1
            out = tool_executor(name, params)
            if out.get("terminate"):
                terminated_flag = True
            return out

        bridge = _UnixJSONToolBridge(_counting_exec)
        py_path = _repo_pythonpath()
        try:
            bridge_cfg_path = os.path.join(bridge.sock_dir, "mcp_bridge_cfg.json")
            _write_private_json(bridge_cfg_path, {
                "socketPath": bridge.sock_path,
                "token": bridge.token,
                "tools": tool_schemas,
            })
            with tempfile.TemporaryDirectory(prefix="kbd-codex-") as empty_cwd:
                last_msg_path = os.path.join(empty_cwd, "last_message.txt")
                args = [
                    codex_bin,
                    "exec",
                    "--ephemeral",
                    "--ignore-rules",
                    "--skip-git-repo-check",
                    "-s", "read-only",
                    "-C", empty_cwd,
                    "--json",
                    "-o", last_msg_path,
                ]
                if model:
                    args.extend(["-m", model])
                mcp_args_json = json.dumps(["-B", "-m", "kb_digest_core.agent_runtime", "--mcp-bridge", bridge_cfg_path])
                mcp_table = (
                    f"mcp_servers={{kb_digest = {{command = {json.dumps(sys.executable)}, "
                    f"args = {mcp_args_json}, env = {{PYTHONPATH = {json.dumps(py_path)}}}}}}}"
                )
                args.extend(["-c", mcp_table])
                combined_prompt = f"{system_prompt}\n\n{initial_message}"
                env = {**ensure_node_in_path(), "PYTHONPATH": py_path}
                try:
                    proc = subprocess.run(
                        args,
                        input=combined_prompt.encode("utf-8"),
                        capture_output=True,
                        timeout=max(5.0, float(deadline_seconds)),
                        cwd=empty_cwd,
                        env=env,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    raise Failed(f"{stage}:codex-runtime-timeout") from None
                except OSError as exc:
                    raise Failed(f"{stage}:codex-runtime-exec:{type(exc).__name__}") from None
                final_text = ""
                if os.path.isfile(last_msg_path):
                    final_text = Path(last_msg_path).read_text(encoding="utf-8", errors="replace").strip()
        finally:
            bridge.close()

        if proc.returncode != 0 and not terminated_flag:
            err_raw = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip()
            err_snip = redact(err_raw)[:240]
            detail = f":{err_snip}" if err_snip else ""
            raise Failed(f"{stage}:codex-runtime-exit-{proc.returncode}{detail}")

        usage = _zero_usage()
        turns = 0
        for line in proc.stdout.decode("utf-8", "replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            etype = str(ev.get("type") or "")
            if etype == "turn.completed":
                turns += 1
                u = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
                usage["input"] += int(u.get("input_tokens") or 0)
                usage["output"] += int(u.get("output_tokens") or 0)
                usage["cacheRead"] += int(u.get("cached_input_tokens") or u.get("cache_read_input_tokens") or 0)
                usage["cacheWrite"] += int(u.get("cache_creation_input_tokens") or 0)
            elif etype in ("item.completed", "message") and not final_text:
                item = ev.get("item") if isinstance(ev.get("item"), dict) else ev
                if item.get("type") in ("agent_message", "message") and isinstance(item.get("text"), str):
                    final_text = item["text"].strip()
        _record_stage_usage(self._llm.stage_calls, self._llm.stage_usage, stage, usage)
        return AgentRuntimeRun(
            runtime=self.name,
            turns=turns or (1 if tool_calls_count or final_text else 0),
            tool_calls=tool_calls_count,
            usage=usage,
            final_text=final_text,
            stop_reason="finish" if terminated_flag else "stop",
        )

    def complete_json(
        self,
        stage: str,
        system_prompt: str,
        user_message: str,
        *,
        retries: int = 1,
    ) -> LLMResult:
        cfg = self._llm.config
        spec = cfg.for_stage(stage, model_override=self._llm.model_override, backend_override="codex-cli")
        t0 = time.time()
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            try:
                data, usage = _call_codex_cli(cfg, spec, system_prompt, user_message)
                _record_stage_usage(self._llm.stage_calls, self._llm.stage_usage, stage, usage)
                return LLMResult(data=data, usage=usage, elapsed=round(time.time() - t0, 2), backend=spec.backend, model=spec.model, thinking=spec.thinking)
            except (Failed, OSError, ValueError) as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise Failed(f"{stage}:{last_err}") from None
        raise Failed(f"{stage}:{last_err}")


def detect_available_runtimes(cfg: LLMConfig) -> dict[str, dict[str, Any]]:
    """Probe available native agent runtimes safely (NEVER reads or returns secret values)."""
    pi_bin = resolve_pi_bin(cfg.pi_bin)
    claude_bin = resolve_claude_bin(cfg.claude_bin)
    codex_bin = resolve_codex_bin(cfg.codex_bin)
    api_key_env_set = bool(os.environ.get(cfg.openai_api_key_env, "").strip())
    base = cfg.openai_base_url.rstrip("/")
    custom_endpoint = bool(base and base != DEFAULT_OPENAI_BASE_URL)
    return {
        "pi": {"available": _is_exec_available(pi_bin), "bin": pi_bin, "native_tools": True},
        "claude": {"available": _is_exec_available(claude_bin), "bin": claude_bin, "native_tools": True},
        "codex": {"available": _is_exec_available(codex_bin), "bin": codex_bin, "native_tools": True},
        "openai": {
            "available": api_key_env_set or custom_endpoint,
            "base_url": base,
            "api_key_env": cfg.openai_api_key_env,
            "api_key_env_set": api_key_env_set,
            "native_tools": True,
        },
    }


def resolve_agent_runtime(
    llm: LLMClient,
    stage: str,
    requested: str | AgentRuntime = "auto",
) -> AgentRuntime:
    """Resolve a native `AgentRuntime` for tool-calling sessions (`json-loop` retired)."""
    if not isinstance(requested, str):
        if callable(getattr(requested, "run_tool_session", None)) or callable(getattr(requested, "arun_tool_session", None)):
            return requested
        raise Deferred(f"invalid-agent-runtime:{requested!r}")

    req = requested.strip() or "auto"
    if req not in VALID_AGENT_RUNTIMES:
        raise Deferred(f"unsupported-agent-runtime:{req}")

    if not isinstance(llm, ConfiguredLLMClient):
        if callable(getattr(llm, "run_tool_session", None)) or callable(getattr(llm, "arun_tool_session", None)):
            return llm  # type: ignore[return-value]
        if req == "auto" and callable(getattr(llm, "supports_native_tool_loop", None)) and bool(llm.supports_native_tool_loop(stage)):
            return _LegacyNativeClientRuntime(llm)
        raise Deferred("agent-runtime-requires-native-runtime")

    factory_map: dict[str, Callable[[ConfiguredLLMClient], AgentRuntime]] = {
        "pi": PiNativeAgentRuntime,
        "openai": OpenAINativeAgentRuntime,
        "claude": ClaudeCodeAgentRuntime,
        "codex": CodexCLIAgentRuntime,
    }
    if req == "auto":
        spec = llm.config.for_stage(stage, model_override=llm.model_override, backend_override=llm.backend_override)
        backend_to_rt = {
            "pi-rpc": "pi",
            "openai-compat": "openai",
            "claude-cli": "claude",
            "codex-cli": "codex",
        }
        target_name = backend_to_rt.get(spec.backend)
        if not target_name:
            raise Deferred(f"unsupported-llm-backend:{spec.backend}")
        rt = factory_map[target_name](llm)
        if not rt.is_available():
            raise Deferred(f"agent-runtime-unavailable:{target_name}")
        return rt

    rt = factory_map[req](llm)
    if not rt.is_available():
        raise Deferred(f"agent-runtime-unavailable:{req}")
    return rt


@dataclass
class UnifiedToolSessionResult:
    runtime: str
    native_tools: bool
    finished: bool
    finish_payload: dict[str, Any] = field(default_factory=dict)
    final_text: str = ""
    steps: int = 0
    schema_repairs: int = 0
    stop_reason: str = "finish"
    aborted: bool = False
    usage: dict[str, int] = field(default_factory=lambda: {k: 0 for k in USAGE_KEYS})
    session_reused: bool = False
    llm_calls: int = 0


class _NativeDispatchState:
    """Shared validation, logging, noop-streak, image forwarding, and phase-switch state for sync & async sessions."""

    def __init__(
        self,
        *,
        registry: ToolRegistry | Callable[[], ToolRegistry],
        phase: int,
        phase_getter: Callable[[], int] | None,
        noop_cap: int,
        actions_log: list[dict[str, Any]],
        invalid_detail_override: str | Callable[[], str | None] | None,
        on_native_tool_complete: Callable[[int, int], tuple[str | None, bool, str | None]] | None,
    ):
        self.registry = registry
        self.phase = phase
        self.phase_getter = phase_getter
        self.noop_cap = max(3, noop_cap)
        self.log = actions_log
        self.invalid_detail_override = invalid_detail_override
        self.on_native_tool_complete = on_native_tool_complete
        self.noop_streak = 0
        self.noop_hit = False
        self.finished = False
        self.finish_payload: dict[str, Any] = {}
        self.schema_repairs = 0
        self.forced_stop_reason: str | None = None
        self.call_seq = 0

    def validate(self, tool_name: str, raw_params: dict[str, Any]) -> tuple[ToolCall | None, int, float, dict[str, Any] | None]:
        self.call_seq += 1
        t_call = time.monotonic()
        cur_phase = self.phase_getter() if self.phase_getter is not None else self.phase
        cur_reg = self.registry() if callable(self.registry) else self.registry
        clean_params = {k: v for k, v in (raw_params or {}).items() if k != "action"}
        parsed = cur_reg.parse_turn({"action": tool_name, **clean_params}, max_actions=1)
        if not parsed.ok:
            self.schema_repairs += 1
            self.noop_streak += 1
            self.noop_hit = self.noop_streak >= self.noop_cap
            err_txt = f"SCHEMA VALIDATION ERROR ({tool_name}): {'; '.join(parsed.errors)}"
            det_ovr = self.invalid_detail_override() if callable(self.invalid_detail_override) else self.invalid_detail_override
            self.log.append({
                "phase": cur_phase,
                "step": self.call_seq,
                "action": tool_name,
                "latency_ms": round((time.monotonic() - t_call) * 1000.0, 1),
                "detail": det_ovr if det_ovr is not None else "schema_error",
            })
            return None, cur_phase, t_call, {
                "text": err_txt,
                "isError": True,
                "terminate": self.noop_hit,
                "details": {"tool": tool_name, "schema_error": True},
            }
        return parsed.calls[0], cur_phase, t_call, None

    def finalize(self, tool_name: str, call: ToolCall, cur_phase: int, t_call: float, exec_res: ToolExecutionResult) -> dict[str, Any]:
        self.log.append({
            "phase": cur_phase,
            "step": self.call_seq,
            "action": tool_name,
            "latency_ms": round((time.monotonic() - t_call) * 1000.0, 1),
            "detail": exec_res.detail,
        })
        if exec_res.is_finish:
            self.finished = True
            self.finish_payload = (
                exec_res.finish_payload if exec_res.finish_payload is not None else dict(call.raw)
            )
            return {
                "text": exec_res.observation or "Finished. Stop immediately and do not call any more tools.",
                "isError": False,
                "terminate": True,
                "details": {"tool": tool_name, "detail": exec_res.detail},
            }

        if exec_res.progress_delta > 0:
            self.noop_streak = 0
        else:
            self.noop_streak += 1
            if self.noop_streak >= self.noop_cap:
                self.noop_hit = True

        obs_text = exec_res.observation
        force_terminate = False
        if self.on_native_tool_complete is not None:
            extra_obs, should_stop, stop_lbl = self.on_native_tool_complete(self.call_seq, self.noop_streak)
            if extra_obs:
                obs_text = f"{obs_text}\n\n{extra_obs}" if obs_text else extra_obs
                self.noop_streak = 0
                self.noop_hit = False
            if should_stop:
                force_terminate = True
                if stop_lbl:
                    self.forced_stop_reason = stop_lbl

        out: dict[str, Any] = {
            "text": obs_text,
            "isError": exec_res.progress_delta == 0 and obs_text.startswith("ERROR"),
            "terminate": self.noop_hit or force_terminate,
            "details": {"tool": tool_name, "detail": exec_res.detail},
        }
        if exec_res.images:
            out["images"] = list(exec_res.images)
        return out

    def build_result(
        self,
        rt_name: str,
        stage: str,
        native_res: AgentRuntimeRun,
        budgets: ToolLoopBudgets,
        usage_acc: dict[str, int] | None,
        calls_made: list[str] | None,
    ) -> UnifiedToolSessionResult:
        local_usage = _zero_usage()
        _add_usage_dict(local_usage, native_res.usage)
        _add_usage_dict(usage_acc, native_res.usage)
        turns = int(native_res.turns or 0)
        if calls_made is not None and turns > 0:
            calls_made.extend([stage] * turns)
        total_repairs = self.schema_repairs + int(native_res.schema_repairs or 0)
        if self.forced_stop_reason:
            stop_reason = self.forced_stop_reason
        elif self.finished:
            stop_reason = "finish"
        elif native_res.aborted:
            stop_reason = "deadline"
        elif self.noop_hit:
            stop_reason = "noop_streak"
        elif turns >= budgets.max_steps:
            stop_reason = "step_cap"
        else:
            stop_reason = "finish"
        return UnifiedToolSessionResult(
            runtime=rt_name,
            native_tools=True,
            finished=self.finished,
            finish_payload=self.finish_payload,
            final_text=str(native_res.final_text or ""),
            steps=turns,
            schema_repairs=total_repairs,
            stop_reason=stop_reason,
            aborted=bool(native_res.aborted),
            usage=local_usage,
            session_reused=False,
            llm_calls=turns,
        )


def run_agent_tool_session(
    *,
    llm: LLMClient,
    stage: str,
    registry: ToolRegistry | Callable[[], ToolRegistry],
    system_prompt: str | Callable[[bool], str],
    initial_message: str | Callable[[bool], str],
    handler: Callable[[ToolCall, int], ToolExecutionResult],
    budgets: ToolLoopBudgets,
    runtime: str | AgentRuntime = "auto",
    deadline: float | None = None,
    phase: int = 1,
    phase_getter: Callable[[], int] | None = None,
    usage_acc: dict[str, int] | None = None,
    calls_made: list[str] | None = None,
    actions_log: list[dict[str, Any]] | None = None,
    invalid_detail_override: str | Callable[[], str | None] | None = None,
    on_native_tool_complete: Callable[[int, int], tuple[str | None, bool, str | None]] | None = None,
) -> UnifiedToolSessionResult:
    """Run one bounded native tool-calling session on any `AgentRuntime`."""
    rt = resolve_agent_runtime(llm, stage, runtime)
    sys_prompt = system_prompt(True) if callable(system_prompt) else system_prompt
    init_msg = initial_message(True) if callable(initial_message) else initial_message
    eff_deadline_secs = (
        max(5.0, float(deadline - time.monotonic()))
        if deadline is not None
        else max(5.0, float(budgets.deadline_seconds))
    )
    init_reg = registry() if callable(registry) else registry
    tool_schemas = init_reg.render_json_schemas()
    state = _NativeDispatchState(
        registry=registry,
        phase=phase,
        phase_getter=phase_getter,
        noop_cap=budgets.max_noop_streak,
        actions_log=actions_log if actions_log is not None else [],
        invalid_detail_override=invalid_detail_override,
        on_native_tool_complete=on_native_tool_complete,
    )

    def _native_dispatch(tool_name: str, raw_params: dict[str, Any]) -> dict[str, Any]:
        call, cur_phase, t_call, err_out = state.validate(tool_name, raw_params)
        if err_out is not None or call is None:
            return err_out or {"text": "SCHEMA VALIDATION ERROR", "isError": True, "terminate": True}
        exec_res = handler(call, state.call_seq)
        return state.finalize(tool_name, call, cur_phase, t_call, exec_res)

    native_res = rt.run_tool_session(
        stage=stage,
        system_prompt=sys_prompt,
        initial_message=init_msg,
        tool_schemas=tool_schemas,
        tool_executor=_native_dispatch,
        max_turns=budgets.max_steps,
        deadline_seconds=eff_deadline_secs,
    )
    return state.build_result(rt.name, stage, native_res, budgets, usage_acc, calls_made)


async def arun_agent_tool_session(
    *,
    llm: LLMClient,
    stage: str,
    registry: ToolRegistry | Callable[[], ToolRegistry],
    system_prompt: str | Callable[[bool], str],
    initial_message: str | Callable[[bool], str],
    handler: Callable[[ToolCall, int], Any],
    budgets: ToolLoopBudgets,
    runtime: str | AgentRuntime = "auto",
    deadline: float | None = None,
    phase: int = 1,
    phase_getter: Callable[[], int] | None = None,
    usage_acc: dict[str, int] | None = None,
    calls_made: list[str] | None = None,
    actions_log: list[dict[str, Any]] | None = None,
    invalid_detail_override: str | Callable[[], str | None] | None = None,
    on_native_tool_complete: Callable[[int, int], tuple[str | None, bool, str | None]] | None = None,
) -> UnifiedToolSessionResult:
    """Async counterpart of `run_agent_tool_session` supporting async runtimes & async tool handlers."""
    rt = resolve_agent_runtime(llm, stage, runtime)
    sys_prompt = system_prompt(True) if callable(system_prompt) else system_prompt
    init_msg = initial_message(True) if callable(initial_message) else initial_message
    eff_deadline_secs = (
        max(5.0, float(deadline - time.monotonic()))
        if deadline is not None
        else max(5.0, float(budgets.deadline_seconds))
    )
    init_reg = registry() if callable(registry) else registry
    tool_schemas = init_reg.render_json_schemas()
    state = _NativeDispatchState(
        registry=registry,
        phase=phase,
        phase_getter=phase_getter,
        noop_cap=budgets.max_noop_streak,
        actions_log=actions_log if actions_log is not None else [],
        invalid_detail_override=invalid_detail_override,
        on_native_tool_complete=on_native_tool_complete,
    )

    arun = getattr(rt, "arun_tool_session", None)
    if callable(arun):
        async def _async_dispatch(tool_name: str, raw_params: dict[str, Any]) -> dict[str, Any]:
            call, cur_phase, t_call, err_out = state.validate(tool_name, raw_params)
            if err_out is not None or call is None:
                return err_out or {"text": "SCHEMA VALIDATION ERROR", "isError": True, "terminate": True}
            maybe_res = handler(call, state.call_seq)
            exec_res = await maybe_res if inspect.isawaitable(maybe_res) else maybe_res
            return state.finalize(tool_name, call, cur_phase, t_call, exec_res)

        native_res = await arun(
            stage=stage,
            system_prompt=sys_prompt,
            initial_message=init_msg,
            tool_schemas=tool_schemas,
            tool_executor=_async_dispatch,
            max_turns=budgets.max_steps,
            deadline_seconds=eff_deadline_secs,
        )
        return state.build_result(rt.name, stage, native_res, budgets, usage_acc, calls_made)

    loop = asyncio.get_running_loop()

    def _sync_dispatch(tool_name: str, raw_params: dict[str, Any]) -> dict[str, Any]:
        call, cur_phase, t_call, err_out = state.validate(tool_name, raw_params)
        if err_out is not None or call is None:
            return err_out or {"text": "SCHEMA VALIDATION ERROR", "isError": True, "terminate": True}
        maybe_res = handler(call, state.call_seq)
        if inspect.isawaitable(maybe_res):
            exec_res = asyncio.run_coroutine_threadsafe(maybe_res, loop).result()
        else:
            exec_res = maybe_res
        return state.finalize(tool_name, call, cur_phase, t_call, exec_res)

    native_res = await asyncio.to_thread(
        rt.run_tool_session,
        stage=stage,
        system_prompt=sys_prompt,
        initial_message=init_msg,
        tool_schemas=tool_schemas,
        tool_executor=_sync_dispatch,
        max_turns=budgets.max_steps,
        deadline_seconds=eff_deadline_secs,
    )
    return state.build_result(rt.name, stage, native_res, budgets, usage_acc, calls_made)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kb_digest_core.agent_runtime")
    parser.add_argument("--mcp-bridge", required=True, help="Path to 0600 MCP bridge config JSON")
    args = parser.parse_args(argv)
    return run_stdio_mcp_bridge(args.mcp_bridge)


if __name__ == "__main__":
    raise SystemExit(main())
