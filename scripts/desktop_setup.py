"""Clone or fast-forward Portfolio Desk and verify an isolated local install."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

from run_module import ROOT, project_environment, virtual_python


REPOSITORY = "https://github.com/MchakkaGT/portfolio-desk.git"
ORIGINS = {REPOSITORY.lower(), REPOSITORY[:-4].lower(),
           "git@github.com:mchakkagt/portfolio-desk.git",
           "ssh://git@github.com/mchakkagt/portfolio-desk.git"}


def run(command, *, cwd=None, env=None, capture=False):
    return subprocess.run(command, cwd=cwd, env=env, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def git(root, *args):
    return run(["git", "-C", str(root), *args], capture=True).strip()


def prepare_checkout(destination, offline):
    if offline:
        if not (destination / "scripts" / "health_check.py").is_file():
            raise ValueError("--offline requires an existing Portfolio Desk checkout.")
        return
    if not shutil.which("git"):
        raise ValueError("Git is missing. Install Git for this operating system and reopen the terminal.")
    if not destination.exists() or destination.is_dir() and not any(destination.iterdir()):
        destination.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "--branch", "main", REPOSITORY, str(destination)])
        return
    if not (destination / ".git").exists():
        raise ValueError("Destination exists and is not a Git checkout. Use an empty folder.")
    if git(destination, "remote", "get-url", "origin").lower() not in ORIGINS:
        raise ValueError("Destination origin is not the Portfolio Desk repository.")
    if git(destination, "branch", "--show-current") != "main":
        raise ValueError("Destination is not on main. Review the current branch before updating.")
    if git(destination, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("Destination has local changes. Review them before updating.")
    run(["git", "-C", str(destination), "fetch", "origin", "main"])
    if subprocess.run(["git", "-C", str(destination), "merge-base", "--is-ancestor",
                       "HEAD", "FETCH_HEAD"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        raise ValueError("Local main is ahead of or diverged from origin/main. Review it before updating.")
    run(["git", "-C", str(destination), "merge", "--ff-only", "FETCH_HEAD"])


def setup(destination, offline, live):
    prepare_checkout(destination, offline)
    private = destination / "private"
    if private.is_symlink():
        raise ValueError("private/ is a symlink. Use a private local checkout with its own data directory.")
    private.mkdir(mode=0o700, exist_ok=True)
    interpreter = virtual_python(destination)
    if not interpreter.is_file():
        run([sys.executable, "-m", "venv", str(destination / ".venv")])
    env = project_environment(destination)
    run([str(interpreter), "-c", "import sys; assert sys.version_info >= (3,11), 'Python 3.11+ required'"], env=env)
    if os.name == "nt" and not offline:
        run([str(interpreter), "-m", "pip", "--disable-pip-version-check", "install",
             "--requirement", str(destination / "requirements.txt")], cwd=destination, env=env)
    run([str(interpreter), str(destination / "scripts/health_check.py"), "--tests", *(["--live"] if live else [])],
        cwd=destination, env=env)
    print(f"Setup verified in {destination}")
    print(f'Dashboard launch from the checkout: "{interpreter}" scripts/run_module.py robinhood_review.dashboard')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, default=ROOT, help="Checkout path. Defaults to this checkout.")
    parser.add_argument("--offline", action="store_true", help="Verify this existing checkout without Git or package network requests.")
    parser.add_argument("--live", action="store_true", help="Also verify read-only Robinhood access after completing OAuth.")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.exit(1, "Python 3.11 or later is required.\n")
    if args.offline and args.live:
        parser.error("--live requires network access and cannot be combined with --offline")
    try:
        setup(args.destination.expanduser().resolve(), args.offline, args.live)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Setup stopped: {exc}\n")


if __name__ == "__main__":
    main()
