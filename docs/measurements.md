# Measurements

Every number in the README comes from one machine running claude-mem 16.1.3 for
47 days (2026-10-10 → 2026-11-26) with this proxy in front of a single
OpenAI-compatible upstream. Raw material: the proxy's own JSON log
(`done` / `stubbed condense request` lines) and claude-mem's worker log. No
prompt text is in either, which is why the method below only uses metadata.

## 1. Hidden reasoning (`reasoning_effort`)

Method: 6 requests per arm, identical system + user message (a 60-line tool
output, "record one `<observation>` block"), same model, `max_tokens: 600`.
Arm A sends the request untouched, arm B sends `reasoning_effort: "none"`. Both
arms go straight to the upstream, so the proxy cannot influence the result.

| arm | completion_tokens | reasoning_tokens | mean output | mean reasoning | reasoning share | hit `max_tokens` |
|---|---|---|---|---|---|---|
| A: default | 419, 600, 458, 600, 600, 600 | 104, 600, 196, 490, 600, 600 | 546 | 432 | 79 % | 3 / 6 (truncated) |
| B: `none` | 235, 195, 227, 223, 205, 222 | 0, 0, 0, 0, 0, 0 | 218 | 0 | 0 % | 0 / 6 |

`max_tokens: 600` is deliberately small so truncation shows up in a short
experiment. claude-mem's real budget is larger
(`CLAUDE_MEM_OBSERVER_MAX_OUTPUT_TOKENS`, 4096 default, 8192 on this machine), so
the exact saving scales with the model's thinking budget and prompt size — the
mechanism (billed reasoning tokens, truncation risk at the cap) is the same.
The 79 % share is why we do not claim a fixed percentage in the README.

Production evidence: in 20 353 logged upstream calls with injection active,
`reasoning_chars` was 0 in every response and no upstream returned
`reasoning_tokens > 0`.

## 2. Condense requests answered locally

claude-mem emits an extra completion whenever a tool payload is too big for the
observer prompt. The proxy answers those itself.

- Count of `stubbed condense request` lines in the proxy log: **1 031** total,
  **660** on the days covered by the retained claude-mem logs.
- Payload size comes from claude-mem's own fallback line, which is logged once
  per unsuccessful condensation:
  `Oversized field compression unusable … originalChars=<n>`.

Aggregated over the retained logs:

```
events       : 601
total chars  : 18 861 925
mean chars   : 31 384
max chars    : 655 650
tokens (÷4)  : ≈ 4 715 481
```

The `÷4` is the usual rough chars-per-token ratio; treat it as an order of
magnitude, not an invoice. The count of skipped upstream calls (660) exceeds the
count of logged payload sizes (601) because claude-mem only logs the fallback for
payloads it actually tried to shrink, and log retention differs per file.

What this does **not** claim: the summarisation call the proxy avoided would also
have produced output tokens, and on some providers prompt caching makes those
prompts cheaper than the naive count. Both make the real saving *smaller* than
`chars/4`, which is the direction we are comfortable being wrong in.

## 3. Observability side effects

From the same 47-day log, the proxy made visible what was previously invisible in
claude-mem's own logs: `429` rate limiting, upstream `5xx`, requests the worker
aborted client-side, and per-request token usage. These are diagnostics, not
savings, but they are how the fallback-chain problem (a dead Anthropic fallback
pausing memory capture) was found in the first place.

## Reproducing

```bash
# count skipped upstream calls
grep -c 'stubbed condense request' ~/.claude-mem/logs/*proxy*.log

# sum the payloads claude-mem tried to shrink
grep -ohE 'originalChars=[0-9]+' ~/.claude-mem/logs/claude-mem-*.log \
  | sed 's/.*=//' \
  | python3 -c 'import sys; v=[int(x) for x in sys.stdin]; print(len(v), sum(v), sum(v)//4)'

# check that no reasoning tokens are being produced
grep -o '"completion_tokens_details": {[^}]*}' ~/.claude-mem/logs/*proxy*.log | sort | uniq -c
```

For the A/B in §1 you need direct upstream access and a key; keep it out of the
repository and out of shell history redirection you might share.
