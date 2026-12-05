/** Panel 2: Chaos console — list scenarios, run one, show the receipt. */
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ChaosRunStatus, ChaosScenario, DataSource } from "../types";
import { ModeBadge } from "./ModeBadge";

interface Props {
  readonly source: DataSource;
}

export function ChaosConsole({ source }: Props) {
  const { t } = useTranslation();
  const [scenarios, setScenarios] = useState<ChaosScenario[]>([]);
  const [mode, setMode] = useState("");
  const [runStatus, setRunStatus] = useState<ChaosRunStatus | null>(null);

  useEffect(() => {
    void source.scenarios().then((r) => {
      setScenarios(r.scenarios);
      setMode(r.mode);
    });
  }, [source]);

  const startRun = async (scenarioId: string) => {
    try {
      const response = await fetch(
        `/v1/control-tower/chaos/run?scenario=${encodeURIComponent(scenarioId)}`,
        { method: "POST" },
      );
      if (!response.ok) {
        const body = await response.json() as Record<string, unknown>;
        setRunStatus({
          run_id: "",
          scenario: scenarioId,
          status: "failed",
          error: String(body["detail"] ?? response.statusText),
          mode,
        });
        return;
      }
      const data = (await response.json()) as ChaosRunStatus;
      setRunStatus(data);
      // Poll for completion.
      if (data.run_id) {
        void pollRun(data.run_id);
      }
    } catch (err) {
      setRunStatus({
        run_id: "",
        scenario: scenarioId,
        status: "failed",
        error: String(err),
        mode,
      });
    }
  };

  const pollRun = async (runId: string) => {
    for (let i = 0; i < 60; i++) {
      await new Promise((r) => setTimeout(r, 2000));
      try {
        const response = await fetch(`/v1/control-tower/chaos/runs/${runId}`);
        if (!response.ok) continue;
        const data = (await response.json()) as ChaosRunStatus;
        setRunStatus(data);
        if (data.status !== "running") return;
      } catch {
        // Retry on network error.
      }
    }
  };

  return (
    <section aria-labelledby="chaos-heading">
      <h2 id="chaos-heading">
        {t("chaos")} {mode && <ModeBadge mode={mode} />}
      </h2>
      <table role="grid" aria-label={t("chaos")}>
        <thead>
          <tr>
            <th scope="col">ID</th>
            <th scope="col">Title</th>
            <th scope="col">Action</th>
          </tr>
        </thead>
        <tbody>
          {scenarios.map((s) => (
            <tr key={s.id}>
              <td>{s.id}</td>
              <td>{s.title}</td>
              <td>
                <button type="button" onClick={() => void startRun(s.id)}>
                  {t("runScenario")}
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {runStatus && (
        <div role="status" aria-live="polite" style={{ marginTop: 16 }}>
          <h3>
            {t("status")}: {runStatus.status}
          </h3>
          {runStatus.error && <p style={{ color: "#dc2626" }}>{runStatus.error}</p>}
          {runStatus.receipt && (
            <pre style={{ maxHeight: 300, overflow: "auto", fontSize: 12 }}>
              {JSON.stringify(runStatus.receipt, null, 2)}
            </pre>
          )}
        </div>
      )}
    </section>
  );
}
