#!/usr/bin/env python3
"""Parse the recorded scenario into replay/results.json — the render source for the artifacts.

Reads:  replay/limiter.jsonl (the limiter's own log)      replay/session.json (opencode export)
        replay/steps.json     (which prompt ran in which part)  replay/state.json
Writes: replay/results.json   (tracked — everything downstream reads this, never the raw logs)

Same pattern as the OpenRouter experiment: the raw run is noise, the aggregate is the truth.
"""
import json
import pathlib

HERE = pathlib.Path(__file__).resolve().parent.parent
REPLAY = HERE / "replay"


def load(name):
    path = REPLAY / name
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_lines(name):
    path = REPLAY / name
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def transcript_events(path):
    """The transcript files are JSON-lines; pull out the parts that matter."""
    if not path.exists():
        return []
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("{"):
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return events


def summarise_part(label):
    events = transcript_events(REPLAY / f"transcript-{label}.txt")
    out = {
        "part": label,
        "text": None,
        "error": None,
        "error_type": None,
        "retries": 0,
        "tool_calls": 0,
        "finish_reason": None,
    }
    for event in events:
        kind = event.get("type")
        if kind == "text":
            out["text"] = (out["text"] or "") + event.get("part", {}).get("text", "")
        elif kind == "tool_use":
            out["tool_calls"] += 1
        elif kind == "retry":
            out["retries"] += 1
            out["error"] = (event.get("error") or {}).get("message")
            out["error_type"] = (event.get("error") or {}).get("type")
        elif kind == "error":
            out["error"] = (event.get("error") or {}).get("message")
            out["error_type"] = (event.get("error") or {}).get("type")
        elif kind == "step_finish":
            out["finish_reason"] = event.get("part", {}).get("reason")
    return out


def main():
    lines = load_lines("limiter.jsonl")
    steps = load("steps.json") or []
    session = load("session.json")
    state = load("state.json")
    config = json.loads((HERE / "config.replay.json").read_text(encoding="utf-8"))

    requests = [line for line in lines if line.get("type") == "request"]
    events = [line for line in lines if line.get("type") == "event"]

    parts = []
    for step in steps:
        summary = summarise_part(step["part"])
        summary["prompt"] = step["prompt"]
        summary["exit"] = step["exit"]
        summary["elapsed_s"] = step["elapsed_s"]
        parts.append(summary)

    refused = [e for e in events if e.get("event") == "cap_refused"]
    courtesy = [e for e in events if e.get("event") == "cap_notice_passthrough"]
    alerts = [e for e in events if e.get("event") == "alert_fired"]

    allowed = [r for r in requests if r.get("ok")]
    queued = [r for r in requests if r.get("queued")]
    counted = [r for r in requests if r.get("counted")]
    waited = [r["waited_s"] for r in queued]

    # the first instant the budget was spent, and the request that hit it
    cap_hit = None
    for request in requests:
        if request.get("counted") and request.get("budget_used_after") == request.get("cap"):
            cap_hit = request
            break

    result = {
        "scenario": {
            "what": "an opencode agent harnesses a remote free model through the local limiter",
            "config": config,
            "session_id": "ses-harness-limiter-replay",
            "steps": steps,
        },
        "parts": parts,
        "summary": {
            "requests_total": len(requests),
            "requests_allowed": len(allowed),
            "requests_counted": len(counted),
            "requests_queued": len(queued),
            "requests_refused": len(refused),
            "courtesy_calls": len(courtesy),
            "os_alerts": len(alerts),
            "longest_wait_s": round(max(waited), 3) if waited else 0.0,
            "total_waited_s": round(sum(waited), 3),
            "cap": config.get("daily_cap"),
            "budget_at_end": state.get("count") if state else None,
            "cap_hit_at_utc": cap_hit["at_utc"] if cap_hit else None,
            "cap_hit_after_requests": cap_hit.get("seq") if cap_hit else None,
            "retries_seen_by_opencode": sum(p.get("retries", 0) for p in parts),
            "model_explained_after_refusal": any(
                p.get("text") and "09:00 KST" in p["text"] for p in parts
            ),
        },
        "timeline": {
            "requests": requests,
            "events": events,
        },
        "session": {
            "info": (session or {}).get("info"),
            "message_count": len((session or {}).get("messages", [])),
        },
    }

    out = REPLAY / "results.json"
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")

    s = result["summary"]
    print(f"wrote {out.name}")
    print(f"  requests {s['requests_total']}  allowed {s['requests_allowed']}  "
          f"queued {s['requests_queued']}  refused {s['requests_refused']}")
    print(f"  courtesy calls {s['courtesy_calls']}  os alerts {s['os_alerts']}  "
          f"opencode retries {s['retries_seen_by_opencode']}")
    print(f"  longest wait {s['longest_wait_s']}s   cap hit at {s['cap_hit_at_utc']}")
    print(f"  model explained the refusal: {s['model_explained_after_refusal']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
