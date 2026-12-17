// Every tool server must launch one exact, reviewed version, with its
// dependencies locked to the time of that review. Each case below is
// a catalog that `sync-marketplace.py --check` has to refuse, by name.
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const SYNC = path.join(ROOT, "scripts", "sync-marketplace.py");
const COMMIT = "5e4f5cd173c7ff3eed37ee3f1de6c266b937c5dc";
const DIGEST = `sha256:${"a".repeat(64)}`;
const CUTOFF = "2026-12-17T00:00:00Z";

function plugin(name, server, extra = {}) {
  return {
    name,
    displayName: name,
    version: "0.1.0",
    description: `${name} fixture`,
    category: "Test",
    keywords: [name],
    capabilities: ["mcp"],
    sourceRefs: ["https://example.com"],
    trust: "reference-local",
    ...(server ? { mcpServers: { [name]: { type: "stdio", ...server } } } : {}),
    skill: { description: "Fixture.", useCases: ["Test"], guardrails: ["Stay in the fixture"] },
    ...extra,
  };
}

function withFixture(plugins, run) {
  const dir = mkdtempSync(path.join(tmpdir(), "coven-launch-pins-"));
  try {
    const marketplace = path.join(dir, "marketplace");
    mkdirSync(marketplace);
    writeFileSync(path.join(marketplace, "catalog.json"), JSON.stringify({
      schemaVersion: "opencoven.marketplace.catalog.v1",
      name: "fixture",
      displayName: "Fixture",
      description: "Fixture",
      version: "0.1.0",
      generatedBy: "scripts/sync-marketplace.py",
      plugins,
    }));
    const sync = (...args) => spawnSync("python3", [SYNC, "--marketplace-root", marketplace, ...args], { cwd: ROOT, encoding: "utf8" });
    const read = (file) => JSON.parse(readFileSync(path.join(marketplace, file), "utf8"));
    return run(sync, read);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

const failures = [];
function check(label, run) {
  try { run(); } catch (error) { failures.push(`${label}: ${error.message.split("\n")[0]}`); }
}

function rejects(label, server, reason) {
  check(label, () => withFixture([plugin("sample-server", server)], (sync) => {
    for (const args of [[], ["--check"]]) {
      const result = sync(...args);
      assert.notEqual(result.status, 0, "unpinned launch passed");
      assert.match(result.stderr, /sample-server/, `the entry is not named in: ${result.stderr}`);
      assert.match(result.stderr, reason, `unclear reason: ${result.stderr}`);
    }
  }));
}

function accepts(label, server) {
  check(label, () => withFixture([plugin("sample-server", server)], (sync) => {
    const result = sync();
    assert.equal(result.status, 0, result.stderr);
    assert.equal(sync("--check").status, 0);
  }));
}

const npx = (...args) => ({ command: "npx", args });
const uvx = (...args) => ({ command: "uvx", args });
// A launch with its dependencies locked to the review time.
const npxAt = (...args) => npx(`--before=${CUTOFF}`, ...args);
const uvxAt = (...args) => uvx("--exclude-newer", CUTOFF, ...args);
const dnx = (...args) => ({ command: "dnx", args });
const docker = (...args) => ({ command: "docker", args });

// --- npm
rejects("npx: missing version", npx("-y", "some-server"), /exact version/);
rejects("npx: missing version, scoped", npx("-y", "@scope/some-server"), /exact version/);
rejects("npx: latest", npx("-y", "@scope/some-server@latest"), /exact version/);
rejects("npx: other dist-tag", npx("-y", "some-server@next"), /exact version/);
rejects("npx: caret range", npx("-y", "some-server@^1.2.3"), /exact version/);
rejects("npx: tilde range", npx("-y", "some-server@~1.2.3"), /exact version/);
rejects("npx: comparison range", npx("-y", "some-server@>=1.2.3"), /exact version/);
rejects("npx: partial version", npx("-y", "some-server@1.2"), /exact version/);
rejects("npx: wildcard", npx("-y", "some-server@1.2.x"), /exact version/);
rejects("npx: Git branch", npx("-y", "git+https://github.com/o/r.git#main"), /full commit/);
rejects("npx: Git without a ref", npx("-y", "github:o/r"), /exact version|full commit/);
rejects("npx: short commit", npx("-y", "git+https://github.com/o/r.git#5e4f5cd"), /full commit/);
rejects("npx: unpinned --package", npx("-y", "--package", "some-server", "some-bin"), /exact version/);
rejects("npx: unpinned --package=", npx("-y", "--package=some-server@latest", "some-bin"), /exact version/);
rejects("npx: second --package unpinned", npx("-p", "a@1.0.0", "-p", "b", "a"), /exact version/);
rejects("npx: unknown option before the package", npx("--registry", "https://example.com", "a@1.0.0"), /option/);
rejects("npx: no package", npx("-y"), /package/);
rejects("npx: full path", { command: "/usr/local/bin/npx", args: ["-y", "some-server"] }, /exact version/);
rejects("npx: Windows shim", { command: "npx.cmd", args: ["-y", "some-server"] }, /exact version/);

// --- PyPI
rejects("uvx: missing version", uvx("some-server"), /--from|==/);
rejects("uvx: --from without version", uvx("--from", "some-server", "some-server"), /==/);
rejects("uvx: latest", uvx("some-server@latest"), /--from|==/);
rejects("uvx: range", uvx("--from", "some-server>=1.2", "some-server"), /==/);
rejects("uvx: compatible range", uvx("--from", "some-server~=1.2", "some-server"), /==/);
rejects("uvx: wildcard", uvx("--from", "some-server==1.*", "some-server"), /==/);
rejects("uvx: exact plus a second clause", uvx("--from", "some-server==1.2,>1", "some-server"), /==/);
rejects("uvx: Git without a ref", uvx("--from", "git+https://github.com/o/r", "r"), /full commit/);
rejects("uvx: Git branch", uvx("--from", "git+https://github.com/o/r@main", "r"), /full commit/);
rejects("uvx: Git tag", uvx("--from", "git+https://github.com/o/r@v2.1.0", "r"), /full commit/);
rejects("uvx: unpinned --with", uvx("--from", "a==1.0", "--with", "b", "a"), /==/);

// --- dependencies: an exact server can still pull whatever its dependencies resolve to
rejects("npx: no cutoff", npx("-y", "some-server@1.2.3"), /--before/);
rejects("npx: cutoff after the package goes to the server", npx("-y", "some-server@1.2.3", `--before=${CUTOFF}`), /--before/);
rejects("npx: cutoff without a value", npx("--before", "-y", "some-server@1.2.3"), /--before=/);
rejects("npx: date without a time", npx("--before=2026-12-17", "-y", "some-server@1.2.3"), /UTC time/);
rejects("npx: local time", npx("--before=2026-12-17T00:00:00-06:00", "-y", "some-server@1.2.3"), /UTC time/);
rejects("npx: impossible date", npx("--before=2026-13-40T00:00:00Z", "-y", "some-server@1.2.3"), /UTC time/);
rejects("npx: cutoff in the future", npx("--before=2999-01-01T00:00:00Z", "-y", "some-server@1.2.3"), /future/);
rejects("npx: two cutoffs", npx(`--before=${CUTOFF}`, "--before=2020-01-01T00:00:00Z", "-y", "some-server@1.2.3"), /more than one/);
rejects("npx: cutoff does not excuse a range", npxAt("-y", "some-server@^1.2.3"), /exact version/);
rejects("uvx: no cutoff", uvx("--from", "some-server==1.2.3", "some-server"), /--exclude-newer/);
rejects("uvx: cutoff after the command goes to the server", uvx("--from", "some-server==1.2.3", "some-server", "--exclude-newer", CUTOFF), /--exclude-newer/);
rejects("uvx: cutoff without a value", uvx("--from", "some-server==1.2.3", "--exclude-newer"), /--exclude-newer/);
rejects("uvx: date without a time", uvx("--exclude-newer", "2026-12-17", "--from", "some-server==1.2.3", "some-server"), /UTC time/);
rejects("uvx: cutoff in the future", uvx("--exclude-newer=2999-01-01T00:00:00Z", "--from", "some-server==1.2.3", "some-server"), /future/);
rejects("uvx: two cutoffs", uvxAt("--exclude-newer=2020-01-01T00:00:00Z", "--from", "some-server==1.2.3", "some-server"), /more than one/);
rejects("uvx: one package exempted from the cutoff", uvxAt("--exclude-newer-package", "dep=2999-01-01T00:00:00Z", "--from", "some-server==1.2.3", "some-server"), /option/);
rejects("uvx: cutoff does not excuse a range", uvxAt("--from", "some-server>=1.2", "some-server"), /==/);

// --- NuGet
rejects("dnx: missing version", dnx("Some.Server", "--yes"), /exact version/);
rejects("dnx: wildcard", dnx("Some.Server@1.*", "--yes"), /exact version/);
rejects("dnx: range", dnx("Some.Server@[1.0,2.0)", "--yes"), /exact version/);
rejects("dnx: later --version overrides", dnx("Some.Server@1.2.3", "--version", "*"), /--version/);
rejects("dnx: later --version= overrides", dnx("Some.Server@1.2.3", "--version=*"), /--version/);

// --- containers
rejects("docker: no tag", docker("run", "-i", "--rm", "org/image"), /digest/);
rejects("docker: latest", docker("run", "-i", "--rm", "org/image:latest"), /digest/);
rejects("docker: version tag is mutable", docker("run", "-i", "--rm", "org/image:1.4.1"), /digest/);
rejects("docker: short digest", docker("run", "-i", "org/image@sha256:abc"), /digest/);
rejects("docker: digest only in a later argument", docker("run", "-i", "org/image", `x@${DIGEST}`), /digest/);
rejects("docker: digest only in an option value", docker("run", "-e", `X=a@${DIGEST}`, "org/image"), /digest/);
rejects("docker: unknown option", docker("run", "--mystery", `org/image@${DIGEST}`, "org/image"), /option/);
rejects("docker: not run", docker("compose", "up"), /docker run/);

// --- ways around the rules above
for (const [command, args] of [
  ["bunx", ["some-server"]], ["pipx", ["run", "some-server"]], ["podman", ["run", "org/image"]],
  ["npm", ["exec", "some-server"]], ["pnpm", ["dlx", "some-server"]], ["yarn", ["dlx", "some-server"]],
  ["uv", ["tool", "run", "some-server"]], ["dotnet", ["dnx", "Some.Server"]],
  ["sh", ["-c", "npx -y some-server"]], ["cmd", ["/c", "npx some-server"]], ["env", ["npx", "some-server"]],
]) rejects(`${command}: unsupported launcher`, { command, args }, /not supported/);

// --- exact forms stay valid
accepts("npx exact", npxAt("-y", "some-server@1.2.3", "--flag", "x@latest"));
accepts("npx exact, scoped prerelease", npxAt("-y", "@scope/some-server@1.2.3-beta.4"));
accepts("npx exact --package", npxAt("-y", "--package=some-server@1.2.3", "some-bin"));
accepts("npx full commit", npxAt("-y", `git+https://github.com/o/r.git#${COMMIT}`));
accepts("uvx exact", uvxAt("--from", "some-server==2026.12.5", "some-server", "--x", "y"));
accepts("uvx exact prerelease", uvxAt("--from", "some-server==0.0.1a8", "some-server"));
accepts("uvx exact with extras", uvxAt("--from", "some-server[cli]==1.2", "some-server"));
accepts("npx cutoff after -y", npx("-y", `--before=${CUTOFF}`, "some-server@1.2.3"));
accepts("uvx cutoff with =", uvx(`--exclude-newer=${CUTOFF}`, "--from", "some-server==1.2.3", "some-server"));
accepts("uvx cutoff between packages", uvx("--from", "some-server==1.2.3", "--exclude-newer", CUTOFF, "--with", "dep==2.0", "some-server"));
accepts("uvx full commit", uvxAt("--from", `git+https://github.com/o/r@${COMMIT}`, "r"));
accepts("dnx exact", dnx("Some.Server@1.4.23", "--source", "https://api.nuget.org/v3/index.json", "--yes"));
accepts("docker digest", docker("run", "-i", "--rm", "-e", "TOKEN", `org/image@${DIGEST}`));
accepts("docker tag and digest", docker("run", "-i", "--rm", `org/image:1.4.1@${DIGEST}`));
accepts("installed tool", { command: "gws", args: ["mcp"] });
accepts("remote", { type: "http", url: "https://example.com/mcp" });

// A withdrawn entry says why, is not offered, and keeps its pinned launch for
// people who already installed it.
const pinned = npxAt("-y", "old-server@1.2.3");
const reason = "The publisher archived it with a known flaw.";
check("withdrawn entry", () => withFixture(
  [plugin("old-server", pinned, { withdrawn: { reason, replacement: "new-server" } }), plugin("new-server", npxAt("new-server@2.0.0"))],
  (sync, read) => {
    const result = sync();
    assert.equal(result.status, 0, result.stderr);
    for (const file of ["marketplace.json", ".claude-plugin/marketplace.json", "exports/codex/marketplace.json"]) {
      const entry = read(file).plugins.find((p) => p.name === "old-server");
      assert.equal(entry.policy.installation, "NOT_AVAILABLE", file);
      assert.equal(read(file).plugins.find((p) => p.name === "new-server").policy.installation, "AVAILABLE", file);
    }
    assert.deepEqual(read("marketplace.json").plugins[0].withdrawn, { reason, replacement: "new-server" });
    const manifest = read("plugins/old-server/plugin.json");
    assert.deepEqual(manifest["x-coven"].withdrawn, { reason, replacement: "new-server" });
    assert.deepEqual(manifest.mcpServers["old-server"].args, pinned.args);
    assert.deepEqual(Object.keys(read("exports/mcp/mcp.json").mcpServers), ["new-server"]);
  },
));
const withdrawnFails = (label, withdrawn, server, pattern) => check(label, () => withFixture(
  [plugin("old-server", server, { withdrawn })],
  (sync) => { const r = sync("--check"); assert.notEqual(r.status, 0, "passed"); assert.match(r.stderr, pattern); },
));
withdrawnFails("withdrawn without a reason", {}, pinned, /old-server.*reason/);
withdrawnFails("withdrawn with an unknown replacement", { reason, replacement: "ghost" }, pinned, /old-server.*ghost/);
withdrawnFails("withdrawn does not excuse an unpinned launch", { reason }, npx("-y", "old-server"), /old-server.*exact version/);

// Crafts carry their own servers; the rule covers the real catalog end to end.
check("every production server", () => {
  const result = spawnSync("python3", [SYNC, "--check"], { cwd: ROOT, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
});

if (failures.length) {
  console.error(failures.join("\n"));
  console.error(`launch-pins.test.mjs: ${failures.length} failed`);
  process.exit(1);
}
console.log("launch-pins.test.mjs: ok");
