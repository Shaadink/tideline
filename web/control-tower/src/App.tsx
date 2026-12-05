/** TIDELINE Control Tower — five panels in one page. */
import { useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { ApiSource } from "./api";
import { DuckDbSource } from "./duckdb";
import { ChaosConsole } from "./components/ChaosConsole";
import { FinOpsPanel } from "./components/FinOpsPanel";
import { FleetMap } from "./components/FleetMap";
import { ModeBadge } from "./components/ModeBadge";
import { TenantSwitcher } from "./components/TenantSwitcher";
import { TimeMachine } from "./components/TimeMachine";
import type { DataSource } from "./types";

function useDataSource(): { source: DataSource; mode: string; ready: boolean } {
  const [mode, setMode] = useState<"checking" | "api" | "duckdb">("checking");

  useEffect(() => {
    fetch("/v1/control-tower/fleet", { signal: AbortSignal.timeout(3000) })
      .then((r) => { setMode(r.ok ? "api" : "duckdb"); })
      .catch(() => { setMode("duckdb"); });
  }, []);

  const source = useMemo(
    () => (mode === "api" ? new ApiSource() : new DuckDbSource()),
    [mode],
  );

  return { source, mode, ready: mode !== "checking" };
}

export default function App() {
  const { t, i18n } = useTranslation();
  const { source, mode, ready } = useDataSource();

  const toggleLang = () => {
    const next = i18n.language === "ar" ? "en" : "ar";
    void i18n.changeLanguage(next);
    document.documentElement.lang = next;
    document.documentElement.dir = next === "ar" ? "rtl" : "ltr";
  };

  if (!ready) {
    return <div style={{ padding: 48, textAlign: "center" }}>Loading data source…</div>;
  }

  return (
    <div style={{ fontFamily: "system-ui, sans-serif", padding: 24, maxWidth: 1200, margin: "0 auto" }}>
      <header style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <h1>{t("title")} <ModeBadge mode={mode === "api" ? "LIVE" : "SYNTHETIC"} /></h1>
        <button type="button" onClick={toggleLang} aria-label="Toggle language">
          {i18n.language === "ar" ? "English" : "العربية"}
        </button>
      </header>
      <main>
        <FleetMap source={source} />
        <hr />
        <ChaosConsole source={source} />
        <hr />
        <TenantSwitcher source={source} />
        <hr />
        <TimeMachine source={source} />
        <hr />
        <FinOpsPanel source={source} />
      </main>
      <footer style={{ marginTop: 32, fontSize: 12, color: "#6b7280" }}>
        <p>
          {t("attribution")}: Contains data from Digitraffic (CC BY 4.0), UK HM Treasury (OGL),
          EU European Commission, UN Security Council. OpenStreetMap contributors.
        </p>
      </footer>
    </div>
  );
}
