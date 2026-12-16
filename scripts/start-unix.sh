#!/bin/sh
# Keep both processes in this terminal. Ctrl-C stops them.
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$root"
.venv/bin/python gateway.py &
gateway=$!
.venv/bin/python panel.py &
panel=$!
cleanup() {
    trap - INT TERM EXIT
    kill "$gateway" "$panel" 2>/dev/null || :
    wait "$gateway" "$panel" 2>/dev/null || :
}
trap cleanup EXIT
trap 'exit 0' INT TERM
# Poll both processes because POSIX wait cannot wait for whichever finishes first.
while kill -0 "$gateway" 2>/dev/null && kill -0 "$panel" 2>/dev/null; do sleep 1; done
printf '%s\n' 'Gateway or panel stopped; stopping both.' >&2
exit 1
