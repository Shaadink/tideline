import { useTranslation } from "react-i18next";

import { moment } from "../format";
import type { VesselView as VesselData } from "../types";

// The hull screen. Two panels that look similar and must never be read as the same thing: a
// designation published by a government, and an ownership path inferred from a graph. They are
// separated visually, worded differently, and the inferred panel always carries its confidence.
//
// The caveats panel is last and is never empty: a screen that shows no gaps is claiming there
// are none.

export function VesselView({
  view,
  onBack,
}: {
  view: VesselData;
  onBack: () => void;
}): JSX.Element {
  const { t, i18n } = useTranslation();
  return (
    <div className="vessel">
      <button type="button" className="link" onClick={onBack}>
        ← {t("case.back")}
      </button>
      <h1>{view.identity.name ?? view.vessel_key}</h1>
      <p data-testid="vessel-headline">{view.headline}</p>
      <p className="muted">
        {t("vessel.asOf", {
          asOf: moment(view.as_of, i18n.language),
          knownAt: moment(view.known_at, i18n.language),
        })}
      </p>

      <section aria-labelledby="identity-heading" className="panel">
        <h2 id="identity-heading">{t("vessel.identity")}</h2>
        <dl>
          <dt>IMO</dt>
          <dd>{view.identity.imo ?? "—"}</dd>
          <dt>MMSI</dt>
          <dd>{view.identity.mmsi ?? "—"}</dd>
          <dt>{t("inbox.vessel")}</dt>
          <dd>{view.vessel_key}</dd>
        </dl>
        <p>{t("vessel.nameChanges", { count: view.identity.name_changes })}</p>
      </section>

      <section aria-labelledby="sanctions-heading" className="panel panel-sanctions">
        <h2 id="sanctions-heading">{t("vessel.sanctions")}</h2>
        <p data-testid="designation-state">
          <strong>
            {view.sanctions.is_designated ? t("vessel.designated") : t("vessel.notDesignated")}
          </strong>
          {view.sanctions.lists.length > 0 && <> — {view.sanctions.lists.join(", ")}</>}
        </p>
        <ul>
          {view.sanctions.direct.map((item) => (
            <li key={item.assertion_id}>
              {item.list_id} · {item.subject_name} · {item.programme} · {item.measure}
            </li>
          ))}
        </ul>
        <div className="panel-inferred" data-testid="inferred-panel">
          <h3>{t("vessel.inferred")}</h3>
          <p>{view.sanctions.inferred.explanation}</p>
          <p className="muted">
            {view.sanctions.inferred.confidence === null
              ? "—"
              : `${Math.round(view.sanctions.inferred.confidence * 100)}%`}
          </p>
        </div>
      </section>

      <section aria-labelledby="risk-heading" className="panel">
        <h2 id="risk-heading">{t("vessel.risk")}</h2>
        {view.risk.scored ? (
          <>
            <p data-testid="risk-band">
              <strong>{view.risk.band}</strong> · {Math.round(view.risk.score ?? 0)}/100
            </p>
            <ul>
              {(view.risk.contributions ?? []).map((item) => (
                <li key={item.name}>
                  +{item.points.toFixed(1)} {item.name} — {item.reason}
                </li>
              ))}
            </ul>
          </>
        ) : (
          <p className="muted">{t("vessel.notScored")}</p>
        )}
      </section>

      <section aria-labelledby="behaviour-heading" className="panel">
        <h2 id="behaviour-heading">{t("vessel.behaviour")}</h2>
        <ul>
          {Object.entries(view.behaviour.by_code).map(([code, count]) => (
            <li key={code}>
              {code}: {count}
            </li>
          ))}
        </ul>
        <p className="muted">{view.behaviour.caveat}</p>
      </section>

      <section aria-labelledby="history-heading" className="panel">
        <h2 id="history-heading">{t("vessel.history")}</h2>
        {!view.history.psc_known && <p className="muted">{t("vessel.noPsc")}</p>}
        <p>{t("vessel.previousAdverse", { count: view.history.previous_adverse })}</p>
      </section>

      <section aria-labelledby="caveats-heading" className="panel panel-caveats">
        <h2 id="caveats-heading">{t("vessel.caveats")}</h2>
        <ul data-testid="caveats">
          {view.caveats.map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ul>
      </section>
    </div>
  );
}
