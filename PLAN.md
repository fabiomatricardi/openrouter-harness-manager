# Plan — a rate limiter that opencode can respect

**Written 2026-11-27, after the OpenRouter runs (phase 1, run 1, run 2) and a reading of the OpenCode V2 docs.**

## The question

Fabio's problem: an agent harness like opencode fires requests far faster than a free-tier API allows.
He wants a hard ceiling he controls — **requests per minute** and **total allowed per day (say 920)** —
with two visible consequences: an **alert to the OS** when the total is reached, and a **message readable
from opencode** so the agent knows what happened instead of silently failing.

## Answer 1 — there is no native RPM/RPD setting in `opencode.jsonc`

Checked against the OpenCode V2 configuration guide (https://opencode.ai/docs/config) and the providers
guide (https://opencode.ai/docs/providers). The full configuration surface is:

`model`, `default_agent`, `agents`, `permissions`, `policies`, `plugins`, `mcp`, `skills`, `instructions`,
`references`, `formatter`, `lsp`, `websearch`, `compaction`, `warming`, `worktrees`, `media`, `output`,
`snapshots`, `shell`, `username`, `update`, `experimental`.

**Nothing in that list is a request-rate limiter.** The provider surface is equally explicit — it has
`settings.baseURL`, `headers`, `body`, `settings.headerTimeout / chunkTimeout / timeout / encoding /
transport`, `apiKey`, `env`, `package`, `models`, `variants`, and `policies` (`provider.use` allow/deny).
No RPM, no RPD, no daily budget, no quota field anywhere.

**Conclusion: no configuration file can do this.** It has to be code — either inside opencode or between
opencode and OpenRouter.

## Answer 2 — there are three seams, and they are not equally good

### Seam A — `providers.openrouter.settings.baseURL` → a local proxy

The providers guide says explicitly: *"Keep the native OpenRouter package when overriding its endpoint or
routing through an OpenRouter-compatible gateway. This preserves OpenRouter request and reasoning
behavior."* So:

```jsonc title="opencode.jsonc"
{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "openrouter": {
      "settings": {
        "baseURL": "http://127.0.0.1:8787/api/v1"
      }
    }
  }
}
```

No `package` override → opencode keeps its **native OpenRouter runtime** (reasoning models, `:free` routing,
model catalog) and only the network hop changes. The proxy is a transparent forwarder.

### Seam B — an opencode plugin (V2 plugin API)

The server-plugin API exposes session hooks that see every model call:

| hook | what it sees | what it can do |
|---|---|---|
| `model.request` | assembled request, `headers`, `options`; scoped by `{ providerID }` | modify headers/options |
| `http.request` | the native `Request` object; `event.kind` = `primary` / `compaction` / `title` / `generate` | modify the request; **await** inside it |
| `http.response` | the native `Response` | replace it |
| `retry` | `event.error { type, message, status }`, `event.attempt`, `event.decision` | veto a retry, or change its delay |

Hook callbacks may return `Promise<void>`, so `http.request` **can await a delay** — that is a rate limiter
without any proxy. `http.response` sees the status, so successes can be counted the way OpenRouter counts
them. `ctx.storage` gives durable JSON counters.

### Seam C — both, which is what I recommend

The plugin is the wrong place to be the *only* enforcement point, for three concrete reasons:

1. **It only sees opencode.** The same key is also called by scripts, by `curl`, by other harnesses.
   A proxy is the single choke point for *all* of them.
2. **The API key.** With a proxy, the real `OPENROUTER_API_KEY` lives in the proxy's own gitignored
   `.env` and is injected on the way out. opencode can be given a placeholder.
3. **The OS alert.** A toast is a Windows notification; a background process is the natural place to raise
   it. A plugin can shell out to do it, but that is a plugin doing a process's job.

The plugin is still needed for two things the proxy cannot do:

- **Stop opencode burning retries on our own cap.** The `retry` hook can veto the built-in retry of a 429
  that carries our marker, so the cap is reported once instead of three times.
- **Make the message visible to the model**, not only to the user: `model.request` can inject a system line
  explaining the exhausted budget and the reset time.

## The design

### The app — `harness-limiter`

A single-file Python service (`ThreadingHTTPServer` + `requests`, both already on this machine) on
`127.0.0.1:8787`. It is a **transparent forwarder**: it does not re-implement the API, it moves bytes.

```
opencode ──POST /api/v1/chat/completions──▶ harness-limiter ──▶ api.openrouter.ai
                (Authorization: placeholder)   (injects the real key)
```

### The three behaviours

**1 — Requests per minute: queue, do not fail.**

A sliding 60-second window over forwarded requests. When the window is full, the request **waits** for the
next free slot instead of being rejected. An agent harness that gets a 429 mid-task loses its turn;
one that waits keeps working. Configurable as `rpm` (default **18**, under OpenRouter's documented 20).

> Why 18 and not 20: the documented 20/min was never measured on this account (see `RESULTS.md`), and the
> daily counter *lags*. A limiter that sits exactly on a limit it cannot verify is a limiter that fails
> open. 18 leaves two slots of headroom and still moves a harness at a useful speed.

**2 — Total per day: reject, with a message.**

A daily counter with the cap set in the config (**default 920** = 1000 minus a safety margin). The day
boundary is **UTC**, because OpenRouter's is: their window rolls at **09:00 KST**. On reaching the cap the
proxy stops forwarding and answers opencode with:

```json
{
  "error": {
    "message": "LOCAL_DAILY_CAP reached: 920 of 920 free-model requests used for this UTC day. Quota resets at 09:00 KST. Do not retry before then.",
    "type": "rate_limit_exceeded",
    "code": "local_daily_cap"
  }
}
```

HTTP **429** with `Retry-After: <seconds to reset>`. The string `LOCAL_DAILY_CAP` is the marker the
companion plugin's `retry` hook matches on, so opencode does not retry three times against a cap that will
not lift for hours.

**3 — OS alert, once, when the cap is hit.**

On Windows, `msg.exe * "<text>"` raises a system message box with **zero install** (it ships with Windows).
A PowerShell toast is the prettier alternative but needs an AppUserModelID to register, so `msg.exe` is the
default and the toast is an option behind a flag. The alert fires **once per day**, not once per request,
or a 920-request backlog would produce 920 message boxes.

### What the OpenRouter experiment says the limiter must get right

These are measured facts, not assumptions — they come from `../RESULTS.md`:

1. **Count successes, not attempts.** OpenRouter's `free_model_daily_requests` counts **successes only**
   (run 1: 20 successes → `used: 20`; the 10 rejected requests were never counted). A limiter that counts
   attempts would stop early; one that counts failures would never stop.
2. **The counter lags.** Read immediately after a burst it showed 15; 2m39s later, 20. **The limiter's own
   counter is the truth it enforces on — never the remote one.** It may *report* the remote one for
   comparison, but it must not depend on it.
3. **Upstream 429s are not your cap.** The real wall on `:free` models in both runs was
   `provider_error_code: tpm_rate_limit_exceeded` / `limit_source: upstream_provider_shared_pool` —
   *someone else's* tokens-per-minute pool. A limiter that treats every 429 as "our" budget is wrong, and a
   limiter that treats an upstream 429 as the platform cap is also wrong. The proxy must classify, exactly as
   `scripts/burst.py` does: platform vs upstream vs unknown.
4. **Rotation is not a free lunch.** Run 2 spread 3 requests over 8 models and got *fewer* successes per
   minute (16) than run 1's concentrated burst (20). Rotation does not defeat the cap; it only spreads the
   upstream throttles.

### Logging and the replay/artifact requirement

The proxy writes one JSONL line per request — timestamp, model, status, latency, verdict — and a small
`state.json` with the counters. **That log is the same shape as `experiments/openrouter-limits/results.json`**,
so the letter's replay artifact can be rendered from the limiter's own day of traffic rather than from a
synthetic burst. The limiter is therefore both the tool and a second experiment.

## The opencode side, in full

```jsonc title="opencode.jsonc"
{
  "$schema": "https://opencode.ai/config.json",
  "model": "openrouter/nvidia/nemotron-3.5-lightning:free",
  "providers": {
    "openrouter": {
      "settings": {
        "baseURL": "http://127.0.0.1:8787/api/v1"
      }
    }
  },
  "plugins": [
    { "package": "./plugins/opencode-local-cap", "options": { "cap": 920 } }
  ]
}
```

The companion plugin is small: a `retry` hook that vetoes retries on `LOCAL_DAILY_CAP`, and a
`model.request` hook scoped to `{ providerID: "openrouter" }` that injects one system line when the budget
is exhausted, so the model can tell the user what is wrong instead of retrying into it.

## Decisions taken (Fabio, 2026-11-27)

| question | answer |
|---|---|
| Build the proxy, the plugin, or both? | **Both.** The proxy is the single choke point; the plugin does the two things only opencode can do. |
| Language | **Python** — `requests` is already installed and the experiment scripts are Python. |
| Which requests count against the 920/day cap? | **Only `:free` models** — it mirrors OpenRouter's own `free_model_daily_requests` counter, which is scoped to free models. |
| When does the daily budget reset? | **The UTC day**, rolling at **09:00 KST** — exactly OpenRouter's window, so the two counters line up. |

**Built and tested** — see [`README.md`](README.md). The implementation is `limiter.py`, the
companion plugin is `plugins/opencode-local-cap/`.

### What run 3 changed in this plan

Run 3 measured **40 successful requests in 27 seconds** with no platform 429, so the documented
20 requests/minute was **not** the wall on this account. Two consequences for the limiter:

1. **18 rpm, not 20.** The documented cap was never confirmed on this account, and a limiter that
   sits exactly on a limit it cannot verify fails open. 18 leaves two slots of headroom.
2. **The cap is still worth having.** It is not a safety net against a documented wall any more —
   it is a budget *Fabio chooses*, so that a runaway agent loop cannot quietly spend the day's
   1,000 requests before he notices. That is a different justification, and the README says so.

## What is NOT decided here

- **Whether opencode's global config is edited now.** The config change is a `baseURL` plus the plugin
  entry; it lives in `~/.config/opencode/opencode.jsonc`, outside this repo, so it is Fabio's call.

## Decisions needed from Fabio

1. **Build the proxy app, or the plugin only, or both?**
2. **Language:** Python (recommended) or Node/Bun?
3. **Where the cap applies:** all requests through the proxy, or only `:free` models?
4. **The daily window:** copy OpenRouter's UTC day (resets 09:00 KST, recommended) or use a local midnight?
