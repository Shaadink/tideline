/** Shared types for the control tower. */

export interface FleetFeature {
  type: "Feature";
  geometry: { type: "Point"; coordinates: [number, number] } | null;
  properties: {
    vessel_key: string;
    name: string;
    mmsi: number | null;
    imo: number | null;
    flag: string;
    open_findings: number;
    max_severity: string;
    score: number | null;
  };
}

export interface FleetResponse {
  type: "FeatureCollection";
  features: FleetFeature[];
  mode: string;
  total: number;
}

export interface ChaosScenario {
  id: string;
  title: string;
  seed: number;
  proves: string[];
}

export interface ChaosRunStatus {
  run_id: string;
  scenario: string;
  status: "running" | "completed" | "failed";
  receipt?: Record<string, unknown>;
  error?: string;
  mode: string;
}

export interface Tenant {
  tenant_id: string;
  display_name: string;
  kind: string;
}

export interface TimeMachineResponse {
  valid_ts_ms: number;
  system_ts_ms: number;
  designations: unknown[];
  total: number;
  note?: string;
  mode: string;
}

export interface FinOpsResponse {
  violations: Array<{ code: string; file: string; detail: string }>;
  total: number;
  mode: string;
}

export interface ProofReceiptsResponse {
  receipts: Array<Record<string, unknown>>;
  total: number;
  mode: string;
}

/** The data source the control tower reads from: either the live API or DuckDB-WASM. */
export interface DataSource {
  fleet(): Promise<FleetResponse>;
  scenarios(): Promise<{ scenarios: ChaosScenario[]; total: number; mode: string }>;
  tenants(): Promise<{ tenants: Tenant[]; total: number; enforcement: string; mode: string }>;
  timeMachine(validMs: number, systemMs: number): Promise<TimeMachineResponse>;
  finopsGuard(): Promise<FinOpsResponse>;
  proofReceipts(): Promise<ProofReceiptsResponse>;
}
