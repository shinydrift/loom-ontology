"""`engine.options`: every one is applied, and one that would not be is refused."""

from __future__ import annotations

from dataclasses import replace

import pytest

from loom.config import EngineConfig, load_config, parse_size
from loom.errors import Diagnostics

pytest.importorskip("duckdb", reason="needs the [duckdb] extra")
pytest.importorskip("pyiceberg", reason="needs the [iceberg] extra")

from loom.catalog import ScanTooLarge, open_catalogs
from loom.query.engine import EngineError
from loom.query.engines.duckdb import DuckDBEngine
from loom.resolver import build_resolver


def errors(tmp_path, options):
    path = tmp_path / "loom.yaml"
    path.write_text(f"catalogs: {{ c: {{ type: iceberg-rest, uri: 'http://x' }} }}\nengine: {{ options: {options} }}\n")
    diag = Diagnostics()
    load_config(path, diag)
    return "\n".join(e.render() for e in diag.errors)


@pytest.mark.parametrize(
    ("text", "size"), [("512MB", 512_000_000), ("2GiB", 2 * 2**30), ("1.5 kb", 1500), ("1TB", 10**12)]
)
def test_a_size_has_a_unit(text, size):
    assert parse_size(text) == size


@pytest.mark.parametrize(
    ("options", "says"),
    [
        ("{ memory_limt: 1GB }", "did you mean 'memory_limit'"),
        ("{ memory_limit: 1000 }", "write it like 512MB"),
        ("{ max_scan: 0MB }", "not a size"),
        ("{ threads: 0 }", "positive integer"),
        ("{ threads: true }", "positive integer"),
        ("{ temp_directory: 5 }", "must be a path"),
        ("{ max_scan: 512MB, large_scans: 0 }", "'engine.options.large_scans' must be a positive integer"),
        ("{ large_scans: 2 }", "needs 'max_scan'"),
    ],
)
def test_an_option_that_could_not_be_applied_is_refused(tmp_path, options, says):
    assert says in errors(tmp_path, options)


def test_good_options_are_accepted(tmp_path):
    good = "{ max_scan: 512MB, large_scans: 2, memory_limit: 1GB, threads: 2, temp_directory: /tmp/x, max_temp_directory_size: 1GB }"
    assert errors(tmp_path, good) == ""


def test_duckdb_is_opened_with_them(tmp_path):
    engine = DuckDBEngine(
        catalogs={},
        options={
            "memory_limit": "1GiB", "threads": 2, "temp_directory": str(tmp_path), "max_scan": "1MB", "large_scans": 2
        },
    )
    names = ("memory_limit", "threads", "temp_directory")
    got = [engine._cursor().execute(f"SELECT current_setting('{n}')").fetchone()[0] for n in names]
    assert got == ["1.0 GiB", 2, str(tmp_path)]


def test_a_setting_duckdb_turns_down_names_the_option():
    with pytest.raises(EngineError, match="engine.options"):
        DuckDBEngine(catalogs={}, options={"memory_limit": "lots"})._cursor()


def limited(seeded, size):
    _, ontology, config = seeded
    return build_resolver(ontology, replace(config, engine=EngineConfig(options={"max_scan": size})))


def test_a_read_that_fits_answers_as_it_did(seeded):
    _, ontology, config = seeded
    free, held = build_resolver(ontology, config), limited(seeded, "10MB")
    assert held.list("Order") == free.list("Order")
    assert held.get("Customer", "c1") == free.get("Customer", "c1")


def test_a_read_that_does_not_fit_is_stopped_and_an_exact_filter_still_works(seeded):
    held = limited(seeded, "0.1KB")
    with pytest.raises(ScanTooLarge, match="max_scan"):
        held.list("Order")
    assert held.get("Order", "o1")["orderId"] == "o1"


def test_the_allowance_is_for_the_read_and_not_for_each_table(seeded):
    _, _, config = seeded
    catalog = open_catalogs(config)["local"]
    orders = catalog.scan("sales.orders", columns=["customer_id", "id", "total_amount", "created_at"]).nbytes
    held = limited(seeded, f"{(orders + 1) / 1000}KB")
    held.list("Order")
    with pytest.raises(ScanTooLarge):
        held.traverse("Customer", "c1", "orders")


def test_an_agent_is_told_in_words(seeded):
    from loom.mcp.server import LoomMCPServer

    text, is_error = LoomMCPServer.from_resolver(limited(seeded, "0.1KB")).call("list_order", {})
    assert is_error and text.startswith("this read was stopped")
