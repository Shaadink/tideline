// The stubbed API the browser tests run against.
//
// Hand-written rather than recorded: every field here is one the UI reads, so a change to the
// published shape breaks these tests loudly instead of leaving a screen rendering "undefined".
// The real shapes are proved against the real API in tests/api/test_cases_flow.py.

export const ANALYST = "ana";
export const APPROVER = "sven";

const HOUR = 3_600_000;

export function timer(
  name: string,
  status: "on_track" | "at_risk" | "breached" | "met",
  remaining: number,
  paused = 0,
): Record<string, unknown> {
  return {
    name,
    target_ms: 24 * HOUR,
    elapsed_ms: 24 * HOUR - remaining,
    paused_ms: paused,
    remaining_ms: remaining,
    share_used: 0.5,
    status,
    breached: status === "breached",
    stopped: status === "met",
  };
}

export function inboxRow(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    case_id: "case_p2",
    vessel_key: "imo:9074729",
    state: "NEW",
    priority: "P2",
    risk_score: 41.2,
    risk_band: "elevated",
    codes: ["DARK_GAP"],
    alerts: 1,
    assignee_id: null,
    opened_at: "2026-12-02T08:00:00.000Z",
    needs_approval: false,
    proposed_by: null,
    sla_status: "on_track",
    sla_breached: false,
    resolve_remaining_ms: 20 * HOUR,
    first_touch_status: "on_track",
    ...overrides,
  };
}

export function inboxPage(rows: Record<string, unknown>[]): Record<string, unknown> {
  return {
    at: "2026-12-02T12:00:00.000Z",
    matched: rows.length,
    offset: 0,
    limit: 50,
    has_more: false,
    filter: {},
    summary: {
      total: rows.length,
      open_cases: rows.length,
      unassigned: rows.filter((row) => row["assignee_id"] === null).length,
      awaiting_info: 0,
      pending_approval: rows.filter((row) => row["needs_approval"] === true).length,
      breached: rows.filter((row) => row["sla_breached"] === true).length,
      at_risk: 0,
      breach_rate: 0,
      by_state: {},
      by_priority: {},
    },
    rows,
  };
}

export function caseDetail(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    case_id: "case_p2",
    tenant_id: "tenant-nordea",
    vessel_key: "imo:9074729",
    state: "IN_REVIEW",
    priority: "P2",
    opened_at: "2026-12-02T08:00:00.000Z",
    opened_by: ANALYST,
    assignee_id: ANALYST,
    risk_score: 41.2,
    risk_band: "elevated",
    codes: ["DARK_GAP"],
    alerts: [
      {
        alert_id: "alert-dark-1",
        code: "DARK_GAP",
        severity: "HIGH",
        window_start: "2026-12-01T21:00:00.000Z",
        summary: "11 hours with no positions in a risk corridor",
      },
    ],
    proposal: null,
    decision: null,
    paused_ms: 0,
    reopened_count: 0,
    notes: [
      {
        note_id: "note_first",
        author_id: ANALYST,
        at: "2026-12-02T09:00:00.000Z",
        body: "Checked Rotterdam port calls: nothing in the window.",
        supersedes: null,
        is_correction: false,
        shareable: false,
      },
    ],
    attachments: [
      {
        attachment_id: "att_1",
        filename: "berth.pdf",
        content_type: "application/pdf",
        size_bytes: 20_480,
        sha256: "a".repeat(64),
        uploaded_by: ANALYST,
        at: "2026-12-02T09:05:00.000Z",
      },
    ],
    sla: {
      case_id: "case_p2",
      priority: "P2",
      status: "on_track",
      breached: false,
      first_touch: timer("first_touch", "met", 3 * HOUR),
      resolve: timer("resolve", "on_track", 20 * HOUR),
    },
    audit: [
      {
        seq: 1,
        at: "2026-12-02T08:00:00.000Z",
        actor_id: ANALYST,
        actor_roles: ["ANALYST"],
        action: "CASE_OPENED",
        detail: {},
        entry_hash: "b".repeat(64),
      },
    ],
    audit_intact: true,
    ...overrides,
  };
}

export function vesselView(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    vessel_key: "imo:9074729",
    as_of: "2026-12-02T12:00:00.000Z",
    known_at: "2026-12-02T12:00:00.000Z",
    headline: "NORDIC EMBER: elevated risk (41/100)",
    identity: {
      name: "NORDIC EMBER",
      flag: "PA",
      imo: 9074729,
      mmsi: 273000001,
      name_changes: 1,
      flag_changes: 1,
    },
    behaviour: {
      count: 2,
      by_code: { DARK_GAP: 2 },
      worst_severity: "HIGH",
      caveat:
        "Positions come from terrestrial AIS receivers. Beyond roughly 40 nautical miles from a receiver there may be no coverage, so an absence of positions is not by itself evidence that a vessel went dark.",
      findings: [],
    },
    sanctions: {
      is_designated: false,
      lists: [],
      direct: [],
      inferred: {
        explanation:
          "An ownership or management path to a designated party. This is a lead derived from public sources, not a designation of this vessel.",
        confidence: 0.62,
      },
    },
    risk: {
      scored: true,
      score: 41.2,
      band: "elevated",
      explanation: "imo:9074729: 41/100 (elevated)",
      contributions: [{ name: "going_dark", points: 8.4, reason: "2 dark gaps in 365 days" }],
    },
    history: { psc_known: false, previous_adverse: 0, cases: [] },
    caveats: [
      "Positions come from terrestrial AIS receivers.",
      "This hull has no port state control record in the free inspection data, which means it was not found there - not that it has never been inspected.",
    ],
    ...overrides,
  };
}
