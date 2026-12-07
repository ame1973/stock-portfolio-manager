import { lstatSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "@playwright/test";
import config from "../../../playwright.config";

const root = process.env.SPM_E2E_CREDENTIAL_ROOT;
const log = process.env.SPM_SUGGESTIONS_SERVER_LOG;
if (!root || process.env.SPM_E2E_COMPOSE_PROJECT !== "spm-e2e-credential-browser-fixture" || !log
  || basename(log) !== "server.log" || dirname(dirname(log)) !== tmpdir() || !basename(dirname(log)).startsWith("spm-source-suggestions-server-log-")) {
  throw new Error("An isolated source-suggestions fixture root and log are required");
}
const logDir = lstatSync(dirname(log)); const logFile = lstatSync(log);
if (!logDir.isDirectory() || !logFile.isFile() || logDir.uid !== process.getuid?.() || logFile.uid !== process.getuid?.()
  || (logDir.mode & 0o777) !== 0o700 || (logFile.mode & 0o777) !== 0o600) throw new Error("An owner-only source-suggestions fixture log is required");
export default defineConfig(config, {
  testDir: import.meta.dirname,
  testMatch: "source-suggestions.fixture.ts",
  outputDir: join(root, "browser-output"),
  timeout: 140_000,
  webServer: {
    command: 'uv run python -I tests/e2e/dividend-events/timeline_server.py >> "$SPM_SUGGESTIONS_SERVER_LOG" 2>&1',
    cwd: fileURLToPath(new URL("../../../", import.meta.url)),
    url: `${process.env.SPM_E2E_BASE_URL}/api/v1/health/ready`,
    reuseExistingServer: false, stdout: "pipe", stderr: "pipe",
    gracefulShutdown: { signal: "SIGTERM", timeout: 5000 },
  },
});
