"""Start every tool server in the catalog with its literal command, then list its tools.

Runs on a throwaway CI runner only. These are other people's programs, so it refuses
to run anywhere else unless told the machine is disposable.

Each server gets placeholder credentials and an environment without the runner's own
tokens. A server passes only when it answers initialize and lists at least one tool.
A server this machine cannot run is reported as skipped, never as passing.

An npx server's package is installed first, with its own time limit, so the start is
timed on its own: npm can take minutes to install a large tree on a Windows runner.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.server
import json
import os
import platform
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
FAKE = "placeholder-not-a-credential"
WINDOWS = os.name == "nt"
LAUNCHERS = ("npx", "uvx", "dnx", "docker")
INSTALL_SECONDS = 1500
# Nothing a server needs starts with these, and some of them carry the job's tokens.
PRIVATE_ENV = re.compile(r"^(GITHUB_|ACTIONS_|RUNNER_|INPUT_|GH_|NODE_AUTH|NPM_TOKEN)|TOKEN|SECRET|PASSWORD", re.IGNORECASE)


class MockUpstream(http.server.BaseHTTPRequestHandler):
    """A tiny MCP server for the one entry that only forwards to another."""

    def do_GET(self) -> None:  # noqa: N802
        self.send_response(405)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        if self.headers.get("authorization") != f"Bearer {FAKE}":
            self.send_response(401)
            self.end_headers()
            return
        message = json.loads(body)
        if "id" not in message:
            self.send_response(202)
            self.end_headers()
            return
        if message["method"] == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock-upstream", "version": "1"},
            }
        else:
            result = {"tools": [{"name": "mock_tool", "inputSchema": {"type": "object"}}]}
        payload = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_: Any) -> None:
        pass


def placeholders(work: Path, upstream_port: int) -> dict[str, str]:
    data = work / "data"
    repository = work / "repo"
    data.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    return {
        "COVEN_MCP_FILESYSTEM_ROOT": str(data),
        "COVEN_MCP_GIT_REPOSITORY": str(repository),
        "COVEN_MCP_LOCAL_TIMEZONE": "America/Chicago",
        "SQLITE_DB_PATH": str(work / "sqlite.db"),
        # sqlite:///C:/path on Windows, sqlite:////path elsewhere.
        "DBHUB_DSN": "sqlite:///" + (work / "dbhub.db").as_posix(),
        "SEARXNG_URL": "http://127.0.0.1:9",
        "MDB_MCP_CONNECTION_STRING": "mongodb://127.0.0.1:9/x",
        "POSTGRES_CONNECTION_STRING": "postgresql://127.0.0.1:9/x",
        "AZURE_DEVOPS_ORG": "placeholder-org",
        "NETDATA_MCP_URL": f"http://127.0.0.1:{upstream_port}/mcp",
    }


def docker_problem() -> str | None:
    if not shutil.which("docker"):
        return "Docker is not installed on this runner"
    info = subprocess.run(["docker", "info", "--format", "{{.OSType}}"], capture_output=True, text=True)
    if info.returncode != 0:
        return "Docker is installed but not running on this runner"
    kind = info.stdout.strip()
    return None if kind == "linux" else f"this runner's Docker runs {kind} containers, not Linux ones"


def stop(process: subprocess.Popen[str]) -> None:
    """End the launcher and the server it started."""
    if WINDOWS:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        pass


def descendants(root: int, rows: list[tuple[int, int, str]]) -> list[str]:
    """Command lines of every process below root, from (pid, parent, command) rows."""
    found, below = [], {root}
    for _ in range(12):
        new = [(pid, command) for pid, parent, command in rows if parent in below and pid not in below]
        if not new:
            break
        below.update(pid for pid, _ in new)
        found += [" ".join(command.split())[:240] for _, command in new]
    return found[:20]


def running_under(pid: int) -> list[str]:
    """What a server that has not answered is still doing, such as building a native module."""
    try:
        if WINDOWS:
            listing = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress"],
                capture_output=True, text=True, timeout=60,
            )
            rows = [(item["ProcessId"], item["ParentProcessId"], item.get("CommandLine") or "") for item in json.loads(listing.stdout)]
        else:
            listing = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,command="], capture_output=True, text=True, timeout=60)
            rows = [(int(a), int(b), c) for a, b, c in (line.split(None, 2) for line in listing.stdout.splitlines() if len(line.split(None, 2)) == 3)]
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        return [f"could not list processes: {error}"]
    return descendants(pid, rows)


def start(name: str, server: dict[str, Any], values: dict[str, str], work: Path) -> dict[str, Any]:
    def fill(text: str) -> str:
        return re.sub(r"\$\{(\w+)\}", lambda match: values.get(match[1], FAKE), text)

    result: dict[str, Any] = {"name": name, "command": [server["command"], *server["args"]]}
    if server["command"] == "docker":
        problem = docker_problem()
        if problem:
            return {**result, "status": "skipped", "reason": problem}
    # PATHEXT turns npx into npx.cmd on Windows; a bare name would not start there.
    program = shutil.which(server["command"])
    if not program:
        return {**result, "status": "failed", "reason": f"{server['command']} is not installed on this runner"}

    home = work / "cwd" / name
    home.mkdir(parents=True)
    env = {key: value for key, value in os.environ.items() if not PRIVATE_ENV.search(key)}
    env.update({key: fill(value) for key, value in (server.get("env") or {}).items()})
    env["NO_UPDATE_NOTIFIER"] = "1"
    if server["command"] == "npx":
        # A large tree can take npm minutes to install on a Windows runner, so the
        # install has its own limit and the start below times the server alone.
        installed = install(program, [fill(arg) for arg in server["args"]], home, env)
        result.update(installed)
        if "reason" in installed:
            return {"stderr_tail": "", **result, "status": "failed", "stdout_noise": []}
    started = time.time()
    process = subprocess.Popen(
        [program, *map(fill, server["args"])],
        cwd=home, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=not WINDOWS,
    )
    lines: queue.Queue[str | None] = queue.Queue()
    errors: list[str] = []
    noise: list[str] = []

    def read_output() -> None:
        assert process.stdout
        for line in process.stdout:
            lines.put(line)
        lines.put(None)

    def read_errors() -> None:
        assert process.stderr
        errors.extend(process.stderr)

    threading.Thread(target=read_output, daemon=True).start()
    threading.Thread(target=read_errors, daemon=True).start()

    def send(message: dict[str, Any]) -> None:
        assert process.stdin
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    def answer(request: int, seconds: float) -> dict[str, Any]:
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                line = lines.get(timeout=max(0.1, deadline - time.time()))
            except queue.Empty:
                break
            if line is None:
                raise RuntimeError(f"exited with status {process.wait()}")
            try:
                message = json.loads(line)
            except ValueError:
                noise.append(line[:200])
                continue
            if message.get("id") == request and ("result" in message or "error" in message):
                if "error" in message:
                    raise RuntimeError(f"answered with an error: {json.dumps(message['error'])[:300]}")
                return message["result"]
            if message.get("method") and "id" in message:
                reply = {"roots": []} if message["method"] == "roots/list" else {}
                send({"jsonrpc": "2.0", "id": message["id"], "result": reply})
        raise RuntimeError(f"no answer to request {request} in {seconds:.0f} seconds")

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {"roots": {}},
            "clientInfo": {"name": "marketplace-start-check", "version": "1"}}})
        result["server"] = answer(1, 420).get("serverInfo")
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools: list[str] = []
        cursor = None
        request = 2
        while True:
            send({"jsonrpc": "2.0", "id": request, "method": "tools/list", "params": {"cursor": cursor} if cursor else {}})
            page = answer(request, 120)
            tools += [tool["name"] for tool in page["tools"]]
            cursor = page.get("nextCursor")
            request += 1
            if not cursor:
                break
        if not tools:
            raise RuntimeError("listed no tools")
        result.update(status="passed", tools=len(tools))
    except (RuntimeError, OSError, KeyError) as error:
        result.update(status="failed", reason=str(error))
        if process.poll() is None:
            result["still_running"] = running_under(process.pid)
    finally:
        stop(process)
    result["seconds"] = round(time.time() - started, 1)
    result["stdout_noise"] = noise[:5]
    result["stderr_tail"] = "".join(errors)[-2500:]
    return result


def npx_install(args: list[str]) -> list[str]:
    """The same npx options and package, running node instead of the server.

    npx keys its cache by package, so the start that follows reuses this install.
    """
    for index, arg in enumerate(args):
        if not arg.startswith("-"):
            return [*args[:index], f"--package={arg}", "--", "node", "-e", "0"]
    raise ValueError("npx names no package")


def install(program: str, args: list[str], home: Path, env: dict[str, str]) -> dict[str, Any]:
    """Install an npx server's package on its own clock; the result says how it went."""
    began = time.time()
    process = subprocess.Popen(
        [program, *npx_install(args)], cwd=home, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        start_new_session=not WINDOWS,
    )
    try:
        output, _ = process.communicate(timeout=INSTALL_SECONDS)
    except subprocess.TimeoutExpired:
        stop(process)
        return {"install_seconds": round(time.time() - began, 1), "reason": f"npm did not finish installing in {INSTALL_SECONDS} seconds"}
    result: dict[str, Any] = {"install_seconds": round(time.time() - began, 1)}
    if process.returncode:
        result.update(reason=f"npm could not install it (status {process.returncode})", stderr_tail=output[-2500:])
    return result


def known_failures(path: Path, system: str) -> dict[str, str]:
    """Failures already looked into, as {platform: {server: reason}}."""
    return json.loads(path.read_text("utf-8")).get(system, {}) if path.exists() else {}


def judge(results: list[dict[str, Any]], known: dict[str, str]) -> list[str]:
    """Mark known failures, and return everything that should fail the run."""
    problems = []
    for result in results:
        reason = known.get(result["name"])
        if result["status"] == "failed" and reason:
            result.update(status="known failure", known=reason)
        elif result["status"] == "failed":
            problems.append(f"{result['name']} did not start: {result['reason']}")
        elif result["status"] == "passed" and reason:
            problems.append(f"{result['name']} starts now; remove it from the known failures")
    for name in sorted(set(known) - {result["name"] for result in results}):
        problems.append(f"{name} is a known failure but was not started")
    return problems


def summary(system: str, results: list[dict[str, Any]]) -> str:
    counts = {status: sum(r["status"] == status for r in results) for status in ("passed", "failed", "known failure", "skipped")}
    lines = [
        f"### {system}: {counts['passed']} of {len(results)} servers started",
        "",
        f"{counts['failed']} failed, {counts['known failure']} known failures, {counts['skipped']} skipped. A skipped server was not tested.",
        "",
        "| Server | Result | Tools | Install seconds | Start seconds | Detail |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in sorted(results, key=lambda r: (r["status"] == "passed", r["name"])):
        detail = (r.get("known") or r.get("reason") or "").replace("|", "\\|").replace("\n", " ")[:300]
        lines.append(f"| {r['name']} | {r['status']} | {r.get('tools', '')} | {r.get('install_seconds', '')} | {r.get('seconds', '')} | {detail} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--catalog", type=Path, default=ROOT / "marketplace" / "catalog.json")
    parser.add_argument("--known-failures", type=Path, default=ROOT / "scripts" / "start-known-failures.json")
    parser.add_argument("--out", type=Path, default=Path("start-results.json"))
    parser.add_argument("--only", nargs="*", default=[], help="start only these plugins")
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--disposable-machine", action="store_true", help="this machine can be thrown away")
    options = parser.parse_args()
    if os.environ.get("GITHUB_ACTIONS") != "true" and not options.disposable_machine:
        print("Refusing to start other people's servers here. Run this on a CI runner.", file=sys.stderr)
        return 2

    system = {"Darwin": "macOS"}.get(platform.system(), platform.system())
    catalog = json.loads(options.catalog.read_text("utf-8"))
    servers = [
        (plugin["name"], server)
        for plugin in catalog["plugins"]
        for server in (plugin.get("mcpServers") or {}).values()
        if server.get("command") in LAUNCHERS and (not options.only or plugin["name"] in options.only)
    ]
    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    # A server can still hold a file open on Windows, so a failed cleanup is not a failed run.
    with tempfile.TemporaryDirectory(prefix="start-servers-", ignore_cleanup_errors=True) as folder:
        work = Path(folder).resolve()
        values = placeholders(work, upstream.server_address[1])
        results = []
        with concurrent.futures.ThreadPoolExecutor(options.jobs) as pool:
            for result in pool.map(lambda entry: start(*entry, values, work), servers):
                results.append(result)
                print(result["status"].upper(), result["name"], result.get("reason", ""), flush=True)
                if result["status"] == "failed" and result.get("stderr_tail"):
                    print("    " + result["stderr_tail"].strip().replace("\n", "\n    "), flush=True)
    problems = judge(results, {} if options.only else known_failures(options.known_failures, system))
    options.out.write_text(json.dumps({"platform": system, "machine": platform.machine(), "results": results}, indent=1), "utf-8")
    text = summary(system, results)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
            file.write(text)
    for problem in problems:
        print(f"::error::{problem}" if os.environ.get("GITHUB_ACTIONS") else problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
