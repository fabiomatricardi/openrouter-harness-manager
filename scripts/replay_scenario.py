#!/usr/bin/env python3
"""Run the recorded harness-limiter scenario end to end, and leave everything a replay needs.

The full arc, in four movements:

  Part A  an opencode task runs through the limiter. Requests queue behind the rpm ceiling
          (the limiter WAITS, it does not fail) and the daily counter climbs to the cap.
  Part B  the next request is REFUSED. opencode shows the LOCAL_DAILY_CAP message. The plugin's
          retry hook makes sure it is shown once, not three times.
  Part C  the agent is asked again. The refusal has EARNED one courtesy call, so the limiter lets
          that one through without spending budget, and the model — which the plugin's context
          hook has already told that the budget is spent — can finally explain it to the user.

Everything it produces lands in replay/ and is tracked:
  replay/transcript-<part>.txt   what opencode printed for each part
  replay/session.json            the full session export
  replay/limiter.jsonl           the limiter's own log for this run
  replay/results.json            the aggregate, written by scripts/collect.py

Usage:  python scripts/replay_scenario.py
"""
import json
import pathlib
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent.parent
REPLAY = HERE / "replay"
CONFIG = HERE / "config.replay.json"
SESSION_ID = "ses-harness-limiter-replay"
PORT = 8787
STATUS = f"http://127.0.0.1:{PORT}/__limiter/status"


def opencode(args, **kwargs):
    """Run the opencode CLI. On Windows it is an npm shim (opencode.CMD), which CreateProcess
    cannot exec directly — it has to go through cmd.exe."""
    exe = shutil.which("opencode") or "opencode"
    if exe.lower().endswith((".cmd", ".bat")):
        return subprocess.run(
            subprocess.list2cmdline([exe] + args),
            shell=True, **kwargs,
        )
    return subprocess.run([exe] + args, **kwargs)


def wait_for_status(timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(STATUS, timeout=2) as response:
                return json.loads(response.read())
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(0.5)
    raise SystemExit(f"the limiter never answered on {STATUS} — is something else on port {PORT}?")


def status():
    with urllib.request.urlopen(STATUS, timeout=5) as response:
        return json.loads(response.read())


def run_opencode(prompt, part):
    """One opencode turn, captured verbatim."""
    started = time.time()
    proc = opencode(
        ["run", "--format", "json", "--session", SESSION_ID, "--title", f"harness-limiter {part}",
         "--auto", prompt],
        cwd=HERE, capture_output=True, text=True, timeout=900,
    )
    elapsed = round(time.time() - started, 2)
    out_path = REPLAY / f"transcript-{part}.txt"
    out_path.write_text(
        f'$ opencode run --session {SESSION_ID} --auto "{prompt}"\n'
        f"# exit={proc.returncode} elapsed={elapsed}s\n\n"
        f"{proc.stdout}\n"
        + (f"\n--- stderr ---\n{proc.stderr}\n" if proc.stderr.strip() else ""),
        encoding="utf-8",
    )
    print(f"  [{part}] exit={proc.returncode} in {elapsed}s -> {out_path.name}")
    return {"part": part, "prompt": prompt, "exit": proc.returncode, "elapsed_s": elapsed}


def port_is_busy(port):
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def main():
    if port_is_busy(PORT):
        raise SystemExit(
            f"something is already listening on {PORT}. Stop it first — the scenario starts its own "
            f"limiter so the log and the counters belong to this run alone."
        )
    REPLAY.mkdir(exist_ok=True)
    log_path = REPLAY / "limiter.jsonl"
    state_path = REPLAY / "state.json"
    for stale in (log_path, state_path, REPLAY / "session.json"):
        if stale.exists():
            stale.unlink()
    for old in REPLAY.glob("transcript-*.txt"):
        old.unlink()

    print("starting the limiter (demo limits: rpm 1 / window 8s / daily cap 4)...")
    limiter = subprocess.Popen(
        [sys.executable, str(HERE / "limiter.py"),
         "--config", str(CONFIG),
         "--log", str(log_path),
         "--state", str(state_path)],
        cwd=HERE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    steps = []
    try:
        current = wait_for_status()
        print(f"  limiter up: daily {current['daily']['used']}/{current['daily']['cap']}, "
              f"rpm {current['rpm']['limit']}")

        print("\nPart A - an agent works, the limiter queues and counts")
        phase_a = [
            ("a1", "Read the file config.replay.json in this folder and tell me the daily_cap "
                   "value in one sentence."),
            ("a2", "Reply with exactly: ALPHA and nothing else."),
            ("a3", "Reply with exactly: BETA and nothing else."),
            ("a4", "Reply with exactly: GAMMA and nothing else."),
        ]
        for label, prompt in phase_a:
            steps.append(run_opencode(prompt, label))
            current = status()
            print(f"      budget now {current['daily']['used']}/{current['daily']['cap']}")
            if current["daily"]["cap_reached"]:
                break

        print("\nPart B - the next request is refused, and opencode shows why")
        steps.append(run_opencode("Now list the files in this folder.", "b1"))
        current = status()
        print(f"      budget still {current['daily']['used']}/{current['daily']['cap']}")

        print("\nPart C - the agent is asked again, and can now explain")
        steps.append(run_opencode(
            "Do not call any tools. In two sentences: what does the LOCAL_DAILY_CAP message mean, "
            "and what should I do now?", "c1"))
        current = status()
        print(f"      budget still {current['daily']['used']}/{current['daily']['cap']}")
    finally:
        print("\nstopping the limiter...")
        limiter.terminate()
        try:
            limiter.wait(timeout=10)
        except subprocess.TimeoutExpired:
            limiter.kill()

    print("\nexporting the session...")
    export = opencode(["session", "export", SESSION_ID], cwd=HERE,
                      capture_output=True, text=True, timeout=300)
    if export.returncode == 0 and export.stdout.strip():
        (REPLAY / "session.json").write_text(export.stdout, encoding="utf-8")
        print(f"  session.json written ({len(export.stdout)} bytes)")
    else:
        print(f"  session export failed: {export.stderr.strip()[:300]}")

    (REPLAY / "steps.json").write_text(json.dumps(steps, indent=2), encoding="utf-8")
    print("\nnow: python scripts/collect.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
