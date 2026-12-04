// The one place that talks to the API.
//
// Two rules. A failure is surfaced with the server's own message and request id rather than a
// generic "something went wrong": the API writes refusals for a person to read, and swallowing
// them would waste that. And the bearer token lives in session storage only - never in a cookie,
// never in local storage - so a closed tab ends the session and nothing is sent automatically
// with a cross-site request.

import type { ApiError, CaseDetail, InboxPage, Note, VesselView } from "./types";

const TOKEN_KEY = "tideline.token";

export class RequestFailed extends Error {
  readonly status: number;
  readonly code: string;
  readonly requestId: string | undefined;

  constructor(status: number, body: ApiError | null, fallback: string) {
    super(body?.message ?? fallback);
    this.name = "RequestFailed";
    this.status = status;
    this.code = body?.error ?? "error";
    this.requestId = body?.request_id;
  }
}

export function token(): string {
  return sessionStorage.getItem(TOKEN_KEY) ?? "";
}

export function setToken(value: string): void {
  sessionStorage.setItem(TOKEN_KEY, value.trim());
}

export function clearToken(): void {
  sessionStorage.removeItem(TOKEN_KEY);
}

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  headers.set("Accept", "application/json");
  if (!(init.body instanceof FormData) && init.body !== undefined) {
    headers.set("Content-Type", "application/json");
  }
  const bearer = token();
  if (bearer !== "") {
    headers.set("Authorization", `Bearer ${bearer}`);
  }
  const response = await fetch(path, { ...init, headers });
  if (!response.ok) {
    let body: ApiError | null = null;
    try {
      body = (await response.json()) as ApiError;
    } catch {
      body = null;
    }
    throw new RequestFailed(response.status, body, response.statusText);
  }
  return (await response.json()) as T;
}

export const api = {
  inbox: (query = ""): Promise<InboxPage> => call<InboxPage>(`/v1/cases${query}`),
  approvals: (): Promise<InboxPage> => call<InboxPage>("/v1/queues/approvals"),
  mine: (): Promise<InboxPage> => call<InboxPage>("/v1/queues/mine"),
  breaching: (): Promise<InboxPage> => call<InboxPage>("/v1/queues/breaching"),
  caseDetail: (caseId: string): Promise<CaseDetail> => call<CaseDetail>(`/v1/cases/${caseId}`),
  vessel: (vesselKey: string): Promise<VesselView> =>
    call<VesselView>(`/v1/vessels/${encodeURIComponent(vesselKey)}`),
  assign: (caseId: string, assigneeId: string): Promise<CaseDetail> =>
    call<CaseDetail>(`/v1/cases/${caseId}/assignment`, {
      method: "POST",
      body: JSON.stringify({ assignee_id: assigneeId }),
    }),
  addNote: (caseId: string, body: string, supersedes: string | null): Promise<Note> =>
    call<Note>(`/v1/cases/${caseId}/notes`, {
      method: "POST",
      body: JSON.stringify({ body, supersedes, shareable: false }),
    }),
  propose: (caseId: string, outcome: string, rationale: string): Promise<CaseDetail> =>
    call<CaseDetail>(`/v1/cases/${caseId}/proposal`, {
      method: "POST",
      body: JSON.stringify({ outcome, rationale }),
    }),
  approve: (caseId: string, note: string): Promise<CaseDetail> =>
    call<CaseDetail>(`/v1/cases/${caseId}/approval`, {
      method: "POST",
      body: JSON.stringify({ note }),
    }),
  reject: (caseId: string, reason: string): Promise<CaseDetail> =>
    call<CaseDetail>(`/v1/cases/${caseId}/rejection`, {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),
  requestInfo: (caseId: string, reason: string): Promise<CaseDetail> =>
    call<CaseDetail>(`/v1/cases/${caseId}/info-request`, {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),
  resume: (caseId: string, note: string): Promise<CaseDetail> =>
    call<CaseDetail>(`/v1/cases/${caseId}/resumption`, {
      method: "POST",
      body: JSON.stringify({ note }),
    }),
};
