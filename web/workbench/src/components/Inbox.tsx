import { useTranslation } from "react-i18next";

import { duration, moment } from "../format";
import type { InboxPage, InboxRow } from "../types";
import { statusLabel } from "./SlaBadge";

// The queue. A table, with a real <caption> and real column headers, because this is tabular data
// and a grid of divs is unusable with a screen reader. Each row's link names the case, so a
// reader tabbing through hears "Open case case_8f21" rather than "link, link, link".

function Row({ row, onOpen }: { row: InboxRow; onOpen: (caseId: string) => void }): JSX.Element {
  const { t, i18n } = useTranslation();
  const remaining = duration(row.resolve_remaining_ms, i18n.language);
  return (
    <tr data-testid={`inbox-row-${row.case_id}`} data-priority={row.priority}>
      <td>
        <button
          type="button"
          className="link"
          onClick={() => onOpen(row.case_id)}
          aria-label={t("inbox.openCase", { id: row.case_id })}
        >
          {row.case_id}
        </button>
      </td>
      <td>{row.vessel_key}</td>
      <td>
        <span className={`pill pill-${row.priority.toLowerCase()}`}>{row.priority}</span>
      </td>
      <td>{row.state}</td>
      <td>
        {row.risk_band === null ? (
          <span className="muted">{t("inbox.notScored")}</span>
        ) : (
          `${row.risk_band} (${Math.round(row.risk_score ?? 0)})`
        )}
      </td>
      <td>{row.codes.join(", ")}</td>
      <td>
        {row.assignee_id ?? <span className="muted">{t("inbox.unassigned")}</span>}
      </td>
      <td>
        <span className={`badge badge-${row.sla_status}`}>
          {statusLabel(row.sla_status, t)}
          <span className="badge-time">
            {row.resolve_remaining_ms < 0
              ? t("inbox.overdue", { time: remaining })
              : t("inbox.remaining", { time: remaining })}
          </span>
        </span>
      </td>
    </tr>
  );
}

export function Inbox({
  page,
  caption,
  emptyMessage,
  onOpen,
}: {
  page: InboxPage;
  caption: string;
  emptyMessage?: string;
  onOpen: (caseId: string) => void;
}): JSX.Element {
  const { t, i18n } = useTranslation();
  if (page.rows.length === 0) {
    return (
      <p className="empty" data-testid="queue-empty">
        {emptyMessage ?? t("queues.empty")}
      </p>
    );
  }
  return (
    <>
      <p className="summary" data-testid="queue-summary">
        {t("queues.matched", { count: page.matched })} ·{" "}
        {t("queues.summary", {
          open: page.summary.open_cases,
          unassigned: page.summary.unassigned,
          waiting: page.summary.awaiting_info,
          approval: page.summary.pending_approval,
          breached: page.summary.breached,
        })}
      </p>
      <table className="queue">
        <caption>
          {caption} — {moment(page.at, i18n.language)}
        </caption>
        <thead>
          <tr>
            <th scope="col">{t("inbox.caseId")}</th>
            <th scope="col">{t("inbox.vessel")}</th>
            <th scope="col">{t("inbox.priority")}</th>
            <th scope="col">{t("inbox.state")}</th>
            <th scope="col">{t("inbox.risk")}</th>
            <th scope="col">{t("inbox.codes")}</th>
            <th scope="col">{t("inbox.assignee")}</th>
            <th scope="col">{t("inbox.sla")}</th>
          </tr>
        </thead>
        <tbody>
          {page.rows.map((row) => (
            <Row key={row.case_id} row={row} onOpen={onOpen} />
          ))}
        </tbody>
      </table>
    </>
  );
}
