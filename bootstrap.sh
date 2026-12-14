#!/bin/sh
# Run with sh bootstrap.sh; no global packages or shell settings are changed.
set -eu
script_root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if ! command -v python3 >/dev/null 2>&1; then
    printf '%s\n' 'Install Python 3.11+ from python.org or your trusted package manager, then reopen the terminal.' >&2
    exit 1
fi
exec python3 "$script_root/scripts/desktop_setup.py" "$@"
