// Module 14: the investigator workbench in a browser (feature M7).
//
// What only a browser can answer is tested here, and nothing else. The state machine, the
// permissions and the audit chain are proved in Python against a real application and a real
// database (tests/api/test_cases_flow.py); repeating them through a UI would be slower and would
// prove less. What is left is genuinely browser-shaped:
//
//   * the queue renders worst-first, and a P1 is not buried under an older P4;
//   * a proposal the viewer made shows an explanation instead of an approve button they would be
//     refused - the control has to teach, not obstruct;
//   * a designation and an inferred ownership path are visibly separate things on the hull screen;
//   * Arabic actually flips the document, rather than translating strings into a left-to-right
//     layout;
//   * every control can be reached and operated from the keyboard, each page has one h1 and a
//     skip link, and a refusal is announced through role="alert" rather than leaving a button
//     that silently does nothing.
//
// The API is stubbed in the page so these answers are deterministic.

import { expect, test, type Page } from "@playwright/test";

import { APPROVER, ANALYST, caseDetail, inboxPage, inboxRow, vesselView } from "./fixtures";

const TOKEN = "tok-analyst";

async function stub(
  page: Page,
  options: {
    rows?: Record<string, unknown>[];
    detail?: Record<string, unknown>;
    vessel?: Record<string, unknown>;
    refuse?: { status: number; body: Record<string, unknown> };
  } = {},
): Promise<void> {
  const rows = options.rows ?? [inboxRow()];
  const detail = options.detail ?? caseDetail();
  await page.route("**/v1/**", async (route) => {
    const url = route.request().url();
    const method = route.request().method();
    if (options.refuse !== undefined && method === "POST") {
      await route.fulfill({
        status: options.refuse.status,
        contentType: "application/json",
        body: JSON.stringify(options.refuse.body),
      });
      return;
    }
    if (url.includes("/v1/vessels/")) {
      await route.fulfill({ json: options.vessel ?? vesselView() });
      return;
    }
    if (url.includes("/v1/queues/approvals")) {
      await route.fulfill({ json: inboxPage(rows.filter((row) => row["needs_approval"] === true)) });
      return;
    }
    if (url.includes("/v1/queues/mine")) {
      await route.fulfill({ json: inboxPage(rows.filter((row) => row["assignee_id"] !== null)) });
      return;
    }
    if (url.includes("/v1/queues/breaching")) {
      await route.fulfill({ json: inboxPage(rows.filter((row) => row["sla_breached"] === true)) });
      return;
    }
    if (url.match(/\/v1\/cases\/[^/]+$/) !== null) {
      await route.fulfill({ json: detail });
      return;
    }
    if (url.endsWith("/v1/cases") && method === "GET") {
      await route.fulfill({ json: inboxPage(rows) });
      return;
    }
    await route.fulfill({ json: detail });
  });
}

async function signIn(page: Page): Promise<void> {
  await page.goto("/");
  await page.getByTestId("token").fill(TOKEN);
  await page.getByTestId("sign-in").click();
}

test.describe("the queue", () => {
  test("renders worst first, with priority leading", async ({ page }) => {
    await stub(page, {
      rows: [
        inboxRow({ case_id: "case_p1", priority: "P1", sla_status: "at_risk" }),
        inboxRow({
          case_id: "case_p4",
          priority: "P4",
          sla_status: "breached",
          sla_breached: true,
          resolve_remaining_ms: -7_200_000,
        }),
      ],
    });
    await signIn(page);
    const ids = await page.locator("table.queue tbody tr").evaluateAll((rows) =>
      rows.map((row) => row.getAttribute("data-testid")),
    );
    expect(ids).toEqual(["inbox-row-case_p1", "inbox-row-case_p4"]);
  });

  test("shows the counts a queue is judged by, breaches included", async ({ page }) => {
    await stub(page, {
      rows: [inboxRow({ sla_breached: true, sla_status: "breached" }), inboxRow({ case_id: "b" })],
    });
    await signIn(page);
    await expect(page.getByTestId("queue-summary")).toContainText("breached 1");
  });

  test("an overdue case says how far over, not just that it is red", async ({ page }) => {
    await stub(page, {
      rows: [
        inboxRow({ sla_status: "breached", sla_breached: true, resolve_remaining_ms: -7_200_000 }),
      ],
    });
    await signIn(page);
    await expect(page.locator("table.queue tbody")).toContainText("over");
    await expect(page.locator("table.queue tbody")).toContainText("Breached");
  });

  test("the approval queue explains that your own proposals are never listed", async ({ page }) => {
    await stub(page, { rows: [inboxRow()] });
    await signIn(page);
    await page.getByTestId("queue-approvals").click();
    await expect(page.getByTestId("queue-empty")).toContainText("own proposals are never listed");
  });

  test("an unscored hull says so rather than showing a zero", async ({ page }) => {
    await stub(page, { rows: [inboxRow({ risk_band: null, risk_score: null })] });
    await signIn(page);
    await expect(page.locator("table.queue tbody")).toContainText("Not scored");
  });
});

test.describe("the two steps", () => {
  test("a proposal I made shows an explanation and no approve button", async ({ page }) => {
    await stub(page, {
      detail: caseDetail({
        state: "PENDING_APPROVAL",
        assignee_id: ANALYST,
        proposal: {
          proposed_by: ANALYST,
          at: "2026-12-02T10:00:00.000Z",
          outcome: "TRUE_POSITIVE",
          rationale: "no berth record exists for the claimed port call",
        },
      }),
    });
    await signIn(page);
    await page.getByRole("button", { name: /Open case/ }).click();
    await expect(page.getByTestId("cannot-approve-own")).toContainText("second person");
    await expect(page.getByTestId("approve")).toHaveCount(0);
  });

  test("somebody else's proposal can be approved or sent back", async ({ page }) => {
    await stub(page, {
      detail: caseDetail({
        state: "PENDING_APPROVAL",
        assignee_id: ANALYST,
        proposal: {
          proposed_by: APPROVER,
          at: "2026-12-02T10:00:00.000Z",
          outcome: "FALSE_POSITIVE",
          rationale: "a receiver clock error explains the gap",
        },
      }),
    });
    await signIn(page);
    await page.getByRole("button", { name: /Open case/ }).click();
    await expect(page.getByTestId("pending-proposal")).toContainText(APPROVER);
    await expect(page.getByTestId("approve")).toBeEnabled();
    await expect(page.getByTestId("reject")).toBeDisabled();
    await page.getByLabel("What still needs doing?").fill("attach the port statement first");
    await expect(page.getByTestId("reject")).toBeEnabled();
  });

  test("a short rationale cannot be submitted", async ({ page }) => {
    await stub(page);
    await signIn(page);
    await page.getByRole("button", { name: /Open case/ }).click();
    await expect(page.getByTestId("propose")).toBeDisabled();
    await page.getByTestId("rationale").fill("ok");
    await expect(page.getByTestId("propose")).toBeDisabled();
    await page.getByTestId("rationale").fill("no berth record for the claimed port call");
    await expect(page.getByTestId("propose")).toBeEnabled();
  });

  test("a refusal from the API is announced, not swallowed", async ({ page }) => {
    await stub(page, {
      refuse: {
        status: 403,
        body: {
          error: "self_approval",
          message: "the actor who proposed an outcome cannot approve it",
          request_id: "abc123",
        },
      },
    });
    await signIn(page);
    await page.getByRole("button", { name: /Open case/ }).click();
    await page.getByTestId("rationale").fill("no berth record for the claimed port call");
    await page.getByTestId("propose").click();
    const alert = page.getByRole("alert");
    await expect(alert).toBeVisible();
    await expect(alert).toContainText("somebody else must approve");
    await expect(alert).toContainText("abc123");
  });

  test("a decided case shows both names", async ({ page }) => {
    await stub(page, {
      detail: caseDetail({
        state: "CLOSED",
        decision: {
          outcome: "TRUE_POSITIVE",
          adverse: true,
          proposed_by: ANALYST,
          approved_by: APPROVER,
          proposed_at: "2026-12-02T10:00:00.000Z",
          approved_at: "2026-12-02T11:00:00.000Z",
          rationale: "no berth record exists for the claimed port call",
          approval_note: "Concur.",
        },
      }),
    });
    await signIn(page);
    await page.getByRole("button", { name: /Open case/ }).click();
    const decision = page.getByTestId("decision");
    await expect(decision).toContainText(ANALYST);
    await expect(decision).toContainText(APPROVER);
  });
});

test.describe("the case screen", () => {
  test("the audit trail is on the page, with its verification in words", async ({ page }) => {
    await stub(page);
    await signIn(page);
    await page.getByRole("button", { name: /Open case/ }).click();
    await expect(page.getByTestId("audit-state")).toContainText("verified");
    await expect(page.getByRole("heading", { name: "Audit trail" })).toBeVisible();
  });

  test("a broken chain is announced as an alert", async ({ page }) => {
    await stub(page, { detail: caseDetail({ audit_intact: false }) });
    await signIn(page);
    await page.getByRole("button", { name: /Open case/ }).click();
    await expect(page.getByTestId("audit-state")).toHaveAttribute("role", "alert");
    await expect(page.getByTestId("audit-state")).toContainText("report this");
  });

  test("excluded waiting time is shown beside the clocks", async ({ page }) => {
    await stub(page, { detail: caseDetail({ paused_ms: 30 * 3_600_000 }) });
    await signIn(page);
    await page.getByRole("button", { name: /Open case/ }).click();
    await expect(page.getByTestId("paused-total")).toContainText("Excluded");
  });

  test("a note can be written and a correction names what it supersedes", async ({ page }) => {
    await stub(page);
    await signIn(page);
    await page.getByRole("button", { name: /Open case/ }).click();
    await expect(page.getByTestId("save-note")).toBeDisabled();
    await page.getByTestId("note-body").fill("Draught change is consistent with a transfer.");
    await expect(page.getByTestId("save-note")).toBeEnabled();
    await expect(page.getByTestId("note-note_first")).toContainText("Rotterdam");
  });
});

test.describe("the hull screen", () => {
  test("a designation and an inferred path are separate panels", async ({ page }) => {
    await stub(page);
    await signIn(page);
    await page.getByRole("button", { name: /Open case/ }).click();
    await page.getByRole("button", { name: "imo:9074729" }).click();
    await expect(page.getByTestId("designation-state")).toContainText("Not named on any list");
    const inferred = page.getByTestId("inferred-panel");
    await expect(inferred).toContainText("not a designation of this vessel");
    await expect(inferred).toContainText("62%");
  });

  test("the gaps panel is rendered, not hidden", async ({ page }) => {
    await stub(page);
    await signIn(page);
    await page.getByRole("button", { name: /Open case/ }).click();
    await page.getByRole("button", { name: "imo:9074729" }).click();
    await expect(page.getByTestId("caveats")).toContainText("terrestrial AIS");
    await expect(page.getByTestId("caveats")).toContainText("not that it has never been inspected");
  });

  test("an unscored hull shows no band", async ({ page }) => {
    await stub(page, {
      vessel: vesselView({
        risk: { scored: false, explanation: "This hull has not been scored yet; no band is shown." },
      }),
    });
    await signIn(page);
    await page.getByRole("button", { name: /Open case/ }).click();
    await page.getByRole("button", { name: "imo:9074729" }).click();
    await expect(page.getByTestId("risk-band")).toHaveCount(0);
    await expect(page.getByRole("heading", { name: "Risk" })).toBeVisible();
  });
});

test.describe("Arabic and right-to-left", () => {
  test("switching language flips the document, not only the words", async ({ page }) => {
    await stub(page);
    await signIn(page);
    await expect(page.locator("html")).toHaveAttribute("dir", "ltr");
    await page.getByTestId("language").selectOption("ar");
    await expect(page.locator("html")).toHaveAttribute("dir", "rtl");
    await expect(page.locator("html")).toHaveAttribute("lang", "ar");
  });

  test("the queue is translated, including the column headers", async ({ page }) => {
    await stub(page);
    await signIn(page);
    await page.getByTestId("language").selectOption("ar");
    await expect(page.locator("table.queue thead")).toContainText("السفينة");
    await expect(page.getByRole("heading", { level: 1 })).toContainText("تدلاين");
  });

  test("the chosen language survives a reload", async ({ page }) => {
    await stub(page);
    await signIn(page);
    await page.getByTestId("language").selectOption("ar");
    await page.reload();
    await expect(page.locator("html")).toHaveAttribute("dir", "rtl");
  });
});

test.describe("accessibility", () => {
  test("there is a skip link and exactly one h1", async ({ page }) => {
    await stub(page);
    await signIn(page);
    await expect(page.locator("a.skip")).toHaveCount(1);
    await expect(page.getByRole("heading", { level: 1 })).toHaveCount(1);
  });

  test("the whole queue can be reached from the keyboard", async ({ page }) => {
    await stub(page);
    await signIn(page);
    await page.keyboard.press("Tab"); // skip link
    await expect(page.locator("a.skip")).toBeFocused();
    for (let index = 0; index < 20; index += 1) {
      await page.keyboard.press("Tab");
      const focused = await page.evaluate(() => document.activeElement?.getAttribute("aria-label"));
      if (focused !== null && focused !== undefined && focused.startsWith("Open case")) {
        return;
      }
    }
    throw new Error("the case link could not be reached with the keyboard");
  });

  test("a case can be opened with the keyboard alone", async ({ page }) => {
    await stub(page);
    await signIn(page);
    await page.getByRole("button", { name: /Open case/ }).focus();
    await page.keyboard.press("Enter");
    await expect(page.getByRole("heading", { name: "Disposition" })).toBeVisible();
  });

  test("the queue is a table with a caption and column headers", async ({ page }) => {
    await stub(page);
    await signIn(page);
    await expect(page.locator("table.queue caption")).toBeVisible();
    await expect(page.locator("table.queue th[scope=col]")).toHaveCount(8);
  });

  test("the active queue is marked for a screen reader, not only underlined", async ({ page }) => {
    await stub(page);
    await signIn(page);
    await expect(page.getByTestId("queue-inbox")).toHaveAttribute("aria-current", "page");
    await page.getByTestId("queue-mine").click();
    await expect(page.getByTestId("queue-mine")).toHaveAttribute("aria-current", "page");
  });

  test("the token field is a password field and is not remembered", async ({ page }) => {
    await page.goto("/");
    const field = page.getByTestId("token");
    await expect(field).toHaveAttribute("type", "password");
    await expect(field).toHaveAttribute("autocomplete", "off");
  });
});
