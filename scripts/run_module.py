"""Run a Portfolio Desk module with this checkout's isolated interpreter."""

import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def virtual_python(root=ROOT):
    return root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def project_environment(root=ROOT):
    return {**os.environ, "PYTHONPATH": str(root / "src"), "PYTHONUTF8": "1"}


def main():
    if len(sys.argv) < 2 or not sys.argv[1].startswith("robinhood_review"):
        print("Usage: python scripts/run_module.py robinhood_review[.module] [arguments]", file=sys.stderr)
        return 2
    interpreter = virtual_python()
    if not interpreter.is_file():
        print("The project virtual environment is missing. Run the desktop bootstrap first.", file=sys.stderr)
        return 2
    return subprocess.call([str(interpreter), "-m", *sys.argv[1:]], cwd=ROOT, env=project_environment())


if __name__ == "__main__":
    raise SystemExit(main())
