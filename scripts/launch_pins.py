"""Refuse a tool server whose launch can resolve to a different release later.

That covers the server and what it depends on: npx and uvx must carry a cutoff
time, so no dependency resolves to a release published after the review.

Anything this module cannot read with certainty is refused rather than guessed:
an unknown option may take a value, and misreading it would let an unpinned
package through.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

SEMVER = r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
NPM_EXACT_RE = re.compile(rf"(?:@[a-z0-9~._-]+/)?[a-z0-9~._-]+@{SEMVER}", re.IGNORECASE)
NPM_GIT_RE = re.compile(r"git\+https://[^\s#@]+#[0-9a-f]{40}")
PYPI_EXACT_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9._,-]+\])?"
    r"==\d+(?:\.\d+)*(?:(?:a|b|rc)\d+)?(?:\.post\d+)?(?:\.dev\d+)?"
)
PYPI_GIT_RE = re.compile(r"git\+https://[^\s#@]+@[0-9a-f]{40}")
NUGET_EXACT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*@\d+\.\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?")
IMAGE_DIGEST_RE = re.compile(r"[a-z0-9][a-z0-9._:/-]*(?::[A-Za-z0-9_.-]+)?@sha256:[0-9a-f]{64}")

CUTOFF_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

DOCKER_FLAGS = {"-i", "-t", "-it", "-ti", "--interactive", "--tty", "--rm", "--init", "--read-only"}
DOCKER_VALUE_OPTIONS = {
    "-e", "--env", "-v", "--volume", "--mount", "--name", "--network", "--user", "-u", "-w",
    "--workdir", "--entrypoint", "--cap-drop", "--security-opt", "--memory", "--cpus",
}

# Other ways to fetch and run a package, and shells that could hide one. Teach
# this module to read one before allowing it.
UNSUPPORTED = {
    "bunx", "bun", "pipx", "pip", "podman", "nerdctl", "npm", "pnpm", "pnpx", "yarn", "uv", "dotnet",
    "deno", "go", "cargo", "nix", "sh", "bash", "zsh", "fish", "dash", "cmd", "powershell", "pwsh",
    "env", "sudo", "xargs", "nohup", "time",
}


def _command_name(command: str) -> str:
    name = re.split(r"[\\/]", command)[-1].lower()
    return re.sub(r"\.(?:exe|cmd|bat|ps1)$", "", name)


def _cutoff_problem(option: str, values: list[str]) -> str | None:
    """Why these cutoff values do not lock dependencies to one past moment."""
    example = f"{option}=2026-12-17T00:00:00Z"
    if not values:
        return (
            f"dependencies are not locked: add {example}, the time this release was reviewed, "
            "before the package"
        )
    if len(values) > 1:
        return f"more than one {option}; keep one"
    value = values[0]
    try:
        if not CUTOFF_RE.fullmatch(value):
            raise ValueError(value)
        cutoff = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        # A bare date means a different moment on each machine.
        return f"{option} {value!r} must be a UTC time, such as {example}"
    if cutoff > datetime.now(timezone.utc):
        return f"{option} {value!r} is in the future, so it locks nothing yet"
    return None


def _npx(args: list[str]) -> str | None:
    packages: list[str] = []
    cutoffs: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in {"-y", "--yes"}:
            index += 1
        elif arg == "--before":
            return "write the npx cutoff as one argument: --before=2026-12-17T00:00:00Z"
        elif arg.startswith("--before="):
            cutoffs.append(arg.split("=", 1)[1])
            index += 1
        elif arg in {"-p", "--package"}:
            if index + 1 >= len(args):
                return f"npx option {arg} names no package"
            packages.append(args[index + 1])
            index += 2
        elif arg.startswith("--package="):
            packages.append(arg.split("=", 1)[1])
            index += 1
        elif arg.startswith("-"):
            return f"unrecognized npx option {arg!r} before the package"
        else:
            # With --package, the first positional is a binary name instead.
            packages = packages or [arg]
            break
    if not packages:
        return "npx names no package"
    for package in packages:
        if package.startswith(("git+", "git:", "git@", "http:", "https:")):
            if not NPM_GIT_RE.fullmatch(package):
                return f"{package!r} must be git+https with a full commit (#<40 hex characters>)"
        elif not NPM_EXACT_RE.fullmatch(package):
            return f"{package!r} needs an exact version, such as name@1.2.3"
    return _cutoff_problem("--before", cutoffs)


def _uvx(args: list[str]) -> str | None:
    source = None
    requirements: list[str] = []
    cutoffs: list[str] = []
    index = 0
    while index < len(args) and args[index].startswith("-"):
        option, separator, value = args[index].partition("=")
        if option not in {"--from", "--with", "--exclude-newer"}:
            return f"unrecognized uvx option {args[index]!r} before the command"
        if not separator:
            if index + 1 >= len(args):
                return f"uvx option {option} has no value"
            value = args[index + 1]
            index += 1
        if option == "--exclude-newer":
            cutoffs.append(value)
        else:
            if option == "--from":
                source = value
            requirements.append(value)
        index += 1
    if source is None:
        return "uvx needs --from name==1.2.3 before the command"
    if index >= len(args):
        return "uvx names no command to run"
    for requirement in requirements:
        if requirement.startswith("git+"):
            if not PYPI_GIT_RE.fullmatch(requirement):
                return f"{requirement!r} needs a full commit (@<40 hex characters>)"
        elif not PYPI_EXACT_RE.fullmatch(requirement):
            return f"{requirement!r} needs one exact version, such as name==1.2.3"
    return _cutoff_problem("--exclude-newer", cutoffs)


def _dnx(args: list[str]) -> str | None:
    if not args or args[0].startswith("-"):
        return "dnx must name the package first"
    if not NUGET_EXACT_RE.fullmatch(args[0]):
        return f"{args[0]!r} needs an exact version, such as Name@1.2.3"
    for arg in args[1:]:
        if arg == "--":
            break
        if arg.split("=", 1)[0] in {"--version", "--prerelease"}:
            return f"dnx {arg!r} can override the pinned version; use Name@1.2.3 only"
    return None


def _docker(args: list[str]) -> str | None:
    if not args or args[0] != "run":
        return "only docker run is supported"
    index = 1
    while index < len(args) and args[index].startswith("-"):
        option, separator, _ = args[index].partition("=")
        if args[index] in DOCKER_FLAGS:
            index += 1
        elif option in DOCKER_VALUE_OPTIONS:
            index += 1 if separator else 2
        else:
            return f"unrecognized docker run option {args[index]!r} before the image"
    if index >= len(args):
        return "docker run names no image"
    if not IMAGE_DIGEST_RE.fullmatch(args[index]):
        return f"{args[index]!r} needs an image digest (@sha256:<64 hex characters>); tags can move"
    return None


RUNNERS = {"npx": _npx, "uvx": _uvx, "dnx": _dnx, "docker": _docker}


def launch_problem(server: Any) -> str | None:
    """Why this server's launch is not one exact release, or None when it is."""
    if not isinstance(server, dict):
        return "the server must be an object"
    command = server.get("command")
    if command is None:
        return None if isinstance(server.get("url"), str) else "the server has no command or url"
    args = server.get("args", [])
    if not isinstance(command, str) or not command.strip():
        return "command must be a non-empty string"
    if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
        return "args must be a list of strings"
    name = _command_name(command)
    if re.search(r"\s", name):
        return f"command {command!r} must be a program name; put its arguments in args"
    if name in UNSUPPORTED:
        return f"launching through {name!r} is not supported; use npx, uvx, dnx or docker with an exact version"
    runner = RUNNERS.get(name)
    return runner(args) if runner else None


def validate_launch_pins(plugins: list[dict[str, Any]]) -> None:
    """Report every unpinned entry at once, each by plugin and server name."""
    problems: list[str] = []
    for plugin in plugins:
        craft = plugin.get("craft")
        for servers in (plugin.get("mcpServers"), craft.get("mcpServers") if isinstance(craft, dict) else None):
            if servers is None:
                continue
            if not isinstance(servers, dict):
                problems.append(f'Plugin "{plugin["name"]}" mcpServers must be an object')
                continue
            for name, server in servers.items():
                problem = launch_problem(server)
                if problem:
                    problems.append(f'Plugin "{plugin["name"]}" server "{name}" is not pinned: {problem}')
    if problems:
        raise ValueError("\n".join(problems))


def validate_withdrawn(plugins: list[dict[str, Any]]) -> None:
    by_name = {plugin["name"]: plugin for plugin in plugins}
    for plugin in plugins:
        if "withdrawn" not in plugin:
            continue
        label = f'Plugin "{plugin["name"]}" withdrawn'
        withdrawn = plugin["withdrawn"]
        if not isinstance(withdrawn, dict) or set(withdrawn) - {"reason", "replacement"}:
            raise ValueError(f"{label} must be an object with a reason and an optional replacement")
        if not isinstance(withdrawn.get("reason"), str) or not withdrawn["reason"].strip():
            raise ValueError(f"{label} needs a reason people can read")
        replacement = withdrawn.get("replacement")
        if replacement is not None and (replacement not in by_name or "withdrawn" in by_name[replacement]):
            raise ValueError(f"{label} names an unavailable replacement: {replacement!r}")
