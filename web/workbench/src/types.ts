// The shapes the API returns. Written by hand from the domain's row forms rather than generated,
// because a hand-written type is read by the next person; where a field is optional here it is
// optional in the API, and `unknown` is used where the UI must not assume a shape.

export type SlaStatus = "on_track" | "at_risk" | "breached" | "met";

export interface Timer {
  readonly name: string;
  readonly target_ms: number;
  readonly elapsed_ms: number;
  readonly paused_ms: number;
  readonly remaining_ms: number;
  readonly share_used: number;
  readonly status: SlaStatus;
  readonly breached: boolean;
  readonly stopped: boolean;
}

export interface SlaReading {
  readonly case_id: string;
  readonly priority: string;
  readonly status: SlaStatus;
  readonly breached: boolean;
  readonly first_touch: Timer;
  readonly resolve: Timer;
}

export interface InboxRow {
  readonly case_id: string;
  readonly vessel_key: string;
  readonly state: string;
  readonly priority: string;
  readonly risk_score: number | null;
  readonly risk_band: string | null;
  readonly codes: readonly string[];
  readonly alerts: number;
  readonly assignee_id: string | null;
  readonly opened_at: string;
  readonly needs_approval: boolean;
  readonly proposed_by: string | null;
  readonly sla_status: SlaStatus;
  readonly sla_breached: boolean;
  readonly resolve_remaining_ms: number;
  readonly first_touch_status: SlaStatus;
}

export interface InboxSummary {
  readonly total: number;
  readonly open_cases: number;
  readonly unassigned: number;
  readonly awaiting_info: number;
  readonly pending_approval: number;
  readonly breached: number;
  readonly at_risk: number;
  readonly breach_rate: number;
}

export interface InboxPage {
  readonly at: string;
  readonly matched: number;
  readonly offset: number;
  readonly limit: number | null;
  readonly has_more: boolean;
  readonly summary: InboxSummary;
  readonly rows: readonly InboxRow[];
}

export interface Note {
  readonly note_id: string;
  readonly author_id: string;
  readonly at: string;
  readonly body: string;
  readonly supersedes: string | null;
  readonly is_correction: boolean;
  readonly shareable: boolean;
}

export interface Attachment {
  readonly attachment_id: string;
  readonly filename: string;
  readonly content_type: string;
  readonly size_bytes: number;
  readonly sha256: string;
  readonly uploaded_by: string;
  readonly at: string;
}

export interface AuditEntry {
  readonly seq: number;
  readonly at: string;
  readonly actor_id: string;
  readonly actor_roles: readonly string[];
  readonly action: string;
  readonly detail: Readonly<Record<string, unknown>>;
  readonly entry_hash: string;
}

export interface Decision {
  readonly outcome: string;
  readonly adverse: boolean;
  readonly proposed_by: string;
  readonly approved_by: string;
  readonly proposed_at: string;
  readonly approved_at: string;
  readonly rationale: string;
  readonly approval_note: string;
}

export interface Proposal {
  readonly proposed_by: string;
  readonly at: string;
  readonly outcome: string;
  readonly rationale: string;
}

export interface CaseAlertRow {
  readonly alert_id: string;
  readonly code: string;
  readonly severity: string;
  readonly window_start: string;
  readonly summary: string;
}

export interface CaseDetail {
  readonly case_id: string;
  readonly tenant_id: string;
  readonly vessel_key: string;
  readonly state: string;
  readonly priority: string;
  readonly opened_at: string;
  readonly opened_by: string;
  readonly assignee_id: string | null;
  readonly risk_score: number | null;
  readonly risk_band: string | null;
  readonly codes: readonly string[];
  readonly alerts: readonly CaseAlertRow[];
  readonly proposal: Proposal | null;
  readonly decision: Decision | null;
  readonly paused_ms: number;
  readonly reopened_count: number;
  readonly notes: readonly Note[];
  readonly attachments: readonly Attachment[];
  readonly sla: SlaReading;
  readonly audit: readonly AuditEntry[];
  readonly audit_intact: boolean;
}

export interface VesselView {
  readonly vessel_key: string;
  readonly as_of: string;
  readonly known_at: string;
  readonly headline: string;
  readonly identity: {
    readonly name: string | null;
    readonly flag: string | null;
    readonly imo: number | null;
    readonly mmsi: number | null;
    readonly name_changes: number;
    readonly flag_changes: number;
  };
  readonly behaviour: {
    readonly count: number;
    readonly by_code: Readonly<Record<string, number>>;
    readonly worst_severity: string | null;
    readonly caveat: string;
    readonly findings: readonly {
      readonly alert_id: string;
      readonly code: string;
      readonly severity: string;
      readonly window_start: string;
    }[];
  };
  readonly sanctions: {
    readonly is_designated: boolean;
    readonly lists: readonly string[];
    readonly direct: readonly {
      readonly assertion_id: string;
      readonly list_id: string;
      readonly subject_name: string;
      readonly programme: string;
      readonly measure: string;
    }[];
    readonly inferred: {
      readonly explanation: string;
      readonly confidence: number | null;
    };
  };
  readonly risk: {
    readonly scored: boolean;
    readonly score?: number;
    readonly band?: string;
    readonly explanation: string;
    readonly contributions?: readonly {
      readonly name: string;
      readonly points: number;
      readonly reason: string;
    }[];
  };
  readonly history: {
    readonly psc_known: boolean;
    readonly previous_adverse: number;
    readonly cases: readonly { readonly case_id: string; readonly state: string }[];
  };
  readonly caveats: readonly string[];
}

export interface ApiError {
  readonly error: string;
  readonly message: string;
  readonly detail?: Readonly<Record<string, unknown>>;
  readonly request_id?: string;
}
