#!/bin/sh
# First installation on Linux, WSL or macOS; reruns preserve existing configuration.
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
source="$HOME/.local/share/telegram-mcp"
revision=cd8b7ceae31668988f2d672e44d60fbda903b1e6
command -v git >/dev/null
command -v uv >/dev/null
cd "$root"
uv python find 3.14.7 >/dev/null 2>&1 || uv python install 3.14.7
uv python find 3.13.3 >/dev/null 2>&1 || uv python install 3.13.3
uv sync --frozen --python 3.14.7
if [ ! -e "$source" ]; then
    mkdir -p "$(dirname "$source")"
    git clone https://github.com/chigwell/telegram-mcp.git "$source"
    git -C "$source" checkout --detach "$revision"
fi
if [ "$(git -C "$source" rev-parse HEAD)" != "$revision" ]; then
    echo "Telegram checkout is not at $revision: $source. Leave it unchanged and resolve it before retrying." >&2
    exit 1
fi
uv sync --project "$source" --frozen --python 3.13.3
config="$HOME/.config/social-mcp-hub"
if [ ! -e "$config" ]; then
    .venv/bin/python scripts/init-linux.py
else
    for file in gateway.json hub-token hub-admin-password; do
        if [ ! -s "$config/$file" ]; then
            echo "Incomplete configuration at $config; restore it before retrying." >&2
            exit 1
        fi
    done
fi
bridge="$HOME/.local/bin/social-mcp-hub-bridge"
if [ -e "$bridge" ] || [ -L "$bridge" ]; then
    if [ -L "$bridge" ] || [ ! -f "$bridge" ] || ! cmp -s scripts/social-mcp-hub-bridge.mjs "$bridge"; then
        echo "Existing bridge left unchanged. Check it before registration: $bridge" >&2
    fi
else
    mkdir -p "$HOME/.local/bin"
    tmp=$(mktemp "$HOME/.local/bin/.hub-bridge.XXXXXX")
    trap 'rm -f "$tmp"' EXIT
    cat scripts/social-mcp-hub-bridge.mjs > "$tmp"
    chmod 700 "$tmp"
    ln "$tmp" "$bridge"
fi
printf '%s\n' 'Installation complete. Run scripts/start-unix.sh and open http://127.0.0.1:18881' "Panel password: $config/hub-admin-password"
