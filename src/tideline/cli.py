"""TIDELINE command line.

The commands the Makefile already promises: run a chaos scenario with its three-pillar proof,
print the latest proof receipts, and rebuild the oracle and compare it with the pipeline.

Everything here is a thin shell over the library. The CLI chooses directories, prints results and
sets an exit code; it holds no rules of its own, so ``make chaos S=s04`` and a test calling
``run_scenario`` prove exactly the same thing.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated

import typer

from tideline.chaos.generator import available_scenarios, load_scenario
from tideline.chaos.runner import run_scenario
from tideline.common.config import get_settings
from tideline.common.errors import TidelineError
from tideline.common.logging import configure_logging
from tideline.ingest.adapters import (
    ADAPTER_CLASSES,
    HistoricalAisAdapter,
    build_extractors,
    historical_sources,
    live_sources,
)
from tideline.ingest.envelope import RawDelivery
from tideline.ingest.live import DEFAULT_INTERVAL_SECONDS, LiveFeed
from tideline.oracle.batch_oracle import build_oracle
from tideline.oracle.pillars import prove
from tideline.oracle.receipts import (
    build_receipt,
    read_receipts,
    receipt_dir,
    render_receipts,
    write_receipt,
)
from tideline.streaming.pipeline import LivePipeline

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="TIDELINE maritime risk intelligence platform.",
)

ScenarioOption = Annotated[
    str, typer.Option("--scenario", "-s", help="Chaos scenario id, for example s04.")
]


@app.command()
def chaos(
    scenario: ScenarioOption = "s01",
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help="Where to write this run's artefacts.")
    ] = None,
    keep: Annotated[
        bool, typer.Option("--keep/--no-keep", help="Keep the run directory afterwards.")
    ] = True,
) -> None:
    """Run one chaos scenario and prove it with all three pillars."""
    settings = get_settings()
    root = (settings.data_dir / "chaos" if runs_dir is None else runs_dir) / scenario
    if root.exists():
        _clear(root)
    root.mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    try:
        run = run_scenario(scenario, root=root)
        with build_oracle(run.ledger) as oracle:
            oracle.load_observed(run.observed_tables())
            proof = prove(run, oracle=oracle)
        run.ledger.write(root / "truth")
    except TidelineError as exc:
        typer.secho(f"{scenario}: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    duration_ms = int((time.monotonic() - started) * 1000)
    receipt = build_receipt(run, proof, duration_ms=duration_ms)
    path = write_receipt(receipt, receipt_dir(settings.data_dir))
    typer.echo(receipt.render())
    typer.echo(f"receipt: {path}")
    if not keep:
        _clear(root)
    if not proof.ok:
        typer.secho(proof.summary(), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


@app.command()
def proof() -> None:
    """Print the latest proof receipts."""
    settings = get_settings()
    directory = receipt_dir(settings.data_dir)
    receipts = read_receipts(directory) if directory.is_dir() else []
    typer.echo(render_receipts(receipts))
    if receipts and not all(item.ok for item in receipts):
        raise typer.Exit(code=1)


@app.command()
def oracle(
    scenario: ScenarioOption = "s01",
    database: Annotated[
        Path | None,
        typer.Option("--database", help="Write the oracle to this DuckDB file instead of memory."),
    ] = None,
) -> None:
    """Rebuild the DuckDB oracle for a scenario and report every disagreement."""
    settings = get_settings()
    root = settings.data_dir / "chaos" / f"{scenario}-oracle"
    if root.exists():
        _clear(root)
    root.mkdir(parents=True, exist_ok=True)
    target = (
        database if database is not None else settings.duckdb_path.parent / f"{scenario}.duckdb"
    )

    run = run_scenario(scenario, root=root)
    with build_oracle(run.ledger, path=target) as engine:
        engine.load_observed(run.observed_tables())
        mismatches = engine.all_mismatches()
        typer.echo(f"oracle: {target}")
        for name, rows in mismatches.items():
            typer.echo(f"  {name}: {len(rows)} disagreement(s)")
            for row in rows[:5]:
                typer.echo(f"      {row}")
    if any(mismatches.values()):
        raise typer.Exit(code=1)


@app.command()
def scenarios() -> None:
    """List the bundled chaos scenarios."""
    for name in available_scenarios():
        spec = load_scenario(name)
        typer.echo(f"{name}  {spec.title}")
        for claim in spec.proves:
            typer.echo(f"      - {claim}")


SourceOption = Annotated[str, typer.Option("--source", help="Registered AIS source id.")]


def _pipeline(root: Path) -> LivePipeline:
    """Build a pipeline writing under *root*, with every source's extractor registered."""
    return LivePipeline(root=root, extractors=build_extractors(), keep_outcomes=False)


def _report(pipeline: LivePipeline, *, label: str) -> None:
    """Print what a run produced and where its receipt is."""
    receipt = pipeline.receipt
    typer.echo(f"{label}: {receipt.describe()}")
    codes = pipeline.codes_published()
    typer.echo(f"  codes in gold.vessel_alerts: {', '.join(codes) if codes else '(none)'}")
    typer.echo(f"  dark windows live: {len(pipeline.gold.live_windows())}")
    for disposition, count in sorted(receipt.dispositions.items()):
        typer.echo(f"  {disposition}: {count}")
    typer.echo(f"  receipt: {pipeline.write_receipt()}")


@app.command("ingest-live")
def ingest_live(
    source: SourceOption = "digitraffic",
    polls: Annotated[
        int, typer.Option("--polls", help="How many snapshots to poll before stopping.")
    ] = 4,
    interval: Annotated[
        float, typer.Option("--interval", help="Seconds between polls.")
    ] = DEFAULT_INTERVAL_SECONDS,
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help="Where to write Bronze and the receipt.")
    ] = None,
) -> None:
    """Poll a live AIS feed into Bronze, Silver and Gold.

    Bounded on purpose: it polls a fixed number of times and then verifies the run, so the command
    always ends with a proof rather than needing to be killed. A long-running ingest is this same
    loop with a larger count, which is what the deployed worker uses.
    """
    if source not in live_sources():
        typer.echo(
            f"'{source}' is not a live source. Available: {', '.join(live_sources())}", err=True
        )
        raise typer.Exit(code=2)
    if source != "digitraffic":
        # Honest refusal rather than a silent no-op: the other live sources are websocket or
        # credentialed feeds, and their pollers are not written yet.
        typer.echo(
            f"'{source}' is a stream, not an HTTP snapshot; only digitraffic polls today.",
            err=True,
        )
        raise typer.Exit(code=2)

    settings = get_settings()
    root = (settings.data_dir / "live" if runs_dir is None else runs_dir) / source
    if root.exists():
        _clear(root)
    root.mkdir(parents=True, exist_ok=True)

    pipeline = _pipeline(root)
    feed = LiveFeed(pipeline, interval_seconds=interval, keep_results=True)
    started = time.monotonic()
    try:
        feed.run(polls=polls)
    except TidelineError as exc:
        typer.echo(f"live ingest failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    failures = sum(1 for result in feed.results if not result.ok)
    typer.echo(f"polled {feed.polls} times in {time.monotonic() - started:.1f}s")
    if failures:
        typer.echo(f"  {failures} poll(s) failed and were recorded as provider outages")
    for window in feed.outages:
        typer.echo(f"  outage {window.from_ts_ms} -> {window.to_ts_ms}")
    _report(pipeline, label="live")


@app.command()
def replay(
    source: SourceOption = "dma",
    path: Annotated[Path | None, typer.Option("--path", help="Historical file to replay.")] = None,
    speed: Annotated[
        float,
        typer.Option(
            "--speed",
            help="Replay this many times faster than real time; 0 replays with no pacing.",
        ),
    ] = 1.0,
    batch_size: Annotated[
        int, typer.Option("--batch-size", help="Deliveries per micro-batch.")
    ] = 500,
    limit: Annotated[
        int, typer.Option("--limit", help="Stop after this many deliveries; 0 means all.")
    ] = 0,
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help="Where to write Bronze and the receipt.")
    ] = None,
) -> None:
    """Replay a historical AIS file through the same pipeline the live feed uses.

    The received timestamps come from event time plus the source's declared publication delay, so
    a replay reproduces the original lane decisions instead of marking a whole backfill DEFERRED
    (ADR 0001). That is what makes a replay comparable with a live run.
    """
    if source not in historical_sources():
        typer.echo(
            f"'{source}' is not a historical source. Available: {', '.join(historical_sources())}",
            err=True,
        )
        raise typer.Exit(code=2)
    if batch_size <= 0:
        typer.echo("--batch-size must be positive", err=True)
        raise typer.Exit(code=2)

    settings = get_settings()
    resolved = _replay_path(source, path, settings.data_dir)
    if resolved is None:
        typer.echo(
            f"no {source} file found. Download one and pass --path, or put it in "
            f"{settings.data_dir / 'replay' / source}. Nothing is downloaded for you: these "
            f"files are gigabytes and the licence terms are yours to accept.",
            err=True,
        )
        raise typer.Exit(code=2)

    adapter = ADAPTER_CLASSES[source]()
    if not isinstance(adapter, HistoricalAisAdapter):  # pragma: no cover - guarded above
        typer.echo(f"'{source}' cannot read files", err=True)
        raise typer.Exit(code=2)

    root = (settings.data_dir / "replay-runs" if runs_dir is None else runs_dir) / source
    if root.exists():
        _clear(root)
    root.mkdir(parents=True, exist_ok=True)

    pipeline = _pipeline(root)
    pacer = _Pacer(speed)
    typer.echo(f"replaying {resolved}")
    try:
        for batch in _batches(adapter.read_file(resolved), batch_size, limit):
            outcome = pipeline.offer(batch)
            pacer.wait(outcome.split.watermark_after_ms)
        pipeline.finish()
    except TidelineError as exc:
        typer.echo(f"replay failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    _report(pipeline, label="replay")


def _replay_path(source: str, given: Path | None, data_dir: Path) -> Path | None:
    """Return the file to replay, or None when there is nothing to read."""
    if given is not None:
        return given if given.is_file() else None
    candidates = sorted((data_dir / "replay" / source).glob("*"))
    return next((item for item in candidates if item.is_file()), None)


def _batches(
    deliveries: Iterator[RawDelivery], size: int, limit: int
) -> Iterator[list[RawDelivery]]:
    """Chunk a delivery stream into micro-batches, stopping at *limit*.

    Lazy on purpose: a DMA day file holds tens of millions of rows, and reading it into memory to
    count it would be a different program from the one that runs in production.
    """
    batch: list[RawDelivery] = []
    for seen, delivery in enumerate(deliveries, start=1):
        batch.append(delivery)
        if len(batch) >= size:
            yield batch
            batch = []
        if limit and seen >= limit:
            break
    if batch:
        yield batch


class _Pacer:
    """Sleeps so a replay advances at a chosen multiple of real time.

    Paces on the watermark rather than on a wall-clock budget, because the point of a paced replay
    is to watch the system behave as it would on the day, not to finish in a chosen time. A single
    sleep is capped, so a file with a six-hour hole in it does not strand the operator.
    """

    __slots__ = ("_cap", "_last_ms", "_speed")

    def __init__(self, speed: float, *, cap_seconds: float = 5.0) -> None:
        """Create a pacer for this speed multiplier."""
        self._speed = speed
        self._last_ms: int | None = None
        self._cap = cap_seconds

    def wait(self, watermark_ms: int) -> None:
        """Sleep for the event time elapsed since the last call, scaled by the speed."""
        previous = self._last_ms
        self._last_ms = watermark_ms
        if previous is None or self._speed <= 0:
            return
        advance = watermark_ms - previous
        if advance > 0:
            time.sleep(min(advance / 1000.0 / self._speed, self._cap))


def _clear(path: Path) -> None:
    """Remove a run directory and everything in it.

    Bronze refuses to overwrite a partition, which is exactly right in production and a nuisance
    for a command you run twice in a row, so each run starts from a clean directory of its own.
    """
    for child in sorted(path.rglob("*"), reverse=True):
        if child.is_file():
            child.unlink()
        else:
            child.rmdir()
    if path.exists():
        path.rmdir()


def main() -> None:
    """Entry point for ``python -m tideline.cli``.

    Logging is configured here rather than at import time: a library that configures the root
    logger when it is imported is a library that fights every program embedding it.
    """
    configure_logging()
    app()


if __name__ == "__main__":
    main()
