import { spawn } from "node:child_process";
import { mkdtemp, readFile, readdir, realpath, rm, stat } from "node:fs/promises";
import { createServer } from "node:net";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

if (process.env.PWDEBUG || process.env.DEBUG || process.env.NODE_DEBUG) throw new Error("PRIVATE_E2E_CONFIGURATION_REQUIRED");
const root = await mkdtemp(join(tmpdir(), "spm-credential-browser-"));
const project = fileURLToPath(new URL("../../../", import.meta.url));
try {
  const socket = createServer();
  await new Promise((done, reject) => { socket.once("error", reject); socket.listen(0, "127.0.0.1", done); });
  const address = socket.address();
  if (!address || typeof address === "string") throw new Error("FIXTURE_PORT_UNAVAILABLE");
  await new Promise(done => socket.close(done));
  const cli = join(dirname(createRequire(import.meta.url).resolve("@playwright/test/package.json")), "cli.js");
  const result = await new Promise((done, reject) => {
    const child = spawn(process.execPath, [cli, "test", "--config", resolve(project, "tests/e2e/holdings/playwright.config.ts")], {
      cwd: project,
      env: { ...process.env, PATH: `${join(project, ".venv/bin")}:${process.env.PATH}`, APP_ENV: "test", PUBLIC_ORIGIN: `http://127.0.0.1:${address.port}`, SPM_E2E_BASE_URL: `http://127.0.0.1:${address.port}`,
        SPM_E2E_COMPOSE_PROJECT: "spm-e2e-credential-browser-fixture", SPM_E2E_CREDENTIAL_ROOT: root,
        DATA_DIR: join(root, "data"), BACKUP_DIR: join(root, "backups"), PROVIDER_SECRET_DIR: join(root, "operator"), MANAGED_PROVIDER_SECRET_DIR: join(root, "managed") },
      stdio: ["ignore", "pipe", "pipe"], timeout: 150_000,
    });
    const chunks = []; let length = 0;
    const capture = chunk => { length += chunk.length; if (length > 1_048_576) { child.kill(); reject(new Error("FIXTURE_OUTPUT_LIMIT")); } else chunks.push(chunk); };
    child.stdout.on("data", capture); child.stderr.on("data", capture); child.once("error", reject);
    child.once("close", (code, signal) => done({ code, signal, output: Buffer.concat(chunks).toString() }));
  });
  if (result.code !== 0 || result.signal || !result.output.includes("1 passed, 0 failed")) throw new Error("PRIVATE_BROWSER_FAILED");
  console.log("PASS isolated holdings browser: real trade replay, responsive layouts, manual valuations, review, retry and logout");
} catch {
  const stages = new Set(["SETUP", "SEED", "RESPONSIVE", "HKD", "FAILURE", "REVIEW", "REVIEW_VALUATION", ...[360, 768, 1440].flatMap(width => ["NAV", "SELECT", "VALUES", "VALUATION", "VAL_SUBMIT", "VAL_RESPONSE", "VAL_RESULT", "VAL_MISSING", "VAL_MISSING_SUBMIT", "VAL_MISSING_QUALITY", "VAL_MISSING_VALUES", "VAL_STALE", "VAL_REFRESH", "VAL_LAYOUT"].map(part => `VIEW_${width}_${part}`))]);
  const current = await readFile(join(root, "stage"), "utf8").catch(() => "");
  console.error(`FAIL isolated holdings browser${stages.has(current) ? ` at ${current}` : ""} (private diagnostics suppressed)`);
  process.exitCode = 1;
} finally {
  // Remove only the exact temporary fixture created above, after inspecting its identity and entries.
  const resolvedRoot = await realpath(root);
  const info = await stat(root);
  if (resolvedRoot !== root || dirname(root) !== await realpath(tmpdir()) || !basename(root).startsWith("spm-credential-browser-") || !info.isDirectory() || info.uid !== process.getuid() || (info.mode & 0o777) !== 0o700) {
    console.error("FAIL isolated holdings cleanup scope rejected"); process.exitCode = 1;
  } else {
    await readdir(root);
    await rm(root, { recursive: true, force: true });
  }
}
