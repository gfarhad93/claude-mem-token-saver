import http.client
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest

import proxy as token_proxy


class FakeUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    requests: ClassVar[list[dict]] = []
    reject_reasoning: ClassVar[bool] = False

    def log_message(self, format, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeUpstream.requests.append(
            {"path": self.path, "body": body, "auth": self.headers.get("Authorization")}
        )
        if FakeUpstream.reject_reasoning and "reasoning_effort" in body:
            payload = b'{"error":{"message":"unknown field reasoning_effort"}}'
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if body.get("stream"):
            chunks = [
                {"choices": [{"index": 0, "delta": {"reasoning": "think"}}]},
                {"choices": [{"index": 0, "delta": {"content": "hello"}}]},
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 2,
                        "total_tokens": 12,
                    },
                },
            ]
            payload = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            ctype = "text/event-stream"
        else:
            payload = json.dumps(
                {
                    "choices": [{"index": 0, "message": {"content": "hello"}}],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 2,
                        "total_tokens": 12,
                    },
                }
            )
            ctype = "application/json"
        data = payload.encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def upstream_port(monkeypatch):
    FakeUpstream.requests = []
    FakeUpstream.reject_reasoning = False
    upstream = _serve(FakeUpstream)
    monkeypatch.setattr(
        token_proxy, "UPSTREAM", f"http://127.0.0.1:{upstream.server_address[1]}"
    )
    monkeypatch.setattr(token_proxy.State, "inject_reasoning", True)
    yield upstream
    upstream.shutdown()


@pytest.fixture
def proxy_port(upstream_port):
    server = _serve(token_proxy.ProxyHandler)
    yield server.server_address[1]
    server.shutdown()


def _post(port, body):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(
        "POST",
        "/v1/chat/completions",
        body=json.dumps(body),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer test-key",
        },
    )
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp, data


def test_injects_reasoning_effort_and_forwards_auth(proxy_port):
    resp, data = _post(proxy_port, {"model": "m", "messages": [{"role": "user", "content": "hi"}]})
    assert resp.status == 200
    assert json.loads(data)["choices"][0]["message"]["content"] == "hello"
    sent = FakeUpstream.requests[0]
    assert sent["path"] == "/v1/chat/completions"
    assert sent["body"]["reasoning_effort"] == "none"
    assert sent["auth"] == "Bearer test-key"


def test_keeps_explicit_reasoning_effort(proxy_port):
    _post(proxy_port, {"model": "m", "messages": [], "reasoning_effort": "low"})
    assert FakeUpstream.requests[0]["body"]["reasoning_effort"] == "low"


def test_streams_sse_through_unchanged(proxy_port):
    resp, data = _post(
        proxy_port,
        {"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status == 200
    assert resp.getheader("Content-Type") == "text/event-stream"
    assert b'"content": "hello"' in data
    assert data.rstrip().endswith(b"data: [DONE]")


def test_retries_without_reasoning_when_rejected(proxy_port, upstream_port):
    FakeUpstream.reject_reasoning = True
    resp, _ = _post(proxy_port, {"model": "m", "messages": [{"role": "user", "content": "hi"}]})
    assert resp.status == 200
    assert len(FakeUpstream.requests) == 2
    assert "reasoning_effort" not in FakeUpstream.requests[1]["body"]
    assert token_proxy.State.inject_reasoning is False
    _post(proxy_port, {"model": "m", "messages": []})
    assert "reasoning_effort" not in FakeUpstream.requests[2]["body"]


@pytest.mark.parametrize("stream", [False, True])
def test_condense_request_is_stubbed_locally(proxy_port, stream):
    content = f"{token_proxy.CONDENSE_MARKER} 12800 characters. <payload> big </payload>"
    resp, data = _post(
        proxy_port,
        {"model": "m", "stream": stream, "messages": [{"role": "user", "content": content}]},
    )
    assert resp.status == 200
    assert FakeUpstream.requests == []
    if stream:
        assert data.rstrip().endswith(b"data: [DONE]")
    else:
        assert json.loads(data)["choices"][0]["message"]["content"] == ""


def test_condense_marker_in_content_parts_is_detected():
    body = {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": f"{token_proxy.CONDENSE_MARKER} 900 chars"}]}
        ]
    }
    assert token_proxy.is_condense_request(body) is True


def test_ordinary_request_is_not_stubbed():
    body = {"messages": [{"role": "user", "content": "condense nothing, just say hi"}]}
    assert token_proxy.is_condense_request(body) is False


def test_survives_client_disconnect_mid_request(proxy_port):
    sock = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
    sock.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: upstream\r\n")
    sock.close()
    time.sleep(0.2)
    resp, _ = _post(proxy_port, {"model": "m", "messages": []})
    assert resp.status == 200


def test_usage_tracker_parses_sse_split_across_chunks():
    tracker = token_proxy.UsageTracker()
    sse = (
        b'data: {"choices":[{"delta":{"reasoning":"abcd"}}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":5}}\n\ndata: [DONE]\n\n'
    )
    tracker.feed_sse(sse[:20])
    tracker.feed_sse(sse[20:])
    assert tracker.reasoning_chars == 4
    assert tracker.usage == {"prompt_tokens": 5}
