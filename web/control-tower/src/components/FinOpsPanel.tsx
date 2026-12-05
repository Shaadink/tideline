/** Panel 5: FinOps & proof — Terraform guard violations and proof receipts. */
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import type { DataSource, FinOpsResponse, ProofReceiptsResponse } from "../types";
import { ModeBadge } from "./ModeBadge";

interface Props {
  readonly source: DataSource;
}

export function FinOpsPanel({ source }: Props) {
  const { t } = useTranslation();
  const [guard, setGuard] = useState<FinOpsResponse | null>(null);
  const [receipts, setReceipts] = useState<ProofReceiptsResponse | null>(null);

  useEffect(() => {
    void source.finopsGuard().then(setGuard);
    void source.proofReceipts().then(setReceipts);
  }, [source]);

  return (
    <section aria-labelledby="finops-heading">
      <h2 id="finops-heading">
        {t("finops")}{" "}
        {guard && <ModeBadge mode={guard.mode} />}
      </h2>

      <h3>{t("violations")} ({guard?.total ?? 0})</h3>
      {guard && guard.violations.length === 0 && <p>✅ No violations</p>}
      {guard && guard.violations.length > 0 && (
        <table role="grid" aria-label={t("violations")}>
          <thead>
            <tr>
              <th scope="col">Code</th>
              <th scope="col">File</th>
              <th scope="col">Detail</th>
            </tr>
          </thead>
          <tbody>
            {guard.violations.map((v, i) => (
              <tr key={i}>
                <td>{v.code}</td>
                <td>{v.file}</td>
                <td>{v.detail}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <h3>{t("receipts")} ({receipts?.total ?? 0})</h3>
      {receipts && receipts.receipts.length === 0 && <p>{t("noData")}</p>}
      {receipts && receipts.receipts.length > 0 && (
        <div style={{ maxHeight: 300, overflow: "auto" }}>
          {receipts.receipts.map((r, i) => (
            <details key={i} style={{ marginBottom: 8 }}>
              <summary>
                {String(r["scenario"] ?? `Receipt ${i + 1}`)} —{" "}
                {r["ok"] ? "✅ PASS" : "❌ FAIL"}
              </summary>
              <pre style={{ fontSize: 12 }}>{JSON.stringify(r, null, 2)}</pre>
            </details>
          ))}
        </div>
      )}
    </section>
  );
}
