"""Open or update the one issue that says which locked tool servers need a look.

Reads the report audit_lock.py wrote. The report repeats text from package registries,
so everything taken from it is reduced to plain words before it reaches the issue.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

TITLE = "Locked tool servers need a look"
README = "https://github.com/OpenCoven/marketplace#pinning-tool-servers"
SECTIONS = [
    ("problem", "Not checked", "These were not audited this time. That is not the same as clean."),
    ("advisory", "New advisories in locked trees", "Move the pin or the cutoff, withdraw the server, or record a decision in `marketplace/advisory-decisions.json`."),
    ("look-again", "Held servers due another look", "The date on these decisions has come."),
    ("newer", "Newer releases ready to take", "At least 14 days old, with no high or critical advisory in the tree they resolve today. Check the project's own security page before moving."),
]


def plain(text: str) -> str:
    """Words only: no mention, link, image, HTML or table break can come out of this."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w .,:;()'/+=<>~^-]", " ", text)).replace("<", "‹").replace(">", "›").strip()[:240]


def marker(test_run: bool) -> str:
    return "<!-- marketplace-lock-watch:test -->" if test_run else "<!-- marketplace-lock-watch:v1 -->"


def body(report: dict[str, Any], run_url: str, test_run: bool) -> str:
    findings = report["findings"]
    lines = [marker(test_run), f"<!-- keys: {json.dumps(sorted({item['key'] for item in findings}))} -->"]
    if test_run:
        lines += ["**This is a test of the check, run against a made-up catalog with a known advisory. Nothing needs doing.**", ""]
    lines += [f"The [weekly check]({run_url}) audited {report['trees']} locked trees on {report['checkedAt'][:10]}. It changes no pins.", ""]
    if not findings:
        lines.append("Nothing needs a look.")
    for kind, title, note in SECTIONS:
        chosen = [item for item in findings if item["kind"] == kind]
        if not chosen:
            continue
        lines += [f"## {title}", "", note, ""]
        for item in sorted(chosen, key=lambda item: (item["server"], item["text"])):
            link = ""
            if re.fullmatch(r"GHSA(-[0-9a-z]{4}){3}", item.get("id", "")):
                link = f" [{item['id']}](https://github.com/advisories/{item['id']})"
            elif item.get("id"):
                link = f" {plain(item['id'])}"
            severity = f" {plain(item['severity'])}," if item.get("severity") else ""
            pinned = f" (pinned: {plain(item['pinned'])})" if item.get("pinned") else ""
            lines.append(f"- **{plain(item['server'])}**:{severity} {plain(item['text'])}{pinned}{link}")
        lines.append("")
    if report["notCovered"]:
        lines += ["## Not covered by this check", "", f"Container images are locked by digest but not audited here: {', '.join(map(plain, report['notCovered']))}.", ""]
    lines += ["", f"How to choose a release or move a cutoff: [Pinning tool servers]({README})."]
    return "\n".join(lines)[:60000]


def keys_in(text: str) -> set[str]:
    match = re.search(r"<!-- keys: (\[.*?\]) -->", text or "")
    return set(json.loads(match[1])) if match else set()


def gh(method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    command = ["gh", "api", "-X", method, path]
    if payload is not None:
        command += ["--input", "-"]
    result = subprocess.run(command, input=json.dumps(payload) if payload is not None else None, capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        raise SystemExit(f"GitHub refused {method} {path}: {result.stderr.strip()[-400:]}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def publish(report: dict[str, Any], repository: str, run_url: str, test_run: bool, call: Any = gh) -> str:
    text = body(report, run_url, test_run)
    issues = call("GET", f"repos/{repository}/issues?state=open&creator=github-actions%5Bbot%5D&per_page=100")
    current = next((issue for issue in issues if "pull_request" not in issue and marker(test_run) in (issue["body"] or "")), None)
    title = f"{TITLE} (test run)" if test_run else TITLE
    if not report["findings"]:
        if not current:
            return "nothing to report"
        call("PATCH", f"repos/{repository}/issues/{current['number']}", {"body": text, "state": "closed", "state_reason": "completed"})
        return f"closed #{current['number']}: nothing needs a look"
    if not current:
        created = call("POST", f"repos/{repository}/issues", {"title": title, "body": text})
        return f"opened #{created['number']}"
    added = {item["key"] for item in report["findings"]} - keys_in(current["body"])
    call("PATCH", f"repos/{repository}/issues/{current['number']}", {"title": title, "body": text})
    if added:
        # Editing an issue notifies nobody, so say when something is new.
        servers = sorted({plain(item["server"]) for item in report["findings"] if item["key"] in added})
        call("POST", f"repos/{repository}/issues/{current['number']}/comments", {"body": f"{len(added)} new since the last check: {', '.join(servers)}. The issue text is up to date."})
    return f"updated #{current['number']}, {len(added)} new"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("report", type=Path)
    parser.add_argument("--test-run", action="store_true")
    parser.add_argument("--print", action="store_true", help="show the issue text and change nothing")
    options = parser.parse_args()
    run_url = "{}/{}/actions/runs/{}".format(
        os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
        os.environ.get("GITHUB_REPOSITORY", "OpenCoven/marketplace"),
        os.environ.get("GITHUB_RUN_ID", "0"),
    )
    if options.report.exists():
        report = json.loads(options.report.read_text("utf-8"))
    else:
        from datetime import datetime, timezone
        report = {"checkedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "trees": 0, "notCovered": [], "findings": [
            {"kind": "problem", "key": "problem:check", "server": "every server", "text": "the check stopped before it wrote a report"}]}
    if options.print:
        print(body(report, run_url, options.test_run))
        return 0
    print(publish(report, os.environ["GITHUB_REPOSITORY"], run_url, options.test_run))
    return 0


if __name__ == "__main__":
    sys.exit(main())
