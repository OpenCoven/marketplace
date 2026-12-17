"""Audit every locked dependency tree, and look for a newer release worth moving to.

Reports two things, and changes no pins:

1. an advisory in a locked tree that marketplace/advisory-decisions.json does not
   record, or a held server whose date to look again has come;
2. a newer release of a pinned server that is at least 14 days old and carries no
   high or critical advisory in the tree it resolves today.

A tree that cannot be resolved or audited is reported as a problem and fails the run:
"not checked" must never read as "clean".

Resolving runs package managers on other people's packages, so the workflow gives this
script no token. It writes report.json, which a separate job turns into an issue.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
MIN_AGE = timedelta(days=14)
SERIOUS = {"high", "critical"}
MAX_CANDIDATES = 4
# uvx runs a server on whichever Python it finds, and an older one can resolve older
# dependencies. Audit a current version and the oldest that Python itself still supports.
PYTHONS = ("3.13", "3.11")
Advisory = dict[str, str]


class Unresolvable(RuntimeError):
    """The package manager answered, and says no set of dependencies fits."""


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def moment(text: str) -> datetime:
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def fetch(url: str, body: Any = None) -> Any:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", "User-Agent": "marketplace-lock-audit"},
    )
    with urllib.request.urlopen(request, timeout=90) as response:
        return json.load(response)


def version_key(version: str) -> tuple[int, ...] | None:
    """Order plain releases. A prerelease has no key, so it is never offered."""
    return tuple(int(part) for part in version.split(".")) if re.fullmatch(r"\d+(\.\d+)*", version) else None


# --- Reading the catalog -------------------------------------------------------------


def locked_servers(catalog: dict[str, Any]) -> list[dict[str, Any]]:
    """Each launch with what its tree depends on. launch_pins.py already checked the form."""
    servers = []
    for plugin in catalog["plugins"]:
        for server in (plugin.get("mcpServers") or {}).values():
            args = server.get("args") or []
            entry = {"name": plugin["name"], "withdrawn": "withdrawn" in plugin, "launcher": server.get("command")}
            if entry["launcher"] == "npx":
                entry["cutoff"] = next(arg.split("=", 1)[1] for arg in args if arg.startswith("--before="))
                entry["package"] = next(arg for arg in args if not arg.startswith("-"))
            elif entry["launcher"] == "uvx":
                entry["cutoff"] = args[args.index("--exclude-newer") + 1]
                entry["package"] = args[args.index("--from") + 1]
                entry["with"] = [args[i + 1] for i, arg in enumerate(args) if arg == "--with"]
            elif entry["launcher"] == "dnx":
                entry["package"] = args[0]
            elif entry["launcher"] == "docker":
                entry["package"] = next(arg for arg in args if "@sha256:" in arg)
            else:
                continue
            servers.append(entry)
    return servers


# --- Resolving and auditing ------------------------------------------------------------


def run(command: list[str], cwd: str, text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=cwd, input=text, capture_output=True, text=True, encoding="utf-8", timeout=600)


def npm_advisories(package: str, cutoff: str) -> list[Advisory]:
    with tempfile.TemporaryDirectory(prefix="audit-lock-") as folder:
        Path(folder, "package.json").write_text('{"name":"audit","version":"1.0.0","private":true}', "utf-8")
        # Resolves the tree without installing it or running any package's scripts.
        resolved = run(
            ["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-fund", "--no-audit", f"--before={cutoff}", package],
            folder,
        )
        if resolved.returncode != 0:
            raise RuntimeError(f"npm could not resolve {package}: {resolved.stderr.strip()[-300:]}")
        installed = json.loads(Path(folder, "package-lock.json").read_text("utf-8"))["packages"]
        audit = run(["npm", "audit", "--json"], folder)
    try:
        report = json.loads(audit.stdout)
        report["metadata"]["vulnerabilities"]
    except (ValueError, KeyError, TypeError):
        raise RuntimeError(f"npm audit gave no result for {package}: {audit.stderr.strip()[-300:]}") from None
    found: dict[tuple[str, str], Advisory] = {}
    for name, entry in report["vulnerabilities"].items():
        for via in entry["via"]:
            if isinstance(via, dict):
                versions = sorted({installed[node]["version"] for node in entry["nodes"] if node in installed})
                identifier = via["url"].rsplit("/", 1)[-1]
                found[identifier, name] = {
                    "id": identifier, "package": name, "installed": ", ".join(versions),
                    "severity": via["severity"], "title": via["title"],
                }
    return list(found.values())


def osv_advisories(ecosystem: str, packages: list[tuple[str, str]]) -> list[Advisory]:
    answers = fetch("https://api.osv.dev/v1/querybatch", {"queries": [
        {"version": version, "package": {"name": name, "ecosystem": ecosystem}} for name, version in packages
    ]})["results"]
    if len(answers) != len(packages):
        raise RuntimeError(f"OSV answered for {len(answers)} of {len(packages)} packages")
    found = []
    for (name, version), answer in zip(packages, answers):
        records = [fetch(f"https://api.osv.dev/v1/vulns/{item['id']}") for item in answer.get("vulns", [])]
        records = [record for record in records if not record.get("withdrawn")]
        identifiers = {record["id"] for record in records}
        for record in records:
            # PYSEC repeats a GitHub advisory without its severity.
            if not record["id"].startswith("GHSA-") and any(alias in identifiers for alias in record.get("aliases", [])):
                continue
            found.append({
                "id": record["id"], "package": name, "installed": version,
                "severity": str(record.get("database_specific", {}).get("severity") or "unknown").lower(),
                "title": record.get("summary") or "no summary",
            })
    return found


def uv_packages(package: str, extras: list[str], cutoff: str, python: str) -> list[tuple[str, str]] | None:
    """The locked packages on one Python, or None where the server does not support it."""
    with tempfile.TemporaryDirectory(prefix="audit-lock-") as folder:
        resolved = run(
            ["uv", "pip", "compile", "-q", "--no-header", "--no-annotate", "--python-version", python, "--exclude-newer", cutoff, "-"],
            folder, "\n".join([package, *extras]),
        )
    packages = re.findall(r"^([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^\s;]+)", resolved.stdout, re.MULTILINE)
    if resolved.returncode == 0 and packages:
        return packages
    if python != PYTHONS[0] and "--python-version" in resolved.stderr:
        return None
    failure = Unresolvable if "unsatisfiable" in re.sub(r"\s+", " ", resolved.stderr) else RuntimeError
    raise failure(f"uv could not resolve {package} on Python {python}: {resolved.stderr.strip()[-300:]}")


def uv_advisories(package: str, extras: list[str], cutoff: str) -> list[Advisory]:
    current = uv_packages(package, extras, cutoff, PYTHONS[0]) or []
    found = osv_advisories("PyPI", current)
    for python in PYTHONS[1:]:
        others = [item for item in uv_packages(package, extras, cutoff, python) or [] if item not in current]
        for item in osv_advisories("PyPI", others) if others else []:
            if item["id"] not in {known["id"] for known in found}:
                found.append({**item, "installed": f"{item['installed']} (only on Python {python}.0 or similar)"})
    return found


def tree_advisories(server: dict[str, Any], package: str, cutoff: str | None) -> list[Advisory]:
    if server["launcher"] == "npx":
        return npm_advisories(package, cutoff or "")
    if server["launcher"] == "uvx":
        return uv_advisories(package, server.get("with", []), cutoff or "")
    # NuGet.Mcp.Server carries everything it needs, so the package is the whole tree.
    return osv_advisories("NuGet", [tuple(package.split("@", 1))])  # type: ignore[list-item]


# --- Newer releases --------------------------------------------------------------------


def npm_releases(name: str) -> dict[str, datetime]:
    data = fetch("https://registry.npmjs.org/" + name.replace("/", "%2f"))
    return {v: moment(data["time"][v]) for v, entry in data["versions"].items() if not entry.get("deprecated") and v in data["time"]}


def pypi_releases(name: str) -> dict[str, datetime]:
    data = fetch(f"https://pypi.org/pypi/{name}/json")
    return {
        version: min(moment(file["upload_time_iso_8601"]) for file in files)
        for version, files in data["releases"].items() if files and not all(file["yanked"] for file in files)
    }


def nuget_releases(name: str) -> dict[str, datetime]:
    index = fetch(f"https://api.nuget.org/v3/registration5-semver1/{name.lower()}/index.json")
    releases = {}
    for page in index["items"]:
        for item in page.get("items") or fetch(page["@id"])["items"]:
            entry = item["catalogEntry"]
            if entry.get("listed", True):
                releases[entry["version"]] = moment(entry["published"])
    return releases


def git_releases(repository: str) -> dict[str, tuple[str, datetime]]:
    """Plain version tags with their commit and date, read without an API token."""
    with tempfile.TemporaryDirectory(prefix="audit-lock-") as folder:
        for command in (["init", "-q", "--bare"], ["fetch", "-q", "--filter=tree:0", repository, "+refs/tags/*:refs/tags/*"]):
            result = run(["git", *command], folder)
            if result.returncode != 0:
                raise RuntimeError(f"git could not read {repository}: {result.stderr.strip()[-300:]}")
        listed = run(["git", "for-each-ref", "--format=%(refname:strip=2) %(objectname) %(*objectname) %(creatordate:iso-strict)", "refs/tags"], folder)
    releases = {}
    for line in listed.stdout.splitlines():
        tag, *commits, created = line.split()
        releases[tag.removeprefix("v")] = (commits[-1], moment(created))
    return releases


def newer_releases(server: dict[str, Any], now: datetime) -> list[tuple[str, str, datetime]]:
    """(version, package to launch, published), newest first, for releases old enough to take."""
    package = server["package"]
    if package.startswith("git+"):
        repository, commit = package.removeprefix("git+").rsplit("@", 1)
        tags = git_releases(repository)
        current = next((version for version, (oid, _) in tags.items() if oid == commit), None)
        if current is None:
            raise RuntimeError(f"no release tag points at the pinned commit {commit[:12]}")
        dates = {version: date for version, (_, date) in tags.items()}
        address = lambda version: f"git+{repository}@{tags[version][0]}"  # noqa: E731
    elif server["launcher"] == "uvx":
        name, current = package.split("==", 1)
        dates = pypi_releases(name.split("[", 1)[0])
        address = lambda version: f"{name}=={version}"  # noqa: E731
    else:
        name, current = package.rsplit("@", 1)
        dates = npm_releases(name) if server["launcher"] == "npx" else nuget_releases(name)
        address = lambda version: f"{name}@{version}"  # noqa: E731
    pinned = version_key(current)
    if pinned is None:
        # A prerelease pin, such as 0.0.1a8, has no order here. Compare by date instead.
        if current not in dates:
            raise RuntimeError(f"{package} is not listed by its registry")
        newer = [version for version, date in dates.items() if date > dates[current]]
    else:
        newer = [version for version in dates if (key := version_key(version)) and key > pinned]
    ready = [version for version in newer if now - dates[version] >= MIN_AGE]
    # Highest version first; a project may publish a fix to an older line later.
    ready.sort(key=lambda version: (version_key(version) or (), dates[version]), reverse=True)
    return [(version, address(version), dates[version]) for version in ready]


# --- The report ------------------------------------------------------------------------


def check(server: dict[str, Any], now: datetime, audit: Callable[..., list[Advisory]] = tree_advisories,
          releases: Callable[..., list[tuple[str, str, datetime]]] = newer_releases) -> dict[str, Any]:
    result: dict[str, Any] = {**server, "problems": []}
    if server["launcher"] == "docker":
        return {**result, "covered": False}
    result["covered"] = True
    try:
        result["advisories"] = audit(server, server["package"], server.get("cutoff"))
    except Exception as error:  # noqa: BLE001 - any failure means this tree was not audited
        result["problems"].append(f"the locked tree was not audited: {error}")
    if server["withdrawn"]:
        return result
    try:
        for version, package, published in releases(server, now)[:MAX_CANDIDATES]:
            # The --with pins mend the release in use. A newer one is judged without them.
            try:
                advisories = audit({**server, "with": []}, package, stamp(now))
            except Unresolvable as error:
                # uvx could not start this release either, so it is not one to offer.
                result.setdefault("unusable", []).append(f"{version}: {error}")
                continue
            if not any(item["severity"] in SERIOUS | {"unknown"} for item in advisories):
                result["newer"] = {"version": version, "published": stamp(published), "minor_advisories": len(advisories)}
                break
    except Exception as error:  # noqa: BLE001
        result["problems"].append(f"newer releases were not checked: {error}")
    return result


def find(results: list[dict[str, Any]], decisions: dict[str, Any], now: datetime) -> list[dict[str, str]]:
    """What a person should look at. Each key stays the same from week to week."""
    findings = []
    for result in results:
        name = result["name"]
        for problem in result["problems"]:
            findings.append({"kind": "problem", "key": f"problem:{name}", "server": name, "text": problem})
        decision = decisions.get(name, {})
        if not result["withdrawn"]:
            recorded = set(decision.get("advisories", []))
            for item in result.get("advisories", []):
                if item["id"] not in recorded:
                    findings.append({
                        "kind": "advisory", "key": f"advisory:{name}:{item['id']}", "server": name, "id": item["id"],
                        "severity": item["severity"], "text": f"{item['package']} {item['installed']}: {item['title']}",
                    })
            due = decision.get("lookAgain")
            if due and due <= now.strftime("%Y-%m-%d"):
                findings.append({"kind": "look-again", "key": f"look-again:{name}:{due}", "server": name, "text": f"{due}: {decision['reason']}"})
        if "newer" in result:
            newer = result["newer"]
            note = f", with {newer['minor_advisories']} lower-severity advisories" if newer["minor_advisories"] else ""
            findings.append({
                "kind": "newer", "key": f"newer:{name}:{newer['version']}", "server": name,
                "text": f"{newer['version']}, published {newer['published'][:10]}{note}", "pinned": result["package"],
            })
    return findings


def validate_decisions(decisions: Any, names: set[str]) -> list[str]:
    problems = []
    for name, decision in decisions.items():
        if name not in names:
            problems.append(f"{name} is not a locked server in the catalog")
        if decision.get("decision") not in {"hold", "accept"}:
            problems.append(f"{name}: decision must be hold or accept")
        if not str(decision.get("reason", "")).strip():
            problems.append(f"{name}: say why")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(decision.get("lookAgain", ""))):
            problems.append(f"{name}: lookAgain must be a date, such as 2027-01-14")
        if not decision.get("advisories"):
            problems.append(f"{name}: list the advisories this decision covers")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--catalog", type=Path, default=ROOT / "marketplace" / "catalog.json")
    parser.add_argument("--decisions", type=Path, default=ROOT / "marketplace" / "advisory-decisions.json")
    parser.add_argument("--out", type=Path, default=Path("report.json"))
    parser.add_argument("--check-decisions", action="store_true", help="only validate the decisions file, offline")
    options = parser.parse_args()
    servers = locked_servers(json.loads(options.catalog.read_text("utf-8")))
    decisions = json.loads(options.decisions.read_text("utf-8"))["servers"]
    invalid = validate_decisions(decisions, {server["name"] for server in servers})
    if invalid:
        print("\n".join(invalid), file=sys.stderr)
        return 2
    if options.check_decisions:
        print(f"advisory_decisions_ok servers={len(decisions)}")
        return 0

    now = datetime.now(timezone.utc)
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda server: check(server, now), servers))
    findings = find(results, decisions, now)
    options.out.write_text(json.dumps({
        "checkedAt": stamp(now),
        "trees": sum(result["covered"] for result in results),
        "notCovered": [result["name"] for result in results if not result["covered"]],
        "findings": findings,
        "results": results,
    }, indent=1), "utf-8")
    for finding in findings:
        print(finding["kind"], finding["server"], finding.get("id", ""), finding["text"])
    problems = [finding for finding in findings if finding["kind"] == "problem"]
    print(f"{len(results)} servers, {len(findings)} findings, {len(problems)} not checked")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
