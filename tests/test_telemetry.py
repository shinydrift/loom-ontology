"""What a server says about itself, and that none of it is data."""

from __future__ import annotations

import json
import threading

import pytest

from loom.config import load_config
from loom.errors import Diagnostics
from loom.mcp.server import LoomMCPServer
from loom.mcp.telemetry import Readiness, Telemetry


def config(tmp_path, mcp):
    path = tmp_path / "loom.yaml"
    path.write_text(f"catalogs: {{ c: {{ type: iceberg-rest, uri: 'http://x' }} }}\nmcp: {mcp}\n")
    diag = Diagnostics()
    return load_config(path, diag).mcp, [e.message for e in diag.errors], [w.message for w in diag.warnings]


# ---- the config ------------------------------------------------------------------


def test_the_request_log_is_on_over_http_and_off_over_a_pipe(tmp_path):
    assert config(tmp_path, "{ transport: http }")[0].logs_requests
    assert not config(tmp_path, "{ transport: stdio }")[0].logs_requests
    assert config(tmp_path, "{ transport: stdio, request_log: true }")[0].logs_requests
    assert not config(tmp_path, "{ transport: http, request_log: false }")[0].logs_requests


def test_events_are_off_unless_asked_for_and_need_no_http(tmp_path):
    assert not config(tmp_path, "{ transport: http }")[0].events
    mcp, errors, _ = config(tmp_path, "{ transport: stdio, events: true }")
    assert mcp.events and not errors


@pytest.mark.parametrize(
    ("mcp", "says"),
    [
        ("{ transport: http, metrics: 1 }", "'mcp.metrics' must be true or false"),
        ("{ transport: http, events: 1 }", "'mcp.events' must be true or false"),
        ("{ transport: stdio, metrics: true }", "mcp.metrics set but transport is 'stdio'"),
        ("{ transport: http, path: /healthz }", "Loom answers itself"),
    ],
)
def test_a_setting_that_cannot_work_is_refused(tmp_path, mcp, says):
    assert any(says in e for e in config(tmp_path, mcp)[1])


def test_an_open_port_with_no_login_is_warned_about_and_still_starts(tmp_path):
    public = "transport: http, host: 0.0.0.0, allowed_hosts: [x]"
    _, errors, [warning] = config(tmp_path, f"{{ {public} }}")
    assert not errors and "anyone who can reach port 8000 can read everything" in warning
    auth = "auth: { issuer: 'https://i', audience: a, jwks_uri: 'https://i/k' }"
    assert config(tmp_path, f"{{ {public}, {auth} }}")[1:] == ([], [])
    assert config(tmp_path, "{ transport: http }")[2] == []


# ---- calls -----------------------------------------------------------------------


@pytest.fixture
def served(seeded):
    pytest.importorskip("duckdb", reason="needs the [duckdb] extra")
    from dataclasses import replace

    from loom.mcp.server import build_server

    _, ontology, cfg = seeded
    server, _ = build_server(ontology, replace(cfg, mcp=replace(cfg.mcp, writes=True)))
    lines: list[str] = []
    server.telemetry = Telemetry(log=True, write=lines.append)
    return server, lines


def test_every_way_a_call_can_end_is_told_apart_and_no_data_is_logged(served, monkeypatch):
    server, lines = served
    server.call("get_customer", {"key": "c1"})
    server.call("get_customer", {"nope": "secret-argument"})
    server.call("run_upgrade_tier", {"parameters": {"customer": "c3", "newTier": "gold"}})
    server.call("run_upgrade_tier", {"parameters": {"customer": "c3", "newTier": "gold"}})
    server.call("secret-tool-name", {})

    def broken(_arguments):
        raise RuntimeError("disk on fire")

    object.__setattr__(server.tools["list_order"], "handler", broken)
    assert server.call("list_order", {}) == ("RuntimeError: disk on fire", True)

    events = [json.loads(line) for line in lines]
    assert [(e["tool"], e["outcome"]) for e in events] == [
        ("get_customer", "ok"),
        ("get_customer", "error"),
        ("run_upgrade_tier", "applied"),
        ("run_upgrade_tier", "refused"),
        ("unknown", "error"),
        ("list_order", "crashed"),
    ]
    assert events[-1]["error"] == "RuntimeError: disk on fire"
    for held in ("secret", "c1", "c3", "Ada"):
        assert not any(held in line for line in lines)


def test_metrics_add_up(served):
    server, _ = served
    for _ in range(3):
        server.call("get_customer", {"key": "c1"})
    server.telemetry.rejected(401)
    text = server.telemetry.metrics("9.9")
    for line in (
        'loom_info{version="9.9"} 1',
        "loom_calls_in_progress 0",
        'loom_calls_total{tool="get_customer",outcome="ok"} 3',
        'loom_call_seconds_bucket{tool="get_customer",le="+Inf"} 3',
        'loom_call_seconds_count{tool="get_customer"} 3',
        'loom_http_rejected_total{status="401"} 1',
    ):
        assert line in text.splitlines()


def test_counting_survives_threads():
    telemetry = Telemetry()

    def work():
        for _ in range(200):
            with telemetry.call("t") as seen:
                seen["outcome"] = "ok"

    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert 'loom_calls_total{tool="t",outcome="ok"} 1600' in telemetry.metrics("x")


# ---- readiness -------------------------------------------------------------------


def test_readiness_is_asked_once_in_a_while_and_says_why_only_to_the_operator(monkeypatch):
    asked, lines, clock = [], [], [100.0]
    monkeypatch.setattr("loom.mcp.telemetry.time.monotonic", lambda: clock[0])
    broken = [True]

    def check():
        asked.append(1)
        if broken[0]:
            raise RuntimeError("no route to catalog")

    readiness = Readiness(check, Telemetry(log=True, write=lines.append))
    assert not readiness.ask() and not readiness.ask()
    assert len(asked) == 1 and "no route to catalog" in lines[0]
    broken[0] = False
    clock[0] += 6
    assert readiness.ask() and readiness.ask() and len(asked) == 2


def test_a_hanging_catalog_is_waited_on_by_one_caller():
    entered, release = threading.Event(), threading.Event()

    def check():
        entered.set()
        release.wait(5)

    readiness = Readiness(check, Telemetry())
    first = threading.Thread(target=readiness.ask)
    first.start()
    entered.wait(5)
    assert readiness.ask() is False  # at once, not after five seconds
    release.set()
    first.join()
    assert readiness.ask() is True


def test_a_server_built_by_hand_is_silent(capsys):
    LoomMCPServer(tools={}).call("x", {})
    assert capsys.readouterr().err == ""
