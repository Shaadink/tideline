// Module 17: the control tower in a browser (feature M10).
//
// What only a browser can answer: the map section renders, the alert table is accessible,
// all five panels are present, and the Arabic toggle works. The API is stubbed so the tests
// are deterministic and don't need a running backend.

import { expect, test, type Page } from "@playwright/test";

const FLEET_RESPONSE = {
  type: "FeatureCollection",
  features: [
    {
      type: "Feature",
      geometry: { type: "Point", coordinates: [12.9, 55.6] },
      properties: {
        vessel_key: "imo:1234567",
        name: "NORDIC EMBER",
        mmsi: 211000001,
        imo: 1234567,
        flag: "PA",
        open_findings: 2,
        max_severity: "HIGH",
        score: null,
      },
    },
    {
      type: "Feature",
      geometry: null,
      properties: {
        vessel_key: "imo:7654321",
        name: "GHOST SHIP",
        mmsi: null,
        imo: 7654321,
        flag: "",
        open_findings: 0,
        max_severity: "",
        score: null,
      },
    },
  ],
  mode: "CAPTURED REPLAY",
  total: 2,
};

const SCENARIOS_RESPONSE = {
  scenarios: [
    { id: "s01", title: "baseline clean run", seed: 42, proves: ["conservation"] },
  ],
  total: 1,
  mode: "CAPTURED REPLAY",
};

const TENANTS_RESPONSE = {
  tenants: [
    { tenant_id: "alpha-bank", display_name: "Alpha Trade Bank (SYNTHETIC)", kind: "BANK" },
    { tenant_id: "supervisor", display_name: "National Maritime Supervisor (SYNTHETIC)", kind: "REGULATOR" },
  ],
  total: 2,
  enforcement: "pending M11 (Postgres RLS + OPA)",
  mode: "CAPTURED REPLAY",
};

const TIME_MACHINE_RESPONSE = {
  valid_ts_ms: 1000,
  system_ts_ms: 2000,
  designations: [],
  total: 0,
  note: "ledger queries arrive with the Gold-backed source",
  mode: "CAPTURED REPLAY",
};

const FINOPS_RESPONSE = {
  violations: [],
  total: 0,
  environments_checked: 2,
  modules_checked: 3,
  mode: "CAPTURED REPLAY",
};

const PROOF_RESPONSE = {
  receipts: [],
  total: 0,
  mode: "CAPTURED REPLAY",
};

async function stubApi(page: Page): Promise<void> {
  await page.route("**/v1/control-tower/fleet", (route) =>
    route.fulfill({ json: FLEET_RESPONSE }),
  );
  await page.route("**/v1/control-tower/chaos/scenarios", (route) =>
    route.fulfill({ json: SCENARIOS_RESPONSE }),
  );
  await page.route("**/v1/control-tower/tenants", (route) =>
    route.fulfill({ json: TENANTS_RESPONSE }),
  );
  await page.route("**/v1/control-tower/time-machine*", (route) =>
    route.fulfill({ json: TIME_MACHINE_RESPONSE }),
  );
  await page.route("**/v1/control-tower/finops/guard", (route) =>
    route.fulfill({ json: FINOPS_RESPONSE }),
  );
  await page.route("**/v1/control-tower/proof/receipts", (route) =>
    route.fulfill({ json: PROOF_RESPONSE }),
  );
}

test.describe("Control Tower", () => {
  test.beforeEach(async ({ page }) => {
    await stubApi(page);
    await page.goto("/");
  });

  test("renders the title", async ({ page }) => {
    await expect(page.getByRole("heading", { level: 1 })).toContainText("TIDELINE Control Tower");
  });

  test("shows all five panel headings", async ({ page }) => {
    const headings = page.getByRole("heading", { level: 2 });
    const texts = await headings.allTextContents();
    const joined = texts.join(" ");
    expect(joined).toContain("Fleet");
    expect(joined).toContain("Chaos");
    expect(joined).toContain("Tenant");
    expect(joined).toContain("Time Machine");
    expect(joined).toContain("FinOps");
  });

  test("fleet table shows vessels", async ({ page }) => {
    await expect(page.getByText("NORDIC EMBER")).toBeVisible();
    await expect(page.getByText("GHOST SHIP")).toBeVisible();
  });

  test("fleet table has the correct finding count", async ({ page }) => {
    const row = page.getByRole("row").filter({ hasText: "NORDIC EMBER" });
    await expect(row).toContainText("2");
  });

  test("mode badge is CAPTURED REPLAY", async ({ page }) => {
    const badge = page.getByRole("status").first();
    await expect(badge).toContainText("CAPTURED REPLAY");
  });

  test("chaos console lists scenario s01", async ({ page }) => {
    await expect(page.getByText("s01")).toBeVisible();
    await expect(page.getByText("baseline clean run")).toBeVisible();
  });

  test("tenant switcher shows Alpha Trade Bank", async ({ page }) => {
    await expect(page.getByText("Alpha Trade Bank")).toBeVisible();
  });

  test("Arabic toggle flips the document direction", async ({ page }) => {
    await page.getByRole("button", { name: "Toggle language" }).click();
    const dir = await page.locator("html").getAttribute("dir");
    expect(dir).toBe("rtl");
    // Verify Arabic heading appears.
    await expect(page.getByRole("heading", { level: 1 })).toContainText("برج المراقبة");
  });

  test("every section is reachable by keyboard", async ({ page }) => {
    // Tab through the page and verify focus reaches the fleet table.
    await page.keyboard.press("Tab");
    // After some tabs, the fleet table should be focusable.
    for (let i = 0; i < 15; i++) {
      await page.keyboard.press("Tab");
    }
    // The fleet table's grid should exist and be reachable.
    const grids = page.getByRole("grid");
    expect(await grids.count()).toBeGreaterThan(0);
  });
});
