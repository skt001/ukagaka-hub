#!/usr/bin/env bash
# stop-services.sh -- ask the services started from this repository to stop.
# Equivalent to helper/windows/担当を停止する.bat. Optional arguments name
# individual services (irc hub sstp voice); default is all four.

set -u
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." || exit 1

if command -v uv >/dev/null 2>&1; then
    exec uv run --no-project --python ">=3.11" python helper/stop-services.py "$@"
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
    echo "Python 3.11 or newer is required (or install uv)." >&2
    exit 1
}
exec python3 helper/stop-services.py "$@"
