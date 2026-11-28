/**
 * opencode-local-cap — makes the local limiter's daily ceiling legible inside opencode.
 *
 * The limiter (../../limiter.py) refuses a request once the daily budget is spent, with an
 * HTTP 429 whose body carries the marker LOCAL_DAILY_CAP. Three things still need doing here,
 * because only opencode can do them:
 *
 *   1. Stop opencode burning its built-in retries against a wall that will not move for hours.
 *      The `retry` hook vetoes the retry when the error carries our marker.
 *   2. Tell the MODEL, not only the user. The `context` hook pushes one system line explaining
 *      that the budget is spent and when it resets, so the agent stops trying and says so.
 *   3. Let the model actually READ that explanation. A refused request never reaches the model,
 *      so a system line alone would be delivered to nobody. The `model.request` hook tags the
 *      request with `x-local-cap-notice`, and the limiter lets exactly ONE such request per UTC
 *      day through without spending budget — a courtesy call so the agent can deliver the
 *      message instead of failing silently. It is the headroom in the 920-vs-1000 margin that
 *      pays for it.
 *
 * Load it: it lives in .opencode/plugins/, so opencode finds it automatically in this project.
 */
import { Plugin } from "@opencode/plugin"

const MARKER = "LOCAL_DAILY_CAP"

export default Plugin.define({
  id: "opencode-local-cap",
  async setup(ctx) {
    const options = (ctx.options ?? {}) as { baseURL?: string }
    const baseURL = options.baseURL ?? "http://127.0.0.1:8787"

    const status = async () => {
      try {
        const response = await fetch(`${baseURL}/__limiter/status`)
        if (!response.ok) return undefined
        return await response.json()
      } catch {
        // The limiter being down must never break the session.
        return undefined
      }
    }

    // 1. Do not retry a refusal that will not lift.
    await ctx.session.hook("retry", (event) => {
      const status = event.error.status
      const message = event.error.message ?? ""
      if (status === 429 && message.includes(MARKER)) {
        event.decision = { retry: false }
      }
    })

    // 2. Say it in the model's own context, so it can tell the user instead of looping.
    await ctx.session.hook(
      "context",
      async (event) => {
        const current = await status()
        if (!current?.daily?.cap_reached) return
        event.system.push({
          type: "text",
          text:
            `The OpenRouter free-model request budget for this UTC day is spent ` +
            `(${current.daily.used}/${current.daily.cap}). The quota resets at 09:00 KST. ` +
            `Do not retry API calls for now — tell the user the budget is exhausted and ` +
            `offer a paid model or a local model as the alternative.`,
        })
      },
      { providerID: "openrouter" },
    )

    // 3. Tag the request so the limiter can let this one through to deliver the message.
    await ctx.session.hook(
      "model.request",
      async (event) => {
        const current = await status()
        if (!current?.daily?.cap_reached) return
        event.headers["x-local-cap-notice"] = "1"
      },
      { providerID: "openrouter" },
    )
  },
})
