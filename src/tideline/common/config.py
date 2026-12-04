"""Configuration, loaded only from the environment or a ``.env`` file.

No secret is ever a literal in code (coding standards, feature S4). Every setting has a safe
local default so the test suite needs no environment at all, and the lane policy derived from
these settings is the single source of truth for architecture rule 1.
"""

from __future__ import annotations

import functools
import os
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import Field, SecretStr, computed_field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from tideline.common.errors import ConfigError

#: The dotenv read when nothing says otherwise. ``TIDELINE_ENV_FILE`` overrides it, which is
#: how the test suite keeps off a developer's real configuration (D-118).
DEFAULT_ENV_FILE: Final[str] = ".env"

Environment = Literal["local", "test", "staging", "azure", "databricks"]


class LanePolicy(BaseSettings):
    """The watermark and lane admission policy (architecture rule 1, ADR 0001).

    ``L`` is the allowed lateness. A delivery is HOT when
    ``received_ts - event_ts <= L - 2 * trigger``; otherwise it is DEFERRED. The two-trigger
    margin exists because a record landing at exactly ``L`` can still be dropped between two
    micro-batches.
    """

    model_config = SettingsConfigDict(env_prefix="TIDELINE_", extra="ignore")

    lateness_minutes: Annotated[int, Field(ge=1, le=1440)] = 15
    trigger_seconds: Annotated[int, Field(ge=1, le=600)] = 30
    #: Explicit HOT-lane threshold. Checked against the derived value so a mis-set .env is caught.
    hot_lane_minutes: Annotated[int, Field(ge=1, le=1440)] = 14

    @computed_field  # type: ignore[prop-decorator]
    @property
    def lateness_ms(self) -> int:
        """Allowed lateness ``L`` in milliseconds."""
        return self.lateness_minutes * 60_000

    @computed_field  # type: ignore[prop-decorator]
    @property
    def trigger_ms(self) -> int:
        """Micro-batch trigger interval in milliseconds."""
        return self.trigger_seconds * 1_000

    @computed_field  # type: ignore[prop-decorator]
    @property
    def hot_lane_threshold_ms(self) -> int:
        """``L - 2 * trigger``: the largest delay still admitted to the HOT lane."""
        return self.lateness_ms - 2 * self.trigger_ms

    def validate_consistency(self) -> None:
        """Check the configured HOT threshold matches the derived one.

        Raises:
            ConfigError: when ``hot_lane_minutes`` disagrees with ``L - 2 * trigger``, or when the
                margin leaves no room for the HOT lane at all.
        """
        if self.hot_lane_threshold_ms <= 0:
            raise ConfigError(
                "trigger interval is too large for the allowed lateness: no HOT lane would exist",
                lateness_minutes=self.lateness_minutes,
                trigger_seconds=self.trigger_seconds,
            )
        derived_minutes = self.hot_lane_threshold_ms / 60_000
        if abs(derived_minutes - self.hot_lane_minutes) > 1e-9:
            raise ConfigError(
                "TIDELINE_HOT_LANE_MINUTES disagrees with L - 2*trigger; fix .env rather than "
                "letting two lane policies exist",
                configured=self.hot_lane_minutes,
                derived=derived_minutes,
            )


class Settings(BaseSettings):
    """All TIDELINE configuration. Instantiate through :func:`get_settings`."""

    # ``TIDELINE_ENV_FILE`` names the dotenv to read, defaulting to the repository's own. The
    # test suite points it at a file that does not exist, because a suite that reads whatever
    # ``.env`` a developer happens to have is a suite whose result depends on that machine. It
    # took a real credential landing in ``.env`` for that to show: a test asserting "no token is
    # configured" started failing, which is the mild version of what this prevents (D-118).
    model_config = SettingsConfigDict(
        env_prefix="TIDELINE_",
        env_file=DEFAULT_ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    env: Environment = "local"
    seed: int = 20261202
    data_dir: Path = Path("./data")
    service_name: str = "tideline"

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = True

    # --- streaming transport ---
    kafka_bootstrap: str = "localhost:19092"
    kafka_security_protocol: Literal["PLAINTEXT", "SASL_SSL", "SSL", "SASL_PLAINTEXT"] = "PLAINTEXT"
    kafka_sasl_mechanism: str = ""
    kafka_sasl_username: str = ""
    kafka_sasl_password: SecretStr = SecretStr("")
    topic_ais_raw: str = "tideline.ais.raw.v1"
    topic_ais_deferred: str = "tideline.ais.deferred.v1"
    topic_ais_quarantine: str = "tideline.ais.quarantine.v1"
    topic_sanctions: str = "tideline.sanctions.assertion.v1"
    topic_alerts: str = "tideline.alerts.v1"
    topic_audit: str = "tideline.audit.v1"

    # --- object storage ---
    # SeaweedFS S3 gateway, not MinIO (D-094): MinIO's images stopped being pullable without a
    # login. The endpoint is a setting, so the cloud run points at ADLS instead.
    s3_endpoint: str = "http://localhost:8333"
    s3_region: str = "us-east-1"
    s3_access_key: str = "tideline"
    s3_secret_key: SecretStr = SecretStr("tideline-dev-secret")
    s3_bucket_lake: str = "tideline-lake"
    s3_bucket_evidence: str = "tideline-evidence"
    s3_bucket_quarantine: str = "tideline-quarantine"
    s3_bucket_proof: str = "tideline-proof"

    # --- postgres ---
    pg_host: str = "localhost"
    pg_port: int = 5432
    pg_db: str = "tideline"
    pg_user: str = "tideline"
    pg_password: SecretStr = SecretStr("tideline-dev-secret")
    pg_app_user: str = "tideline_app"
    pg_app_password: SecretStr = SecretStr("tideline-app-dev-secret")

    valkey_url: str = "redis://localhost:6379/0"
    duckdb_path: Path = Path("./data/oracle/tideline_oracle.duckdb")

    # --- identity and policy ---
    oidc_issuer: str = "http://localhost:8081/realms/tideline"
    oidc_client_id: str = "tideline-api"
    oidc_client_secret: SecretStr = SecretStr("")
    oidc_audience: str = "tideline-api"
    opa_url: str = "http://localhost:8181"
    auth_mode: Literal["oidc", "static", "disabled"] = "oidc"

    # --- api ---
    api_host: str = "0.0.0.0"  # noqa: S104 - bound inside a container, fronted by Traefik
    api_port: int = 8000
    api_base_url: str = "http://localhost:8000"
    api_rate_limit_per_minute: int = 600
    webhook_signing_secret: SecretStr = SecretStr("change-me-dev-only")
    webhook_max_attempts: int = 6

    # --- crypto ---
    master_key_provider: Literal["local", "openbao", "keyvault"] = "local"
    master_key_b64: SecretStr = SecretStr("")
    evidence_signing_key_path: Path = Path("./data/keys/evidence_ed25519.pem")
    tenant_pseudonym_salt: SecretStr = SecretStr("dev-salt-change-me")

    # --- feeds ---
    digitraffic_http: str = "https://meri.digitraffic.fi/api/ais/v1/locations"
    digitraffic_ws: str = "wss://meri.digitraffic.fi:443/mqtt"
    kystverket_url: str = "https://historic.ais.barentswatch.no"
    aisstream_ws: str = "wss://stream.aisstream.io/v0/stream"
    aisstream_api_key: SecretStr = SecretStr("")
    aishub_url: str = ""
    aishub_username: str = ""

    # --- reference data ---
    ofac_sdn_url: str = (
        "https://sanctionslistservice.ofac.treas.gov/api/PublicationPreview/exports/SDN.XML"
    )
    # CONSOLIDATED.XML, not CONS.XML: CONS.XML answers 200 with a zero-byte body, which no
    # status check catches. The classic sdnList schema, not CONS_ADVANCED.XML: the advanced
    # export is a different schema, and the adapter that exists reads the classic one (D-113).
    ofac_cons_url: str = "https://sanctionslistservice.ofac.treas.gov/api/PublicationPreview/exports/CONSOLIDATED.XML"
    # The FCDO UK Sanctions List, which from 28 January 2026 is the only UK source: OFSI's
    # consolidated list was retired and its storage account now refuses public access (D-109).
    uk_sanctions_url: str = "https://sanctionslist.fcdo.gov.uk/docs/UK-Sanctions-List.csv"
    # The EU FSF download refuses an anonymous request: it needs ?token=<portal user id>, which
    # means an account on the EU FSF portal. That is the owner's credential, not this build's, so
    # the URL stays as published and the adapter stays unfetched until a token is configured
    # (D-114, LIMITATIONS).
    eu_sanctions_url: str = (
        "https://webgate.ec.europa.eu/fsd/fsf/public/files/xmlFullSanctionsList_1_1/content"
    )
    #: Token for ``eu_sanctions_url``. Empty means the EU list cannot be downloaded (D-114).
    eu_sanctions_token: SecretStr = SecretStr("")
    un_sanctions_url: str = "https://scsanctions.un.org/resources/xml/en/consolidated.xml"
    wikidata_sparql: str = "https://query.wikidata.org/sparql"
    # Free marine model output, no key and no registration; attribution required (see
    # licences.LICENCES["cc-by-4.0"]). Used only to decide whether slow steaming was weather.
    open_meteo_marine_url: str = "https://marine-api.open-meteo.com/v1/marine"

    # --- observability ---
    otel_endpoint: str = "http://localhost:4317"
    otel_enabled: bool = False
    metrics_port: int = 9464

    # --- ml / copilot ---
    mlflow_uri: str = "http://localhost:5000"
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:3b-instruct"
    copilot_enabled: bool = False

    # --- lane policy ---
    lateness_minutes: Annotated[int, Field(ge=1, le=1440)] = 15
    trigger_seconds: Annotated[int, Field(ge=1, le=600)] = 30
    hot_lane_minutes: Annotated[int, Field(ge=1, le=1440)] = 14

    @field_validator("data_dir", "duckdb_path", "evidence_signing_key_path", mode="after")
    @classmethod
    def _expand(cls, value: Path) -> Path:
        """Expand ``~`` so a home-relative path works on every platform."""
        return value.expanduser()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def lanes(self) -> LanePolicy:
        """The validated lane policy derived from these settings."""
        policy = LanePolicy(
            lateness_minutes=self.lateness_minutes,
            trigger_seconds=self.trigger_seconds,
            hot_lane_minutes=self.hot_lane_minutes,
        )
        policy.validate_consistency()
        return policy

    @property
    def is_production_like(self) -> bool:
        """True in environments where development defaults must not be used."""
        return self.env in ("staging", "azure", "databricks")

    def postgres_dsn(self, *, as_app: bool = True) -> str:
        """Return a libpq DSN.

        Args:
            as_app: connect as the application role (``NOBYPASSRLS``), which is what every
                request path must use so row-level security is always in force. Pass False only
                for migrations and bootstrap.
        """
        user = self.pg_app_user if as_app else self.pg_user
        password = (self.pg_app_password if as_app else self.pg_password).get_secret_value()
        return f"postgresql://{user}:{password}@{self.pg_host}:{self.pg_port}/{self.pg_db}"

    def path_in_data(self, *parts: str) -> Path:
        """Return a path under the configured data directory, creating parents on demand."""
        target = self.data_dir.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def assert_no_dev_secrets(self) -> None:
        """Fail fast if a production-like environment still holds a development secret.

        Raises:
            ConfigError: listing every setting that still carries a local default.
        """
        if not self.is_production_like:
            return
        offenders: list[str] = []
        checks: dict[str, str] = {
            "pg_password": self.pg_password.get_secret_value(),
            "pg_app_password": self.pg_app_password.get_secret_value(),
            "webhook_signing_secret": self.webhook_signing_secret.get_secret_value(),
            "tenant_pseudonym_salt": self.tenant_pseudonym_salt.get_secret_value(),
            "s3_secret_key": self.s3_secret_key.get_secret_value(),
        }
        for name, value in checks.items():
            if not value or "dev" in value.lower() or "change-me" in value.lower():
                offenders.append(name)
        if self.master_key_provider == "local":
            offenders.append("master_key_provider (must be openbao or keyvault)")
        if offenders:
            raise ConfigError(
                "development secrets are still configured in a production-like environment",
                env=self.env,
                offenders=offenders,
            )


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, loaded once.

    Tests clear the cache through :func:`reset_settings` after changing the environment.
    """
    # The dotenv is resolved here rather than in ``model_config``, which is evaluated once at
    # import and so cannot see an environment a test sets up afterwards (D-118).
    settings = Settings(_env_file=os.environ.get("TIDELINE_ENV_FILE", DEFAULT_ENV_FILE))
    settings.lanes.validate_consistency()
    return settings


def reset_settings() -> None:
    """Clear the settings cache. Used by tests and by the CLI after loading a profile."""
    get_settings.cache_clear()
