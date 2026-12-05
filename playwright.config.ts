import { defineConfig, devices } from "@playwright/test";

// The browser tests run against the built workbench with the API stubbed in the page (see
// tests/e2e/workbench.spec.ts). That is a deliberate split of responsibility: the API's own
// behaviour is proved by tests/api, against a real application and a real database, and what is
// left to prove in a browser is the part only a browser can tell us - that the queue renders in
// the right order, that a self-approval is explained rather than silently refused, that the
// Arabic layout is actually right-to-left, and that every control can be reached from the
// keyboard. Stubbing the transport keeps those answers deterministic.
//
// `webServer` builds and previews the real bundle rather than running the dev server, so what is
// tested is what would be deployed.

export default defineConfig({
  testDir: "./tests/e2e",
  timeout: 30_000,
  expect: { timeout: 5_000 },
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [["github"], ["list"]] : [["list"]],
  use: {
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    locale: "en-GB",
    timezoneId: "UTC",
  },
  projects: [
    {
      name: "workbench",
      testMatch: "workbench.spec.ts",
      use: { ...devices["Desktop Chrome"], baseURL: "http://localhost:4173" },
    },
    {
      name: "control-tower",
      testMatch: "control_tower.spec.ts",
      use: { ...devices["Desktop Chrome"], baseURL: "http://localhost:4174" },
    },
  ],
  webServer: [
    {
      command: "npm --prefix web/workbench run build && npm --prefix web/workbench run preview",
      url: "http://localhost:4173",
      reuseExistingServer: !process.env.CI,
      timeout: 180_000,
    },
    {
      command: "npm --prefix web/control-tower run build && npm --prefix web/control-tower run preview",
      url: "http://localhost:4174",
      reuseExistingServer: !process.env.CI,
      timeout: 180_000,
    },
  ],
});
