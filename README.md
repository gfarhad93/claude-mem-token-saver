# claude-mem-token-saver

A single-file (333-line) loopback proxy that cuts the token bill of [claude-mem](https://github.com/thedotmack/claude-mem) — and makes its memory writes stop getting truncated.

```
agent ──hooks──▶ claude-mem worker ──▶ 127.0.0.1:11435 ──▶ your OpenAI-compatible upstream
                                        (this proxy)
```

It is provider-agnostic: point it at any OpenAI-compatible `/v1/chat/completions` endpoint (Ollama Cloud, OpenRouter, vLLM, llama.cpp, a gateway, …). It never stores credentials — the client's `Authorization` header is forwarded as-is.

## The two things it does

### 1. Turn off hidden reasoning (`reasoning_effort`)

Reasoning tokens are billed as **output** tokens, and claude-mem gives the observer a fixed output budget (`CLAUDE_MEM_OBSERVER_MAX_OUTPUT_TOKENS`, 4096 by default). When a thinking model spends that budget on hidden reasoning, the structured XML reply comes back truncated, claude-mem cannot parse it, asks again, and after two unusable replies **drops the batch**.

The proxy injects `reasoning_effort: "none"` into every `/chat/completions` request that does not set the field itself (claude-mem never sets it). Requests that already choose an effort are left alone. If the upstream rejects the field with a `400` mentioning it, injection is disabled for the life of the process and the request is replayed untouched.

Measured on 6 paired requests with identical prompts (same model, same context, `max_tokens: 600`):

| | mean output tokens | reasoning share | replies cut off by the cap |
|---|---|---|---|
| default (thinking on) | 546 | 79 % | 3 / 6 |
| `reasoning_effort: "none"` | 218 | 0 % | 0 / 6 |

≈60 % fewer output tokens, and the XML actually arrives whole. See [docs/measurements.md](docs/measurements.md) for the method.

### 2. Answer "condense this tool payload" requests locally

When a tool output is too large for the observer, claude-mem asks a model to *paraphrase* it down to N characters. That is a full extra completion with a multi-kilobyte prompt — and the result is thrown away whenever the model returns nothing useful.

The proxy recognises those requests (the prompt contains `Condense the tool payload below to under`) and answers them itself with an empty completion, which is exactly the "give up" signal claude-mem already handles: it falls back to plain truncation immediately, no upstream call, no tokens.

On one machine over 30 days of claude-mem logs: **660 condense calls answered locally**, of which 601 carried a logged payload of **18.9 M characters total** (avg 31 k, max 656 k) ≈ **4.7 M prompt tokens that were never spent** — on top of the extra completion each of them would have produced.

## Results, honestly

From the same 47-day proxy log (~20 350 real upstream calls):

- 100 % of observer calls carry `reasoning_effort: "none"` (`reasoning_chars: 0` in every logged response);
- 1 031 upstream calls avoided entirely (4.8 % of total request volume, up to 17 % on busy days);
- failure modes you can now see in the log instead of silently paying for them: upstream `429`s, `5xx`, client aborts, and per-request token usage.

What it does **not** do: it does not make claude-mem cheaper if your model ignores `reasoning_effort`, and it does not reduce the (by far largest) cost — the observer prompt itself. It only removes waste around it.

## Quick start

```bash
# 1. clone
git clone https://github.com/gfarhad93/claude-mem-token-saver.git
cd claude-mem-token-saver

# 2. run it (uv handles the single file)
CMEM_PROXY_UPSTREAM=https://your-provider.example.com \
CMEM_PROXY_PORT=11435 \
uv run --script proxy.py
```

Check it:

```bash
curl -s http://127.0.0.1:11435/healthz
# {"ok": true, "inject_reasoning": true}
```

Then point claude-mem at it — `~/.claude-mem/settings.json`:

```json
{
  "CLAUDE_MEM_PROVIDER": "openai-compatible",
  "CLAUDE_MEM_OPENAI_COMPAT_PRESET": "custom",
  "CLAUDE_MEM_OPENAI_COMPAT_BASE_URL": "http://127.0.0.1:11435/v1",
  "CLAUDE_MEM_OPENAI_COMPAT_MODEL": "<your-model>",
  "CLAUDE_MEM_QUOTA_FALLBACK_PROVIDER": "off"
}
```

The upstream key stays in `~/.claude-mem/.env` as `OPENAI_COMPAT_API_KEY`; the proxy just passes it through.

`CLAUDE_MEM_QUOTA_FALLBACK_PROVIDER: "off"` is optional but recommended when your fallback is an Anthropic plan you no longer have: the empty default falls back to Claude, which then fails auth and pauses capture.

Restart claude-mem and confirm:

```bash
claude-mem restart
curl -s http://127.0.0.1:37702/api/health      # ai.provider = openai-compatible
tail -f ~/.claude-mem/logs/cmem-token-proxy.log | grep -E 'done|stubbed'
```

Every forwarded request logs one `done` line with `injected`, `usage` and `reasoning_chars`; every skipped one logs `stubbed condense request`.

## Run as a service

- macOS: [deploy/com.example.cmem-token-proxy.plist](deploy/com.example.cmem-token-proxy.plist) — replace `__HOME__`, then `launchctl bootstrap gui/$(id -u) <file>`.
- Linux: [deploy/cmem-token-proxy.service](deploy/cmem-token-proxy.service) — systemd user unit, `systemctl --user enable --now cmem-token-proxy`.

Both templates only need `CMEM_PROXY_UPSTREAM`; no secrets in the unit files.

## Configuration

| variable | default | meaning |
|---|---|---|
| `CMEM_PROXY_UPSTREAM` | `https://ollama.com` | upstream base URL (scheme + host; path is prefixed) |
| `CMEM_PROXY_HOST` | `127.0.0.1` | bind address — keep it loopback |
| `CMEM_PROXY_PORT` | `11435` | bind port |
| `CMEM_PROXY_REASONING_EFFORT` | `none` | value injected as `reasoning_effort`; empty = don't inject |
| `CMEM_PROXY_TIMEOUT` | `300` | upstream socket timeout, seconds |

## Design notes / limitations

- **Fail-open.** If the request does not look like a condense request, it is forwarded untouched. If claude-mem ever changes the wording of that prompt, the stub simply stops firing and you are back to baseline — nothing breaks. The marker string is pinned in `proxy.py` as `CONDENSE_MARKER`; PRs for new wordings are welcome.
- **No secrets, no prompts.** Logs contain path, model, message count, status, duration, token usage and reasoning length. Prompt text and headers other than a boolean "did we inject" are never logged. There is no config file holding a key, because the proxy does not authenticate anything itself.
- **Loopback only.** The proxy forwards any path to the upstream, so it must not be exposed. Default bind is `127.0.0.1`; do not change it to `0.0.0.0`.
- **Streaming is passed through byte-for-byte** with chunked transfer encoding, so `stream: true` clients keep working.
- Verified against claude-mem **16.1.3** (OpenAI-compatible provider). Other providers (`openrouter`, `gemini`, `codex`) do not go through a base URL like this; use it with the `openai-compatible` provider only.
- If the upstream rejects `reasoning_effort`, injection self-disables and you get no savings — check the log for `upstream rejected reasoning_effort`.

## Tests

```bash
uv run --with pytest python -m pytest tests -q
```

10 tests: injection, opt-out, SSE passthrough, self-disable on 400, condense stubbing (JSON + SSE + content-parts), client disconnect mid-request, usage parsing across split chunks.

## License

MIT — see [LICENSE](LICENSE).
