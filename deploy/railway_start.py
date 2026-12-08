"""Railway start command: the API and the agent worker in one container.

Railway mounts a volume on one service only, and both processes write the same SQLite file,
so they share a container. If either process exits, the other is stopped and this exits
non-zero, so Railway's restart policy brings the whole service back.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from typing import Mapping, Sequence


def commands(env: Mapping[str, str]) -> list[list[str]]:
    port = str(env.get("PORT") or "8000")
    api = [sys.executable, "-m", "uvicorn", "--factory", "insurenow.api:app_factory",
           "--host", "0.0.0.0", "--port", port]
    worker = [sys.executable, "-m", "insurenow.worker", "start"]
    return [api, worker]


def child_env(env: Mapping[str, str]) -> dict[str, str]:
    """The environment both processes get. With a Railway volume attached, the database is
    forced onto it: a DB_PATH outside the volume (say a copied "insurenow.db") would live in
    the container's own disk and be wiped on every redeploy."""
    out = dict(env)
    mount = (env.get("RAILWAY_VOLUME_MOUNT_PATH") or "").rstrip("/")
    if mount:
        current = env.get("DB_PATH") or ""
        if not (os.path.isabs(current) and (current + "/").startswith(mount + "/")):
            out["DB_PATH"] = f"{mount}/insurenow.db"
            print(f"railway_start: DB_PATH set to {out['DB_PATH']} (on the volume)", flush=True)
    elif env.get("RAILWAY_ENVIRONMENT"):
        print("railway_start: WARNING no volume attached: the database is lost on every redeploy", flush=True)
    return out


def _stop(procs: Sequence[subprocess.Popen], grace_s: float) -> None:
    for p in procs:
        if p.poll() is None:
            p.terminate()
    deadline = time.monotonic() + grace_s
    for p in procs:
        try:
            p.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            p.kill()


def run(cmds: Sequence[Sequence[str]], *, poll_s: float = 1.0, grace_s: float = 20.0,
        env: Mapping[str, str] | None = None) -> int:
    procs = [subprocess.Popen(list(c), env=dict(env) if env is not None else None) for c in cmds]
    stopping = {"sig": None}

    def on_signal(signum, _frame):
        stopping["sig"] = signum

    old = {s: signal.signal(s, on_signal) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        while True:
            if stopping["sig"] is not None:      # Railway redeploy or stop: shut both down cleanly
                _stop(procs, grace_s)
                return 0
            for p in procs:
                code = p.poll()
                if code is not None:
                    _stop(procs, grace_s)
                    return code or 1             # even a clean exit means half the service is gone
            time.sleep(poll_s)
    finally:
        for s, h in old.items():
            signal.signal(s, h)


if __name__ == "__main__":
    sys.exit(run(commands(os.environ), env=child_env(os.environ)))
