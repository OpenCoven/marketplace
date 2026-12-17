"""Offline tests for the weekly audit and the issue it keeps."""

from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audit_lock
import report_lock_issue

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2027, 1, 4, 6, 17, tzinfo=timezone.utc)
CATALOG = json.loads((ROOT / "marketplace" / "catalog.json").read_text("utf-8"))


def server(**changes):
    return {"name": "sample", "withdrawn": False, "launcher": "npx", "package": "sample@1.0.0", "cutoff": "2026-12-17T00:00:00Z", **changes}


def advisory(identifier="GHSA-aaaa-bbbb-cccc", severity="high"):
    return {"id": identifier, "package": "dep", "installed": "1.0.0", "severity": severity, "title": "A flaw"}


def checked(audit=lambda *_: [], releases=lambda *_: [], **changes):
    return audit_lock.check(server(**changes), NOW, audit, releases)


class Reading(unittest.TestCase):
    def test_every_launch_in_the_catalog_is_audited_or_named(self):
        launches = [
            plugin["name"] for plugin in CATALOG["plugins"] for entry in (plugin.get("mcpServers") or {}).values()
            if entry.get("command") in {"npx", "uvx", "dnx", "docker"}
        ]
        self.assertEqual([entry["name"] for entry in audit_lock.locked_servers(CATALOG)], launches)

    def test_recorded_decisions_are_complete(self):
        decisions = json.loads((ROOT / "marketplace" / "advisory-decisions.json").read_text("utf-8"))["servers"]
        offered = {entry["name"] for entry in audit_lock.locked_servers(CATALOG) if not entry["withdrawn"]}
        self.assertEqual(audit_lock.validate_decisions(decisions, offered), [])

    def test_a_decision_needs_a_reason_a_date_and_its_advisories(self):
        problems = audit_lock.validate_decisions({"sample": {"decision": "hold"}, "gone": {}}, {"sample"})
        text = "\n".join(problems)
        for expected in ("sample: say why", "sample: lookAgain", "sample: list the advisories", "gone is not a locked server"):
            self.assertIn(expected, text)


class Finding(unittest.TestCase):
    def kinds(self, result, decisions=None):
        return [item["kind"] for item in audit_lock.find([result], decisions or {}, NOW)]

    def test_an_unrecorded_advisory_is_reported_and_a_recorded_one_is_not(self):
        result = checked(lambda *_: [advisory()])
        self.assertEqual(self.kinds(result), ["advisory"])
        held = {"sample": {"reason": "why", "lookAgain": "2027-02-01", "advisories": ["GHSA-aaaa-bbbb-cccc"]}}
        self.assertEqual(self.kinds(result, held), [])
        self.assertEqual(self.kinds(checked(lambda *_: [advisory(), advisory("GHSA-dddd-eeee-ffff")]), held), ["advisory"])

    def test_a_held_server_comes_back_on_its_date(self):
        held = {"sample": {"reason": "why", "lookAgain": "2027-01-04", "advisories": ["GHSA-aaaa-bbbb-cccc"]}}
        self.assertEqual(self.kinds(checked(lambda *_: [advisory()]), held), ["look-again"])

    def test_a_tree_that_could_not_be_audited_is_never_clean(self):
        def broken(*_):
            raise RuntimeError("registry is down")
        self.assertEqual(set(self.kinds(checked(broken))), {"problem"})

    def test_a_withdrawn_server_is_audited_but_asks_for_nothing(self):
        result = checked(lambda *_: [advisory()], withdrawn=True)
        self.assertEqual(len(result["advisories"]), 1)
        self.assertEqual(self.kinds(result), [])

    def test_an_image_is_named_as_not_covered(self):
        self.assertFalse(checked(launcher="docker")["covered"])


class OlderPython(unittest.TestCase):
    def audit(self, trees):
        def packages(_package, _extras, _cutoff, python):
            return trees[python]
        flawed = {("dep", "1.0.0"): "GHSA-aaaa-bbbb-cccc", ("other", "1.0.0"): "GHSA-dddd-eeee-ffff"}
        with mock.patch.object(audit_lock, "uv_packages", packages), \
                mock.patch.object(audit_lock, "osv_advisories", lambda _, tree: [advisory(flawed[item]) for item in tree if item in flawed]):
            return audit_lock.uv_advisories("sample==1.0.0", [], "2026-12-17T00:00:00Z")

    def test_a_flaw_only_an_older_python_gets_is_reported_and_says_so(self):
        found = self.audit({"3.13": [("dep", "2.0.0"), ("other", "1.0.0")], "3.11": [("dep", "1.0.0"), ("other", "1.0.0")]})
        self.assertEqual([item["id"] for item in found], ["GHSA-dddd-eeee-ffff", "GHSA-aaaa-bbbb-cccc"])
        self.assertNotIn("Python", found[0]["installed"])
        self.assertIn("only on Python 3.11", found[1]["installed"])

    def test_a_server_that_does_not_support_the_older_python_is_still_audited(self):
        self.assertEqual(len(self.audit({"3.13": [("dep", "1.0.0")], "3.11": None})), 1)


class NewerReleases(unittest.TestCase):
    ready = [("1.2.0", "sample@1.2.0", NOW - timedelta(days=20)), ("1.1.0", "sample@1.1.0", NOW - timedelta(days=40))]

    def test_the_newest_release_without_a_serious_advisory_is_offered(self):
        def audit(_server, package, _cutoff):
            return [advisory(severity="critical" if package.endswith("1.2.0") else "moderate")]
        result = checked(audit, lambda *_: self.ready)
        self.assertEqual(result["newer"], {"version": "1.1.0", "published": "2026-11-25T06:17:00Z", "minor_advisories": 1})

    def test_a_newer_release_is_judged_without_the_pins_that_mend_this_one(self):
        seen = []
        checked(lambda entry, package, _cutoff: seen.append((package, entry["with"])) or [], lambda *_: self.ready, **{"with": ["dep==1.0.0"]})
        self.assertEqual(seen, [("sample@1.0.0", ["dep==1.0.0"]), ("sample@1.2.0", [])])

    def test_a_release_that_cannot_resolve_is_passed_over_but_a_locked_tree_is_not(self):
        def audit(_server, package, _cutoff):
            if package.endswith(("1.2.0", "1.0.0")):
                raise audit_lock.Unresolvable("no solution")
            return []
        result = checked(audit, lambda *_: self.ready)
        self.assertEqual(result["newer"]["version"], "1.1.0")
        self.assertEqual(result["unusable"], ["1.2.0: no solution"])
        self.assertEqual(result["problems"], ["the locked tree was not audited: no solution"])

    def test_an_advisory_of_unknown_severity_is_not_called_clean(self):
        self.assertNotIn("newer", checked(lambda *_: [advisory(severity="unknown")], lambda *_: self.ready))

    def test_young_older_and_prerelease_versions_are_not_offered(self):
        dates = {
            "0.9.0": NOW - timedelta(days=20), "1.0.0": NOW - timedelta(days=60), "1.1.0": NOW - timedelta(days=14),
            "1.2.0": NOW - timedelta(days=13, hours=23), "1.3.0-beta.1": NOW - timedelta(days=30), "1.10.0": NOW - timedelta(days=15),
        }
        with mock.patch.object(audit_lock, "npm_releases", return_value=dates):
            offered = audit_lock.newer_releases(server(), NOW)
        self.assertEqual([version for version, _, _ in offered], ["1.10.0", "1.1.0"])

    def test_a_prerelease_pin_is_compared_by_date(self):
        dates = {"0.0.1a7": NOW - timedelta(days=90), "0.0.1a8": NOW - timedelta(days=60), "0.0.1a9": NOW - timedelta(days=30)}
        with mock.patch.object(audit_lock, "pypi_releases", return_value=dates):
            offered = audit_lock.newer_releases(server(launcher="uvx", package="sample==0.0.1a8"), NOW)
        self.assertEqual([package for _, package, _ in offered], ["sample==0.0.1a9"])

    def test_a_commit_pin_moves_to_the_next_tagged_commit(self):
        tags = {"2.0.0": ("a" * 40, NOW - timedelta(days=90)), "2.1.0": ("b" * 40, NOW - timedelta(days=30))}
        with mock.patch.object(audit_lock, "git_releases", return_value=tags):
            offered = audit_lock.newer_releases(server(launcher="uvx", package=f"git+https://example.com/x@{'a' * 40}"), NOW)
        self.assertEqual(offered[0][1], f"git+https://example.com/x@{'b' * 40}")


class Issue(unittest.TestCase):
    def report(self, *findings):
        return {"checkedAt": "2027-01-04T06:17:00Z", "trees": 32, "notCovered": ["terraform"], "findings": list(findings)}

    def finding(self, text="dep 1.0.0: A flaw", key="advisory:sample:GHSA-aaaa-bbbb-cccc"):
        return {"kind": "advisory", "key": key, "server": "sample", "id": "GHSA-aaaa-bbbb-cccc", "severity": "high", "text": text}

    def publish(self, report, issues=(), test_run=False):
        calls = []

        def call(method, path, payload=None):
            calls.append((method, path, payload))
            return list(issues) if method == "GET" else {"number": 9}
        return report_lock_issue.publish(report, "OpenCoven/marketplace", "https://run", test_run, call), calls

    def open_issue(self, *findings, test_run=False):
        return {"number": 7, "body": report_lock_issue.body(self.report(*findings), "https://run", test_run)}

    def test_registry_text_cannot_mention_link_or_break_out(self):
        hostile = "@OpenCoven/all [click](https://evil.example) ![x](https://evil.example/p.png) <img src=x> --> | `code` #1"
        text = report_lock_issue.body(self.report(self.finding(hostile)), "https://run", False)
        line = next(line for line in text.splitlines() if line.startswith("- **sample**"))
        visible = line.replace("[GHSA-aaaa-bbbb-cccc](https://github.com/advisories/GHSA-aaaa-bbbb-cccc)", "")
        for character in "@[]!<>|`#":
            self.assertNotIn(character, visible)

    def test_it_opens_one_issue_then_updates_it(self):
        self.assertEqual(self.publish(self.report(self.finding()))[0], "opened #9")
        outcome, calls = self.publish(self.report(self.finding()), [self.open_issue(self.finding())])
        self.assertEqual(outcome, "updated #7, 0 new")
        self.assertEqual([method for method, _, _ in calls], ["GET", "PATCH"])

    def test_something_new_is_said_in_a_comment(self):
        second = self.finding(key="advisory:sample:GHSA-dddd-eeee-ffff")
        outcome, calls = self.publish(self.report(self.finding(), second), [self.open_issue(self.finding())])
        self.assertEqual(outcome, "updated #7, 1 new")
        self.assertTrue(calls[-1][1].endswith("/comments"))

    def test_it_closes_the_issue_when_nothing_is_left(self):
        self.assertEqual(self.publish(self.report())[0], "nothing to report")
        _, calls = self.publish(self.report(), [self.open_issue(self.finding())])
        self.assertEqual(calls[-1][2]["state"], "closed")

    def test_a_test_run_never_touches_the_real_issue(self):
        outcome, _ = self.publish(self.report(self.finding()), [self.open_issue(self.finding())], test_run=True)
        self.assertEqual(outcome, "opened #9")


if __name__ == "__main__":
    unittest.main()
