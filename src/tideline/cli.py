"""TIDELINE command line.

The commands the Makefile already promises: run a chaos scenario with its three-pillar proof,
print the latest proof receipts, and rebuild the oracle and compare it with the pipeline.

Everything here is a thin shell over the library. The CLI chooses directories, prints results and
sets an exit code; it holds no rules of its own, so ``make chaos S=s04`` and a test calling
``run_scenario`` prove exactly the same thing.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Annotated

import typer

from tideline.chaos.generator import available_scenarios, load_scenario
from tideline.chaos.runner import run_scenario
from tideline.common.config import get_settings
from tideline.common.errors import TidelineError
from tideline.oracle.batch_oracle import build_oracle
from tideline.oracle.pillars import prove
from tideline.oracle.receipts import (
    build_receipt,
    read_receipts,
    receipt_dir,
    render_receipts,
    write_receipt,
)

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
    """Entry point for ``python -m tideline.cli``."""
    app()


if __name__ == "__main__":
    main()
