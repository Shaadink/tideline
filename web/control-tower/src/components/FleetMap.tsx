/** Panel 1: Fleet map — renders vessels on a MapLibre map with an accessible alert list. */
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { DataSource, FleetFeature, FleetResponse } from "../types";
import { ModeBadge } from "./ModeBadge";

interface Props {
  readonly source: DataSource;
}

export function FleetMap({ source }: Props) {
  const { t } = useTranslation();
  const mapContainer = useRef<HTMLDivElement>(null);
  const [data, setData] = useState<FleetResponse | null>(null);
  const [mapError, setMapError] = useState(false);

  useEffect(() => {
    void source.fleet().then(setData);
  }, [source]);

  // Try to initialise MapLibre; fall back to the alert list if WebGL is unavailable.
  useEffect(() => {
    if (!data || !mapContainer.current) return;
    let map: maplibregl.Map | undefined;
    void (async () => {
      try {
        const maplibregl = await import("maplibre-gl");
        await import("maplibre-gl/dist/maplibre-gl.css");
        map = new maplibregl.Map({
          container: mapContainer.current!,
          style: {
            version: 8,
            sources: {
              "osm-raster": {
                type: "raster",
                tiles: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"],
                tileSize: 256,
                attribution:
                  '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
              },
            },
            layers: [
              {
                id: "osm-raster",
                type: "raster",
                source: "osm-raster",
                minzoom: 0,
                maxzoom: 19,
              },
            ],
          },
          center: [30, 30],
          zoom: 2,
        });
        map.on("load", () => {
          map!.addSource("fleet", {
            type: "geojson",
            data: {
              type: "FeatureCollection",
              features: data.features.filter(
                (f): f is FleetFeature & { geometry: NonNullable<FleetFeature["geometry"]> } =>
                  f.geometry !== null,
              ),
            },
          });
          map!.addLayer({
            id: "fleet-circles",
            type: "circle",
            source: "fleet",
            paint: {
              "circle-radius": 6,
              "circle-color": [
                "match",
                ["get", "max_severity"],
                "HIGH",
                "#ef4444",
                "MEDIUM",
                "#f59e0b",
                "LOW",
                "#3b82f6",
                "#6b7280",
              ],
              "circle-stroke-width": 1,
              "circle-stroke-color": "#fff",
            },
          });
        });
      } catch {
        setMapError(true);
      }
    })();
    return () => {
      map?.remove();
    };
  }, [data]);

  if (!data) return <p>{t("loading")}</p>;

  return (
    <section aria-labelledby="fleet-heading">
      <h2 id="fleet-heading">
        {t("fleet")} <ModeBadge mode={data.mode} />
      </h2>
      {mapError && (
        <p role="alert" style={{ color: "#dc2626" }}>
          {t("mapError")}
        </p>
      )}
      <div
        ref={mapContainer}
        style={{ width: "100%", height: 400, display: mapError ? "none" : "block" }}
        aria-hidden={mapError}
      />
      <table role="grid" aria-label={t("fleet")}>
        <thead>
          <tr>
            <th scope="col">{t("vessel")}</th>
            <th scope="col">{t("flag")}</th>
            <th scope="col">{t("findings")}</th>
            <th scope="col">{t("severity")}</th>
          </tr>
        </thead>
        <tbody>
          {data.features.map((f) => (
            <tr key={f.properties.vessel_key}>
              <td>{f.properties.name || f.properties.vessel_key}</td>
              <td>{f.properties.flag}</td>
              <td>{f.properties.open_findings}</td>
              <td>{f.properties.max_severity || "—"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}
