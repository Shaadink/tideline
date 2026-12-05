/** The honesty badge: LIVE, CAPTURED REPLAY or SYNTHETIC. */
import { useTranslation } from "react-i18next";

const COLORS: Record<string, string> = {
  LIVE: "#22c55e",
  "CAPTURED REPLAY": "#3b82f6",
  SYNTHETIC: "#f59e0b",
};

export function ModeBadge({ mode }: { readonly mode: string }) {
  const { t } = useTranslation();
  const bg = COLORS[mode] ?? "#6b7280";
  return (
    <span
      role="status"
      aria-label={`${t("mode")}: ${mode}`}
      style={{
        display: "inline-block",
        padding: "2px 8px",
        borderRadius: 4,
        backgroundColor: bg,
        color: "#fff",
        fontSize: 12,
        fontWeight: 600,
        letterSpacing: "0.05em",
      }}
    >
      {mode}
    </span>
  );
}
