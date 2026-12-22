# AI Usage Indicator

Tray indicator for **Claude Code** and **OpenAI Codex** rate limits: 5-hour
window, weekly windows, per-model windows, and Claude's **extra credits** —
with desktop notifications before you run into a wall.

![ring](docs/ring.png)

## Why not one of the existing tools

Every ready-made alternative either skips Codex or reads your OAuth tokens out of
`~/.claude/.credentials.json` and `~/.codex/auth.json`. This one never touches a
credential:

* **Claude Code** — runs the built-in `/usage` command in safe mode without
  saving a session. It reads `usage_report.rate_limits` from the assistant
  event. If the CLI can't provide a usable report, the indicator retries
  with the older `get_usage` control request within the same timeout. Uses the
  `claude` CLI if installed, otherwise the copy downloaded by Claude Desktop.
* **OpenAI Codex** — spawns `codex app-server` and calls `account/rateLimits/read`
  over JSON-RPC. Same deal: the CLI holds the credential, not this process. This
  reads all returned quota windows, the individual spend allowance and
  available limit resets when reported. Uses the `codex` CLI if installed,
  otherwise the copy bundled with ChatGPT Desktop. Sign in once with either.
  When the live request fails the indicator falls back to the
  `rate_limits` snapshots Codex writes into `~/.codex/sessions/**/*.jsonl`, which
  are only as fresh as your last Codex session. Data older than
  `codex_stale_minutes` is greyed out and never raises an alert.

See [subscription usage sources](docs/usage-sources.md) for protocol details.

The Codex figures are **account-wide**, not CLI-specific. If you drive Codex
through another client on the same ChatGPT account — [Pi](https://github.com/earendil-works/pi),
for instance — its consumption is included, because the quota lives on the
account rather than on the tool.

## Requirements

Ubuntu 24.04 / GNOME 46, all shipped by default:

```
python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1 gir1.2-notify-0.7
```

Tray icons on GNOME need the AppIndicator extension (`ubuntu-appindicators@ubuntu.com`),
which Ubuntu enables out of the box.

Arch / KDE Plasma 6:

```sh
pacman -S python-gobject python-cairo gtk3 libayatana-appindicator libnotify
```

Plasma speaks the StatusNotifierItem protocol itself, so there is no extension
to install or enable.

## Run

```sh
python3 ai_usage_indicator.py
```

Tick **"Beim Anmelden starten"** in the menu to install
`~/.config/autostart/ai-usage-indicator.desktop`.

To have `git pull` on `main` restart a running indicator with the new code:

```sh
git config core.hooksPath hooks
```

## What the panel shows

A progress ring coloured by the worst active window (green < 60 %, yellow < 85 %,
orange < 95 %, red above). Most of the time that ring is all you get.

A window only earns a spot in the label once it reaches `label_min_percent`
— by default the lowest entry in `thresholds`, so the label and the first
notification appear together:

```
5h 97% · cx 5h 88% · 7d 81%
 │        │           └─ Claude weekly, all models
 │        └───────────── Codex 5-hour window ("cx" prefix)
 └────────────────────── Claude 5-hour window
```

Hottest window first. A provider you have not touched all day stays below the
floor and costs no panel width at all, and stale Codex figures never appear no
matter how high they are.

That label is an AppIndicator extension to the tray protocol, and Plasma is one
of the panels that exports the property but never draws it. So on KDE the worst
figure goes *inside* the ring instead:

![ring with the figure inside](docs/ring-kde.png)

and hovering the icon gives the full breakdown that no longer fits anywhere
else. `panel_readout` chooses between the two; `auto` decides by
`XDG_CURRENT_DESKTOP` and gets GNOME and Plasma right by itself.

Codex labels follow the duration reported by the CLI. A weekly-only account
shows `cx 7d`. Additional quotas include their name or ID, e.g. `cx Spark 5h`.
The menu breaks out every window with its percentage and reset countdown, plus
Claude's extra-credit spend and Codex's individual spend limit.

## Notifications

* **Thresholds** — one notification per window each time it crosses 80 %, 95 % and
  100 % (configurable). Keyed on the window's reset timestamp, so each new window
  re-arms the alerts.
* **Extra credits** — Claude reports `extra_usage.used_credits`. When that number
  goes *up* between two polls you are spending real money past your plan limit, and
  you get a critical notification with the delta and the running total. Rate-limited
  to `extra_credit_notify_cooldown_seconds`.

## Configuration

`~/.config/ai-usage-indicator/config.json`, written on first start. Restart to apply.

| Key | Default | Meaning |
| --- | --- | --- |
| `poll_interval_seconds` | `180` | Refresh interval |
| `thresholds` | `[80, 95, 100]` | Percentages that raise a notification |
| `label_min_percent` | `null` | Percentage a window needs to show in the panel label; `null` uses the lowest threshold |
| `panel_readout` | `"auto"` | `label` puts the figures next to the icon, `icon` draws the worst one inside the ring, `auto` picks by desktop |
| `show_codex` | `true` | Show the Codex section at all |
| `codex_stale_minutes` | `60` | Older Codex data is greyed out and never alerts |
| `extra_credit_notify_cooldown_seconds` | `900` | Minimum gap between extra-credit warnings |
| `claude_timeout_seconds` | `60` | Timeout for the Claude CLI call |
| `codex_timeout_seconds` | `30` | Timeout for the Codex app-server call |

`~/.config/ai-usage-indicator/state.json` remembers which alerts already fired and
the last credit balance, so a restart does not re-fire everything.

## Troubleshooting

No icon in the panel — on GNOME the extension is the usual culprit, everywhere
else the watcher tells you whether the item ever registered:

```sh
gnome-extensions info ubuntu-appindicators@ubuntu.com      # GNOME only, must be ENABLED
gdbus call --session --dest org.kde.StatusNotifierWatcher \
  --object-path /StatusNotifierWatcher \
  --method org.freedesktop.DBus.Properties.Get \
  org.kde.StatusNotifierWatcher RegisteredStatusNotifierItems   # must list ai_usage_indicator
```

Figures missing next to the icon: the panel is dropping the label. Set
`"panel_readout": "icon"` to move the worst one into the ring.

Claude shows "nicht angemeldet": run the `auth login` command from the message.
Without a `claude` CLI it contains the full path of the copy in
`~/.config/Claude/claude-code/`.

Codex shows "nicht angemeldet": sign in to ChatGPT Desktop, or run

```sh
codex login
```

Check the Claude report and the older fallback separately. If only Claude Desktop
is installed, replace `claude` with the path of its copy.

```sh
claude -p /usage --verbose --output-format stream-json --no-session-persistence --safe-mode \
  | jq 'select(.type == "assistant") | .usage_report.rate_limits'
```

```sh
echo '{"type":"control_request","request_id":"1","request":{"subtype":"get_usage"}}' \
  | claude --print --verbose --input-format stream-json --output-format stream-json | jq
```

Check the live Codex result from the repository directory.

```sh
python3 -c 'import ai_usage_indicator as app; app.extend_path(); print(app.fetch_codex_live(30))'
```

## License

MIT — see [LICENSE](LICENSE).
