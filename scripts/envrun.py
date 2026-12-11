"""Run a command with settings from .env added to the environment (real environment variables win).

    python scripts/envrun.py python seed/load_seed.py

Used by the Makefile so that DATABASE_URL in .env reaches tools that only read the environment.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path = ROOT / ".env") -> dict[str, str]:
    env = dict(os.environ)
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            env.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    return env


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: envrun.py COMMAND [ARGS...]")
    cmd = [sys.executable if sys.argv[1] == "python" else sys.argv[1], *sys.argv[2:]]
    sys.exit(subprocess.call(cmd, env=load_dotenv(), cwd=ROOT))
