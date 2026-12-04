import { useTranslation } from "react-i18next";

import { duration } from "../format";
import type { SlaStatus, Timer } from "../types";

// An SLA badge carries a word, a colour and - where a clock has been paused - the excluded time.
// Colour is never the only signal: the status word is always present, because a red pill is
// invisible to a colour-blind reader and to anyone using a screen reader (WCAG 1.4.1).

export function statusLabel(status: SlaStatus, t: (key: string) => string): string {
  return t(`sla.${status}`);
}

export function SlaBadge({ timer, label }: { timer: Timer; label: string }): JSX.Element {
  const { t, i18n } = useTranslation();
  const over = timer.remaining_ms < 0;
  const time = duration(timer.remaining_ms, i18n.language);
  return (
    <span className={`badge badge-${timer.status}`} data-testid={`sla-${timer.name}`}>
      <span className="badge-label">{label}</span>
      <strong>{statusLabel(timer.status, t)}</strong>
      {!timer.stopped && (
        <span className="badge-time">
          {over ? t("inbox.overdue", { time }) : t("inbox.remaining", { time })}
        </span>
      )}
      {timer.paused_ms > 0 && (
        <span className="badge-paused">
          {t("sla.paused", { time: duration(timer.paused_ms, i18n.language) })}
        </span>
      )}
    </span>
  );
}
