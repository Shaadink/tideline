import { useState } from "react";
import { useTranslation } from "react-i18next";

import { bytes, duration, moment } from "../format";
import type { CaseDetail } from "../types";
import { Disposition } from "./Disposition";
import { SlaBadge } from "./SlaBadge";

// One case: the alerts behind it, the notes, the attachments, the two clocks, the decision and
// the trail. The trail is rendered on the page rather than hidden behind a tab, because the
// product's claim is that every action is recorded, and a claim nobody looks at is a claim
// nobody checks. The verification result is shown next to it, in words.

export function CaseView({
  detail,
  actorId,
  busy,
  onBack,
  onAssign,
  onNote,
  onPropose,
  onApprove,
  onReject,
  onAwaitInfo,
  onResume,
  onOpenVessel,
}: {
  detail: CaseDetail;
  actorId: string;
  busy: boolean;
  onBack: () => void;
  onAssign: () => void;
  onNote: (body: string, supersedes: string | null) => void;
  onPropose: (outcome: string, rationale: string) => void;
  onApprove: (note: string) => void;
  onReject: (reason: string) => void;
  onAwaitInfo: (reason: string) => void;
  onResume: () => void;
  onOpenVessel: (vesselKey: string) => void;
}): JSX.Element {
  const { t, i18n } = useTranslation();
  const [body, setBody] = useState("");
  const [supersedes, setSupersedes] = useState<string | null>(null);
  const [waitReason, setWaitReason] = useState("");

  return (
    <div className="case">
      <button type="button" className="link" onClick={onBack}>
        ← {t("case.back")}
      </button>
      <header>
        <h1>{detail.case_id}</h1>
        <p>
          <button type="button" className="link" onClick={() => onOpenVessel(detail.vessel_key)}>
            {detail.vessel_key}
          </button>{" "}
          · <span className={`pill pill-${detail.priority.toLowerCase()}`}>{detail.priority}</span>{" "}
          · {detail.state}
        </p>
        <p className="muted">
          {t("case.opened", { at: moment(detail.opened_at, i18n.language), who: detail.opened_by })}
          {detail.reopened_count > 0 && ` · ${t("case.reopened", { count: detail.reopened_count })}`}
        </p>
        <div className="badges">
          <SlaBadge timer={detail.sla.first_touch} label={t("sla.firstTouch")} />
          <SlaBadge timer={detail.sla.resolve} label={t("sla.resolve")} />
        </div>
        {detail.paused_ms > 0 && (
          <p className="muted" data-testid="paused-total">
            {t("case.pausedTotal", { time: duration(detail.paused_ms, i18n.language) })}
          </p>
        )}
        <div className="actions">
          {detail.assignee_id === null && (
            <button type="button" onClick={onAssign} disabled={busy} data-testid="assign">
              {t("case.assign")}
            </button>
          )}
          {detail.state === "AWAITING_INFO" ? (
            <button type="button" onClick={onResume} disabled={busy} data-testid="resume">
              {t("case.resume")}
            </button>
          ) : (
            <span className="inline">
              <label htmlFor="wait-reason" className="visually-hidden">
                {t("case.reasonPlaceholder")}
              </label>
              <input
                id="wait-reason"
                type="text"
                value={waitReason}
                placeholder={t("case.reasonPlaceholder")}
                onChange={(event) => setWaitReason(event.target.value)}
              />
              <button
                type="button"
                onClick={() => onAwaitInfo(waitReason)}
                disabled={busy || waitReason.trim().length < 12}
                data-testid="await-info"
              >
                {t("case.awaitInfo")}
              </button>
            </span>
          )}
        </div>
      </header>

      <Disposition
        detail={detail}
        actorId={actorId}
        busy={busy}
        onPropose={onPropose}
        onApprove={onApprove}
        onReject={onReject}
      />

      <section aria-labelledby="alerts-heading" className="panel">
        <h2 id="alerts-heading">{t("case.alerts")}</h2>
        <ul>
          {detail.alerts.map((alert) => (
            <li key={alert.alert_id}>
              <strong>{alert.code}</strong> · {alert.severity} ·{" "}
              {moment(alert.window_start, i18n.language)}
              {alert.summary !== "" && <> — {alert.summary}</>}
            </li>
          ))}
        </ul>
      </section>

      <section aria-labelledby="notes-heading" className="panel">
        <h2 id="notes-heading">{t("case.notes")}</h2>
        {detail.notes.length === 0 ? (
          <p className="muted">{t("case.noNotes")}</p>
        ) : (
          <ol className="notes">
            {detail.notes.map((note) => (
              <li key={note.note_id} data-testid={`note-${note.note_id}`}>
                <p className="muted">
                  {note.author_id} · {moment(note.at, i18n.language)}
                  {note.is_correction && note.supersedes !== null && (
                    <> · {t("case.correctionOf", { id: note.supersedes })}</>
                  )}
                </p>
                <p>{note.body}</p>
                <button
                  type="button"
                  className="link"
                  onClick={() => setSupersedes(note.note_id)}
                >
                  {t("case.correctionOf", { id: note.note_id })}
                </button>
              </li>
            ))}
          </ol>
        )}
        <label htmlFor="note-body">{t("case.addNote")}</label>
        <textarea
          id="note-body"
          rows={3}
          value={body}
          placeholder={t("case.notePlaceholder")}
          onChange={(event) => setBody(event.target.value)}
          data-testid="note-body"
        />
        <button
          type="button"
          className="primary"
          disabled={busy || body.trim() === ""}
          data-testid="save-note"
          onClick={() => {
            onNote(body, supersedes);
            setBody("");
            setSupersedes(null);
          }}
        >
          {t("case.saveNote")}
        </button>
      </section>

      <section aria-labelledby="attachments-heading" className="panel">
        <h2 id="attachments-heading">{t("case.attachments")}</h2>
        <ul>
          {detail.attachments.map((item) => (
            <li key={item.attachment_id}>
              {item.filename} · {bytes(item.size_bytes, i18n.language)} ·{" "}
              <code>{item.sha256.slice(0, 12)}</code>
            </li>
          ))}
        </ul>
      </section>

      <section aria-labelledby="audit-heading" className="panel">
        <h2 id="audit-heading">{t("case.audit")}</h2>
        <p
          className={detail.audit_intact ? "ok" : "alarm"}
          data-testid="audit-state"
          role={detail.audit_intact ? undefined : "alert"}
        >
          {detail.audit_intact ? t("case.auditIntact") : t("case.auditBroken")}
        </p>
        <ol className="audit">
          {detail.audit.map((entry) => (
            <li key={entry.seq}>
              <code>{entry.seq}</code> {moment(entry.at, i18n.language)} · {entry.actor_id} ·{" "}
              <strong>{entry.action}</strong>
            </li>
          ))}
        </ol>
      </section>
    </div>
  );
}
