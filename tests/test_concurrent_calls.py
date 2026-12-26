"""Several calls to one server at once: which may overlap, and that none of them mix.

The first half drives the SDK's own `tools/call` handler with made-up tools that wait for each
other, so whether two calls overlapped is a fact and not a matter of timing. The second half is the
state real calls share: the DuckDB engine, a local model, and who the caller is.
"""

import asyncio
import json
import sys
import threading
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from loom.config import DEFAULT_CONCURRENT_READS, load_config
from loom.embed.provider import LocalProvider
from loom.errors import Diagnostics
from loom.mcp.registry import ToolSpec
from loom.mcp.server import LoomMCPServer, build_mcp_server

WAIT = 10
"""Seconds before a tool gives up on the others. Only ever reached by a test that is failing."""


def _server(handlers: dict, concurrent_reads: int) -> LoomMCPServer:
    schema = {"type": "object", "properties": {}}
    return LoomMCPServer(
        tools={name: ToolSpec(name, name, schema, handler) for name, handler in handlers.items()},
        concurrent_reads=concurrent_reads,
    )


def _call_all(server: LoomMCPServer, names: list[str], before=lambda i: None) -> list[str]:
    """Send every call at once, as separate clients of one process would."""
    pytest.importorskip("mcp", reason="needs the [mcp] extra")
    from mcp.types import CallToolRequestParams

    handler = build_mcp_server(server).get_request_handler("tools/call").handler

    async def one(i, name):
        before(i)
        result = await handler(None, CallToolRequestParams(name=name, arguments={}))
        assert not result.is_error, result.content[0].text
        return json.loads(result.content[0].text)

    async def all_of_them():
        return await asyncio.gather(*(one(i, n) for i, n in enumerate(names)))

    return asyncio.run(all_of_them())


class _Counter:
    """A tool that records how many of itself were ever running together."""

    def __init__(self, pause: float = 0.02):
        self.pause, self.running, self.most, self.threads = pause, 0, 0, set()
        self.lock = threading.Lock()

    def __call__(self, _arguments):
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)
            self.threads.add(threading.get_ident())
        threading.Event().wait(self.pause)
        with self.lock:
            self.running -= 1
        return "ok"


# ---- which calls may overlap -----------------------------------------------------------


def test_reads_overlap():
    """Each of these waits for the other three, so the answer only exists if all four were running."""
    together = threading.Barrier(4)
    server = _server({"get_a": lambda _: together.wait(WAIT) >= 0}, concurrent_reads=4)
    assert _call_all(server, ["get_a"] * 4) == [True] * 4


def test_no_more_reads_overlap_than_the_deployment_allows():
    read = _Counter()
    _call_all(_server({"get_a": read}, concurrent_reads=3), ["get_a"] * 12)
    assert read.most <= 3


def test_changes_run_one_at_a_time():
    change = _Counter()
    _call_all(_server({"run_a": change}, concurrent_reads=4), ["run_a"] * 6)
    assert change.most == 1


def test_waiting_changes_do_not_take_a_reads_place():
    """More changes than there are read places, and the first will not finish until a read has."""
    read_done = threading.Event()

    def change(_):
        return read_done.wait(WAIT)

    def read(_):
        read_done.set()
        return True

    server = _server({"run_a": change, "get_a": read}, concurrent_reads=2)
    assert _call_all(server, ["run_a"] * 4 + ["get_a"]) == [True] * 5


def test_one_means_every_call_waits_its_turn_as_it_always_did():
    """Reads and changes both, and on the event loop's own thread rather than a worker."""
    either = _Counter()
    server = _server({"get_a": either, "run_a": either}, concurrent_reads=1)
    _call_all(server, ["get_a", "run_a"] * 4)
    assert either.most == 1
    assert either.threads == {threading.get_ident()}


# ---- what overlapping calls share --------------------------------------------------------


def test_each_overlapping_call_keeps_its_own_caller():
    """The caller is a context variable, and the work now happens on another thread."""
    pytest.importorskip("mcp", reason="needs the [mcp] extra")
    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
    from mcp.server.auth.provider import AccessToken

    from loom.auth import current_principal

    together = threading.Barrier(4)

    def who(_):
        together.wait(WAIT)
        return current_principal().subject

    def signed_in_as(i):
        token = AccessToken(
            token="t", client_id="c", scopes=[], subject=f"user-{i}", claims={"iss": "https://issuer"}
        )
        auth_context_var.set(AuthenticatedUser(token))

    server = _server({"get_a": who}, concurrent_reads=4)
    assert _call_all(server, ["get_a"] * 4, before=signed_in_as) == [f"user-{i}" for i in range(4)]


def test_overlapping_queries_never_answer_with_each_others_rows():
    """Every plan calls its table `t0`. Eight threads each ask for their own table under that name,
    over and over, and each must only ever see its own rows."""
    pytest.importorskip("duckdb", reason="needs the [duckdb] extra")
    pa = pytest.importorskip("pyarrow", reason="needs the [iceberg] extra")
    from loom.query.engine import CompiledQuery, ScanRequest
    from loom.query.engines.duckdb import DuckDBEngine

    class Catalog:
        def scan(self, table, columns=None, predicates=(), limit=None):
            return pa.table({"owner": [table] * 500})

    engine = DuckDBEngine(catalogs={"c": Catalog()})

    def ask(i):
        name = f"table{i % 8}"
        rows = engine.execute(
            CompiledQuery(
                sql='SELECT "t0"."owner" AS "owner" FROM "t0"',
                params=(),
                scans=(ScanRequest(alias="t0", catalog="c", table=name, columns=("owner",)),),
            )
        )
        return len(rows) == 500 and {r["owner"] for r in rows} == {name}

    with ThreadPoolExecutor(8) as pool:
        assert all(pool.map(ask, range(400)))


def test_two_first_searches_load_one_model(monkeypatch):
    loads = []

    class TextEmbedding:
        def __init__(self, model_name):
            loads.append(model_name)
            threading.Event().wait(0.05)

        def embed(self, texts):
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setitem(sys.modules, "fastembed", types.SimpleNamespace(TextEmbedding=TextEmbedding))
    provider = LocalProvider(model="m")
    with ThreadPoolExecutor(4) as pool:
        assert len(list(pool.map(provider.embed, [["a"]] * 4))) == 4
    assert loads == ["m"]


# ---- the setting ---------------------------------------------------------------------------


def _config(tmp_path: Path, mcp: str):
    path = tmp_path / "loom.yaml"
    path.write_text("catalogs:\n  c: { type: iceberg-rest, uri: http://x }\n" + mcp)
    diag = Diagnostics()
    return load_config(path, diag), diag


def test_the_default_and_a_declared_number(tmp_path):
    config, diag = _config(tmp_path, "")
    assert diag.errors == [] and config.mcp.concurrent_reads == DEFAULT_CONCURRENT_READS == 4
    config, diag = _config(tmp_path, "mcp: { concurrent_reads: 1 }\n")
    assert diag.errors == [] and config.mcp.concurrent_reads == 1


@pytest.mark.parametrize("value", ["0", "-1", "65", "yes", "'4'", "2.5"])
def test_a_number_of_reads_that_is_not_one_is_refused(tmp_path, value):
    config, diag = _config(tmp_path, f"mcp: {{ concurrent_reads: {value} }}\n")
    assert any("'mcp.concurrent_reads' must be an integer from 1 to 64" in e.message for e in diag.errors)
    assert config.mcp.concurrent_reads == DEFAULT_CONCURRENT_READS
