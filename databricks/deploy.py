"""Deploy TIDELINE notebooks and config to Databricks workspace.

Usage:
    export DATABRICKS_HOST=https://dbc-fd69dbcf-e53c.cloud.databricks.com
    export DATABRICKS_TOKEN=<your-pat>
    python databricks/deploy.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

try:
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.service.workspace import ImportFormat, Language
except ImportError:
    print("Install databricks-sdk: pip install databricks-sdk")
    sys.exit(1)

WORKSPACE_DIR = "/Shared/tideline"
NOTEBOOKS_DIR = Path(__file__).parent / "notebooks"
SEED_DIR = Path(__file__).parent.parent / "demo" / "seed_data"


def deploy() -> None:
    host = os.environ.get("DATABRICKS_HOST", "")
    token = os.environ.get("DATABRICKS_TOKEN", "")
    if not host or not token:
        print("Set DATABRICKS_HOST and DATABRICKS_TOKEN environment variables")
        sys.exit(1)

    w = WorkspaceClient(host=host, token=token)
    me = w.current_user.me()
    print(f"Connected as: {me.user_name}")

    # Create workspace directory
    w.workspace.mkdirs(WORKSPACE_DIR)
    print(f"Created directory: {WORKSPACE_DIR}")

    # Upload notebooks
    for nb_file in sorted(NOTEBOOKS_DIR.glob("*.py")):
        remote_path = f"{WORKSPACE_DIR}/{nb_file.stem}"
        content = nb_file.read_bytes()
        w.workspace.import_(
            path=remote_path,
            content=content,
            format=ImportFormat.SOURCE,
            language=Language.PYTHON,
            overwrite=True,
        )
        print(f"Uploaded: {nb_file.name} -> {remote_path}")

    # Upload seed data
    if SEED_DIR.exists():
        seed_ws_dir = f"{WORKSPACE_DIR}/seed_data"
        w.workspace.mkdirs(seed_ws_dir)
        for seed_file in SEED_DIR.glob("*.json"):
            remote_path = f"{seed_ws_dir}/{seed_file.name}"
            content = seed_file.read_bytes()
            w.workspace.import_(
                path=remote_path,
                content=content,
                format=ImportFormat.AUTO,
                overwrite=True,
            )
            print(f"Uploaded seed: {seed_file.name}")

    # Upload UC SQL scripts
    uc_dir = Path(__file__).parent / "uc"
    if uc_dir.exists():
        uc_ws_dir = f"{WORKSPACE_DIR}/uc"
        w.workspace.mkdirs(uc_ws_dir)
        for sql_file in uc_dir.glob("*.sql"):
            remote_path = f"{uc_ws_dir}/{sql_file.stem}"
            content = sql_file.read_bytes()
            w.workspace.import_(
                path=remote_path,
                content=content,
                format=ImportFormat.SOURCE,
                language=Language.SQL,
                overwrite=True,
            )
            print(f"Uploaded UC: {sql_file.name}")

    print(f"\nDone. Open {host}/#workspace{WORKSPACE_DIR} to run notebooks.")
    print("Run 00_setup_catalog first, then 01-04 in order.")


if __name__ == "__main__":
    deploy()
