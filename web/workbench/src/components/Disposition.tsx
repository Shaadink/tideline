import { useState } from "react";
import { useTranslation } from "react-i18next";

import type { CaseDetail } from "../types";

// The two steps, in the UI.
//
// The important choice here is what the screen does when the viewer is the proposer: it shows the
// proposal, states plainly that a second person is required, and renders no approve button at
// all. The API refuses self-approval regardless, but a disabled button with a tooltip teaches a
// user that the control is an obstacle to be worked around, while a sentence explaining why
// teaches them what the control is for.

const OUTCOMES = [
  "TRUE_POSITIVE",
  "FALSE_POSITIVE",
  "INCONCLUSIVE",
  "ESCALATED",
  "OUT_OF_SCOPE",
] as const;

const MIN_REASON = 12;

export function Disposition({
  detail,
  actorId,
  onPropose,
  onApprove,
  onReject,
  busy,
}: {
  detail: CaseDetail;
  actorId: string;
  onPropose: (outcome: string, rationale: string) => void;
  onApprove: (note: string) => void;
  onReject: (reason: string) => void;
  busy: boolean;
}): JSX.Element {
  const { t } = useTranslation();
  const [outcome, setOutcome] = useState<string>(OUTCOMES[0]);
  const [rationale, setRationale] = useState("");
  const [note, setNote] = useState("");
  const [reason, setReason] = useState("");

  if (detail.decision !== null) {
    return (
      <section aria-labelledby="disposition-heading" className="panel">
        <h2 id="disposition-heading">{t("disposition.title")}</h2>
        <p data-testid="decision">
          {t("disposition.decided", {
            outcome: t(`disposition.outcomes.${detail.decision.outcome}`),
            proposer: detail.decision.proposed_by,
            approver: detail.decision.approved_by,
          })}
        </p>
        <blockquote>{detail.decision.rationale}</blockquote>
        {detail.decision.approval_note !== "" && <p>{detail.decision.approval_note}</p>}
      </section>
    );
  }

  if (detail.proposal !== null) {
    const mine = detail.proposal.proposed_by === actorId;
    return (
      <section aria-labelledby="disposition-heading" className="panel">
        <h2 id="disposition-heading">{t("disposition.title")}</h2>
        <p data-testid="pending-proposal">
          {t("disposition.pending", {
            who: detail.proposal.proposed_by,
            outcome: t(`disposition.outcomes.${detail.proposal.outcome}`),
          })}
        </p>
        <blockquote>{detail.proposal.rationale}</blockquote>
        {mine ? (
          <p className="notice" data-testid="cannot-approve-own">
            {t("disposition.cannotApproveOwn")}
          </p>
        ) : (
          <div className="stack">
            <label htmlFor="approval-note">{t("disposition.approvalNote")}</label>
            <input
              id="approval-note"
              type="text"
              value={note}
              onChange={(event) => setNote(event.target.value)}
            />
            <button
              type="button"
              className="primary"
              data-testid="approve"
              disabled={busy}
              onClick={() => onApprove(note)}
            >
              {t("disposition.approve")}
            </button>
            <label htmlFor="reject-reason">{t("disposition.rejectReason")}</label>
            <input
              id="reject-reason"
              type="text"
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              aria-describedby="reject-help"
            />
            <p id="reject-help" className="muted">
              {t("case.reasonPlaceholder")}
            </p>
            <button
              type="button"
              data-testid="reject"
              disabled={busy || reason.trim().length < MIN_REASON}
              onClick={() => onReject(reason)}
            >
              {t("disposition.reject")}
            </button>
          </div>
        )}
      </section>
    );
  }

  return (
    <section aria-labelledby="disposition-heading" className="panel">
      <h2 id="disposition-heading">{t("disposition.title")}</h2>
      <p className="muted">{t("disposition.fourEyes")}</p>
      <div className="stack">
        <label htmlFor="outcome">{t("disposition.outcome")}</label>
        <select
          id="outcome"
          value={outcome}
          onChange={(event) => setOutcome(event.target.value)}
          data-testid="outcome"
        >
          {OUTCOMES.map((value) => (
            <option key={value} value={value}>
              {t(`disposition.outcomes.${value}`)}
            </option>
          ))}
        </select>
        <label htmlFor="rationale">{t("disposition.rationale")}</label>
        <textarea
          id="rationale"
          value={rationale}
          rows={4}
          onChange={(event) => setRationale(event.target.value)}
          placeholder={t("disposition.rationalePlaceholder")}
          data-testid="rationale"
        />
        <button
          type="button"
          className="primary"
          data-testid="propose"
          disabled={busy || rationale.trim().length < MIN_REASON}
          onClick={() => onPropose(outcome, rationale)}
        >
          {t("disposition.submit")}
        </button>
      </div>
    </section>
  );
}
