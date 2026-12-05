/** Panel 4: Sanctions time machine — query what we believed at system time S about valid time V. */
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { DataSource, TimeMachineResponse } from "../types";
import { ModeBadge } from "./ModeBadge";

interface Props {
  readonly source: DataSource;
}

export function TimeMachine({ source }: Props) {
  const { t } = useTranslation();
  const [validMs, setValidMs] = useState("");
  const [systemMs, setSystemMs] = useState("");
  const [result, setResult] = useState<TimeMachineResponse | null>(null);
  const [error, setError] = useState("");

  const query = async () => {
    setError("");
    try {
      const r = await source.timeMachine(Number(validMs), Number(systemMs));
      setResult(r);
    } catch (err) {
      setError(String(err));
    }
  };

  return (
    <section aria-labelledby="tm-heading">
      <h2 id="tm-heading">{t("timeMachine")}</h2>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void query();
        }}
      >
        <label>
          Valid time (ms):{" "}
          <input
            type="number"
            value={validMs}
            onChange={(e) => setValidMs(e.target.value)}
            min="0"
            required
            aria-label="Valid timestamp in milliseconds"
          />
        </label>
        <label style={{ marginLeft: 12 }}>
          System time (ms):{" "}
          <input
            type="number"
            value={systemMs}
            onChange={(e) => setSystemMs(e.target.value)}
            min="0"
            required
            aria-label="System timestamp in milliseconds"
          />
        </label>
        <button type="submit" style={{ marginLeft: 12 }}>
          Query
        </button>
      </form>
      {error && <p style={{ color: "#dc2626" }}>{error}</p>}
      {result && (
        <div role="status" aria-live="polite" style={{ marginTop: 12 }}>
          <ModeBadge mode={result.mode} />
          <p>Designations: {result.total}</p>
          {result.note && <p><em>{result.note}</em></p>}
          {result.designations.length > 0 && (
            <pre style={{ maxHeight: 200, overflow: "auto", fontSize: 12 }}>
              {JSON.stringify(result.designations, null, 2)}
            </pre>
          )}
        </div>
      )}
    </section>
  );
}
