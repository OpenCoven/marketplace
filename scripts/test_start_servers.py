"""Offline tests for the check that starts every tool server."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import start_servers

ROOT = Path(__file__).resolve().parent.parent


class Starting(unittest.TestCase):
    def test_it_refuses_to_start_servers_on_a_persons_machine(self):
        env = {key: value for key, value in os.environ.items() if key != "GITHUB_ACTIONS"}
        result = subprocess.run([sys.executable, str(ROOT / "scripts" / "start_servers.py")], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("Refusing", result.stderr)

    def test_a_known_failure_passes_the_run_but_not_the_server(self):
        results = [{"name": "a", "status": "failed", "reason": "no"}, {"name": "b", "status": "skipped", "reason": "no Docker"}]
        self.assertEqual(start_servers.judge(results, {"a": "looked into"}), [])
        self.assertIn("0 of 2 servers started", start_servers.summary("Windows", results))

    def test_new_failures_and_stale_known_failures_fail_the_run(self):
        results = [{"name": "a", "status": "failed", "reason": "no"}, {"name": "b", "status": "passed"}]
        problems = start_servers.judge(results, {"b": "old", "c": "gone"})
        self.assertEqual(len(problems), 3)

    def test_a_server_that_hangs_shows_what_it_is_still_running(self):
        rows = [(1, 0, "init"), (10, 1, "npx.cmd"), (11, 10, "node npm-cli.js exec"), (12, 11, "node-gyp   rebuild"), (13, 99, "unrelated")]
        self.assertEqual(start_servers.descendants(10, rows), ["node npm-cli.js exec", "node-gyp rebuild"])

    def test_npx_installs_the_same_package_before_the_server_starts(self):
        args = ["-y", "--before=2026-12-17T00:00:00Z", "@bytebase/dbhub@2.1.0", "--transport", "stdio"]
        self.assertEqual(
            start_servers.npx_install(args),
            ["-y", "--before=2026-12-17T00:00:00Z", "--package=@bytebase/dbhub@2.1.0", "--", "node", "-e", "0"],
        )

    def test_a_failed_install_fails_the_server_with_its_output(self):
        # Python stands in for npx here: it refuses the npx options, as a broken install would.
        result = start_servers.install(sys.executable, ["-y", "some-package@1.0.0"], ROOT, dict(os.environ))
        self.assertIn("could not install it", result["reason"])
        self.assertTrue(result["stderr_tail"])

    def test_the_runners_own_tokens_are_not_passed_on(self):
        for name in ("GITHUB_TOKEN", "ACTIONS_RUNTIME_TOKEN", "GH_TOKEN", "RUNNER_TEMP", "SOME_SECRET"):
            self.assertTrue(start_servers.PRIVATE_ENV.search(name), name)
        for name in ("PATH", "HOME", "LOCALAPPDATA", "DOTNET_ROOT"):
            self.assertFalse(start_servers.PRIVATE_ENV.search(name), name)


if __name__ == "__main__":
    unittest.main()
