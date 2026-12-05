/** Panel 3: Tenant switcher — shows synthetic tenants with kinds. */
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import type { DataSource, Tenant } from "../types";
import { ModeBadge } from "./ModeBadge";

interface Props {
  readonly source: DataSource;
}

export function TenantSwitcher({ source }: Props) {
  const { t } = useTranslation();
  const [tenants, setTenants] = useState<Tenant[]>([]);
  const [enforcement, setEnforcement] = useState("");
  const [mode, setMode] = useState("");
  const [selected, setSelected] = useState("");

  useEffect(() => {
    void source.tenants().then((r) => {
      setTenants(r.tenants);
      setEnforcement(r.enforcement);
      setMode(r.mode);
      if (r.tenants.length > 0 && !selected) {
        setSelected(r.tenants[0]!.tenant_id);
      }
    });
  }, [source, selected]);

  return (
    <section aria-labelledby="tenants-heading">
      <h2 id="tenants-heading">
        {t("tenants")} {mode && <ModeBadge mode={mode} />}
      </h2>
      <p>
        <strong>{t("enforcement")}:</strong> {enforcement}
      </p>
      <fieldset>
        <legend>{t("tenants")}</legend>
        {tenants.map((tenant) => (
          <label
            key={tenant.tenant_id}
            style={{
              display: "block",
              padding: "4px 8px",
              backgroundColor: selected === tenant.tenant_id ? "#e0e7ff" : "transparent",
              borderRadius: 4,
              cursor: "pointer",
            }}
          >
            <input
              type="radio"
              name="tenant"
              value={tenant.tenant_id}
              checked={selected === tenant.tenant_id}
              onChange={() => setSelected(tenant.tenant_id)}
            />
            {" "}
            {tenant.display_name} <em>({tenant.kind})</em>
          </label>
        ))}
      </fieldset>
    </section>
  );
}
