import { defineConfig } from "@playwright/test";
import config from "../holdings/playwright.config";

export default defineConfig(config, {
  testDir: import.meta.dirname,
  testMatch: "manual-journey.fixture.ts",
  timeout: 110_000,
});
