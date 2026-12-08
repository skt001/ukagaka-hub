#!/usr/bin/env bash

set +m
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." || exit 1

if command -v uv >/dev/null 2>&1; then
    python=$(uv run --no-project --python ">=3.11" python -c \
        'import sys; print(sys.executable)') || {
        echo "Could not select a Python interpreter with uv." >&2
        exit 1
    }
else
    python=$(command -v python3) || {
        echo "Neither uv nor python3 was found." >&2
        exit 1
    }
    if ! "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
        echo "Python 3.11 or newer is required." >&2
        exit 1
    fi
fi

echo "Using Python: $python"
echo "Starting IRC, HUB, SSTP and VOICEVOX. Press Ctrl+C to stop."

pids=()
cleanup() {
    trap '' INT TERM
    for pid in "${pids[@]}"; do
        kill -TERM "$pid" 2>/dev/null || :
    done
    for pid in "${pids[@]}"; do
        wait "$pid" 2>/dev/null || :
    done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

for service in irc hub sstp voicevox; do
    "$python" -u -c '
import os
import runpy
import signal
import sys
from common.instance import stopping

def stop_once(signum, frame):
    if not stopping.is_set():
        stopping.set()
        signal.default_int_handler(signum, frame)

signal.signal(signal.SIGTERM, stop_once)
os.setsid()
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
' "$service.py" --replace &
    pids+=("$!")
done

wait -n "${pids[@]}"
status=$?
echo "A service exited (status $status); stopping the remaining services." >&2
if [ "$status" -eq 0 ]; then
    exit 1
fi
exit "$status"
