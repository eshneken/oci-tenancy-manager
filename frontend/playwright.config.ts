import { defineConfig } from "@playwright/test";

// Use the disposable server's exact public-key pin while keeping general certificate checks on.
const fixtureSpki = process.env.OTM_E2E_TLS_SPKI;

export default defineConfig({
  testDir: "./e2e",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 60_000,
  reporter: [["line"]],
  use: {
    baseURL: process.env.OTM_E2E_ORIGIN,
    launchOptions: fixtureSpki ? { args: [`--ignore-certificate-errors-spki-list=${fixtureSpki}`] } : undefined,
    trace: "off",
    screenshot: "off",
    video: "off",
  },
});
