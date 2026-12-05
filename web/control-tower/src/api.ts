/** API data source: reads from the live TIDELINE API via fetch. */
import type {
  DataSource,
  FinOpsResponse,
  FleetResponse,
  ProofReceiptsResponse,
  TimeMachineResponse,
} from "./types";
import type { ChaosScenario, Tenant } from "./types";

async function get<T>(path: string): Promise<T> {
  const response = await fetch(path);
  if (!response.ok) {
    throw new Error(`${path}: ${response.status} ${response.statusText}`);
  }
  return response.json() as Promise<T>;
}

export class ApiSource implements DataSource {
  fleet(): Promise<FleetResponse> {
    return get("/v1/control-tower/fleet");
  }

  scenarios(): Promise<{ scenarios: ChaosScenario[]; total: number; mode: string }> {
    return get("/v1/control-tower/chaos/scenarios");
  }

  tenants(): Promise<{ tenants: Tenant[]; total: number; enforcement: string; mode: string }> {
    return get("/v1/control-tower/tenants");
  }

  timeMachine(validMs: number, systemMs: number): Promise<TimeMachineResponse> {
    return get(
      `/v1/control-tower/time-machine?valid_ts_ms=${validMs}&system_ts_ms=${systemMs}`,
    );
  }

  finopsGuard(): Promise<FinOpsResponse> {
    return get("/v1/control-tower/finops/guard");
  }

  proofReceipts(): Promise<ProofReceiptsResponse> {
    return get("/v1/control-tower/proof/receipts");
  }
}
