#!/usr/bin/env python3
"""Build the local Iceberg warehouse this example reads from, in the two stages it really has.

Run once, then serve:

    python examples/facilities/seed.py
    loom validate --physical examples/facilities/ontology
    loom serve examples/facilities/ontology

Two stages rather than retail's three, and the missing one is the interesting difference. Retail's
third stage adds two columns with something that is not Loom, to show what happens to columns the
ontology does not own (spec §2 rule 7). This example has no unmanaged columns on purpose: what it
is about is the **write plane** — five actions, and the question of which preconditions an action
can really enforce — so every column here is one an action may set.

1. **`bootstrap`** — `loom apply`, from nothing but the spec. Every column the ontology declares,
   created by Loom's own migration engine, and not one more.
2. **`load`** — `loom sequence seed`, which runs the declared `rooms`, `employees` and `bookings`
   loads from `data/manifest.yaml`. Checked against the declared types, one commit per table, and a
   row apiece in `_loom_meta.loads`.

Both stages are entirely Loom's, called as a library rather than shelled out, so what this script
does and what the two CLI commands do are the same code.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from loom.catalog import open_catalogs  # noqa: E402
from loom.config import find_config, load_config  # noqa: E402
from loom.errors import Diagnostics  # noqa: E402
from loom.ingest import build_sequences  # noqa: E402
from loom.migrate import apply_plan, diff_ontology, snapshot_spec  # noqa: E402
from loom.ontology import build  # noqa: E402

EXAMPLE_DIR = Path(__file__).resolve().parent

TABLES = ["facilities.rooms", "people.employees", "facilities.bookings"]


def bootstrap(ontology, catalogs) -> None:
    """Stage 1 — every table, from nothing but the spec, through Loom's own migration engine."""
    diag = Diagnostics()
    plan = diff_ontology(ontology, catalogs, diag)
    diag.raise_if_errors()
    result = apply_plan(plan, catalogs, snapshot_spec(str(EXAMPLE_DIR / "ontology")))
    if not result.ok:
        raise RuntimeError(f"the example's own spec did not apply: {result.status}")


def load(ontology, config, catalogs) -> None:
    """Stage 2 — the declared rows, through the declared loads, in the declared order."""
    runtime = build_sequences(ontology, config, catalogs)
    result = runtime.run("seed", EXAMPLE_DIR / "data" / "manifest.yaml", actor="seed.py")
    if not result.ok:
        stopped = result.stopped_at or "?"
        raise RuntimeError(
            f"the seed sequence stopped at '{stopped}' — {len(result.landed)} load(s) landed. "
            f"Loading the same drop twice is refused on purpose: a load's id is derived from the "
            f"file's bytes, so the same file through the same entry is one load. Delete "
            f".warehouse, or call seed(fresh=True)."
        )


def seed(example_dir: Path = EXAMPLE_DIR, fresh: bool = True):
    """Both stages, in order. Idempotent when `fresh` is set, and refuses to double-load
    otherwise — which is `derive_load_id` doing exactly what it exists for."""
    diag = Diagnostics()
    config_path = find_config(example_dir / "ontology")
    assert config_path is not None, f"no loom.yaml found near {example_dir}"
    config = load_config(config_path, diag)
    diag.raise_if_errors()
    assert config is not None

    warehouse_dir = Path(config.catalogs["local"].warehouse.removeprefix("file://"))
    if fresh and warehouse_dir.exists():
        shutil.rmtree(warehouse_dir)
    warehouse_dir.mkdir(parents=True, exist_ok=True)

    ontology, _ = build(example_dir / "ontology")
    catalogs = open_catalogs(config)

    bootstrap(ontology, catalogs)
    load(ontology, config, catalogs)
    return config, catalogs


def main() -> int:
    config, catalogs = seed()
    catalog = catalogs["local"]
    print(f"seeded {len(TABLES)} table(s) into {config.catalogs['local'].warehouse}")
    for table in TABLES:
        n = catalog.scan(table).num_rows
        print(f"  {table}: {n} row(s)")
    print("\n  Two of those bookings overlap: b3 and b4 are both in the Atrium on 2026-12-08,")
    print("  09:00-10:30 and 10:00-11:00. Nothing refused them, and nothing in the spec could —")
    print("  see the README on what an action's validation rules can and cannot see.")
    print("\n  r4 (Forge) is out of service, and r1-r3, r5 are held by nobody. Both are states the")
    print("  five actions below read as preconditions rather than decoration.")
    print("\nnext:")
    print("  loom validate --physical examples/facilities/ontology")
    print("  loom query Room examples/facilities/ontology --key r1")
    print("  loom query Room examples/facilities/ontology --key r1 --link bookings")
    print("\n  # the write plane: claim a room, then try to claim it from under somebody")
    print("  loom run holdRoom examples/facilities/ontology \\")
    print("      --param room=r1 --param employee=e1 --param until=2030-01-01T18:00:00Z")
    print("  loom run holdRoom examples/facilities/ontology \\")
    print("      --param room=r1 --param employee=e2 --param until=2030-01-01T19:00:00Z   # refused")
    print("  loom run holdRoom examples/facilities/ontology \\")
    print("      --param room=r4 --param employee=e1 --param until=2030-01-01T18:00:00Z   # refused")
    print("  loom run releaseRoom examples/facilities/ontology --param room=r1")
    print("\n  # and the pair that sequence each other")
    print("  loom run purgeBooking examples/facilities/ontology --param booking=b1   # refused")
    print("  loom run cancelBooking examples/facilities/ontology --param booking=b1")
    print("  loom run purgeBooking examples/facilities/ontology --param booking=b1")
    print("\n  loom serve examples/facilities/ontology    # 15 tools, 5 of them writes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
