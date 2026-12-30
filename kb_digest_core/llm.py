"""Pluggable, model-agnostic LLM JSON completion backends (stdlib-only).

Supports:
  - `pi-rpc`: Any provider/model configured in `pi` (non-blocking stdio RPC, process-group reaping, get_state isolation).
  - `openai-compat`: Any OpenAI-compatible Chat Completions HTTP API (OpenAI, DeepSeek direct, OpenRouter, LiteLLM, Ollama).
  - `claude-cli`: Claude Code CLI with `--no-session-persistence --setting-sources ""`.
  - `codex-cli`: Codex CLI with `exec --ephemeral --ignore-rules --skip-git-repo-check -s read-only`.
  - `CallableLLMClient`: Lightweight bridge for external adapters (e.g. `pydantic-ai` inside a team gateway host).
"""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import selectors
import shutil
import signal
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .common import Failed, redact
from .config import LLMConfig, StageLLMConfig, ensure_node_in_path, resolve_codex_bin, resolve_pi_bin

USAGE_KEYS = ("input", "output", "cacheRead", "cacheWrite")
_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


@dataclass(frozen=True)
class LLMResult:
    data: dict
    usage: dict[str, int]
    elapsed: float
    backend: str
    model: str
    thinking: str


class LLMClient(Protocol):
    def complete_json(self, stage: str, system_prompt: str, user_message: str, *, retries: int = 1) -> LLMResult:
        ...


def parse_json_reply(text: str) -> dict:
    """Strictly extract one JSON object from a model reply (handling fences and adjacent action objects)."""
    raw = text.strip()
    if not raw:
        raise Failed("empty-model-reply")
    candidates = [raw]
    for m in _FENCE_RE.finditer(raw):
        candidates.append(m.group(1).strip())
    for cand in candidates:
        for strict in (True, False):
            try:
                obj = json.loads(cand, strict=strict)
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                continue

    decoder = json.JSONDecoder(strict=False)
    decoded_dicts: list[dict] = []
    pos = 0
    while pos < len(raw):
        brace_idx = raw.find("{", pos)
        if brace_idx == -1:
            break
        try:
            obj, end = decoder.raw_decode(raw, brace_idx)
        except ValueError:
            pos = brace_idx + 1
            continue
        if isinstance(obj, dict):
            decoded_dicts.append(obj)
        pos = end

    if len(decoded_dicts) == 1:
        return decoded_dicts[0]
    if len(decoded_dicts) > 1:
        action_dicts = [d for d in decoded_dicts if "action" in d or "actions" in d]
        preceding_thought = ""
        first_action = action_dicts[0] if action_dicts else None
        for d in decoded_dicts:
            if d is first_action:
                break
            th = d.get("thought")
            if isinstance(th, str) and th.strip():
                preceding_thought = th
        if len(action_dicts) == 1:
            merged = dict(action_dicts[0])
            if preceding_thought and "thought" not in merged:
                merged["thought"] = preceding_thought
            return merged
        if action_dicts and all("action" in d and "actions" not in d for d in action_dicts):
            merged = {"actions": action_dicts}
            if preceding_thought:
                merged["thought"] = preceding_thought
            return merged
        return decoded_dicts[-1]
    raise Failed("invalid-json-model-reply")


@dataclass
class CallableLLMClient:
    """Adapter bridging any host callback `(stage, system_prompt, user_message) -> str | dict` to `LLMClient`."""

    fn: Callable[[str, str, str], str | dict]
    backend_name: str = "host-adapter"
    model_name: str = "host-configured"
    stage_calls: dict[str, int] = field(default_factory=dict)
    stage_usage: dict[str, dict[str, int]] = field(default_factory=dict)

    def complete_json(self, stage: str, system_prompt: str, user_message: str, *, retries: int = 1) -> LLMResult:
        t0 = time.time()
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            try:
                raw = self.fn(stage, system_prompt, user_message)
                data = raw if isinstance(raw, dict) else parse_json_reply(str(raw))
                self.stage_calls[stage] = self.stage_calls.get(stage, 0) + 1
                self.stage_usage.setdefault(stage, {k: 0 for k in USAGE_KEYS})
                return LLMResult(
                    data=data,
                    usage={k: 0 for k in USAGE_KEYS},
                    elapsed=round(time.time() - t0, 2),
                    backend=self.backend_name,
                    model=self.model_name,
                    thinking="host",
                )
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                if attempt < retries:
                    continue
                raise Failed(f"{stage}:{type(exc).__name__}:{exc}") from None
        raise Failed(f"{stage}:{last_err}")


class _RPCWire:
    """Non-blocking stdio JSON-line RPC transport with wall-clock deadline on BOTH send and receive."""

    def __init__(self, proc: subprocess.Popen, timeout: float, output_limit: int = 8 * 1024 * 1024):
        self.proc = proc
        self.deadline = time.monotonic() + timeout
        self.output_limit = output_limit
        self.seen = 0
        self.buf = bytearray()
        assert self.proc.stdin is not None and self.proc.stdout is not None
        os.set_blocking(self.proc.stdin.fileno(), False)
        os.set_blocking(self.proc.stdout.fileno(), False)

    def set_timeout(self, timeout: float) -> None:
        self.deadline = time.monotonic() + max(1.0, float(timeout))
        self.seen = 0

    def send(self, payload: dict) -> None:
        assert self.proc.stdin is not None
        data = memoryview((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        fd = self.proc.stdin.fileno()
        sent = 0
        sel = selectors.DefaultSelector()
        try:
            sel.register(fd, selectors.EVENT_WRITE)
            while sent < len(data):
                rem = self.deadline - time.monotonic()
                if rem <= 0:
                    raise Failed("rpc-send-timeout")
                events = sel.select(timeout=min(rem, 1.0))
                if not events:
                    if self.proc.poll() is not None:
                        raise Failed("rpc-early-exit-on-send")
                    continue
                try:
                    n = os.write(fd, data[sent:])
                    if n <= 0:
                        raise Failed("rpc-write-closed")
                    sent += n
                except BlockingIOError:
                    continue
                except BrokenPipeError:
                    raise Failed("rpc-broken-pipe") from None
        finally:
            sel.close()

    def receive(self) -> dict:
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        sel = selectors.DefaultSelector()
        try:
            sel.register(fd, selectors.EVENT_READ)
            while True:
                nl = self.buf.find(b"\n")
                if nl != -1:
                    line = bytes(self.buf[:nl]).decode("utf-8", "replace").strip()
                    del self.buf[: nl + 1]
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            return obj
                    except ValueError:
                        continue
                rem = self.deadline - time.monotonic()
                if rem <= 0:
                    raise Failed("rpc-timeout")
                events = sel.select(timeout=min(rem, 1.0))
                if not events:
                    if self.proc.poll() is not None:
                        try:
                            tail = os.read(fd, 65536)
                            if tail:
                                self.buf.extend(tail)
                                continue
                        except BlockingIOError:
                            pass
                        raise Failed("rpc-early-exit")
                    continue
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    raise Failed("rpc-early-exit")
                self.seen += len(chunk)
                if self.seen > self.output_limit:
                    raise Failed("rpc-output-limit")
                self.buf.extend(chunk)
        finally:
            sel.close()

    def reply(self, req_id: str) -> dict:
        while True:
            ev = self.receive()
            if ev.get("type") == "response" and ev.get("id") == req_id:
                return ev


@contextmanager
def _connect_rpc(args: list[str], *, timeout: float, env: dict[str, str]):
    """Spawn RPC child in an isolated empty cwd and reap its ENTIRE process group on exit."""
    with tempfile.TemporaryDirectory(prefix="digest-rpc-") as empty_cwd:
        with tempfile.TemporaryFile() as stderr_file:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                cwd=empty_cwd,
                env=env,
                start_new_session=True,
            )
            try:
                yield _RPCWire(proc, timeout=timeout)
            except Failed as exc:
                stderr_tail = ""
                try:
                    stderr_file.seek(0)
                    stderr_tail = stderr_file.read(4096).decode("utf-8", errors="replace").strip()[-240:]
                except OSError:
                    pass
                if stderr_tail and "stderr=" not in str(exc):
                    raise Failed(f"{exc} (stderr={stderr_tail})") from None
                raise
            finally:
                if proc.stdin:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                        proc.wait(timeout=2)
                    except Exception:  # noqa: BLE001
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except OSError:
                            proc.kill()
                        try:
                            proc.wait(timeout=2)
                        except Exception:  # noqa: BLE001
                            pass
                if proc.stdout:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass


def _record_stage_usage(
    stage_calls: dict[str, int],
    stage_usage: dict[str, dict[str, int]],
    stage: str,
    usage: dict[str, int],
) -> None:
    stage_calls[stage] = stage_calls.get(stage, 0) + 1
    acc = stage_usage.setdefault(stage, {k: 0 for k in USAGE_KEYS})
    for k in USAGE_KEYS:
        acc[k] += int(usage.get(k, 0))


def _build_pi_args(cfg: LLMConfig, spec: StageLLMConfig, system_prompt: str) -> tuple[list[str], str | None, str]:
    pi_bin = resolve_pi_bin(cfg.pi_bin)
    if "/" in spec.model:
        provider, model_id = spec.model.split("/", 1)
        model_args = ["--provider", provider, "--model", model_id]
    else:
        provider, model_id = None, spec.model
        model_args = ["--model", spec.model]
    args = [
        pi_bin,
        "--mode", "rpc",
        "--no-session",
        "--no-tools",
        "--no-extensions",
        "--no-mcp",
        "--no-skills",
        "--no-context-files",
        "--no-prompt-templates",
        "--no-themes",
        "--system-prompt", system_prompt,
        *model_args,
        "--thinking", spec.thinking,
    ]
    return args, provider, model_id


_PI_TOOL_BRIDGE_MJS = """import fs from "node:fs";
import net from "node:net";

const cfgPath = process.env.KB_DIGEST_PI_BRIDGE_CFG;
if (!cfgPath) {
  throw new Error("KB_DIGEST_PI_BRIDGE_CFG is not set");
}
const cfg = JSON.parse(fs.readFileSync(cfgPath, "utf8"));
const allowedNames = new Set((cfg.tools || []).map((t) => t.name));
let turns = 0;

function callPython(payload) {
  return new Promise((resolve, reject) => {
    const addr = String(cfg.socketPath || "");
    const socket = addr.startsWith("tcp://")
      ? (() => {
          const hp = addr.slice(6);
          const idx = hp.lastIndexOf(":");
          return net.createConnection({ host: hp.slice(0, idx), port: Number(hp.slice(idx + 1)) });
        })()
      : net.createConnection(addr);
    const chunks = [];
    let settled = false;
    const finish = (err, val) => {
      if (settled) return;
      settled = true;
      try { socket.destroy(); } catch {}
      if (err) reject(err);
      else resolve(val);
    };
    socket.on("connect", () => {
      socket.write(JSON.stringify({ ...payload, token: cfg.token }) + "\\n");
    });
    socket.on("data", (buf) => {
      chunks.push(buf);
      const all = Buffer.concat(chunks);
      const nl = all.indexOf(0x0a);
      if (nl !== -1) {
        try {
          finish(null, JSON.parse(all.subarray(0, nl).toString("utf8")));
        } catch (err) {
          finish(err);
        }
      }
    });
    socket.on("error", (err) => finish(err));
    socket.on("end", () => {
      if (!settled) {
        const all = Buffer.concat(chunks).toString("utf8").trim();
        if (all) {
          try { finish(null, JSON.parse(all)); return; } catch {}
        }
        finish(new Error("Bridge closed before responding"));
      }
    });
  });
}

let terminated = false;

export default function (pi) {
  pi.on("turn_start", () => {
    turns += 1;
  });

  pi.on("tool_call", (event) => {
    if (terminated) {
      return { block: true, reason: "Session already finished; do not call any more tools." };
    }
    if (!allowedNames.has(event.toolName)) {
      return { block: true, reason: "Tool not permitted in KB digest sandbox." };
    }
    if (cfg.maxTurns > 0 && turns > cfg.maxTurns && event.toolName !== "finish") {
      return { block: true, reason: "Step budget reached. Call finish now with your final result." };
    }
  });

  for (const spec of cfg.tools || []) {
    pi.registerTool({
      name: spec.name,
      label: spec.name,
      description: spec.description,
      executionMode: "sequential",
      parameters: spec.parameters,
      async execute(_toolCallId, params) {
        const res = await callPython({ name: spec.name, params: params ?? {} });
        const out = {
          content: [{ type: "text", text: String(res.text ?? "") }],
          details: res.details ?? {},
        };
        if (res.isError) out.isError = true;
        if (res.terminate) {
          terminated = true;
          out.terminate = true;
        }
        return out;
      },
    });
  }
}
"""


class _UnixJSONToolBridge:
    """Ephemeral authenticated JSONL callback server (`AF_UNIX` on POSIX, `127.0.0.1` TCP on Windows/fallback)."""

    def __init__(self, dispatch_fn: Callable[[str, dict[str, Any]], dict[str, Any]], *, prefer_tcp: bool = False):
        self._dispatch_fn = dispatch_fn
        self._lock = threading.Lock()
        self.token = secrets.token_hex(24)
        use_unix = (
            not prefer_tcp
            and os.name != "nt"
            and hasattr(socketserver, "ThreadingUnixStreamServer")
            and hasattr(socket, "AF_UNIX")
        )
        base_tmp = "/tmp" if (os.name != "nt" and os.path.isdir("/tmp")) else None
        self.sock_dir = tempfile.mkdtemp(prefix="kbd-", dir=base_tmp)
        if os.name != "nt":
            os.chmod(self.sock_dir, 0o700)
        bridge = self

        class _Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                raw_line = self.rfile.readline(16 * 1024 * 1024)
                if not raw_line:
                    return
                try:
                    req = json.loads(raw_line.decode("utf-8"))
                except ValueError:
                    self.wfile.write(b'{"ok":false,"text":"invalid-bridge-json","isError":true}\n')
                    return
                tok = req.get("token") if isinstance(req, dict) else ""
                if not isinstance(tok, str) or not hmac.compare_digest(tok, bridge.token):
                    self.wfile.write(b'{"ok":false,"text":"unauthorized-bridge-call","isError":true}\n')
                    return
                name = str(req.get("name") or "")
                params = req.get("params") if isinstance(req.get("params"), dict) else {}
                try:
                    with bridge._lock:
                        out = bridge._dispatch_fn(name, params)
                    payload = {
                        "ok": True,
                        "text": str(out.get("text") or ""),
                        "isError": bool(out.get("isError", False)),
                        "terminate": bool(out.get("terminate", False)),
                        "details": out.get("details") if isinstance(out.get("details"), dict) else {},
                    }
                except Exception as exc:  # noqa: BLE001
                    payload = {
                        "ok": False,
                        "text": f"TOOL ERROR ({name}): {type(exc).__name__}: {exc}",
                        "isError": True,
                        "terminate": False,
                        "details": {},
                    }
                self.wfile.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                self.wfile.flush()

        if use_unix:
            self.sock_path = os.path.join(self.sock_dir, "s.sock")

            class _UnixServer(socketserver.ThreadingUnixStreamServer):
                daemon_threads = True
                allow_reuse_address = True

            self._server: socketserver.BaseServer = _UnixServer(self.sock_path, _Handler)
            os.chmod(self.sock_path, 0o600)
        else:
            class _TCPServer(socketserver.ThreadingTCPServer):
                daemon_threads = True
                allow_reuse_address = True

            self._server = _TCPServer(("127.0.0.1", 0), _Handler)
            port = self._server.server_address[1]
            self.sock_path = f"tcp://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self._thread.start()

    def close(self) -> None:
        try:
            self._server.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._server.server_close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._thread.join(timeout=2.0)
        except Exception:  # noqa: BLE001
            pass
        if self.sock_dir:
            shutil.rmtree(self.sock_dir, ignore_errors=True)


def _build_pi_native_tool_args(
    cfg: LLMConfig,
    spec: StageLLMConfig,
    system_prompt: str,
    extension_path: str,
) -> tuple[list[str], str | None, str]:
    pi_bin = resolve_pi_bin(cfg.pi_bin)
    if "/" in spec.model:
        provider, model_id = spec.model.split("/", 1)
        model_args = ["--provider", provider, "--model", model_id]
    else:
        provider, model_id = None, spec.model
        model_args = ["--model", spec.model]
    args = [
        pi_bin,
        "--mode", "rpc",
        "--no-session",
        "--no-builtin-tools",
        "--no-extensions",
        "-e", extension_path,
        "--no-mcp",
        "--no-skills",
        "--no-context-files",
        "--no-prompt-templates",
        "--no-themes",
        "--system-prompt", system_prompt,
        *model_args,
        "--thinking", spec.thinking,
    ]
    return args, provider, model_id


def _run_pi_preflight(wire: _RPCWire, provider: str | None, model_id: str) -> None:
    for req in (
        {"type": "set_auto_compaction", "enabled": False},
        {"type": "set_auto_retry", "enabled": False},
        {"type": "get_state"},
    ):
        wire.send({"id": req["type"], **req})
        rep = wire.reply(req["type"])
        if rep.get("type") != "response" or rep.get("success") is not True:
            raise Failed("pi-preflight-failed")
        if req["type"] == "get_state":
            st = rep.get("data") if isinstance(rep.get("data"), dict) else {}
            if st.get("sessionFile") is not None:
                raise Failed("pi-not-isolated-session")
            actual_model = st.get("model") if isinstance(st.get("model"), dict) else {}
            if provider and actual_model.get("provider") and actual_model.get("provider") != provider:
                raise Failed(f"pi-provider-mismatch:{actual_model.get('provider')}")
            if model_id and actual_model.get("id") and actual_model.get("id") != model_id:
                raise Failed(f"pi-model-mismatch:{actual_model.get('id')}")


def _execute_pi_turn(wire: _RPCWire, req_id: str, user_message: str) -> tuple[dict, str, dict[str, int]]:
    usage = {k: 0 for k in USAGE_KEYS}
    wire.send({"id": req_id, "type": "prompt", "message": user_message})
    final = None
    ack = settled = False
    while not (ack and settled):
        ev = wire.receive()
        kind = ev.get("type")
        if kind == "response" and ev.get("id") == req_id:
            data = ev.get("data")
            if ev.get("success") is not True or not isinstance(data, dict) or data.get("disposition") != "started":
                raise Failed("pi-prompt-rejected")
            ack = True
        elif kind == "tool_execution_start":
            raise Failed("unexpected-pi-tool-execution")
        elif kind == "message_end" and isinstance(ev.get("message"), dict):
            msg = ev["message"]
            if msg.get("role") == "assistant":
                final = msg
                rep_u = msg.get("usage")
                if isinstance(rep_u, dict):
                    for k in USAGE_KEYS:
                        v = rep_u.get(k)
                        if type(v) is int and v >= 0:
                            usage[k] += v
        elif kind == "agent_settled":
            if ev.get("aborted"):
                raise Failed("pi-model-aborted")
            settled = True
    if not final or final.get("stopReason") != "stop":
        raise Failed(f"pi-stop-{final.get('stopReason') if final else 'none'}")
    blocks = final.get("content") or []
    text = "\n".join(b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    if not text.strip() and blocks:
        btypes = ",".join(str(b.get("type", "?")) for b in blocks if isinstance(b, dict))
        raise Failed(f"empty-model-reply(blocks={btypes})")
    return parse_json_reply(text), text, usage


def _call_pi_rpc(cfg: LLMConfig, spec: StageLLMConfig, system_prompt: str, user_message: str) -> tuple[dict, dict[str, int]]:
    args, provider, model_id = _build_pi_args(cfg, spec, system_prompt)
    with _connect_rpc(args, timeout=spec.timeout, env=ensure_node_in_path()) as wire:
        _run_pi_preflight(wire, provider, model_id)
        data, _, usage = _execute_pi_turn(wire, "run", user_message)
        return data, usage


def _call_openai_compat_messages(
    cfg: LLMConfig,
    spec: StageLLMConfig,
    messages: list[dict[str, str]],
    *,
    timeout: float | None = None,
) -> tuple[dict, str, dict[str, int]]:
    api_key = os.environ.get(cfg.openai_api_key_env, "").strip()
    base = cfg.openai_base_url.rstrip("/")
    url = f"{base}/chat/completions"
    body: dict = {
        "model": spec.model,
        "messages": messages,
        "response_format": {"type": "json_object"},
    }
    if cfg.openai_send_reasoning_effort and spec.thinking != "off":
        effort_map = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "high"}
        body["reasoning_effort"] = effort_map.get(spec.thinking, "low")
    headers = {"Content-Type": "application/json", **cfg.extra_headers}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    eff_timeout = max(1.0, float(timeout if timeout is not None else spec.timeout))
    try:
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
            raw_body = resp.read(8 * 1024 * 1024 + 1)
            if len(raw_body) > 8 * 1024 * 1024:
                raise Failed("openai-response-too-large")
            payload = json.loads(raw_body.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise Failed(f"openai-http-{exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise Failed(f"openai-transport:{type(exc).__name__}") from None
    choices = payload.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        raise Failed("openai-empty-choices")
    msg = choices[0].get("message") or {}
    text = str(msg.get("content") or "")
    u = payload.get("usage") or {}
    prompt_details = u.get("prompt_tokens_details") or {}
    usage = {
        "input": int(u.get("prompt_tokens") or 0),
        "output": int(u.get("completion_tokens") or 0),
        "cacheRead": int(prompt_details.get("cached_tokens") or 0),
        "cacheWrite": 0,
    }
    return parse_json_reply(text), text, usage


def _call_openai_compat(cfg: LLMConfig, spec: StageLLMConfig, system_prompt: str, user_message: str) -> tuple[dict, dict[str, int]]:
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]
    data, _, usage = _call_openai_compat_messages(cfg, spec, messages)
    return data, usage


def _call_claude_cli(cfg: LLMConfig, spec: StageLLMConfig, system_prompt: str, user_message: str) -> tuple[dict, dict[str, int]]:
    """Invoke Claude CLI in isolated, non-persistent mode so it NEVER creates self-digested sessions."""
    claude_bin = cfg.claude_bin or shutil.which("claude") or "claude"
    with tempfile.TemporaryDirectory(prefix="digest-claude-") as empty_cwd:
        args = [
            claude_bin,
            "-p",
            "--no-session-persistence",
            "--output-format", "json",
            "--model", spec.model,
            "--system-prompt", system_prompt,
            "--tools", "",
            "--setting-sources", "",
        ]
        try:
            proc = subprocess.run(
                args,
                input=user_message.encode("utf-8"),
                capture_output=True,
                timeout=spec.timeout,
                cwd=empty_cwd,
                env=ensure_node_in_path(),
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise Failed("claude-cli-timeout") from None
        except OSError as exc:
            raise Failed(f"claude-cli-exec:{type(exc).__name__}") from None
    if proc.returncode != 0:
        raise Failed(f"claude-cli-exit-{proc.returncode}")
    outer = json.loads(proc.stdout.decode("utf-8", "replace"))
    text = outer.get("result") if isinstance(outer, dict) else ""
    u = (outer.get("usage") or {}) if isinstance(outer, dict) else {}
    usage = {
        "input": int(u.get("input_tokens") or 0),
        "output": int(u.get("output_tokens") or 0),
        "cacheRead": int(u.get("cache_read_input_tokens") or 0),
        "cacheWrite": int(u.get("cache_creation_input_tokens") or 0),
    }
    return parse_json_reply(str(text)), usage


def _call_codex_cli(cfg: LLMConfig, spec: StageLLMConfig, system_prompt: str, user_message: str) -> tuple[dict, dict[str, int]]:
    """Invoke Codex CLI in ephemeral read-only mode so it never pollutes user sessions."""
    codex_bin = resolve_codex_bin(cfg.codex_bin)
    with tempfile.TemporaryDirectory(prefix="digest-codex-") as empty_cwd:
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
        if spec.model:
            args.extend(["-m", spec.model])
        combined = f"{system_prompt}\n\n{user_message}"
        try:
            proc = subprocess.run(
                args,
                input=combined.encode("utf-8"),
                capture_output=True,
                timeout=spec.timeout,
                cwd=empty_cwd,
                env=ensure_node_in_path(),
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise Failed("codex-cli-timeout") from None
        except OSError as exc:
            raise Failed(f"codex-cli-exec:{type(exc).__name__}") from None
        if proc.returncode != 0:
            err_snip = redact((proc.stderr or proc.stdout).decode("utf-8", "replace").strip())[:200]
            detail = f":{err_snip}" if err_snip else ""
            raise Failed(f"codex-cli-exit-{proc.returncode}{detail}")
        text = Path(last_msg_path).read_text(encoding="utf-8", errors="replace").strip() if os.path.isfile(last_msg_path) else ""
    usage = {k: 0 for k in USAGE_KEYS}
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
        if ev.get("type") == "turn.completed":
            u = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
            usage["input"] += int(u.get("input_tokens") or 0)
            usage["output"] += int(u.get("output_tokens") or 0)
            usage["cacheRead"] += int(u.get("cached_input_tokens") or u.get("cache_read_input_tokens") or 0)
            usage["cacheWrite"] += int(u.get("cache_creation_input_tokens") or 0)
        elif not text and ev.get("type") in ("item.completed", "message"):
            item = ev.get("item") if isinstance(ev.get("item"), dict) else ev
            if item.get("type") in ("agent_message", "message") and isinstance(item.get("text"), str):
                text = item["text"].strip()
    return parse_json_reply(text), usage


@dataclass
class ConfiguredLLMClient:
    config: LLMConfig
    model_override: str | None = None
    backend_override: str | None = None
    stage_calls: dict[str, int] = field(default_factory=dict)
    stage_usage: dict[str, dict[str, int]] = field(default_factory=dict)

    def supports_native_tool_loop(self, stage: str) -> bool:
        spec = self.config.for_stage(stage, model_override=self.model_override, backend_override=self.backend_override)
        return spec.backend == "pi-rpc"

    def run_native_tool_loop(
        self,
        *,
        stage: str,
        system_prompt: str,
        initial_message: str,
        tool_schemas: list[dict[str, Any]],
        tool_executor: Callable[[str, dict[str, Any]], dict[str, Any]],
        max_turns: int = 12,
        deadline_seconds: float = 300.0,
    ) -> dict[str, Any]:
        """Run a native function-calling loop inside `pi --no-builtin-tools` bridged via authenticated `AF_UNIX`."""
        spec = self.config.for_stage(stage, model_override=self.model_override, backend_override=self.backend_override)
        if spec.backend != "pi-rpc":
            raise Failed(f"native-tool-loop-unsupported-backend:{spec.backend}")
        bridge = _UnixJSONToolBridge(tool_executor)
        total_usage = {k: 0 for k in USAGE_KEYS}
        turns = 0
        final_text = ""
        aborted = False
        try:
            ext_path = os.path.join(bridge.sock_dir, "bridge.mjs")
            cfg_path = os.path.join(bridge.sock_dir, "bridge_cfg.json")
            with open(ext_path, "w", encoding="utf-8") as fh:
                fh.write(_PI_TOOL_BRIDGE_MJS)
            cfg_payload = {
                "socketPath": bridge.sock_path,
                "token": bridge.token,
                "maxTurns": max(0, int(max_turns)),
                "tools": [
                    {
                        "name": str(ts.get("name") or ""),
                        "description": str(ts.get("description") or ""),
                        "parameters": ts.get("parameters") or {"type": "object", "properties": {}},
                    }
                    for ts in tool_schemas
                ],
            }
            fd = os.open(cfg_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(cfg_payload, fh, ensure_ascii=False)

            args, provider, model_id = _build_pi_native_tool_args(self.config, spec, system_prompt, ext_path)
            env = {**ensure_node_in_path(), "KB_DIGEST_PI_BRIDGE_CFG": cfg_path}
            with _connect_rpc(args, timeout=max(5.0, float(deadline_seconds)), env=env) as wire:
                _run_pi_preflight(wire, provider, model_id)
                deadline_mono = time.monotonic() + max(5.0, float(deadline_seconds))
                error_retries = 0
                last_stop_reason = ""
                last_error = ""
                tool_calls_count = 0
                req_id = "run-native"
                wire.send({"id": req_id, "type": "prompt", "message": initial_message})
                while True:
                    ack = False
                    settled = False
                    while not (ack and settled):
                        ev = wire.receive()
                        kind = ev.get("type")
                        if kind == "response" and ev.get("id") == req_id:
                            data = ev.get("data")
                            if ev.get("success") is not True or not isinstance(data, dict) or data.get("disposition") != "started":
                                raise Failed(f"{stage}:pi-prompt-rejected")
                            ack = True
                        elif kind == "tool_execution_start":
                            tool_calls_count += 1
                        elif kind == "message_end" and isinstance(ev.get("message"), dict):
                            msg = ev["message"]
                            if msg.get("role") == "assistant":
                                turns += 1
                                last_stop_reason = str(msg.get("stopReason") or "")
                                last_error = str(msg.get("errorMessage") or "")
                                msg_usage = {k: 0 for k in USAGE_KEYS}
                                rep_u = msg.get("usage")
                                if isinstance(rep_u, dict):
                                    for k in USAGE_KEYS:
                                        v = rep_u.get(k)
                                        if type(v) is int and v >= 0:
                                            msg_usage[k] = v
                                            total_usage[k] += v
                                _record_stage_usage(self.stage_calls, self.stage_usage, stage, msg_usage)
                                blocks = msg.get("content") or []
                                txt = "\n".join(b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()
                                if txt:
                                    final_text = txt
                        elif kind == "agent_settled":
                            aborted = bool(ev.get("aborted"))
                            settled = True
                    if last_stop_reason == "error" and not aborted:
                        rem = deadline_mono - time.monotonic()
                        if error_retries < 1 and turns < max_turns and rem > 25.0:
                            error_retries += 1
                            req_id = "run-native-retry"
                            wire.send({
                                "id": req_id,
                                "type": "prompt",
                                "message": (
                                    "Your previous turn hit a transient upstream timeout before tool calls completed. "
                                    "Continue from the observations already in context using the available tools, then call finish."
                                ),
                            })
                            continue
                        raise Failed(f"{stage}:pi-native-error:{last_error or 'upstream-error'}")
                    break
        finally:
            bridge.close()
        return {
            "turns": turns,
            "tool_calls": tool_calls_count,
            "error_retries": error_retries,
            "usage": total_usage,
            "final_text": final_text,
            "aborted": aborted,
            "last_stop_reason": last_stop_reason,
            "last_error": last_error,
        }

    def complete_json(self, stage: str, system_prompt: str, user_message: str, *, retries: int = 1) -> LLMResult:
        spec = self.config.for_stage(stage, model_override=self.model_override, backend_override=self.backend_override)
        t0 = time.time()
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            try:
                if spec.backend == "pi-rpc":
                    data, usage = _call_pi_rpc(self.config, spec, system_prompt, user_message)
                elif spec.backend == "openai-compat":
                    data, usage = _call_openai_compat(self.config, spec, system_prompt, user_message)
                elif spec.backend == "claude-cli":
                    data, usage = _call_claude_cli(self.config, spec, system_prompt, user_message)
                elif spec.backend == "codex-cli":
                    data, usage = _call_codex_cli(self.config, spec, system_prompt, user_message)
                else:
                    raise Failed(f"unsupported-backend:{spec.backend}")
                _record_stage_usage(self.stage_calls, self.stage_usage, stage, usage)
                return LLMResult(
                    data=data,
                    usage=usage,
                    elapsed=round(time.time() - t0, 2),
                    backend=spec.backend,
                    model=spec.model,
                    thinking=spec.thinking,
                )
            except (Failed, OSError, ValueError) as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise Failed(f"{stage}:{last_err}") from None
        raise Failed(f"{stage}:{last_err}")
