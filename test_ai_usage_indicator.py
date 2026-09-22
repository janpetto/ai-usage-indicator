#!/usr/bin/env python3
"""Regression tests for the AI usage indicator."""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ai_usage_indicator as app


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


if __name__ == "__main__":
    unittest.main()
