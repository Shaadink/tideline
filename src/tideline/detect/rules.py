"""The versioned rule set every detector reads (feature M3).

One file holds every threshold, and every finding carries the ``rule_version`` that produced it.
That matters more than it looks: an alert id is derived from the hull, the window and the rule
version, so two findings with the same id must mean the same thing for ever. Changing a threshold
without changing the version would quietly rewrite history, and a re-run would MERGE a different
judgement onto an old id. :func:`load_rules` therefore refuses a rule set whose version it has
already seen with different content.

Nothing here reads a clock, a database or the environment. The rules are data, validated at the
boundary like every other input, and a detector that wants a number asks the rule set for it
rather than carrying a default of its own.
"""

from __future__ import annotations

import functools
from collections.abc import Mapping
from importlib import resources
from pathlib import Path
from typing import Annotated, Any, Final

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from tideline.common.errors import ConfigError
from tideline.common.hashing import digest_of_mapping
from tideline.common.timeutil import MS_PER_HOUR, MS_PER_MINUTE, MS_PER_SECOND

#: The bundled rule file.
RULES_FILE: Final[str] = "rules.yaml"

#: Where the bundled rule file lives.
RULES_PATH: Final[Path] = Path(__file__).resolve().parent / RULES_FILE

NonNegativeFloat = Annotated[float, Field(ge=0.0)]
PositiveFloat = Annotated[float, Field(gt=0.0)]
PositiveInt = Annotated[int, Field(gt=0)]


class RuleModel(BaseModel):
    """Base for every rule block: strict, frozen, and no silent extras.

    ``extra="forbid"`` is the point of the class. A misspelt threshold that is silently ignored
    would leave the detector running on its default while the file says otherwise, and the only
    symptom would be alerts nobody can explain.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)


class DarkGapSeverity(RuleModel):
    """How far past its threshold a gap has to run to be graded up."""

    high_multiple: PositiveFloat = 3.0
    medium_multiple: PositiveFloat = 1.5

    @model_validator(mode="after")
    def _ordered(self) -> DarkGapSeverity:
        """Check high is stricter than medium."""
        if self.high_multiple <= self.medium_multiple:
            raise ValueError("high_multiple must exceed medium_multiple")
        return self


class DarkGapRules(RuleModel):
    """When silence becomes a finding."""

    risk_corridor_hours: PositiveFloat = 2.0
    open_sea_hours: PositiveFloat = 4.0
    moored_hours: PositiveFloat = 6.0
    min_reportable_minutes: PositiveInt = 10
    provider_outage_grace_minutes: PositiveInt = 15
    severity: DarkGapSeverity = DarkGapSeverity()

    @model_validator(mode="after")
    def _ordered(self) -> DarkGapRules:
        """Check the thresholds rise from corridor to open sea to moored."""
        if not self.risk_corridor_hours <= self.open_sea_hours <= self.moored_hours:
            raise ValueError(
                "dark-gap thresholds must not decrease from risk corridor to open sea to moored"
            )
        if self.min_reportable_minutes * MS_PER_MINUTE >= self.risk_corridor_hours * MS_PER_HOUR:
            raise ValueError("min_reportable_minutes must be shorter than the strictest threshold")
        return self

    @property
    def min_reportable_ms(self) -> int:
        """The shortest gap worth reporting, in milliseconds."""
        return self.min_reportable_minutes * MS_PER_MINUTE

    @property
    def provider_outage_grace_ms(self) -> int:
        """How close to a known outage a gap may start and still be blamed on the provider."""
        return self.provider_outage_grace_minutes * MS_PER_MINUTE

    def threshold_ms(self, *, risk_corridor: bool = False, moored: bool = False) -> int:
        """Return the applicable gap threshold in milliseconds.

        A hull in a risk corridor is held to the strictest threshold even when moored: a tanker
        sitting still in the Danish Straits with its transmitter off is the case the corridor
        threshold exists for.
        """
        if risk_corridor:
            return int(self.risk_corridor_hours * MS_PER_HOUR)
        if moored:
            return int(self.moored_hours * MS_PER_HOUR)
        return int(self.open_sea_hours * MS_PER_HOUR)


class SpoofSeverity(RuleModel):
    """How far past the speed limit counts as high."""

    high_multiple: PositiveFloat = 2.0


class SpoofRules(RuleModel):
    """When a position cannot be where it says it is."""

    tanker_cargo_max_knots: PositiveFloat = 35.0
    other_max_knots: PositiveFloat = 50.0
    min_interval_seconds: PositiveInt = 60
    max_step_km: PositiveFloat = 400.0
    frozen_position_repeats: PositiveInt = 5
    severity: SpoofSeverity = SpoofSeverity()

    @property
    def min_interval_ms(self) -> int:
        """The shortest interval over which an implied speed is trusted."""
        return self.min_interval_seconds * MS_PER_SECOND

    def max_knots(self, ship_type: int | None) -> float:
        """Return the speed limit for a ship type.

        AIS ship types 70-79 are cargo and 80-89 are tankers: heavy hulls that cannot do 35 knots.
        Anything else, including an unknown type, gets the looser limit, because asserting the
        strict one against an unidentified hull would manufacture findings from missing data.
        """
        if ship_type is not None and 70 <= ship_type <= 89:
            return self.tanker_cargo_max_knots
        return self.other_max_knots


class IdentityRules(RuleModel):
    """When a change of identity is worth reporting."""

    coalesce_hours: PositiveFloat = 24.0
    min_attributes: PositiveInt = 1
    high_attribute_count: PositiveInt = 3
    watch_flags: tuple[str, ...] = ()
    at_sea_distance_km: PositiveFloat = 50.0

    @property
    def coalesce_ms(self) -> int:
        """How long changes are gathered into one finding."""
        return int(self.coalesce_hours * MS_PER_HOUR)

    @model_validator(mode="after")
    def _ordered(self) -> IdentityRules:
        """Check the escalation threshold is not below the reporting threshold."""
        if self.high_attribute_count < self.min_attributes:
            raise ValueError("high_attribute_count must be at least min_attributes")
        return self


class StsSeverity(RuleModel):
    """How long a transfer has to run to be graded up."""

    high_duration_minutes: PositiveInt = 180


class StsRules(RuleModel):
    """When two hulls are close enough, slow enough and long enough to be transferring."""

    h3_resolution: Annotated[int, Field(ge=0, le=15)] = 7
    bucket_minutes: PositiveInt = 15
    max_separation_m: PositiveFloat = 500.0
    max_speed_knots: PositiveFloat = 3.0
    min_duration_minutes: PositiveInt = 30
    exclude_in_port: bool = True
    exclude_in_anchorage: bool = True
    anchorage_exception_zone_kinds: tuple[str, ...] = ()
    severity: StsSeverity = StsSeverity()

    @property
    def bucket_ms(self) -> int:
        """The time bucket candidate pairs are grouped into."""
        return self.bucket_minutes * MS_PER_MINUTE

    @property
    def min_duration_ms(self) -> int:
        """The shortest contact worth reporting."""
        return self.min_duration_minutes * MS_PER_MINUTE

    @property
    def max_separation_km(self) -> float:
        """The separation limit in kilometres."""
        return self.max_separation_m / 1000.0


class DraughtSeverity(RuleModel):
    """How large a draught change counts as high."""

    high_change_m: PositiveFloat = 4.0


class DraughtRules(RuleModel):
    """When a reported draught change means cargo moved."""

    min_change_m: PositiveFloat = 1.5
    min_interval_hours: PositiveFloat = 1.0
    port_distance_km: PositiveFloat = 25.0
    implausible_change_m: PositiveFloat = 12.0
    severity: DraughtSeverity = DraughtSeverity()

    @property
    def min_interval_ms(self) -> int:
        """The shortest interval over which a change is attributed to a transfer."""
        return int(self.min_interval_hours * MS_PER_HOUR)

    @model_validator(mode="after")
    def _ordered(self) -> DraughtRules:
        """Check an implausible change is larger than a reportable one."""
        if self.implausible_change_m <= self.min_change_m:
            raise ValueError("implausible_change_m must exceed min_change_m")
        return self


class PortCallRules(RuleModel):
    """When a visit to a port is a call rather than a passage."""

    min_dwell_minutes: PositiveInt = 30
    arrival_speed_knots: PositiveFloat = 1.0
    departure_speed_knots: PositiveFloat = 3.0
    reentry_grace_minutes: PositiveInt = 120

    @property
    def min_dwell_ms(self) -> int:
        """The shortest stay that counts as a call."""
        return self.min_dwell_minutes * MS_PER_MINUTE

    @property
    def reentry_grace_ms(self) -> int:
        """How soon a return counts as the same call."""
        return self.reentry_grace_minutes * MS_PER_MINUTE


class ZoneRules(RuleModel):
    """When presence in a zone is itself the finding."""

    min_dwell_minutes: PositiveInt = 15
    always_report_kinds: tuple[str, ...] = ()
    boundary_grace_km: NonNegativeFloat = 10.0

    @property
    def min_dwell_ms(self) -> int:
        """The shortest presence worth reporting."""
        return self.min_dwell_minutes * MS_PER_MINUTE


class LoiterSeverity(RuleModel):
    """How long loitering has to run to be graded up."""

    high_duration_hours: PositiveFloat = 24.0


class LoiterRules(RuleModel):
    """When slow movement in one place becomes a finding."""

    max_speed_knots: PositiveFloat = 2.0
    min_duration_hours: PositiveFloat = 6.0
    max_radius_km: PositiveFloat = 10.0
    exclude_in_anchorage: bool = True
    exclude_in_port: bool = True
    severity: LoiterSeverity = LoiterSeverity()

    @property
    def min_duration_ms(self) -> int:
        """The shortest loiter worth reporting."""
        return int(self.min_duration_hours * MS_PER_HOUR)


class CloneSeverity(RuleModel):
    """How far apart two simultaneous positions have to be to be graded high."""

    high_separation_km: PositiveFloat = 500.0


class CloneRules(RuleModel):
    """When one MMSI is transmitting from two places."""

    simultaneous_window_minutes: PositiveInt = 10
    max_separation_km: PositiveFloat = 50.0
    impossible_speed_knots: PositiveFloat = 60.0
    severity: CloneSeverity = CloneSeverity()

    @property
    def simultaneous_window_ms(self) -> int:
        """How close in time two positions must be to be treated as simultaneous."""
        return self.simultaneous_window_minutes * MS_PER_MINUTE


class SarMatchRules(RuleModel):
    """How close a radar detection has to be to an AIS position to be the same vessel."""

    max_distance_km: PositiveFloat = 1.0
    max_time_difference_minutes: PositiveInt = 30

    @property
    def max_time_difference_ms(self) -> int:
        """The matching window in milliseconds."""
        return self.max_time_difference_minutes * MS_PER_MINUTE


class RuleSet(RuleModel):
    """Every detector threshold, and the version they are published under."""

    rule_version: str = Field(min_length=1)
    description: str = ""
    dark_gap: DarkGapRules = DarkGapRules()
    spoof: SpoofRules = SpoofRules()
    identity: IdentityRules = IdentityRules()
    sts: StsRules = StsRules()
    draught: DraughtRules = DraughtRules()
    port_call: PortCallRules = PortCallRules()
    zone: ZoneRules = ZoneRules()
    loiter: LoiterRules = LoiterRules()
    clone: CloneRules = CloneRules()
    sar_match: SarMatchRules = SarMatchRules()

    @model_validator(mode="after")
    def _version_shape(self) -> RuleSet:
        """Check the version reads as ``name/number``, so an ordering exists."""
        prefix, _, number = self.rule_version.partition("/")
        if not prefix or not number.isdigit():
            raise ValueError("rule_version must look like 'detect/1'")
        return self

    @property
    def version_number(self) -> int:
        """The numeric part of the version, for comparing two rule sets."""
        return int(self.rule_version.partition("/")[2])

    def digest(self) -> str:
        """A stable digest of every threshold in this rule set.

        Two rule sets with the same version must have the same digest. This is what makes that
        checkable rather than a matter of trust.
        """
        return digest_of_mapping(self.model_dump(mode="json"))

    def to_row(self) -> dict[str, Any]:
        """Return the row form stamped on findings and proof receipts."""
        return {"rule_version": self.rule_version, "rules_digest": self.digest()}


def parse_rules(document: Mapping[str, Any], *, source: str = "<memory>") -> RuleSet:
    """Validate a rule document.

    Raises:
        ConfigError: naming the source and the offending field.
    """
    try:
        return RuleSet.model_validate(dict(document))
    except Exception as exc:
        raise ConfigError("invalid detection rules", source=source, detail=str(exc)) from exc


def read_rules(path: str | Path) -> RuleSet:
    """Read and validate a rule file from disk.

    Raises:
        ConfigError: if the file is missing, unreadable or invalid.
    """
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError("detection rules file is unreadable", path=str(target)) from exc
    document = yaml.safe_load(text)
    if not isinstance(document, Mapping):
        raise ConfigError("detection rules file is not a mapping", path=str(target))
    return parse_rules(document, source=str(target))


def read_bundled_rules() -> RuleSet:
    """Read the rule file shipped with the package.

    Raises:
        ConfigError: if the bundled file is missing or invalid.
    """
    try:
        text = resources.files("tideline.detect").joinpath(RULES_FILE).read_text("utf-8")
    except (FileNotFoundError, ModuleNotFoundError) as exc:  # pragma: no cover - packaging error
        raise ConfigError("bundled detection rules are missing", file=RULES_FILE) from exc
    document = yaml.safe_load(text)
    if not isinstance(document, Mapping):
        raise ConfigError("bundled detection rules are not a mapping", file=RULES_FILE)
    return parse_rules(document, source=f"bundled:{RULES_FILE}")


@functools.lru_cache(maxsize=1)
def default_rules() -> RuleSet:
    """Return the bundled rule set, parsed once."""
    rules = read_bundled_rules()
    register_version(rules)
    return rules


def clear_rules_cache() -> None:
    """Forget the parsed rule set and every registered version. Used by tests."""
    default_rules.cache_clear()
    _SEEN_VERSIONS.clear()


#: Digest of every rule version this process has seen, so a silent edit cannot hide.
_SEEN_VERSIONS: dict[str, str] = {}


def register_version(rules: RuleSet) -> None:
    """Record a rule version's digest, refusing a second meaning for the same version.

    Raises:
        ConfigError: if this version has already been seen with different thresholds. An alert id
            is derived from the rule version, so two rule sets sharing a version would make two
            different judgements indistinguishable for ever.
    """
    digest = rules.digest()
    previous = _SEEN_VERSIONS.get(rules.rule_version)
    if previous is not None and previous != digest:
        raise ConfigError(
            "two different rule sets claim the same rule_version",
            rule_version=rules.rule_version,
            seen_digest=previous,
            new_digest=digest,
        )
    _SEEN_VERSIONS[rules.rule_version] = digest
