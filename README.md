# harness-limiter

[![MIT License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

A local rate limiter that sits between an agent harness (opencode, Claude Code, custom scripts) and OpenRouter.

**Problem:** opencode has no native requests-per-minute or requests-per-day settings. OpenRouter's free tier enforces both (20 req/min, 50–1,000 req/day). An agent loop hitting these limits gets 429 errors and retries into a wall that won't move for hours.

**Solution:** A transparent HTTP proxy that paces requests (queues instead of failing) and enforces a daily budget with a readable refusal message — plus an opencode plugin that makes the ceiling legible to the agent itself.

```
┌─────────────┐     HTTP      ┌──────────────────┐     HTTPS      ┌─────────────────────┐
│  opencode   │ ───────────>  │  harness-limiter │ ─────────────> │  api.openrouter.ai  │
│  (or any    │  (baseURL)    │  :8787           │  (injects key) │  (OpenRouter)       │
│   client)   │               │  - queues @ rpm  │                │                     │
└─────────────┘               │  - caps daily    │                └─────────────────────┘
                              │  - alerts on cap │
                              └──────────────────┘
```

---

## Features

| Feature | Behaviour | Why |
|---------|-----------|-----|
| **RPM pacing** | Sliding 60s window; over limit → request **waits** for next slot | A harness that gets 429 mid-task loses its turn; one that waits keeps working |
| **Daily cap** | Hard ceiling on **successful** requests per UTC day; over limit → **refused** with plain-language 429 | OpenRouter counts successes only. A limiter counting attempts stops early; one counting failures never stops |
| **OS alert** | One system notification per UTC day when ceiling is hit | `msg.exe` on Windows (zero install); configurable |
| **Courtesy call** | One request per refusal allowed through so the model can read the refusal message | The model never sees a refused request — this lets it explain the ceiling to the user |
| **Plugin integration** | opencode plugin vetoes retries, injects context, tags courtesy requests | Only opencode can stop its own retries and tell the model what happened |

---

## Quick Start

### 1. Clone and install

```bash
git clone https://github.com/fabiomatricardi/openrouter-harness-manager.git
cd openrouter-harness-manager
```

### 2. Add your OpenRouter API key

```bash
cp .env.example .env
# Edit .env and add your key:
# OPENROUTER_API_KEY=sk-or-v1-...
```

The real key **never enters opencode's config** — the proxy injects it on the way out.

### 3. Start the limiter

```bash
python limiter.py
```

Output:
```
harness-limiter  http://127.0.0.1:8787  ->  https://openrouter.ai
  rpm         18/min (wait, not fail)
  daily cap   920 successes per UTC day  [2026-11-27: 0 used]
  scope       free models
  alert       msg
```

### 4. Configure opencode (project-scoped, recommended)

Create `.opencode/opencode.jsonc` in your project root:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "model": "openrouter/nvidia/nemotron-3.5-super-vl:free",
  "providers": {
    "openrouter": {
      "name": "OpenRouter via harness-limiter",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:8787/api/v1",
        "apiKey": "local-limiter"
      },
      "models": {
        "nvidia/nemotron-3.5-super-vl:free": {
          "modelID": "nvidia/nemotron-3.5-super-vl:free",
          "name": "Nemotron 3.5 Super VL (free, through the limiter)"
        }
      }
    }
  }
}
```

The companion plugin (in `.opencode/plugins/opencode-local-cap/`) loads automatically — no `plugins` entry needed.

### 5. Run opencode from the project directory

```bash
opencode
```

That's it. Your agent now respects the RPM queue and daily cap.

---

## Configuration

`config.json`:

| Key | Default | Meaning |
|-----|---------|---------|
| `host` / `port` | `127.0.0.1` / `8787` | Where the proxy listens |
| `upstream` | `https://openrouter.ai` | Where to forward requests |
| `rpm` | `18` | Requests per minute; over it, requests **wait** |
| `rpm_window` | `60` | Window in seconds |
| `daily_cap` | `920` | Successful requests per UTC day (1000 minus safety margin) |
| `scope` | `free` | `free` = only `:free` models count; `all` = every model call counts |
| `alert` | `msg` | `msg` = Windows message box; `none` = silent |
| `request_timeout` | `600` | Upstream request timeout in seconds |

### Why 18 RPM, not 20?

The documented OpenRouter cap is 20/min, but testing measured **40 successful requests in 27 seconds** without it firing. A limiter on an unverified limit fails open. 18 leaves two slots of headroom.

### Why 920 daily, not 1000?

OpenRouter's counter **lags** (read 48 when 40 had landed; 75 two minutes later). 80 requests of margin absorb that lag and clock skew.

### Why UTC?

OpenRouter's daily window is UTC, rolling at **09:00 KST**. Copying it keeps counters aligned.

---

## Control Endpoints

```bash
# Current counters
curl http://127.0.0.1:8787/__limiter/status

# Manually reset daily counter (e.g., for testing)
curl -X POST http://127.0.0.1:8787/__limiter/reset
```

---

## What the Companion Plugin Does

The plugin (`.opencode/plugins/opencode-local-cap/index.ts`) handles three things only opencode can do:

1. **`retry` hook** — Vetoes opencode's built-in retry when the error carries `LOCAL_DAILY_CAP`, so the ceiling is reported **once, not three times**.

2. **`context` hook** — Pushes a system line telling the *model* the budget is spent and when it resets (09:00 KST), so the agent stops trying and tells the user.

3. **`model.request` hook** — Tags the request with `x-local-cap-notice`; the limiter allows **one courtesy call per refusal** through without spending budget, so the model can actually read the message and explain it.

---

## Using with Other Clients

The limiter is a standard HTTP proxy. Any OpenAI-compatible client works:

```python
import openai

client = openai.OpenAI(
    base_url="http://127.0.0.1:8787/api/v1",
    api_key="anything"  # dummy; real key injected by limiter
)

response = client.chat.completions.create(
    model="nvidia/nemotron-3.5-super-vl:free",
    messages=[{"role": "user", "content": "Hello"}]
)
```

---

## Files Written (gitignored)

| File | Purpose |
|------|---------|
| `state.json` | Persisted daily counter (survives restarts) |
| `requests.jsonl` | JSONL log: timestamp, model, status, wait time, counter after |

The log shape matches the experiment `results.json`, so real harness traffic can be rendered into replay artifacts.

---

## Project Structure

```
.
├── limiter.py                    # Main proxy server
├── config.json                   # Production config (18 rpm, 920/day)
├── config.replay.json            # Demo config (1 rpm/8s, 4/day)
├── .env.example                  # Template for OPENROUTER_API_KEY
├── .gitignore
├── LICENSE                       # MIT License
├── PLAN.md                       # Design doc & reasoning
├── README.md                     # This file
├── .opencode/
│   ├── opencode.jsonc            # Project-scoped opencode config
│   └── plugins/
│       └── opencode-local-cap/   # Companion plugin (TypeScript)
│           ├── index.ts
│           └── package.json
└── scripts/
    ├── collect.py                # Parse logs → results.json
    └── replay_scenario.py        # Recorded demo scenario
```

---

## Background & Measurements

This limiter was built after measuring OpenRouter's actual free-tier behaviour:

- **Run 1 (burst):** 30 req / 34s → 20 ok, 10 upstream 429, 0 platform
- **Run 2 (rotate 8 models):** 24 req / 29.7s → 16 ok, 8 upstream, 0 platform
- **Run 3 (clean burst):** 40 req / 27s → **40 ok, 0 upstream, 0 platform** (2× documented cap)

Key findings:
- OpenRouter's 20/min cap was **never confirmed** on this account
- Daily counter counts **successes only**, lags ~2 minutes
- Upstream 429s (provider TPM) are **not** the platform cap
- The `$10 credit purchase` threshold unlocks 1,000/day (from 50/day)

Full details in [`PLAN.md`](PLAN.md) and parent [`../RESULTS.md`](../RESULTS.md).

---

## Replay Artifacts (Recorded Demo)

The `replay/` folder contains the recorded scenario: an opencode agent runs through the limiter, hits the daily cap, and the model explains the ceiling.

| Artifact | Description |
|----------|-------------|
| **fig1-the-queue.png** | The queue: 3 requests waited up to 6.4s — 0 errors. The limiter paces the agent, it does not break it. |
| **fig2-the-message.png** | The ceiling is readable: opencode shows the 429 message, and the model explains it to the user. |
| **replay.gif** | Animated replay (5.9s, 192 KB) — frame 1 carries the claim. |
| **replay.mp4** | MP4 master (6.0s, 50 KB) for embedding. |

<p align="center">
  <img src="replay/fig1-the-queue.png" alt="fig1-the-queue: The queue paces requests" width="600"/><br/>
  <em>fig1 — The queue: 3 requests waited up to 6.4s, 0 errors</em>
</p>

<p align="center">
  <img src="replay/fig2-the-message.png" alt="fig2-the-message: The ceiling is readable" width="600"/><br/>
  <em>fig2 — The ceiling is readable: opencode shows the message, model explains it</em>
</p>

<p align="center">
  <img src="replay/replay.gif" alt="replay: animated demo" width="600"/><br/>
  <em>Animated replay — frame 1 carries the claim (Outlook-safe)</em>
</p>

Run the scenario yourself:
```bash
python scripts/replay_scenario.py
# Output in replay/: transcripts, limiter.jsonl, session.json, results.json
```

---

## License

MIT License — see [LICENSE](LICENSE) for details.

Copyright (c) 2026 Fabio Matricardi — fabio.matricardi@gmail.com

---

## Related

- **OpenCode:** https://opencode.ai
- **OpenRouter Limits Docs:** https://openrouter.ai/docs/api_reference/limits
- **Weekly writing on local AI:** [The Poor GPU Guy on Substack](https://thepoorgpuguy.substack.com)
