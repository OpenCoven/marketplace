# OpenCoven Marketplace

<img src="https://raw.githubusercontent.com/OpenCoven/.github/93d44fab673718401cf8374d1a579813c163db1b/profile/assets/readme-kit/craft.svg" width="100%" alt="" />

First-party plugin payloads, Craft sources, knowledge packs, and harness compatibility exports for OpenCoven.

## Authoring

Edit `marketplace/catalog.json` and the relevant sources under `marketplace/craft-sources`, `marketplace/pack-sources`, or manually managed plugin directories. Preserve upstream license and provenance files.

Generate and verify:

```sh
python3 scripts/sync-marketplace.py
python3 scripts/sync-marketplace.py --check
node scripts/sync-marketplace.test.mjs
node scripts/launch-pins.test.mjs
python3 scripts/audit_lock.py --check-decisions
python3 scripts/test_lock_watch.py
python3 scripts/test_start_servers.py
```

Register the marketplace with Codex using the `marketplace/` directory, which contains `.claude-plugin/marketplace.json`.

## Pinning tool servers

Every tool server launches one exact, reviewed release, with its dependencies locked to the time of that review. `sync-marketplace.py` and its `--check` refuse anything else and name the entry:

| Launcher | Required form |
| --- | --- |
| `npx` | `--before=<cutoff> name@1.2.3`, or `git+https://…#<full commit>` in place of the name |
| `uvx` | `--exclude-newer <cutoff> --from name==1.2.3 name`, or `--from git+https://…@<full commit> name` |
| `dnx` | `Name@1.2.3` |
| `docker run` | `image@sha256:<digest>`, optionally with a tag for readers |

The cutoff is a UTC time such as `2026-12-17T00:00:00Z`. npm and PyPI ignore every package version published after it, so a server's dependencies resolve the same way on each start. `dnx` has no such option. `NuGet.Mcp.Server` needs none: its package, and the package for each platform it names at the same version, declare no dependencies and carry every library they load. What still varies is the .NET runtime it finds, 10 or later.

A `uvx` lock also depends on the Python it runs on, because an older Python can need older dependencies. The weekly audit checks Python 3.13 and 3.11.

Other package runners and shells are refused, because the check cannot read what they would launch.

To choose a release:

1. Take one at least 14 days old with no open advisory.
2. Look for advisories on OSV and on the project's own GitHub security page. Many projects publish only on the second.
3. If every release that old has an open advisory, take the oldest release that has none, and say so in the PR.
4. Start the server in an isolated container, with no real credentials, and confirm it lists its tools.
5. Raise the plugin's `version`, so existing installs are offered the update.

A cutoff holds back fixes as well as attacks: a dependency's security fix reaches nobody until the cutoff moves past it. To move a server's cutoff:

1. Set it to the current UTC time or earlier. The check refuses a future time.
2. Audit the tree it now resolves: `npm install --before=<cutoff> name@1.2.3` in an empty folder, then `npm audit`.
3. Start the server as in step 4 above, and raise the plugin's `version`.

Do this when a dependency of a listed server gets an advisory, and whenever a server's own version changes.

When a dependency breaks a pinned server, add it as an exact `uvx --with name==1.2.3`.

To stop offering a server, add `"withdrawn": {"reason": "…", "replacement": "other-plugin"}` to its catalog entry; `replacement` is optional. It leaves the MCP export and is marked `NOT_AVAILABLE`. Its package keeps the pinned launch, so existing installs still work.

## Keeping the lock current

The `Lock watch` workflow runs every Monday, and on demand from the Actions tab. It resolves and audits every locked tree, then opens or updates one issue, "Locked tool servers need a look", when:

- a locked tree has an advisory that `marketplace/advisory-decisions.json` does not record;
- a held server has reached its date to look again;
- a pinned server has a newer release that is at least 14 days old, with no high or critical advisory in the tree it resolves today;
- a tree could not be audited. That also fails the run.

It changes no pins. Container images are locked by digest but not audited, and the issue says so. To see it work, run it with **test_run** on: it checks a made-up catalog with a known advisory and opens a separate test issue.

When a server keeps an advisory, record why in `marketplace/advisory-decisions.json`:

```json
"server-name": {
  "decision": "hold",
  "reason": "Why it is safe enough to keep, and what would change that.",
  "lookAgain": "2027-01-14",
  "advisories": ["GHSA-xxxx-xxxx-xxxx"]
}
```

## Starting every server

The `Start servers` workflow launches each `npx`, `uvx`, `dnx` and `docker` entry on Linux, macOS and Windows, with placeholder credentials and no secrets, and passes a server only when it lists its tools. Each `npx` package is installed first, with its own 25-minute limit, so the 7-minute start limit times the server alone: npm can take minutes to install a large tree on a Windows runner. It runs when the catalog changes and every Monday. A server the runner cannot start, such as a Linux container on macOS, is listed as skipped and never counted as passing.

A failure that cannot be fixed here goes in `scripts/start-known-failures.json` with its reason, as `{"Windows": {"server-name": "reason"}}`. The run fails if a known failure starts working, so the list stays true.

`scripts/start_servers.py` refuses to run on a person's machine, because it starts other people's programs.

## Extraction provenance

Extracted without changing payload bytes from `OpenCoven/coven-cave` commit `febf36ab1cbb76f5ee58b17f6ea75aeea020c630`, as part of https://github.com/OpenCoven/coven-cave/issues/5993. Existing author, license, source revision, and third-party notice metadata is retained. Cave owns the application UI and runtime contracts; this repository owns payload authoring and distribution.

Tweet Thread Lab currently contains a generated validator and schema artifacts from Cave. Regenerate those from the matching Cave protocol sources until their protocol build is extracted separately; do not hand-edit generated validator bytes.

## Distribution

Run node scripts/package-payloads.mjs and node scripts/package-payloads.test.mjs to produce content-addressed plugin JSON assets in dist/. Each asset contains all package files and executable flags. Cave pins the asset SHA-256, byte count, and individual contract hashes in its lightweight catalog. Published releases must never replace an existing asset; update the release and Cave pins together.

The root .claude-plugin/marketplace.json supports codex plugin marketplace add OpenCoven/marketplace. Cave also supports selected-plugin installation through a command-local registry without changing a user's global Codex sources.

## Checks

Before publication run the generator check, sync tests, launch pin tests, advisory decision check, lock watch tests, server start tests, audited Craft content tests, payload packager, and byte-for-byte payload tests. Preserve third-party licenses and provenance. Never commit credentials or add tool/vendor co-author trailers. Commits use Val's author identity and a Coven-Harness provenance trailer.
