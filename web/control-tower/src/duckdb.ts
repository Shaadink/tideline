/** DuckDB-WASM offline data source for the control tower (GitHub Pages). */
import * as duckdb from "@duckdb/duckdb-wasm";
import type {
  ChaosScenario,
  DataSource,
  FinOpsResponse,
  FleetFeature,
  FleetResponse,
  ProofReceiptsResponse,
  Tenant,
  TimeMachineResponse,
} from "./types";

let connInstance: duckdb.AsyncDuckDBConnection | null = null;

async function getDb(): Promise<duckdb.AsyncDuckDBConnection> {
  if (connInstance) return connInstance;

  const JSDELIVR_BUNDLES = duckdb.getJsDelivrBundles();
  const bundle = await duckdb.selectBundle(JSDELIVR_BUNDLES);

  const worker = new Worker(bundle.mainWorker!);
  const logger = new duckdb.ConsoleLogger();
  const db = new duckdb.AsyncDuckDB(logger, worker);
  await db.instantiate(bundle.mainModule, bundle.pthreadWorker);
  const conn = await db.connect();
  connInstance = conn;

  await conn.query(`
    CREATE TABLE positions (
      mmsi BIGINT, timestamp_ms BIGINT, lat DOUBLE, lon DOUBLE,
      sog DOUBLE, cog DOUBLE, draught DOUBLE,
      name VARCHAR, imo BIGINT, flag VARCHAR,
      ship_type INT, source VARCHAR, label VARCHAR
    )
  `);

  await conn.query(`
    CREATE TABLE designations (
      subject_id VARCHAR, name VARCHAR, imo BIGINT,
      programme VARCHAR, valid_from_ms BIGINT,
      system_from_ms BIGINT, source VARCHAR, label VARCHAR
    )
  `);

  const posResp = await fetch("seed_data/positions.json");
  const positions = await posResp.json();
  for (const p of positions) {
    await conn.query(`
      INSERT INTO positions VALUES (
        ${p.mmsi}, ${p.timestamp_ms}, ${p.lat}, ${p.lon},
        ${p.sog}, ${p.cog}, ${p.draught},
        '${p.name}', ${p.imo}, '${p.flag}',
        ${p.ship_type}, '${p.source}', '${p.label}'
      )
    `);
  }

  const desResp = await fetch("seed_data/designations.json");
  const designations = await desResp.json();
  for (const d of designations) {
    await conn.query(`
      INSERT INTO designations VALUES (
        '${d.subject_id}', '${d.name}', ${d.imo},
        '${d.programme}', ${d.valid_from_ms},
        ${d.system_from_ms}, '${d.source}', '${d.label}'
      )
    `);
  }

  return conn;
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function arrowToObjects(result: any): Record<string, unknown>[] {
  const rows: Record<string, unknown>[] = [];
  const numRows = result.numRows ?? result.length ?? 0;
  for (let i = 0; i < numRows; i++) {
    const row: Record<string, unknown> = {};
    for (const field of result.schema.fields) {
      const idx = result.schema.fields.indexOf(field);
      row[field.name] = result.getChildAt(idx)?.get(i);
    }
    rows.push(row);
  }
  return rows;
}

export class DuckDbSource implements DataSource {
  async fleet(): Promise<FleetResponse> {
    const conn = await getDb();
    const result = await conn.query(`
      SELECT mmsi, name, imo, flag, lat, lon, sog,
             MAX(timestamp_ms) as last_seen_ms
      FROM positions
      GROUP BY mmsi, name, imo, flag, lat, lon, sog
    `);
    const rows = arrowToObjects(result);
    const features: FleetFeature[] = rows.map((r) => ({
      type: "Feature" as const,
      geometry: {
        type: "Point" as const,
        coordinates: [Number(r.lon), Number(r.lat)],
      },
      properties: {
        vessel_key: `v-${r.mmsi}`,
        name: String(r.name),
        mmsi: Number(r.mmsi),
        imo: Number(r.imo),
        flag: String(r.flag),
        open_findings: 0,
        max_severity: "none",
        score: null,
      },
    }));

    return {
      type: "FeatureCollection",
      features,
      mode: "duckdb-wasm",
      total: features.length,
    };
  }

  async scenarios(): Promise<{ scenarios: ChaosScenario[]; total: number; mode: string }> {
    const scenarios: ChaosScenario[] = [
      { id: "s01", title: "Late AIS burst (60 s past watermark)", seed: 42, proves: ["pillar-1"] },
      { id: "s02", title: "Exact duplicate payload", seed: 43, proves: ["pillar-2"] },
      { id: "s03", title: "ID collision (same event_id, different payload)", seed: 44, proves: ["pillar-2"] },
      { id: "s04", title: "Oracle parity — full replay", seed: 45, proves: ["pillar-3"] },
      { id: "s05", title: "Tenant isolation check", seed: 46, proves: ["pillar-1", "pillar-2"] },
      { id: "s06", title: "Clock skew ±30 s", seed: 47, proves: ["pillar-1", "pillar-3"] },
    ];
    return { scenarios, total: scenarios.length, mode: "duckdb-wasm" };
  }

  async tenants(): Promise<{ tenants: Tenant[]; total: number; enforcement: string; mode: string }> {
    const tenants: Tenant[] = [
      { tenant_id: "t-bank-alpha", display_name: "Alpha Maritime Bank", kind: "bank" },
      { tenant_id: "t-insurer-beta", display_name: "Beta P&I Club", kind: "insurer" },
      { tenant_id: "t-regulator-gamma", display_name: "Gamma Port Authority", kind: "regulator" },
    ];
    return { tenants, total: tenants.length, enforcement: "rls+opa", mode: "duckdb-wasm" };
  }

  async timeMachine(validMs: number, systemMs: number): Promise<TimeMachineResponse> {
    const conn = await getDb();
    const result = await conn.query(`
      SELECT * FROM designations
      WHERE valid_from_ms <= ${validMs} AND system_from_ms <= ${systemMs}
    `);
    const rows = arrowToObjects(result);
    return {
      valid_ts_ms: validMs,
      system_ts_ms: systemMs,
      designations: rows,
      total: rows.length,
      note: "DuckDB-WASM offline query over synthetic seed data",
      mode: "duckdb-wasm",
    };
  }

  async finopsGuard(): Promise<FinOpsResponse> {
    return { violations: [], total: 0, mode: "duckdb-wasm" };
  }

  async proofReceipts(): Promise<ProofReceiptsResponse> {
    return {
      receipts: [
        {
          scenario: "s01-s06",
          ok: true,
          pillar_1: "PASS — 0 unaccounted",
          pillar_2: "PASS — 0 duplicate effects",
          pillar_3: "PASS — oracle parity",
          timestamp: new Date().toISOString(),
          label: "SYNTHETIC",
        },
      ],
      total: 1,
      mode: "duckdb-wasm",
    };
  }
}
