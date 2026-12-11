"""Run tests/public against the service at BASE_URL.

If nothing answers at BASE_URL, start the service there for the duration of the run (against
DATABASE_URL), so `make test` works whether or not `make run` is already running in another terminal.
"""
from __future__ import annotations

import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlparse

from envrun import ROOT, load_dotenv


def is_up(base_url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{base_url}/healthz", timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


def main() -> int:
    env = load_dotenv()
    base_url = env.setdefault("BASE_URL", "http://localhost:8000").rstrip("/")
    if not env.get("DATABASE_URL"):
        print("Set DATABASE_URL (the database the service uses): the public tests read raw_records.")
        return 2
    server = None
    if not is_up(base_url):
        url = urlparse(base_url)
        print(f"Nothing is running at {base_url}; starting the service for this test run.")
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "--factory", "app.main:create_app", "--host", url.hostname or "127.0.0.1",
             "--port", str(url.port or 8000), "--no-access-log"], cwd=ROOT, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 30
        while not is_up(base_url):
            if server.poll() is not None or time.time() > deadline:
                print("The service did not start. Run `make run` to see why.")
                server.kill()
                return 2
            time.sleep(0.3)
    try:
        return subprocess.call([sys.executable, "-m", "pytest", "tests/public", *sys.argv[1:]], cwd=ROOT, env=env)
    finally:
        if server is not None:
            server.terminate()
            server.wait(timeout=15)


if __name__ == "__main__":
    sys.exit(main())
