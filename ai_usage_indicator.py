#!/usr/bin/env python3
"""Tray indicator for Claude Code and Codex limits using each CLI's own login."""

from __future__ import annotations

import json
import math
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
gi.require_version("Notify", "0.7")

import cairo  # noqa: E402
from gi.repository import AyatanaAppIndicator3 as AppIndicator  # noqa: E402
from gi.repository import GLib, Gtk, Notify  # noqa: E402

APP_ID = "ai-usage-indicator"
CONFIG_DIR = Path(GLib.get_user_config_dir()) / APP_ID
CONFIG_FILE = CONFIG_DIR / "config.json"
STATE_FILE = CONFIG_DIR / "state.json"
ICON_DIR = Path(GLib.get_user_cache_dir()) / APP_ID / "icons"
AUTOSTART_FILE = Path(GLib.get_user_config_dir()) / "autostart" / f"{APP_ID}.desktop"

# Two reset timestamps this close together describe the same window; anything
# further apart is the next one. Real windows are hours apart, the jitter in a
# recomputed timestamp is under a second.
WINDOW_DRIFT_SECONDS = 120

# Size the ring is drawn at. Every panel scales it down to its own icon size,
# so this only has to be large enough that the digits stay sharp on a HiDPI
# screen.
ICON_SIZE = 64

# Bumped whenever the drawing changes. It is part of the icon name, and a host
# that caches icons by name would otherwise keep showing the old picture.
ICON_REVISION = 2

# Desktops whose panel draws the AppIndicator label next to the icon. Plasma
# exports the property and never draws it, so there the numbers have to go into
# the icon itself.
LABEL_CAPABLE_DESKTOPS = ("gnome", "unity", "cinnamon", "mate", "budgie", "pantheon")

DEFAULT_CONFIG = {
    # How often to refresh, in seconds. Each Claude refresh spawns the CLI for
    # about 1.5s and costs no tokens.
    "poll_interval_seconds": 180,
    # Percentages at which to raise a desktop notification, per limit window.
    # Re-arms once the window resets.
    "thresholds": [80, 95, 100],
    # Percentage a window must reach before it appears in the panel label.
    # null means "the lowest entry in thresholds".
    "label_min_percent": None,
    # Where the figures go: "label" next to the icon, "icon" as digits inside
    # the ring for panels that drop the label, "auto" decides by desktop.
    "panel_readout": "auto",
    "show_codex": True,
    # Codex figures older than this are shown greyed out and ignored for alerts.
    "codex_stale_minutes": 60,
    # Warn again about extra-credit burn at most this often.
    "extra_credit_notify_cooldown_seconds": 900,
    "claude_timeout_seconds": 60,
    "codex_timeout_seconds": 30,
}

# GNOME starts autostart programs with a bare PATH - no ~/.local/bin, no
# version-manager shims - so a per-user CLI install is invisible to a plain
# subprocess call. Put the usual install directories back before looking, and
# keep them in os.environ so the CLIs find their own helpers (node, say) too.
def _cli_search_dirs() -> list[Path]:
    home = Path.home()
    dirs = [
        home / ".local" / "bin",
        home / "bin",
        home / ".local" / "share" / "mise" / "shims",
        home / ".asdf" / "shims",
        home / ".npm-global" / "bin",
        home / ".bun" / "bin",
        home / ".volta" / "bin",
        home / ".cargo" / "bin",
        Path("/usr/local/bin"),
    ]
    nvm = home / ".nvm" / "versions" / "node"
    if nvm.is_dir():
        versions = sorted(nvm.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        dirs.extend(version / "bin" for version in versions)
    return dirs


def extend_path() -> None:
    parts = os.environ.get("PATH", os.defpath).split(os.pathsep)
    user_parts = [
        str(directory)
        for directory in _cli_search_dirs()
        if directory.is_dir() and str(directory) not in parts
    ]
    # User-installed CLIs must beat distro packages already present in GNOME's
    # bare PATH. Keep the inherited order behind them so child processes still
    # see every system tool.
    os.environ["PATH"] = os.pathsep.join(user_parts + parts)


def resolve_cli(name: str) -> str:
    """Return the absolute path of a CLI, or raise if it is not installed."""
    found = shutil.which(name)
    if found is None:
        raise FileNotFoundError(f"{name} nicht gefunden")
    return found


# Roots used by the official deb, rpm and Arch packages, and by the community
# codex-desktop build. Other locations are found through the launcher on PATH.
CHATGPT_DESKTOP_ROOTS = (Path("/usr/lib/chatgpt"), Path("/opt/codex-desktop"))


def resolve_codex() -> str:
    """Prefer the codex CLI, else the copy bundled with ChatGPT Desktop."""
    try:
        return resolve_cli("codex")
    except FileNotFoundError:
        pass
    launchers = filter(None, map(shutil.which, ("chatgpt", "codex-desktop")))
    roots = [Path(launcher).resolve().parent for launcher in launchers]
    for root in (*roots, *CHATGPT_DESKTOP_ROOTS):
        bundled = root / "resources" / "codex"
        if bundled.is_file() and os.access(bundled, os.X_OK):
            return str(bundled)
    raise FileNotFoundError("codex nicht gefunden")


# Claude Desktop downloads its own Claude Code here, one directory per version,
# and removes old ones on update. So look it up again for every call.
CLAUDE_DESKTOP_CLI_ROOT = Path(GLib.get_user_config_dir()) / "Claude" / "claude-code"


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def resolve_claude() -> str:
    """Prefer the claude CLI, else the newest copy downloaded by Claude Desktop."""
    try:
        return resolve_cli("claude")
    except FileNotFoundError:
        pass
    bundled = [
        path
        for path in CLAUDE_DESKTOP_CLI_ROOT.glob("*/**/claude")
        if path.is_file() and os.access(path, os.X_OK)
    ]
    if not bundled:
        raise FileNotFoundError("weder claude noch Claude Code aus Claude Desktop gefunden")

    def recency(path: Path):
        version = path.relative_to(CLAUDE_DESKTOP_CLI_ROOT).parts[0]
        return _version_key(version), path.stat().st_mtime

    return str(max(bundled, key=recency))


def resolve_panel_readout(configured: str) -> str:
    """Decide whether the figures can live in the panel label."""
    if configured in ("label", "icon"):
        return configured
    desktops = os.environ.get("XDG_CURRENT_DESKTOP", "").lower().split(":")
    if any(known in name for name in desktops for known in LABEL_CAPABLE_DESKTOPS):
        return "label"
    return "icon"


GREEN = (0.18, 0.63, 0.26)
YELLOW = (0.82, 0.60, 0.13)
ORANGE = (0.91, 0.35, 0.05)
RED = (0.85, 0.21, 0.20)
GREY = (0.55, 0.55, 0.55)

# Blocks in the text bar drawn in each menu row.
BAR_SEGMENTS = 12

def severity_color(percent: float):
    if percent >= 95:
        return RED
    if percent >= 85:
        return ORANGE
    if percent >= 60:
        return YELLOW
    return GREEN


def render_bar(percent: float) -> str:
    """A block bar as plain text.

    AppIndicator exports the menu over DBus via libdbusmenu, which carries only
    an item's plain label: composite widgets and Pango markup are dropped. So
    every visual cue has to survive as text.
    """
    fraction = max(0.0, min(percent, 100.0)) / 100.0
    filled = int(round(fraction * BAR_SEGMENTS))
    if percent > 0:
        filled = max(filled, 1)
    return "\u2588" * filled + "\u2591" * (BAR_SEGMENTS - filled)


def severity_marker(percent: float) -> str:
    """Colour, carried by an emoji because markup cannot cross the DBus menu."""
    if percent >= 95:
        return "\U0001f534"
    if percent >= 85:
        return "\U0001f7e0"
    if percent >= 60:
        return "\U0001f7e1"
    return "\U0001f7e2"


# --------------------------------------------------------------------------
# config / state
# --------------------------------------------------------------------------


def load_config() -> dict:
    config = dict(DEFAULT_CONFIG)
    try:
        config.update(json.loads(CONFIG_FILE.read_text()))
    except FileNotFoundError:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(DEFAULT_CONFIG, indent=2) + "\n")
    except Exception as exc:  # noqa: BLE001 - a broken config must not be fatal
        print(f"[{APP_ID}] ignoring unreadable config: {exc}", file=sys.stderr)
    return config


def load_state() -> dict:
    try:
        state = json.loads(STATE_FILE.read_text())
    except Exception:  # noqa: BLE001
        return {}
    return _migrate_fired(state)


def _migrate_fired(state: dict) -> dict:
    """Lift the old `window@reset -> [levels]` entries into the current shape.

    Without this, the first run after the upgrade would treat every window as
    unseen and repeat the alerts it has already sent.
    """
    fired = state.get("fired")
    if not isinstance(fired, dict):
        return state
    for key, value in list(fired.items()):
        if "@" not in key or not isinstance(value, list):
            continue
        base, _, stamp = key.rpartition("@")
        del fired[key]
        fired[base] = {
            "resets_at": None if stamp == "none" else stamp,
            "levels": sorted(value),
        }
    return state


def save_state(state: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state, indent=2) + "\n")
    except Exception as exc:  # noqa: BLE001
        print(f"[{APP_ID}] could not persist state: {exc}", file=sys.stderr)


# --------------------------------------------------------------------------
# data sources
# --------------------------------------------------------------------------

CONTROL_REQUEST = json.dumps(
    {"type": "control_request", "request_id": "1", "request": {"subtype": "get_usage"}}
)


def _claude_usage(timeout: float, *, legacy: bool) -> dict:
    args = (
        ["--input-format", "stream-json"] if legacy
        else ["--no-session-persistence", "--safe-mode", "/usage"]
    )
    proc = subprocess.run(
        [resolve_claude(), "--print", "--verbose", "--output-format", "stream-json", *args],
        input=CONTROL_REQUEST + "\n" if legacy else "",
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(Path.home()),
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[:300] or "claude failed")

    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        if not legacy and message.get("type") == "assistant":
            payload = message.get("usage_report")
        elif legacy and message.get("type") == "control_response":
            response = message.get("response") or {}
            if response.get("subtype") != "success":
                raise RuntimeError(str(response.get("error", "control request rejected"))[:300])
            payload = response.get("response") or {}
            if not payload.get("rate_limits_available"):
                if _claude_logged_in(timeout) is False:
                    # The copy from Claude Desktop is not on PATH, so name it in full.
                    cli = "claude" if shutil.which("claude") else shlex.quote(resolve_claude())
                    raise RuntimeError(
                        f"nicht angemeldet \u2014 `{cli} auth login` ausf\u00fchren"
                    )
                raise RuntimeError("no rate limit data (API key auth or third-party provider?)")
        else:
            continue
        rates = payload.get("rate_limits") if isinstance(payload, dict) else None
        if not isinstance(rates, dict):
            continue
        rows = rates.get("limits")
        if rows and isinstance(rows, list) and all(
            isinstance(row, dict) and isinstance(row.get("percent"), (float, int))
            for row in rows
        ):
            return rates
        if not rows and (rates.get("five_hour") or rates.get("seven_day")):
            return rates

    raise RuntimeError("no rate limit windows in Claude response")


def fetch_claude(timeout: int) -> dict:
    """Prefer the structured /usage report, reserving time for older CLIs."""
    deadline = time.monotonic() + timeout
    try:
        return _claude_usage(timeout / 2, legacy=False)
    except (RuntimeError, subprocess.TimeoutExpired):
        return _claude_usage(max(0, deadline - time.monotonic()), legacy=True)


def _claude_logged_in(timeout: float) -> bool | None:
    """Ask `claude auth status` whether the CLI holds a usable login.

    A logged-out CLI answers the usage request just like an API-key setup
    (no rate limits), so this tells the two apart. None means unknown.
    """
    try:
        proc = subprocess.run(
            [resolve_claude(), "auth", "status"],
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(Path.home()),
        )
        status = json.loads(proc.stdout)
    except Exception:  # noqa: BLE001 - fall back to the generic message
        return None
    logged_in = status.get("loggedIn") if isinstance(status, dict) else None
    return logged_in if isinstance(logged_in, bool) else None


class CodexAuthError(RuntimeError):
    """Codex is installed but its stored token cannot be refreshed."""


CODEX_INIT = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "clientInfo": {
                "name": "ai-usage-indicator",
                "title": "AI Usage Indicator",
                "version": "1.0.0",
            }
        },
    }
)
CODEX_LIMITS_REQUEST = {"jsonrpc": "2.0", "method": "account/rateLimits/read", "params": {}}


def _pick(source: dict, *names):
    """Read the first present key. The app-server uses camelCase, the rollout
    logs snake_case, and both describe the same windows."""
    for name in names:
        value = source.get(name)
        if value is not None:
            return value
    return None


def _find_windows(payload) -> dict | None:
    """Locate the {primary, secondary} object wherever the response nests it."""
    if not isinstance(payload, dict):
        return None
    if "primary" in payload or "secondary" in payload:
        return payload
    for key in ("rateLimits", "rate_limits", "limits", "result", "usage"):
        found = _find_windows(payload.get(key))
        if found:
            return found
    return None


def fetch_codex_live(timeout: int) -> dict:
    """Ask the Codex CLI's app-server for the account's rate limits.

    Like the Claude path, the CLI uses its own credential; this process never
    reads a token. The figures cover the whole ChatGPT account, so usage burned
    by other clients on the same account (Pi, for instance) is included.
    """
    proc = subprocess.Popen(
        [resolve_codex(), "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=str(Path.home()),
    )
    deadline = time.monotonic() + timeout
    pending = bytearray()

    def send(request: str) -> None:
        proc.stdin.write((request + "\n").encode())
        proc.stdin.flush()

    def await_id(wanted: int) -> dict:
        """Read responses until the one we asked for arrives."""
        while True:
            # A notification and reply can arrive in one read. Drain complete
            # lines before select(), which only sees bytes still in the pipe.
            while b"\n" not in pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
                    raise TimeoutError("codex app-server timed out")
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    raise RuntimeError("codex app-server closed the connection")
                pending.extend(chunk)
            end = pending.index(b"\n") + 1
            line = pending[:end]
            del pending[:end]
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("id") == wanted:
                return message

    try:
        # The request must follow a completed handshake, so wait for its reply
        # rather than writing both at once.
        send(CODEX_INIT)
        if "error" in await_id(1):
            raise RuntimeError("codex app-server initialization failed")
        send(json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}))
        # Immediately after the handshake the server sometimes reports the
        # account as unauthenticated because it has not finished loading the
        # stored token. That clears within a moment, so give it one retry.
        message = None
        for attempt, request_id in enumerate((2, 3)):
            send(json.dumps(CODEX_LIMITS_REQUEST | {"id": request_id}))
            message = await_id(request_id)
            error = message.get("error")
            if not error or attempt:
                break
            if "authentication required" not in str(error.get("message", "")).lower():
                break
            time.sleep(0.5)
    finally:
        proc.kill()
        proc.stdin.close()
        proc.stdout.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    if "error" in message:
        detail = str(message["error"].get("message", ""))
        lowered = detail.lower()
        # A dead or missing token shows up either as a refresh failure or as a
        # 401 from the usage endpoint; both mean "run codex login".
        if any(
            marker in lowered
            for marker in ("refresh", "sign in", "log in", "401", "unauthorized", "authentica")
        ):
            raise CodexAuthError(detail)
        raise RuntimeError(detail[:200])

    result = message.get("result") or {}
    buckets = {
        limit_id: snapshot
        for limit_id, snapshot in (result.get("rateLimitsByLimitId") or {}).items()
        if isinstance(snapshot, dict) and (snapshot.get("primary") or snapshot.get("secondary"))
    }
    # The legacy field generally duplicates the default bucket.
    limits = _find_windows(result)
    if not buckets and not limits:
        raise RuntimeError("no rate limit windows in app-server response")
    return {
        "limits": limits,
        "buckets": buckets,
        "reset_credits": (result.get("rateLimitResetCredits") or {}).get("availableCount"),
        "observed_at": time.time(),
        "live": True,
    }


def _tail_lines(path: Path, max_bytes: int = 512 * 1024) -> list[str]:
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - max_bytes))
        chunk = handle.read()
    return chunk.decode("utf-8", errors="replace").splitlines()


def fetch_codex() -> dict | None:
    """Read the last rate-limit snapshot Codex wrote to its rollout logs.

    Codex has no non-interactive status command, so this is passive: the figures
    are only refreshed while Codex itself is running.
    """
    sessions = Path.home() / ".codex" / "sessions"
    if not sessions.is_dir():
        return None

    rollouts = sorted(
        (p for p in sessions.rglob("*.jsonl") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for rollout in rollouts[:5]:
        for line in reversed(_tail_lines(rollout)):
            if '"rate_limits"' not in line:
                continue
            try:
                limits = json.loads(line)["payload"]["rate_limits"]
            except Exception:  # noqa: BLE001 - skip malformed lines
                continue
            if not limits:
                continue
            return {"limits": limits, "observed_at": rollout.stat().st_mtime, "live": False}
    return None


# --------------------------------------------------------------------------
# normalisation
# --------------------------------------------------------------------------


def parse_iso(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def format_age(minutes: float) -> str:
    if minutes >= 1440:
        return f"{minutes / 1440:.0f}d"
    if minutes >= 60:
        return f"{minutes / 60:.0f}h"
    return f"{minutes:.0f}m"


def format_reset(when: datetime | None) -> str:
    if when is None:
        return "kein Reset-Zeitpunkt"
    local = when.astimezone()
    remaining = (when - datetime.now(timezone.utc)).total_seconds()
    if remaining <= 0:
        return f"Reset fällig ({local:%H:%M})"
    hours, minutes = divmod(int(remaining) // 60, 60)
    days, hours = divmod(hours, 24)
    if days:
        countdown = f"{days}d {hours}h"
    elif hours:
        countdown = f"{hours}h {minutes}m"
    else:
        countdown = f"{minutes}m"
    stamp = f"{local:%H:%M}" if remaining < 18 * 3600 else f"{local:%a %H:%M}"
    return f"in {countdown} ({stamp})"


def normalise_claude(rate_limits: dict) -> dict:
    """Flatten the CLI payload into the windows we display."""
    windows = []

    labels = {
        "session": "5-Stunden-Fenster",
        "weekly_all": "Woche (alle Modelle)",
        "weekly_scoped": "Woche",
    }
    tags = {"session": "5h", "weekly_all": "7d", "weekly_scoped": "7d"}
    for limit in rate_limits.get("limits") or []:
        kind = limit.get("kind")
        name = labels.get(kind, kind or "Limit")
        scope = limit.get("scope") or {}
        model = (scope.get("model") or {}).get("display_name") or ""
        surface = (scope.get("surface") or {}).get("display_name") or ""
        label = " · ".join(filter(None, (model, surface)))
        tag = tags.get(kind, "?")
        if label:
            name = f"{name} ({label})"
            tag = f"{tag} {label}"
        windows.append(
            {
                "key": f"claude:{kind}:{model}" + (f":{surface}" if surface else ""),
                "name": name,
                "tag": tag,
                "percent": float(limit.get("percent") or 0),
                "resets_at": parse_iso(limit.get("resets_at")),
                "is_session": kind == "session",
                "alerting": True,
            }
        )

    # Fall back to the flat fields if `limits` is ever absent.
    if not windows:
        for key, name, is_session in (
            ("five_hour", "5-Stunden-Fenster", True),
            ("seven_day", "Woche (alle Modelle)", False),
        ):
            entry = rate_limits.get(key)
            if not entry:
                continue
            windows.append(
                {
                    "key": f"claude:{key}:",
                    "name": name,
                    "tag": "5h" if is_session else "7d",
                    "percent": float(entry.get("utilization") or 0),
                    "resets_at": parse_iso(entry.get("resets_at")),
                    "is_session": is_session,
                    "alerting": True,
                }
            )

    extra = rate_limits.get("extra_usage") or {}
    credits = None
    if extra.get("is_enabled") and extra.get("used_credits") is not None:
        divisor = 10 ** extra.get("decimal_places", 2)
        used = extra["used_credits"]
        monthly = extra.get("monthly_limit")
        percent = extra.get("utilization")
        if percent is None and monthly:
            percent = 100 * used / monthly
        credits = {
            "used": used / divisor,
            "limit": monthly / divisor if monthly is not None else None,
            "used_minor": used,
            "divisor": divisor,
            "currency": extra.get("currency") or "USD",
            "percent": float(percent or 0),
            "spend_limit_reached": bool(extra.get("spend_limit_reached")),
        }

    return {"windows": windows, "credits": credits}


def _codex_reset(value) -> datetime | None:
    """Accept both Unix seconds and ISO timestamps from Codex."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    return parse_iso(value)


def _codex_windows(limit_id: str, limits: dict, stale: bool) -> list[dict]:
    # Preserve the default bucket's existing alert records across upgrades.
    prefix = "codex" if limit_id == "codex" else f"codex:{limit_id}"
    label = "" if limit_id == "codex" else _pick(limits, "limitName", "limit_name") or limit_id
    windows = []
    for key in ("primary", "secondary"):
        entry = limits.get(key)
        if not entry:
            continue
        minutes = _pick(entry, "window_minutes", "windowMinutes", "windowDurationMins")
        if not minutes:
            minutes = 300 if key == "primary" else 10080
        if minutes % 1440 == 0:
            name, tag = f"{minutes // 1440}-Tage-Fenster", f"{minutes // 1440}d"
        elif minutes % 60 == 0:
            name, tag = f"{minutes // 60}-Stunden-Fenster", f"{minutes // 60}h"
        else:
            name, tag = f"{minutes}-Minuten-Fenster", f"{minutes}m"
        windows.append(
            {
                "key": f"{prefix}:{key}",
                "name": f"{label} · {name}" if label else name,
                "tag": f"cx {label} {tag}" if label else f"cx {tag}",
                "percent": float(_pick(entry, "used_percent", "usedPercent") or 0),
                "resets_at": _codex_reset(_pick(entry, "resets_at", "resetsAt")),
                "is_session": minutes < 1440,
                # Stale figures must never trigger an alert.
                "alerting": not stale,
            }
        )

    return windows


def normalise_codex(payload: dict, stale_minutes: int) -> dict:
    live = payload.get("live", False)
    age_minutes = (time.time() - payload["observed_at"]) / 60
    stale = not live and age_minutes > stale_minutes
    limits = payload.get("limits") or {}
    buckets = payload.get("buckets") or {(_pick(limits, "limitId", "limit_id") or "codex"): limits}
    windows = []
    for limit_id, snapshot in buckets.items():
        windows.extend(_codex_windows(limit_id, snapshot, stale))

    # Codex's answer to Claude's extra credits: a spend allowance with its own
    # reset. Only the app-server reports it; the rollout logs do not.
    quota = None
    account = buckets.get("codex") or limits
    individual = account.get("individualLimit") or limits.get("individualLimit") or {}
    if individual.get("limit") is not None:
        try:
            quota = {
                "used": float(individual.get("used") or 0),
                "limit": float(individual["limit"]),
                "percent": 100.0 - float(individual.get("remainingPercent") or 0),
                "resets_at": _codex_reset(individual.get("resetsAt")),
            }
        except (TypeError, ValueError):
            quota = None

    return {
        "windows": windows,
        "stale": stale,
        "age_minutes": age_minutes,
        "live": live,
        "quota": quota,
        "spend_limit_reached": any(b.get("spendControlReached") for b in [limits, *buckets.values()]),
        "reset_credits": payload.get("reset_credits"),
    }


# --------------------------------------------------------------------------
# icon
# --------------------------------------------------------------------------


def purge_stale_icons() -> None:
    """Drop the icons an earlier revision drew; those names never come back."""
    for icon in ICON_DIR.glob("usage-*.png"):
        if not icon.name.startswith(f"usage-{ICON_REVISION}-"):
            icon.unlink(missing_ok=True)


def render_icon(percent: float, colour, show_percent: bool) -> str:
    """Draw a progress ring and return the icon name for the theme path.

    The name spells out what the picture shows. AppIndicator only reloads when
    the name changes, and Plasma caches by name as well - so a reading that has
    not moved costs no redraw, and one that has can never be served stale.
    """
    value = round(max(0.0, min(percent, 100.0)))
    name = f"usage-{ICON_REVISION}-{value}{'-n' if show_percent else ''}"
    ICON_DIR.mkdir(parents=True, exist_ok=True)

    size = ICON_SIZE
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    ctx = cairo.Context(surface)

    centre = size / 2
    stroke = size * 0.14
    radius = centre - stroke / 2 - size * 0.03
    ctx.set_line_width(stroke)
    ctx.set_line_cap(cairo.LINE_CAP_ROUND)

    ctx.set_source_rgba(*GREY, 0.35)
    ctx.arc(centre, centre, radius, 0, 2 * math.pi)
    ctx.stroke()

    fraction = value / 100.0
    if fraction > 0:
        start = -math.pi / 2
        ctx.set_source_rgb(*colour)
        ctx.arc(centre, centre, radius, start, start + fraction * 2 * math.pi)
        ctx.stroke()

    if show_percent:
        # The panel label is the natural place for this number; where the panel
        # refuses to draw one, it goes inside the ring instead. Same colour as
        # the ring, because a fixed black or white would lose against one of
        # the two panel themes.
        text = str(value)
        # The hole inside the ring, with enough air left that the digits do not
        # touch the stroke - a box roughly inscribed in it.
        clear = radius - stroke / 2
        max_width, max_height = clear * 1.7, clear * 1.15
        ctx.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(max_height)
        extents = ctx.text_extents(text)
        if extents.width > max_width:
            # Three digits never fit at full size; shrink to the widest that does.
            ctx.set_font_size(max_height * max_width / extents.width)
            extents = ctx.text_extents(text)
        ctx.set_source_rgb(*colour)
        ctx.move_to(
            centre - extents.width / 2 - extents.x_bearing,
            centre - extents.height / 2 - extents.y_bearing,
        )
        ctx.show_text(text)
    elif value >= 100:
        # Solid centre dot: the window is exhausted.
        ctx.set_source_rgb(*colour)
        ctx.arc(centre, centre, size * 0.14, 0, 2 * math.pi)
        ctx.fill()

    surface.write_to_png(str(ICON_DIR / f"{name}.png"))
    return name


# --------------------------------------------------------------------------
# indicator
# --------------------------------------------------------------------------


class UsageIndicator:
    def __init__(self, config: dict):
        self.config = config
        self.state = load_state()
        self.readout = resolve_panel_readout(config.get("panel_readout", "auto"))
        self.snapshot: dict = {
            "claude": None,
            "codex": None,
            "codex_hint": None,
            "error": None,
            "updated_at": None,
        }
        self._stop = threading.Event()
        self._wake = threading.Event()

        ICON_DIR.mkdir(parents=True, exist_ok=True)
        purge_stale_icons()
        Notify.init("AI Usage")

        self.indicator = AppIndicator.Indicator.new(
            APP_ID,
            "dialog-information",
            AppIndicator.IndicatorCategory.SYSTEM_SERVICES,
        )
        self.indicator.set_icon_theme_path(str(ICON_DIR))
        self.indicator.set_title("AI Usage")
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.menu = Gtk.Menu()
        self.indicator.set_menu(self.menu)
        self.rebuild_menu()

        self.worker = threading.Thread(target=self._poll_loop, daemon=True)
        self.worker.start()

    # -- polling ----------------------------------------------------------

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            snapshot = {
                "claude": None,
                "codex": None,
                "codex_hint": None,
                "error": None,
                "updated_at": time.time(),
            }
            try:
                snapshot["claude"] = normalise_claude(
                    fetch_claude(self.config["claude_timeout_seconds"])
                )
            except Exception as exc:  # noqa: BLE001 - surface in the menu, keep running
                snapshot["error"] = str(exc)

            if self.config.get("show_codex", True):
                raw = None
                try:
                    raw = fetch_codex_live(self.config["codex_timeout_seconds"])
                except CodexAuthError:
                    # Expected when the Codex CLI has never been logged in on this
                    # machine, or its refresh token expired. Fall back to the logs.
                    snapshot["codex_hint"] = (
                        "nicht angemeldet \u2014 `codex login` oder in ChatGPT Desktop anmelden"
                    )
                except FileNotFoundError:
                    snapshot["codex_hint"] = "weder codex noch ChatGPT Desktop gefunden"
                except Exception as exc:  # noqa: BLE001
                    snapshot["codex_hint"] = f"Live-Abfrage fehlgeschlagen: {exc}"

                if raw is None:
                    try:
                        raw = fetch_codex()
                    except Exception as exc:  # noqa: BLE001
                        print(f"[{APP_ID}] codex log read failed: {exc}", file=sys.stderr)

                if raw:
                    snapshot["codex"] = normalise_codex(raw, self.config["codex_stale_minutes"])

            GLib.idle_add(self._apply_snapshot, snapshot)
            self._wake.wait(timeout=self.config["poll_interval_seconds"])
            self._wake.clear()

    def refresh_now(self, *_args) -> None:
        self._wake.set()

    # -- UI ---------------------------------------------------------------

    def _apply_snapshot(self, snapshot: dict) -> bool:
        self.snapshot = snapshot
        self._check_alerts(snapshot)
        self.update_icon()
        self.rebuild_menu()
        return False

    def label_floor(self) -> float:
        """Percentage a window must reach to be worth panel space."""
        configured = self.config.get("label_min_percent")
        if configured is not None:
            return float(configured)
        thresholds = self.config.get("thresholds") or [80]
        return float(min(thresholds))

    def _all_windows(self) -> list[dict]:
        windows = []
        for source in ("claude", "codex"):
            data = self.snapshot.get(source)
            if data:
                windows.extend(data["windows"])
        return windows

    def update_icon(self) -> None:
        error = self.snapshot.get("error")

        if error and not self.snapshot.get("claude"):
            self.indicator.set_icon_full("dialog-warning", "AI Usage: Fehler")
            self.indicator.set_title(f"AI Usage \u2014 {error}")
            self._set_label("AI ?")
            return

        alerting = [w for w in self._all_windows() if w["alerting"]]
        worst = max((w["percent"] for w in alerting), default=0.0)

        # Only windows that have actually reached the first alert level earn a
        # spot in the panel; the rest of the time the ring alone is enough. A
        # provider left idle all day therefore costs no panel width at all.
        floor = self.label_floor()
        hot = sorted(
            (w for w in alerting if w["percent"] >= floor),
            key=lambda w: w["percent"],
            reverse=True,
        )

        name = render_icon(
            worst, severity_color(worst), self.readout == "icon" and bool(hot)
        )
        self.indicator.set_icon_full(name, f"AI Usage: {worst:.0f}%")
        self.indicator.set_title(self._summary())
        self._set_label(" \u00b7 ".join(f"{w['tag']} {w['percent']:.0f}%" for w in hot))

    def _set_label(self, text: str) -> None:
        """Put the figures beside the icon, where the panel draws them.

        In icon mode the worst figure already sits inside the ring; setting the
        label too would only duplicate it on a panel that honours both.
        """
        if self.readout == "label":
            self.indicator.set_label(text, "cx 5h 100% \u00b7 7d Sonnet 100%")

    def _summary(self) -> str:
        """The hover text: every window, not just the ones above the floor.

        Plasma shows an item's title on hover, so this is where the breakdown
        goes that neither the ring nor a missing label can carry.
        """
        windows = sorted(self._all_windows(), key=lambda w: w["percent"], reverse=True)
        if not windows:
            return "AI Usage"
        return "AI Usage \u2014 " + " \u00b7 ".join(
            f"{w['tag']} {w['percent']:.0f}%" for w in windows
        )

    def rebuild_menu(self) -> None:
        for child in self.menu.get_children():
            self.menu.remove(child)

        claude = self.snapshot.get("claude")
        codex = self.snapshot.get("codex")
        error = self.snapshot.get("error")

        self._heading("Claude Code")
        if error:
            self._note(f"\u26a0  {error}")
        elif claude:
            for window in claude["windows"]:
                self._gauge_row(window["name"], window["percent"], format_reset(window["resets_at"]))
            credits = claude.get("credits")
            if credits:
                self.menu.append(Gtk.SeparatorMenuItem())
                symbol = "\u20ac" if credits["currency"] == "EUR" else credits["currency"]
                if credits["limit"] is None:
                    self._note(f"Extra Credits: {credits['used']:.2f} {symbol}")
                else:
                    self._gauge_row(
                        "Extra Credits",
                        credits["percent"],
                        f"{credits['used']:.2f} / {credits['limit']:.2f} {symbol}",
                    )
                if credits["spend_limit_reached"]:
                    self._note("\u26a0  Ausgabelimit erreicht")
        else:
            self._note("l\u00e4dt \u2026")

        if self.config.get("show_codex", True):
            self.menu.append(Gtk.SeparatorMenuItem())
            hint = self.snapshot.get("codex_hint")
            if codex:
                stale = codex["stale"]
                if stale:
                    suffix = f"  \u2014  veraltet, vor {format_age(codex['age_minutes'])}"
                else:
                    suffix = "" if codex.get("live") else "  \u2014  aus Session-Logs"
                self._heading("OpenAI Codex" + suffix)
                for window in codex["windows"]:
                    self._gauge_row(
                        window["name"],
                        window["percent"],
                        format_reset(window["resets_at"]),
                        dim=stale,
                    )
                quota = codex.get("quota")
                if quota:
                    self._gauge_row(
                        "Individuelles Limit",
                        quota["percent"],
                        f"{quota['used']:.0f} / {quota['limit']:.0f}"
                        f"  \u00b7  {format_reset(quota['resets_at'])}",
                        dim=stale,
                    )
                if codex.get("spend_limit_reached"):
                    self._note("\u26a0  Ausgabelimit erreicht")
                if codex.get("reset_credits") is not None:
                    self._note(f"Verfügbare Limit-Resets: {codex['reset_credits']}")
                if hint:
                    self._note(hint)
            else:
                self._heading("OpenAI Codex")
                self._note(hint or "keine Daten gefunden")

        self.menu.append(Gtk.SeparatorMenuItem())
        updated = self.snapshot.get("updated_at")
        if updated:
            self._note(f"Aktualisiert {datetime.fromtimestamp(updated):%H:%M:%S}")
        self._action("Jetzt aktualisieren", self.refresh_now)

        autostart = Gtk.CheckMenuItem(label="Beim Anmelden starten")
        autostart.set_active(AUTOSTART_FILE.exists())
        autostart.connect("toggled", self.on_autostart_toggled)
        self.menu.append(autostart)

        self._action("Einstellungen \u00f6ffnen", self.on_open_config)
        self._action("Beenden", self.on_quit)
        self.menu.show_all()

    # -- menu building ----------------------------------------------------

    def _heading(self, text: str) -> None:
        """Section title.

        Sensitive like every other row: insensitive would grey it out, and the
        exported menu has no styling left to mark a heading with. The hierarchy
        comes from the data rows being indented under it instead.
        """
        item = Gtk.MenuItem(label=text)
        self.menu.append(item)

    def _note(self, text: str) -> None:
        item = Gtk.MenuItem(label=f"    {text}")
        self.menu.append(item)

    def _gauge_row(self, name: str, percent: float, trailing: str, dim: bool = False) -> None:
        """One limit window.

        Everything before the name is fixed width, so the rows line up even in
        the menu's proportional font.
        """
        marker = "\u26aa" if dim else severity_marker(percent)
        item = Gtk.MenuItem(
            label=f"  {marker}  {percent:3.0f} %  {render_bar(percent)}   {name} \u00b7 {trailing}"
        )
        # Sensitive on purpose: an insensitive item is drawn in the theme's
        # disabled colour, which greyed out every figure.
        self.menu.append(item)

    def _action(self, text: str, handler) -> None:
        item = Gtk.MenuItem(label=text)
        item.connect("activate", handler)
        self.menu.append(item)

    # -- notifications ----------------------------------------------------

    def _notify(self, summary: str, body: str, urgent: bool = False) -> None:
        note = Notify.Notification.new(summary, body, "utilities-system-monitor")
        note.set_urgency(Notify.Urgency.CRITICAL if urgent else Notify.Urgency.NORMAL)
        try:
            note.show()
        except Exception as exc:  # noqa: BLE001
            print(f"[{APP_ID}] notification failed: {exc}", file=sys.stderr)

    @staticmethod
    def _is_next_window(recorded: str | None, current: datetime | None) -> bool:
        """Did the window roll over, or is this the same one seen again?

        The Claude CLI recomputes `resets_at` for every call, so the value
        wobbles by a fraction of a second within one and the same window. Only a
        real jump means the window has rolled over and the alerts must re-arm.
        """
        previous = parse_iso(recorded) if recorded else None
        if previous is None or current is None:
            return previous is not current
        return abs((current - previous).total_seconds()) > WINDOW_DRIFT_SECONDS

    def _check_alerts(self, snapshot: dict) -> None:
        fired = self.state.setdefault("fired", {})
        dirty = False

        for window in self._windows_of(snapshot):
            if not window["alerting"]:
                continue
            key = window["key"]
            record = fired.get(key)
            if not isinstance(record, dict) or self._is_next_window(
                record.get("resets_at"), window["resets_at"]
            ):
                # A fresh window (or a state file from an older layout): re-arm.
                stamp = window["resets_at"]
                record = {"resets_at": stamp.isoformat() if stamp else None, "levels": []}
                fired[key] = record
                dirty = True
            already = set(record["levels"])
            for threshold in sorted(self.config["thresholds"]):
                if window["percent"] >= threshold and threshold not in already:
                    already.add(threshold)
                    dirty = True
                    source = "Codex" if window["key"].startswith("codex") else "Claude Code"
                    if threshold >= 100:
                        self._notify(
                            f"{source}: {window['name']} erschöpft",
                            f"100 % verbraucht – {format_reset(window['resets_at'])}.",
                            urgent=True,
                        )
                    else:
                        self._notify(
                            f"{source}: {window['name']} bei {window['percent']:.0f} %",
                            f"Schwelle {threshold} % überschritten – "
                            f"Reset {format_reset(window['resets_at'])}.",
                            urgent=threshold >= 95,
                        )
            record["levels"] = sorted(already)

        # Drop windows a source no longer reports at all. Sources that failed to
        # answer this round are left alone, so a hiccup does not re-arm alerts.
        live = {w["key"] for w in self._windows_of(snapshot)}
        # A rollout log represents a single bucket. Keep the alerts for other
        # buckets until the next complete live response.
        answered = tuple(
            f"{s}:" for s in ("claude", "codex")
            if snapshot.get(s) and snapshot[s].get("live", True)
        )
        for stale_key in [
            k for k in fired if k.startswith(answered) and k not in live
        ]:
            del fired[stale_key]
            dirty = True

        dirty = self._check_credit_burn(snapshot) or dirty
        if dirty:
            save_state(self.state)

    @staticmethod
    def _windows_of(snapshot: dict) -> list[dict]:
        windows = []
        for source in ("claude", "codex"):
            data = snapshot.get(source)
            if data:
                windows.extend(data["windows"])
        return windows

    def _check_credit_burn(self, snapshot: dict) -> bool:
        claude = snapshot.get("claude")
        credits = claude.get("credits") if claude else None
        if not credits:
            return False

        previous = self.state.get("credits_used_minor")
        now = time.time()
        self.state["credits_used_minor"] = credits["used_minor"]

        if previous is None or credits["used_minor"] <= previous:
            return True

        last_notify = self.state.get("credits_notified_at", 0)
        cooldown = self.config["extra_credit_notify_cooldown_seconds"]
        if now - last_notify < cooldown:
            return True

        symbol = "€" if credits["currency"] == "EUR" else credits["currency"]
        delta = (credits["used_minor"] - previous) / credits["divisor"]
        total = f"{credits['used']:.2f} {symbol}"
        if credits["limit"] is not None:
            total += f" von {credits['limit']:.2f} {symbol} ({credits['percent']:.0f} %)"
        self.state["credits_notified_at"] = now
        self._notify(
            "Claude Code verbraucht Extra Credits",
            f"+{delta:.2f} {symbol} seit der letzten Prüfung – insgesamt {total}.",
            urgent=True,
        )
        return True

    # -- menu actions -----------------------------------------------------

    def on_autostart_toggled(self, item: Gtk.CheckMenuItem) -> None:
        if item.get_active():
            AUTOSTART_FILE.parent.mkdir(parents=True, exist_ok=True)
            script = Path(__file__).resolve()
            AUTOSTART_FILE.write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=AI Usage Indicator\n"
                f"Exec={sys.executable} {script}\n"
                "X-GNOME-Autostart-enabled=true\n"
            )
        else:
            AUTOSTART_FILE.unlink(missing_ok=True)

    def on_open_config(self, *_args) -> None:
        if not CONFIG_FILE.exists():
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            CONFIG_FILE.write_text(json.dumps(DEFAULT_CONFIG, indent=2) + "\n")
        subprocess.Popen(["xdg-open", str(CONFIG_FILE)])

    def on_quit(self, *_args) -> None:
        self._stop.set()
        self._wake.set()
        save_state(self.state)
        Notify.uninit()
        Gtk.main_quit()


def main() -> int:
    extend_path()
    indicator = UsageIndicator(load_config())
    try:
        Gtk.main()
    except KeyboardInterrupt:
        indicator.on_quit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
