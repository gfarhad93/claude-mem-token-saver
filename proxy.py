# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Token-saving loopback proxy for claude-mem.

It sits between claude-mem and any OpenAI-compatible upstream and removes two
avoidable sources of token spend:

1. Hidden reasoning. Every /chat/completions request that does not already set
   `reasoning_effort` gets `reasoning_effort: "<CMEM_PROXY_REASONING_EFFORT>"`
   injected (default `none`). Reasoning tokens are billed as output tokens and
   eat the observer's output budget, which truncates structured XML replies.
   If the upstream rejects the field with a 400 that mentions it, injection is
   disabled for the rest of the process lifetime and requests are replayed
   unchanged.

2. Oversized tool payloads. When claude-mem wants a model to paraphrase a huge
   tool output it sends a request containing CONDENSE_MARKER. The proxy answers
   that request locally with an empty completion, so claude-mem immediately
   falls back to plain truncation instead of paying for a summarisation call.

Request metadata (path, model, message count, status, duration, token usage,
reasoning length) is logged; prompt text and credentials never are. The
Authorization header is forwarded to the upstream as-is -- this process holds no
keys and stores nothing.

Loopback only: the default bind address is 127.0.0.1, and the proxy passes any
path through to the upstream, so do not expose it.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = os.environ.get("CMEM_PROXY_UPSTREAM", "https://ollama.com")
LISTEN_HOST = os.environ.get("CMEM_PROXY_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("CMEM_PROXY_PORT", "11435"))
REASONING_EFFORT = os.environ.get("CMEM_PROXY_REASONING_EFFORT", "none")
UPSTREAM_TIMEOUT = float(os.environ.get("CMEM_PROXY_TIMEOUT", "300"))

CONDENSE_MARKER = "Condense the tool payload below to under"
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "accept-encoding",
}

log = logging.getLogger("cmem_token_proxy")


class State:
    lock = threading.Lock()
    inject_reasoning = bool(REASONING_EFFORT)


def body_has_marker(body: dict, marker: str) -> bool:
    for msg in body.get("messages") or []:
        content = msg.get("content")
        if isinstance(content, str) and marker in content:
            return True
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and marker in str(part.get("text", "")):
                    return True
    return False


def is_condense_request(body: dict) -> bool:
    return body_has_marker(body, CONDENSE_MARKER)


def stub_completion(model: str, stream: bool) -> tuple[str, bytes]:
    created = int(time.time())
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    if not stream:
        payload = {
            "id": "cmem-token-proxy-stub",
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": ""},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        }
        return "application/json", json.dumps(payload).encode()
    chunk = {
        "id": "cmem-token-proxy-stub",
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": ""},
                "finish_reason": "stop",
            }
        ],
    }
    tail = {
        "id": "cmem-token-proxy-stub",
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [],
        "usage": usage,
    }
    body = f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(tail)}\n\ndata: [DONE]\n\n"
    return "text/event-stream", body.encode()


def rejects_reasoning(status: int, body: bytes) -> bool:
    return status == 400 and b"reasoning" in body.lower()


class UsageTracker:
    """Extracts usage and reasoning presence from a JSON or SSE response."""

    def __init__(self) -> None:
        self.usage: dict | None = None
        self.reasoning_chars = 0
        self._buf = b""

    def _inspect(self, obj: dict) -> None:
        if isinstance(obj.get("usage"), dict):
            self.usage = obj["usage"]
        for choice in obj.get("choices") or []:
            part = choice.get("delta") or choice.get("message") or {}
            for key in ("reasoning", "reasoning_content"):
                if isinstance(part.get(key), str):
                    self.reasoning_chars += len(part[key])

    def feed_sse(self, data: bytes) -> None:
        self._buf += data
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if payload == b"[DONE]":
                continue
            try:
                self._inspect(json.loads(payload))
            except (ValueError, AttributeError):
                pass

    def feed_json(self, data: bytes) -> None:
        try:
            self._inspect(json.loads(data))
        except (ValueError, AttributeError):
            pass


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cmem-token-proxy"

    def log_message(self, format: str, *args) -> None:
        pass

    def handle_one_request(self) -> None:
        # A client that hangs up mid-request (claude-mem aborts on transport pauses
        # and timeouts) otherwise makes socketserver print a full traceback.
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._send_bytes(
                200,
                "application/json",
                json.dumps({"ok": True, "inject_reasoning": State.inject_reasoning}).encode(),
            )
            return
        self._forward(None)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        self._forward(raw)

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _open_upstream(
        self, method: str, body: bytes | None
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        url = urllib.parse.urlsplit(UPSTREAM)
        conn_cls = (
            http.client.HTTPSConnection
            if url.scheme == "https"
            else http.client.HTTPConnection
        )
        conn = conn_cls(url.netloc, timeout=UPSTREAM_TIMEOUT)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
        headers["Accept-Encoding"] = "identity"
        if body is not None:
            headers["Content-Length"] = str(len(body))
        conn.request(method, url.path.rstrip("/") + self.path, body=body, headers=headers)
        return conn, conn.getresponse()

    def _forward(self, raw: bytes | None) -> None:
        started = time.monotonic()
        method = self.command
        info: dict = {"path": self.path}
        body_obj = None
        if raw and self.path.rstrip("/").endswith("/chat/completions"):
            try:
                body_obj = json.loads(raw)
            except ValueError:
                body_obj = None

        if isinstance(body_obj, dict):
            info["model"] = body_obj.get("model")
            info["messages"] = len(body_obj.get("messages") or [])
            if is_condense_request(body_obj):
                content_type, stub = stub_completion(
                    str(body_obj.get("model", "")), bool(body_obj.get("stream"))
                )
                self._send_bytes(200, content_type, stub)
                log.info("stubbed condense request %s", json.dumps(info))
                return
            injected = False
            if State.inject_reasoning and "reasoning_effort" not in body_obj:
                body_obj["reasoning_effort"] = REASONING_EFFORT
                injected = True
            send_body = json.dumps(body_obj).encode() if injected else raw
        else:
            injected = False
            send_body = raw

        try:
            conn, resp = self._open_upstream(method, send_body)
            if injected and resp.status == 400:
                err = resp.read()
                conn.close()
                if rejects_reasoning(resp.status, err):
                    with State.lock:
                        State.inject_reasoning = False
                    log.warning(
                        "upstream rejected reasoning_effort; disabling injection: %s",
                        err[:300].decode(errors="replace"),
                    )
                    injected = False
                    conn, resp = self._open_upstream(method, raw)
                else:
                    self._send_bytes(
                        400, resp.getheader("Content-Type", "application/json"), err
                    )
                    log.info("done %s", json.dumps({**info, "status": 400, "injected": True}))
                    return
        except OSError as exc:
            log.error("upstream error %s: %s", json.dumps(info), exc)
            self._send_bytes(
                502,
                "application/json",
                json.dumps({"error": {"message": f"cmem-token-proxy: {exc}"}}).encode(),
            )
            return

        content_type = resp.getheader("Content-Type", "")
        is_sse = "text/event-stream" in content_type
        tracker = UsageTracker()
        self.send_response(resp.status, resp.reason)
        for key, value in resp.getheaders():
            if key.lower() not in HOP_BY_HOP:
                self.send_header(key, value)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        collected = b""
        try:
            while True:
                chunk = resp.read1(65536)
                if not chunk:
                    break
                if is_sse:
                    tracker.feed_sse(chunk)
                elif len(collected) < 4 * 1024 * 1024:
                    collected += chunk
                self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            log.warning("client disconnected %s", json.dumps(info))
        finally:
            conn.close()
        if not is_sse and collected:
            tracker.feed_json(collected)
        info.update(
            status=resp.status,
            injected=injected,
            ms=int((time.monotonic() - started) * 1000),
            usage=tracker.usage,
            reasoning_chars=tracker.reasoning_chars,
        )
        log.info("done %s", json.dumps(info))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), ProxyHandler)
    log.info(
        "cmem-token-proxy listening on %s:%s -> %s (reasoning_effort=%s)",
        LISTEN_HOST,
        LISTEN_PORT,
        UPSTREAM,
        REASONING_EFFORT or "off",
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
