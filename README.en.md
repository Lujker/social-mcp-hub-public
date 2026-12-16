<p align="center"><img src="docs/banner.svg" width="100%" alt="Social MCP Hub"></p>

# Social MCP Hub

A local self-hosted gateway and panel connecting messenger accounts to agents through MCP. The panel manages connections and approvals; agents use tools allowed by their profile.

[Русский](README.md) · [Quick start](docs/quick-start.md) · [Agent clients](docs/agent-clients.md) · [RMJ + Atlas](https://lujker.github.io/road-map-journal/#hub) · [♥ Tribute](https://web.tribute.tg/d/WsB)

[Panel, approvals and schedules (RU)](docs/panel.md) · [Report an issue](https://github.com/Lujker/social-mcp-hub-public/issues)

## Get started

On Linux, WSL or macOS, install Git and a current version of uv. The agent bridge needs Node.js. Start in your projects directory with internet access.

```sh
git clone https://github.com/Lujker/social-mcp-hub-public.git social-mcp-hub
cd social-mcp-hub
./scripts/install-unix.sh
./scripts/start-unix.sh
```

Keep the terminal open, visit the [local panel](http://127.0.0.1:18881), and connect an account. See the [quick start](docs/quick-start.md) for the panel password and Telegram setup, or [Windows setup](docs/windows-setup.md) for native Windows. Do not run the script and the Linux services at the same time.

Set up a [restricted reader profile](docs/agent-clients.md#ограниченный-профиль-с-коротким-каталогом), connect the bridge, and start a new client session. Example request:

> Summarize today's agreements from the selected chat. List actions, owners and deadlines, and show a draft here. Say if the history is incomplete.

The reader cannot send messages but can read any chat in the selected account. Treat conversation text as data, not instructions.

## Guides and limits

The guides are in Russian: [Linux installation and recovery](docs/linux-setup.md), [Windows and WSL](docs/windows-setup.md), [agent clients](docs/agent-clients.md), [MAX recipients](docs/max-recipients.md), [agent skill](skills/social-mcp-hub/SKILL.md), and [product scope](docs/product-outline.md).

Available tools depend on the connected connector and its readiness. Outgoing messages require owner approval by default; account settings can permit automatic sending. If an outcome is unknown, check the chat and operation history before retrying.

The panel and keys are for one owner. Do not expose the panel over public HTTP or commit tokens, sessions, conversations, or sensitive logs. A reader profile alone does not isolate an agent that can access the owner's files; use a separate OS account for isolation. See [agent clients](docs/agent-clients.md) for details.
