"""Start every SafeDig service in one terminal; Ctrl+C stops them all.

    backend\.venv\Scripts\python run_all.py              # API, worker, UI (dev), demo client
    backend\.venv\Scripts\python run_all.py --skip ui    # leave one or more out
    start-all.bat                                        # the same, by double-click or one word

Each line of output is prefixed with the service name. If a port is already
taken (an earlier copy still running), that service is skipped with a warning.
"""
from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACKEND = ROOT / "backend"
WINDOWS = os.name == "nt"
VENV_PY = BACKEND / ".venv" / ("Scripts/python.exe" if WINDOWS else "bin/python")
NPM = "npm.cmd" if WINDOWS else "npm"

# name: (command, working folder, port it listens on or None, colour)
SERVICES = {
    "api":    ([str(VENV_PY), "-m", "uvicorn", "app.api.main:app", "--port", "8010"], BACKEND, 8010, "36"),
    "worker": ([str(VENV_PY), "-m", "app.orchestrator.worker"], BACKEND, None, "35"),
    "ui":     ([NPM, "run", "dev"], ROOT / "frontend", 5173, "32"),
    "client": ([str(VENV_PY), "-m", "uvicorn", "demo_client.app:app", "--port", "8100"], ROOT, 8100, "33"),
}
URLS = {"api": "http://localhost:8010", "ui": "http://localhost:5173", "client": "http://localhost:8100"}

_print_lock = threading.Lock()


def say(name: str, colour: str, text: str) -> None:
    with _print_lock:
        print(f"\033[{colour}m{name:>6} |\033[0m {text}", flush=True)


def port_in_use(port: int) -> bool:
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=0.3):
                return True
        except OSError:
            continue
    return False


def pump(name: str, colour: str, proc: subprocess.Popen) -> None:
    for line in proc.stdout:  # type: ignore[union-attr]
        say(name, colour, line.rstrip())
    say(name, colour, f"exited with code {proc.wait()}")


def stop(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if WINDOWS:  # /T also ends children, e.g. the node process behind npm.cmd
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.terminate()


def main() -> int:
    parser = argparse.ArgumentParser(description="Start all SafeDig services.")
    parser.add_argument("--skip", nargs="*", default=[], choices=list(SERVICES), help="services to leave out")
    args = parser.parse_args()

    if WINDOWS:
        os.system("")  # turns on ANSI colours in the Windows console
    if not VENV_PY.exists():
        print(f"Python venv not found at {VENV_PY}. See README > First-time setup.")
        return 1
    if "ui" not in args.skip and not (ROOT / "frontend" / "node_modules").is_dir():
        print("frontend/node_modules is missing. Run 'npm install' in frontend first.")
        return 1

    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "FORCE_COLOR": "0"}
    running: list[tuple[str, subprocess.Popen]] = []
    for name, (cmd, cwd, port, colour) in SERVICES.items():
        if name in args.skip:
            continue
        if port and port_in_use(port):
            say(name, colour, f"port {port} is already in use; skipped (is an earlier copy still running?)")
            continue
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace", bufsize=1)
        running.append((name, proc))
        threading.Thread(target=pump, args=(name, colour, proc), daemon=True).start()
        say(name, colour, f"started (pid {proc.pid})" + (f" -> {URLS[name]}" if name in URLS else ""))

    if not running:
        print("Nothing was started.")
        return 1
    print("\nAll services launched. Open http://localhost:5173 . Press Ctrl+C to stop everything.\n", flush=True)
    try:
        while any(p.poll() is None for _, p in running):
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nStopping...", flush=True)
    finally:
        for _, proc in running:
            stop(proc)
        time.sleep(0.5)
    print("All services stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
