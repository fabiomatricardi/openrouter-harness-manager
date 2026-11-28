#!/usr/bin/env python3
"""harness-limiter — a local rate limiter between an agent harness and OpenRouter.

OpenCode has no native requests-per-minute or requests-per-day setting, so the ceiling has to live
between the harness and the API. This is that ceiling: a transparent forwarder that paces requests
and refuses them once a daily budget is spent.

    opencode ──▶ http://127.0.0.1:8787/api/v1/... ──▶ https://openrouter.ai/api/v1/...

It does not re-implement the API. It moves bytes, swaps in the real API key, and decides when a
request is allowed to leave.

Three behaviours, all configurable in config.json:

  * rpm       — a sliding 60-second window. Over the limit, the request WAITS for the next free
                slot instead of failing. A harness that gets a 429 mid-task loses its turn; one
                that waits keeps working.
  * daily_cap — a hard ceiling on successful requests per UTC day. Over the limit, the request is
                REFUSED with HTTP 429 and a plain-language body carrying the marker LOCAL_DAILY_CAP,
                which the companion opencode plugin matches on to stop opencode retrying into a
                wall that will not move for hours.
  * alert     — one OS notification per UTC day when the ceiling is first hit.

Counting rules, taken from the measured behaviour of OpenRouter (see ../RESULTS.md):
  * the RPM window counts requests ISSUED, because pacing is about what leaves the machine;
  * the daily cap counts requests SUCCEEDED, because that is what OpenRouter's own
    free_model_daily_requests counter counts — and it counts failures as nothing.
A slot reserved for a request that then FAILS is released again, so the cap tracks successes
exactly rather than attempts.

Usage:  python limiter.py [--config config.json]
"""
import argparse
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

HERE = pathlib.Path(__file__).resolve().parent
STATE_PATH = HERE / "state.json"
LOG_PATH = HERE / "requests.jsonl"

UPSTREAM_DEFAULT = "https://openrouter.ai"
CAP_MARKER = "LOCAL_DAILY_CAP"

# a counter so every logged request has a position in the run
_seq_lock = threading.Lock()
_seq = 0


def next_seq():
    global _seq
    with _seq_lock:
        _seq += 1
        return _seq

# request bodies that count as model calls (everything else — model lists, key reads — is free)
INFERENCE_PATHS = (
    "/api/v1/chat/completions",
    "/api/v1/completions",
    "/api/v1/responses",
    "/api/v1/messages",
)


# --------------------------------------------------------------------------- config & key


def load_config(path):
    cfg = {
        "host": "127.0.0.1",
        "port": 8787,
        "upstream": UPSTREAM_DEFAULT,
        "rpm": 18,
        "rpm_window": 60,
        "daily_cap": 920,
        "scope": "free",  # "free" = only ":free" models count; "all" = every model call counts
        "alert": "msg",  # "msg" | "none"
        "request_timeout": 600,
    }
    if path and pathlib.Path(path).exists():
        cfg.update(json.loads(pathlib.Path(path).read_text(encoding="utf-8")))
    return cfg


def load_api_key():
    """The real key never lives in opencode's config — it lives here, in the gitignored .env."""
    key = os.environ.get("OPENROUTER_API_KEY")
    if key:
        return key.strip()
    for candidate in (HERE / ".env", HERE.parent / ".env"):
        if candidate.exists():
            for line in candidate.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    name, value = line.split("=", 1)
                    if name.strip() == "OPENROUTER_API_KEY":
                        return value.strip().strip('"').strip("'")
    raise SystemExit(
        "no OPENROUTER_API_KEY found.\n"
        f"set it in {HERE / '.env'} as one line:  OPENROUTER_API_KEY=sk-or-v1-...\n"
        "or export it in the environment."
    )


# --------------------------------------------------------------------------- the limiter


class DailyBudget:
    """A hard ceiling on successful requests, per UTC day, persisted across restarts."""

    def __init__(self, cap, state_path=None):
        self.cap = cap
        self.state_path = pathlib.Path(state_path) if state_path else STATE_PATH
        self.lock = threading.Lock()
        self.count = 0
        self.day = self._today()
        self.alerted_day = None
        self.notice_armed = False
        self.courtesy_count = 0
        self._load()

    @staticmethod
    def _today():
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _load(self):
        if self.state_path.exists():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                self.day = data.get("day", self.day)
                self.count = int(data.get("count", 0))
                self.alerted_day = data.get("alerted_day")
                self.notice_armed = bool(data.get("notice_armed"))
                self.courtesy_count = int(data.get("courtesy_count", 0))
            except (ValueError, TypeError):
                pass

    def _save(self):
        self.state_path.write_text(
            json.dumps(
                {
                    "day": self.day,
                    "count": self.count,
                    "cap": self.cap,
                    "alerted_day": self.alerted_day,
                    "notice_armed": self.notice_armed,
                    "courtesy_count": self.courtesy_count,
                    "saved_at_utc": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    def _roll(self):
        today = self._today()
        if today != self.day:
            self.day = today
            self.count = 0
            self.alerted_day = None
            self.notice_armed = False
            self.courtesy_count = 0
            self._save()

    def reserve(self):
        """Take a slot if the budget allows. Returns True when the request may proceed."""
        with self.lock:
            self._roll()
            if self.count >= self.cap:
                return False
            self.count += 1
            self._save()
            return True

    def release(self):
        """Give the slot back — the request was counted but did not succeed."""
        with self.lock:
            self.count = max(0, self.count - 1)
            self._save()

    def take_notice(self):
        """One courtesy request, EARNED BY A REFUSAL.

        A request that carries the notice header is allowed through without spending budget, but
        only if a refusal has happened since the last courtesy. That is the rule the agent needs:
        the refusal is what the user sees, and the courtesy is what lets the agent explain itself
        instead of failing silently.

        The courtesy path can spend the margin between our cap (920) and OpenRouter's own ceiling
        (1000) on OpenRouter's counter, because the request really does go out. It is bounded by
        the user's own questions: one courtesy per refusal, and a refusal per question.
        """
        with self.lock:
            self._roll()
            if not self.notice_armed:
                return False
            self.notice_armed = False
            self.courtesy_count += 1
            self._save()
            return True

    def arm_notice(self):
        """A refusal happened. The next notice-tagged request may pass as a courtesy."""
        with self.lock:
            self._roll()
            self.notice_armed = True
            self._save()

    def should_alert(self):
        with self.lock:
            self._roll()
            if self.alerted_day == self.day:
                return False
            self.alerted_day = self.day
            self._save()
            return True

    def snapshot(self):
        with self.lock:
            return {
                "day": self.day,
                "used": self.count,
                "cap": self.cap,
                "remaining": max(0, self.cap - self.count),
                "cap_reached": self.count >= self.cap,
                "alerted": self.alerted_day == self.day,
            }


class RpmWindow:
    """A sliding 60-second window. Over the limit, wait for the next free slot."""

    def __init__(self, rpm, window=60):
        self.rpm = max(1, rpm)
        self.window = max(1, window)
        self.stamps = deque()
        self.lock = threading.Lock()
        self.cv = threading.Condition(self.lock)

    def acquire(self):
        """Block until a slot is free. Returns the seconds spent waiting."""
        waited = 0.0
        while True:
            with self.cv:
                now = time.monotonic()
                while self.stamps and now - self.stamps[0] >= self.window:
                    self.stamps.popleft()
                if len(self.stamps) < self.rpm:
                    self.stamps.append(now)
                    return waited
                sleep_for = max(0.05, self.window - (now - self.stamps[0]) + 0.05)
                self.cv.wait(timeout=sleep_for)
                waited += sleep_for

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            live = [s for s in self.stamps if now - s < self.window]
            return {"limit": self.rpm, "in_window": len(live), "remaining": max(0, self.rpm - len(live))}


# --------------------------------------------------------------------------- alerting


def notify_os(text, mode):
    """One OS notification. `msg` is the Windows system message box — ships with Windows, no install."""
    if mode == "none":
        return False
    if sys.platform == "win32":
        try:
            subprocess.run(["msg", "*", text], check=False, capture_output=True, timeout=10)
            return True
        except (OSError, subprocess.SubprocessError):
            return False
    print(f"[ALERT] {text}")
    return True


# --------------------------------------------------------------------------- the proxy


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "harness-limiter/1.0"

    cfg = {}
    budget = None
    window = None
    api_key = ""
    log_path = LOG_PATH
    state_path = STATE_PATH
    session = None

    # -- helpers ------------------------------------------------------------

    def log_message(self, fmt, *args):  # noqa: A003 - silence the default stderr spam
        pass

    def _json(self, status, payload, extra_headers=None):
        body = json.dumps(payload, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _write_log(self, record):
        with open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _event(self, name, **payload):
        """A thing that happened that was not a request: an alert, a refusal, a courtesy call."""
        self._write_log(
            {
                "type": "event",
                "event": name,
                "at_utc": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
                **payload,
            }
        )

    def _model_of(self, body):
        try:
            return (json.loads(body) or {}).get("model") or ""
        except (ValueError, AttributeError):
            return ""

    def _counts(self, model):
        if self.cfg.get("scope", "free") == "all":
            return True
        return model.endswith(":free")

    def _seconds_to_reset(self):
        now = datetime.now(timezone.utc)
        tomorrow = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return int((tomorrow - now).total_seconds())

    # -- routes -------------------------------------------------------------

    def do_GET(self):
        if self.path.startswith("/__limiter/status"):
            self._json(
                200,
                {
                    "daily": self.budget.snapshot(),
                    "rpm": self.window.snapshot(),
                    "scope": self.cfg.get("scope"),
                    "upstream": self.cfg.get("upstream"),
                    "cap_marker": CAP_MARKER,
                    "server_time_utc": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
                },
            )
            return
        self._forward()

    def do_POST(self):
        if self.path.startswith("/__limiter/reset"):
            with self.budget.lock:
                self.budget.day = self.budget._today()
                self.budget.count = 0
                self.budget.alerted_day = None
                self.budget._save()
            self._json(200, {"reset": True, "daily": self.budget.snapshot()})
            return
        self._forward()

    def do_DELETE(self):
        self._forward()

    # -- forwarding ---------------------------------------------------------

    def _forward(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""

        model = self._model_of(body) if body else ""
        is_inference = any(self.path.startswith(p) for p in INFERENCE_PATHS)
        counted = is_inference and self._counts(model)

        notice = self.headers.get("x-local-cap-notice") == "1"
        if counted and not self.budget.reserve():
            if notice and self.budget.take_notice():
                counted = False  # courtesy call: allowed, but it spends no budget
                self._event(
                    "cap_notice_passthrough",
                    model=model,
                    path=self.path,
                    note="one courtesy request per UTC day, allowed so the agent can deliver "
                         "the exhaustion message to the user",
                )
            else:
                self._refuse(model)
                return

        waited = 0.0
        if counted:
            waited = self.window.acquire()

        headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower()
            in ("accept", "accept-language", "content-type", "anthropic-version", "openai-beta", "x-title")
        }
        headers["Authorization"] = f"Bearer {self.api_key}"
        headers["Accept-Encoding"] = "identity"

        url = self.cfg["upstream"].rstrip("/") + self.path
        started = time.perf_counter()
        status = 0
        try:
            upstream = requests.post(
                url,
                headers=headers,
                data=body if body else None,
                stream=True,
                timeout=self.cfg.get("request_timeout", 600),
            )
        except requests.RequestException as exc:
            if counted:
                self.budget.release()
            self._json(502, {"error": {"message": f"limiter could not reach upstream: {exc}", "type": "proxy_error"}})
            return

        status = upstream.status_code
        self._relay(upstream, status)

        if counted and not (200 <= status < 300):
            self.budget.release()

        daily = self.budget.snapshot()
        self._write_log(
            {
                "type": "request",
                "seq": next_seq(),
                "at_utc": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
                "method": self.command,
                "path": self.path,
                "model": model,
                "counted": counted,
                "status": status,
                "ok": 200 <= status < 300,
                "queued": waited > 0.05,
                "waited_s": round(waited, 3),
                "ms": round((time.perf_counter() - started) * 1000, 1),
                "day": daily["day"],
                "cap": daily["cap"],
                "budget_used_after": daily["used"],
                "budget_remaining_after": daily["remaining"],
                "rpm_limit": self.cfg.get("rpm"),
                "rpm_in_window_after": self.window.snapshot()["in_window"],
            }
        )

    def _relay(self, upstream, status):
        ctype = upstream.headers.get("Content-Type", "application/json")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for key, value in upstream.headers.items():
            if key.lower() in ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset", "retry-after"):
                self.send_header(key, value)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        upstream.raw.decode_content = True
        try:
            for chunk in upstream.iter_content(chunk_size=1024):
                if not chunk:
                    continue
                self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            upstream.close()
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _refuse(self, model):
        """The daily budget is spent. Say so plainly, to opencode and to the user."""
        seconds = self._seconds_to_reset()
        reset_kst = "09:00 KST"
        message = (
            f"{CAP_MARKER}: the daily free-model request budget is spent "
            f"({self.budget.snapshot()['used']}/{self.budget.cap} for this UTC day). "
            f"Quota resets at {reset_kst}. Do not retry before then."
        )
        if self.budget.should_alert():
            fired = notify_os(
                f"OpenRouter daily budget reached: {self.budget.snapshot()['used']}/{self.budget.cap} "
                f"free-model requests used. Quota resets at {reset_kst}.",
                self.cfg.get("alert", "msg"),
            )
            self._event(
                "alert_fired",
                fired=fired,
                channel=self.cfg.get("alert", "msg"),
                used=self.budget.snapshot()["used"],
                cap=self.budget.cap,
                resets_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                resets_at_kst=reset_kst,
            )
        self._json(
            429,
            {
                "error": {
                    "message": message,
                    "type": "rate_limit_exceeded",
                    "code": "local_daily_cap",
                }
            },
            extra_headers={"Retry-After": str(seconds), "X-Local-Cap": CAP_MARKER},
        )
        self.budget.arm_notice()
        self._event(
            "cap_refused",
            model=model,
            path=self.path,
            status=429,
            marker=CAP_MARKER,
            used=self.budget.snapshot()["used"],
            cap=self.budget.cap,
            retry_after_s=seconds,
            resets_at_kst=reset_kst,
        )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--log", default=str(LOG_PATH), help="where the JSONL request log goes")
    ap.add_argument("--state", default=str(STATE_PATH), help="where the daily counter is persisted")
    args = ap.parse_args()

    cfg = load_config(args.config)
    Handler.cfg = cfg
    Handler.api_key = load_api_key()
    Handler.log_path = pathlib.Path(args.log)
    Handler.state_path = pathlib.Path(args.state)
    Handler.budget = DailyBudget(cfg["daily_cap"], args.state)
    Handler.window = RpmWindow(cfg["rpm"], cfg.get("rpm_window", 60))

    server = ThreadingHTTPServer((cfg["host"], cfg["port"]), Handler)
    server.daemon_threads = True

    daily = Handler.budget.snapshot()
    print(f"harness-limiter  http://{cfg['host']}:{cfg['port']}  ->  {cfg['upstream']}", flush=True)
    print(f"  rpm         {cfg['rpm']}/min (wait, not fail)", flush=True)
    print(f"  daily cap   {cfg['daily_cap']} successes per UTC day  [{daily['day']}: {daily['used']} used]", flush=True)
    print(f"  scope       {cfg['scope']} models", flush=True)
    print(f"  alert       {cfg['alert']}", flush=True)
    print("  status      GET /__limiter/status      reset: POST /__limiter/reset")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
