"""The served surface, held still for clients that pin it.

An MCP client may save the tool list once and tell its agents about that copy, and it may call a
handful of tools from its own code and unpack the envelopes by key. Both are reasonable, and both
break silently: a reworded description makes the saved copy a lie, and a renamed key is a
`KeyError` in somebody else's process. So this file asserts two things a new feature must not move.

**The tool list, byte for byte**, for a spec that did not ask for anything new. A feature that adds
tools does it for the types that opt in, and `surface/retail_tools.json` is what the shipped example
must keep generating without them. When a change to it is *meant*, regenerate the file with

    python tests/test_surface_compat.py

and say in the pull request what a pinned client has to do about it.

**The envelopes a client unpacks**, over a deployment shaped like the smallest real one: rows that
belong to a team, a caller whose token names the team, one create and one delete.
"""

from __future__ import annotations

import json
import textwrap
from dataclasses import replace
from pathlib import Path

import pytest

pytest.importorskip("pyiceberg", reason="needs the [iceberg] extra")
pytest.importorskip("duckdb", reason="needs the [duckdb] extra")

from loom import build  # noqa: E402
from loom.auth import Principal  # noqa: E402
from loom.config import find_config, load_config  # noqa: E402
from loom.errors import Diagnostics  # noqa: E402
from loom.mcp.server import build_server  # noqa: E402

GOLDEN = Path(__file__).parent / "fixtures" / "surface" / "retail_tools.json"
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "retail"


def _load(ontology_dir: Path):
    diag = Diagnostics()
    config = load_config(find_config(ontology_dir), diag)
    ontology, _ = build(ontology_dir)
    diag.raise_if_errors()
    return ontology, config


def _surface(server) -> list[dict]:
    return [
        {"name": t.name, "description": t.description, "inputSchema": t.input_schema}
        for t in server.tools.values()
    ]


def _render(tools: list[dict]) -> str:
    return json.dumps(tools, indent=1) + "\n"


# ---- the tool list ------------------------------------------------------------------


def test_the_example_generates_the_tool_list_it_always_did(project):
    """Order included: a client that saved the list compares it as text."""
    _, ontology, config = project
    server, _ = build_server(ontology, config)
    assert _render(_surface(server)) == GOLDEN.read_text()


def test_without_a_model_only_the_match_tool_is_missing(project):
    """The read-only, no-model deployment is the smallest one there is, and the likeliest to be
    pinned: nothing else about its list may depend on whether a model is configured."""
    _, ontology, config = project
    config = replace(config, mcp=replace(config.mcp, embedding=None))
    server, _ = build_server(ontology, config)
    golden = [t for t in json.loads(GOLDEN.read_text()) if not t["name"].startswith("match_")]
    assert _surface(server) == golden


# ---- the envelopes ------------------------------------------------------------------

NOTE = """
objectType:
  apiName: Note
  primaryKey: noteId
  backing: { catalog: local, table: team.notes }
  properties:
    - { name: noteId, type: string, column: id, unique: true }
    - { name: team, type: string, column: team }
    - { name: text, type: string, column: text }
    - { name: addedAt, type: timestamp, column: added_at }
  searchable: [text]
"""

ADD = """
action:
  apiName: addNote
  description: Add a note
  targetObjectType: Note
  operation: create
  parameters:
    - { name: noteId, type: string }
    - { name: team, type: string }
    - { name: text, type: string }
  effects:
    - createObject:
        set: { noteId: "{{ noteId }}", team: "{{ team }}", text: "{{ text }}", addedAt: "now()" }
"""

REMOVE = """
action:
  apiName: removeNote
  description: Remove a note
  targetObjectType: Note
  operation: delete
  parameters:
    - { name: note, type: objectRef, objectType: Note }
  effects:
    - deleteObject: { key: "{{ note }}" }
"""

CONFIG = """
version: 0
catalogs:
  local: {{ type: iceberg-sql, uri: "sqlite:///{root}/catalog.db", warehouse: "file://{root}/warehouse" }}
engine: {{ type: duckdb }}
mcp:
  name: notes
  transport: http
  writes: true
  actor: test
  auth:
    issuer: https://issuer.test
    audience: notes
    jwks_uri: http://127.0.0.1:1/jwks.json
    claims: {{ team: string }}
governance:
  edit_log: required
  policies:
    - {{ name: own-notes, objectType: Note, rows: "object.team == principal.team" }}
"""


@pytest.fixture
def notes(tmp_path, monkeypatch):
    """Call the served tools as a team.

    The caller is put where the transport would put it. That a token is checked before it gets there
    is `test_mcp_auth`'s subject, and what a client unpacks afterwards is this one's."""
    import loom.mcp.registry as registry
    from loom.cli import main

    ontology_dir = tmp_path / "ontology"
    ontology_dir.mkdir()
    for name, text in (("note", NOTE), ("add", ADD), ("remove", REMOVE)):
        (ontology_dir / f"{name}.yaml").write_text(textwrap.dedent(text))
    (tmp_path / "loom.yaml").write_text(textwrap.dedent(CONFIG.format(root=tmp_path.as_posix())))
    (tmp_path / "warehouse").mkdir()
    assert main(["apply", str(ontology_dir), "--yes"]) == 0

    server, _ = build_server(*_load(ontology_dir))

    def call(team: str, tool: str, arguments: dict) -> dict:
        caller = Principal(
            subject="ann", issuer="https://issuer.test", client_id="ann", claims={"team": team}
        )
        monkeypatch.setattr(registry, "current_principal", lambda: caller)
        text, is_error = server.call(tool, arguments)
        assert is_error is False, text
        return json.loads(text)

    return call


def test_a_client_can_add_list_and_remove(notes):
    added = notes("sales", "run_add_note", {"parameters": {"noteId": "n1", "team": "sales", "text": "hi"}})
    assert added["status"] == "applied" and added["failures"] == []

    page = notes("sales", "list_note", {"limit": 500})
    [row] = page["objects"]
    assert (row["noteId"], row["team"], row["text"]) == ("n1", "sales", "hi")
    assert "T" in row["addedAt"]
    assert (page["count"], page["limit"], page["offset"], page["hasMore"]) == (1, 500, 0, False)

    removed = notes("sales", "run_remove_note", {"parameters": {"note": "n1"}})
    assert removed["status"] == "applied"
    assert notes("sales", "list_note", {})["objects"] == []


def test_a_refusal_is_a_status_with_messages_and_not_an_error(notes):
    note = {"parameters": {"noteId": "n1", "team": "sales", "text": "hi"}}
    notes("sales", "run_add_note", note)
    again = notes("sales", "run_add_note", note)
    assert again["status"] == "refused"
    assert [f["code"] for f in again["failures"]] == ["object_exists"]
    assert all(isinstance(f["message"], str) and f["message"] for f in again["failures"])


def test_another_team_neither_sees_nor_removes_it(notes):
    notes("sales", "run_add_note", {"parameters": {"noteId": "n1", "team": "sales", "text": "hi"}})
    assert notes("legal", "list_note", {})["objects"] == []
    assert notes("legal", "get_note", {"key": "n1"})["found"] is False
    refused = notes("legal", "run_remove_note", {"parameters": {"note": "n1"}})
    assert refused["status"] == "refused"
    assert [r["noteId"] for r in notes("sales", "list_note", {})["objects"]] == ["n1"]


if __name__ == "__main__":
    ontology, config = _load(EXAMPLE / "ontology")
    # No catalog is read to build a tool list, so none has to exist to regenerate this one.
    server, _ = build_server(ontology, config, dict.fromkeys(config.catalogs))
    GOLDEN.parent.mkdir(exist_ok=True)
    GOLDEN.write_text(_render(_surface(server)))
