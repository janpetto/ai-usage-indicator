#!/usr/bin/env python3
"""Regression tests for the AI usage indicator."""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ai_usage_indicator as app


def run_with_cli(name, script, fetch):
    with tempfile.TemporaryDirectory() as directory:
        cli = Path(directory) / name
        cli.write_text("#!/usr/bin/env python3\nimport json, sys\n" + script)
        cli.chmod(0o700)
        with mock.patch.dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"]):
            return fetch(5)


class CliPathTests(unittest.TestCase):
    def test_user_cli_directory_takes_precedence_over_system_path(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            user_bin = root / "user-bin"
            system_bin = root / "system-bin"
            user_bin.mkdir()
            system_bin.mkdir()

            for directory in (user_bin, system_bin):
                executable = directory / "codex"
                executable.write_text("#!/bin/sh\n")
                executable.chmod(executable.stat().st_mode | stat.S_IXUSR)

            with (
                mock.patch.object(app, "_cli_search_dirs", return_value=[user_bin]),
                mock.patch.dict(os.environ, {"PATH": str(system_bin)}),
            ):
                app.extend_path()
                self.assertEqual(app.resolve_cli("codex"), str(user_bin / "codex"))


class CodexPathTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for patch in (
            mock.patch.dict(os.environ, PATH=str(self.bin)),
            mock.patch.object(app, "CHATGPT_DESKTOP_ROOTS", ()),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _executable(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o700)
        return path

    def _install_desktop_app(self):
        launcher = self._executable(self.root / "custom" / "app" / "codex-launcher")
        (self.bin / "chatgpt").symlink_to(launcher)
        return self._executable(launcher.parent / "resources" / "codex")

    def test_cli_takes_precedence_over_desktop_app(self):
        self._install_desktop_app()
        cli = self._executable(self.bin / "codex")
        self.assertEqual(app.resolve_codex(), str(cli))

    def test_follows_launcher_to_desktop_app_in_any_location(self):
        bundled = self._install_desktop_app()
        self.assertEqual(app.resolve_codex(), str(bundled))

    def test_finds_desktop_app_in_known_root_without_launcher(self):
        bundled = self._executable(self.root / "known" / "resources" / "codex")
        with mock.patch.object(app, "CHATGPT_DESKTOP_ROOTS", (self.root / "known",)):
            self.assertEqual(app.resolve_codex(), str(bundled))

    def test_reports_missing_codex(self):
        with self.assertRaises(FileNotFoundError):
            app.resolve_codex()


class ClaudePathTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.bin = Path(directory.name) / "bin"
        self.desktop = Path(directory.name) / "Claude" / "claude-code"
        for patch in (
            mock.patch.dict(os.environ, PATH=str(self.bin)),
            mock.patch.object(app, "CLAUDE_DESKTOP_CLI_ROOT", self.desktop),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _executable(self, path, script="#!/bin/sh\n"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(script)
        path.chmod(0o700)
        return path

    def test_cli_takes_precedence_over_desktop_app(self):
        self._executable(self.desktop / "2.1.354" / "0c55" / "claude")
        cli = self._executable(self.bin / "claude")
        self.assertEqual(app.resolve_claude(), str(cli))

    def test_picks_newest_desktop_version_numerically(self):
        newest = self._executable(self.desktop / "2.1.100" / "0c55" / "claude")
        self._executable(self.desktop / "2.1.99" / "ffff" / "claude")
        (self.desktop / ".not-empty").mkdir()
        self.assertEqual(app.resolve_claude(), str(newest))

    def test_ignores_desktop_copy_that_is_not_executable(self):
        usable = self._executable(self.desktop / "2.1.99" / "0c55" / "claude")
        self._executable(self.desktop / "2.1.100" / "ffff" / "claude").chmod(0o600)
        self.assertEqual(app.resolve_claude(), str(usable))

    def test_reports_missing_claude(self):
        with self.assertRaises(FileNotFoundError):
            app.resolve_claude()

    def test_logged_out_desktop_copy_is_named_by_full_path(self):
        bundled = self._executable(self.desktop / "2.1.354" / "0c55" / "claude")
        results = [_completed(NO_LIMITS), _completed(NO_LIMITS), _completed('{"loggedIn": false}')]
        with mock.patch.object(app.subprocess, "run", side_effect=results):
            with self.assertRaises(RuntimeError) as raised:
                app.fetch_claude(5)
        self.assertIn(f"{bundled} auth login", str(raised.exception))


class ClaudeTests(unittest.TestCase):
    def test_unrecognized_report_format_falls_back_to_control_request(self):
        raw = run_with_cli("claude", """
if "/usage" in sys.argv:
    report = dict(rate_limits=dict(limits={"new_schema": True}))
    print(json.dumps(dict(type="assistant", usage_report=report)))
else:
    payload = dict(rate_limits_available=True, rate_limits=dict(seven_day=dict(utilization=65)))
    response = dict(subtype="success", response=payload)
    print(json.dumps(dict(type="control_response", response=response)))
""", app.fetch_claude)
        window, = app.normalise_claude(raw)["windows"]
        self.assertEqual(window["percent"], 65)

    def test_unknown_credit_values_do_not_look_like_zero_spend_or_zero_budget(self):
        extra = {"is_enabled": True, "used_credits": None, "monthly_limit": None}
        self.assertIsNone(app.normalise_claude({"extra_usage": extra})["credits"])
        extra["used_credits"] = 25
        credits = app.normalise_claude({"extra_usage": extra})["credits"]
        self.assertEqual(credits["used"], 0.25)
        self.assertIsNone(credits["limit"])

    def test_incomplete_report_falls_back_to_control_request(self):
        raw = run_with_cli("claude", """
if "/usage" in sys.argv:
    report = dict(rate_limits=dict(limits=None, extra_usage=None))
    print(json.dumps(dict(type="assistant", usage_report=report)))
else:
    assert json.loads(input())["request"]["subtype"] == "get_usage"
    payload = dict(rate_limits_available=True, rate_limits=dict(five_hour=dict(utilization=37)))
    response = dict(subtype="success", response=payload)
    print(json.dumps(dict(type="control_response", response=response)))
""", app.fetch_claude)
        window, = app.normalise_claude(raw)["windows"]
        self.assertEqual(window["percent"], 37)

    def test_prefers_structured_usage_with_credits_and_scoped_limits(self):
        raw = run_with_cli("claude", """
assert "/usage" in sys.argv and "--no-session-persistence" in sys.argv
assert "--safe-mode" in sys.argv
print(json.dumps(dict(type="system", subtype="init")))
limits = [dict(kind="weekly_scoped", percent=83,
               scope=dict(model=dict(display_name="Opus"), surface=dict(display_name="Code")))]
extra = dict(is_enabled=True, used_credits=125, monthly_limit=500, utilization=None)
report = dict(rate_limits=dict(limits=limits, extra_usage=extra))
print(json.dumps(dict(type="assistant", usage_report=report)))
print(json.dumps(dict(type="result", subtype="success")))
""", app.fetch_claude)
        data = app.normalise_claude(raw)
        window, = data["windows"]
        self.assertEqual(window["tag"], "7d Opus · Code")
        self.assertEqual(data["credits"]["used"], 1.25)
        self.assertEqual(data["credits"]["percent"], 25)


class CodexTests(unittest.TestCase):
    def test_single_bucket_reply_after_an_unsolicited_notification(self):
        raw = run_with_cli("codex", """
init = json.loads(input())
print(json.dumps(dict(id=init["id"], result={})), flush=True)
input()
request = json.loads(input())
limits = dict(primary=dict(usedPercent=28, windowDurationMins=300))
result = dict(rateLimits=limits, rateLimitsByLimitId={})
print(json.dumps(dict(method="account/rateLimits/updated")))
print(json.dumps(dict(id=request["id"], result=result)), flush=True)
input()  # Keep the connection open like a real app-server.
""", app.fetch_codex_live)
        window, = app.normalise_codex(raw, 60)["windows"]
        self.assertEqual(window["key"], "codex:primary")
        self.assertEqual(window["percent"], 28)

    def test_reads_all_buckets_once_after_handshake(self):
        main = {"primary": {"usedPercent": 12, "windowDurationMins": 300}}
        other = {"limitName": "Spark", "primary": {"usedPercent": 91, "windowDurationMins": 60}}
        response = {
            "rateLimits": main,
            "rateLimitsByLimitId": {"codex": main, "spark": other},
            "rateLimitResetCredits": {"availableCount": 2},
        }
        raw = run_with_cli("codex", f"""
assert json.loads(input())["method"] == "initialize"
print(json.dumps(dict(id=1, result={{}})), flush=True)
assert json.loads(input())["method"] == "initialized"
request = json.loads(input())
assert request["method"] == "account/rateLimits/read"
print(json.dumps(dict(id=request["id"], result={response!r})), flush=True)
""", app.fetch_codex_live)
        data = app.normalise_codex(raw, 60)
        self.assertEqual({w["tag"]: w["percent"] for w in data["windows"]},
                         {"cx 5h": 12, "cx Spark 1h": 91})
        self.assertEqual(len(data["windows"]), 2)
        self.assertEqual(len({w["key"] for w in data["windows"]}), 2)
        self.assertEqual(data["reset_credits"], 2)

    def test_primary_can_be_weekly_in_live_and_cached_data(self):
        for field in ("windowDurationMins", "window_minutes"):
            with self.subTest(field=field):
                data = app.normalise_codex({
                    "limits": {"primary": {field: 10080, "usedPercent": 84}},
                    "observed_at": 0,
                    "live": field == "windowDurationMins",
                }, 60)
                window, = data["windows"]
                self.assertEqual(window["tag"], "cx 7d")
                self.assertEqual(window["name"], "7-Tage-Fenster")
                self.assertFalse(window["is_session"])
                self.assertEqual(window["alerting"], data["live"])


def _completed(stdout: str):
    return mock.Mock(returncode=0, stdout=stdout, stderr="")


NO_LIMITS = (
    '{"type":"control_response","response":{"subtype":"success","request_id":"1",'
    '"response":{"subscription_type":null,"rate_limits_available":false,"rate_limits":null}}}\n'
)


class ClaudeFetchTests(unittest.TestCase):
    def _fetch_with_auth_status(self, auth_stdout: str) -> str:
        with (
            mock.patch.object(app, "resolve_cli", return_value="claude"),
            mock.patch.object(app.shutil, "which", return_value="claude"),
            mock.patch.object(
                app.subprocess,
                "run",
                side_effect=[_completed(NO_LIMITS), _completed(NO_LIMITS), _completed(auth_stdout)],
            ),
        ):
            with self.assertRaises(RuntimeError) as raised:
                app.fetch_claude(5)
        return str(raised.exception)

    def test_logged_out_cli_asks_for_login(self):
        message = self._fetch_with_auth_status('{"loggedIn": false, "authMethod": "none"}')
        self.assertIn("claude auth login", message)

    def test_logged_in_cli_without_limits_keeps_generic_message(self):
        message = self._fetch_with_auth_status('{"loggedIn": true, "authMethod": "api_key"}')
        self.assertIn("no rate limit data", message)

    def test_unreadable_auth_status_keeps_generic_message(self):
        message = self._fetch_with_auth_status("not json")
        self.assertIn("no rate limit data", message)


if __name__ == "__main__":
    unittest.main()
