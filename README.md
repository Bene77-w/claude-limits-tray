# Claude Limits Tray

A Linux tray app for checking your Claude and ChatGPT/Codex subscription limits. See how much of your 5-hour and weekly limits you’ve used and when they reset. The interface is in German.

![German Abo-Limits window showing demo usage for Claude, Codex A, and Codex B](docs/screenshot.png)

> **Unofficial.** This project is independent of Anthropic and OpenAI. It never reads or sends your login tokens: it asks the installed Claude Code and Codex clients for their limits through their own programmatic interfaces, the same way IDE integrations do.

## Features

- **Tray icon.** The letter identifies the subscription (`A` for Claude, `C` for Codex). The ring shows 5-hour usage, or the next longer limit if the 5-hour limit is unavailable. The highest usage across the subscription’s limits sets the color: green below 70%, orange from 70%, red from 90%.
- **Automatic subscription selection.** The icon reflects subscriptions used in the last 10 minutes. If several are active, it picks the one with the highest usage on its ring. If none are active, it shows the most recently used subscription.
- **Usage details.** Hover over the icon for limits and reset countdowns across subscriptions. Left-click for each plan and its status, with a progress bar, percentage, and reset time for each limit. Middle-click to refresh or right-click for the menu.
- **Multiple Codex profiles.** The app detects `~/.codex` and single-letter profiles such as `~/.codex-b` and `~/.codex-c`.
- **Background updates.** With the window closed, the app checks activity every 10 seconds and normally refreshes each subscription every 5 minutes. After an error it waits 1 to 5 minutes before retrying.
- **Offline display.** Last known values appear dimmed when stale and are available immediately after restarting the tray.

## Requirements

- Linux with a panel that supports D-Bus StatusNotifierItems. Tested on Cinnamon with X11.
- Python 3.10 or later with GTK 3 bindings. On Debian, Ubuntu, or Linux Mint, install the system packages:

  ```bash
  sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0 python3-dbus python3-pil libglib2.0-bin
  ```

- At least one subscription login, with the client on your `PATH` or in `~/.local/bin`:
  - [Claude Code](https://docs.claude.com/en/docs/claude-code) signed in to a Claude subscription with `/login`.
  - [Codex CLI](https://github.com/openai/codex) signed in with a ChatGPT account. An API key alone is insufficient.

## Installation

```bash
git clone https://github.com/Bene77-w/claude-limits-tray.git
cd claude-limits-tray
./install.sh
```

The installer checks dependencies and creates the `~/.local/bin/usage-tray` symlink. Keep the cloned folder in place so the symlink works.

## Usage

```bash
usage-tray start   # Start in the background
usage-tray stop    # Stop the running instance
usage-tray status  # Check whether it is running (exit code 1 if stopped)
```

The startup log is at `~/.cache/claude-limits-tray/tray.log`. To launch the tray at login, add `usage-tray start` to your desktop’s startup applications.

Run these commands from the cloned folder:

```bash
./claude_limits_tray.py --print  # Print usage once in the terminal
./claude_limits_tray.py --demo   # Start with sample values and no network requests
```

Stop the tray before starting demo mode. A second invocation opens the window of the running instance.

To uninstall, run `./uninstall.sh` from the cloned folder. It stops the tray and removes the command and cache. You can then delete the cloned folder if you no longer need it.

## Privacy and security

| Source | How the app gets the data |
| --- | --- |
| Claude limits and plan | Starts `claude -p --safe-mode --no-session-persistence` in stream-json mode and sends the `get_usage` control request. Safe mode skips hooks, MCP servers, and plugins; no session file is written and no model request is made. |
| Codex limits and plan | Starts `codex app-server` with `CODEX_HOME` set to the profile and calls `account/rateLimits/read`. |
| `~/.claude/projects/` and Codex profile `sessions/` directories | Reads file modification times, Claude model names, and Codex usage-limit entries locally. |
| `~/.claude/.credentials.json` and each Codex profile’s `auth.json` | Reads only the modification time, to retry soon after you sign in again. |

- The app never reads, holds, or sends login tokens and makes no network requests of its own. Each client authenticates, renews its tokens, and talks to its servers itself.
- Each client process ends as soon as it has answered, after 30 seconds at most.
- Claude Code shares one usage snapshot across its processes and contacts the server at most once a minute. While it can’t reach the server, it keeps returning that snapshot for up to an hour without saying how old it is, so Claude values can look current while you’re offline.
- The local cache at `~/.cache/claude-limits-tray/usage.json` contains profile keys, plan names, update timestamps, limit identifiers and labels, usage percentages, and reset times.

## Troubleshooting

| What you see | What to do |
| --- | --- |
| `nicht angemeldet` (not signed in) | Sign in with `/login` in Claude Code or in the affected Codex profile. The tray retries after the login file is updated. |
| `nicht gefunden` (not found) | Install the client or add its directory to `PATH`. |
| `offline?` or `antwortet nicht` (no response) | The client can’t reach its server or didn’t answer within 30 seconds. The tray retries after a minute. |
| Dim tray icon | The values are stale, for example because a request failed. Open the window for details. |
| No tray icon | Check `usage-tray status` and the startup log. If the app is running, check that your panel supports StatusNotifierItems. |

## Development

```bash
python3 -m unittest discover -s tests
```

| File | Role |
| --- | --- |
| `providers.py` | Queries the clients for usage, detects activity, selects the active subscription, and manages the cache independently of GTK. |
| `claude_limits_tray.py` | Implements the D-Bus tray icon, menu, and GTK window. |
| `usage-tray` | Starts the app and uses its D-Bus name to stop it or check its status. |
| `install.sh` and `uninstall.sh` | Install and remove the launcher. |

The app implements StatusNotifierItem directly over D-Bus, so it requires no AppIndicator package. It re-registers the icon automatically when the panel restarts.

## License

[MIT](LICENSE)
