"""Create credentials and an empty gateway configuration for a new Linux user."""
import os
import secrets
from pathlib import Path


if __name__ == "__main__":
    os.umask(0o077)
    config = Path.home() / ".config/social-mcp-hub"
    try:
        config.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        raise SystemExit(f"Configuration already exists at {config}; use the update or recovery instructions.")
    for name in ("hub-token", "hub-admin-password"):
        (config / name).write_text(secrets.token_urlsafe(32) + "\n")
    (config / "gateway.json").write_text('{"port": 18880, "servers": {}}\n')
