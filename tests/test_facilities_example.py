"""The shipped facilities example, held to the claims its README makes.

`examples/facilities` exists to demonstrate the **write plane**, and specifically where an action's
promises stop. So the assertions worth having here are not that five actions exist — `loom validate`
covers that — but that the three claims a reader is asked to believe are true of the code:

**The surface is what the deployment permits.** Its own `loom.yaml` sets `mcp.writes: true`, so the
served tool set is nine read tools, `traverse`, and five `run_` tools. The README prints the number.

**The preconditions that are advertised are enforced.** A second hold on a held room is refused, a
room out of service cannot be held, a booking cannot be purged until something cancelled it — each
against a real Iceberg catalog, through the same runtime `loom run` and `run_hold_room` both call.

**And the one that is not advertised is not enforced, visibly.** The seed data ships two bookings
that overlap in one room, because §4 rule 6 makes an overlap rule unwritable: a validation rule sees
its parameters and the target row, never another row. A test that asserts the overlap is still there
is a test that fails if somebody quietly "fixes" the data — which would leave the README describing
a hole the example no longer shows.
"""

from __future__ import annotations

import importlib.util
import shutil
import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from loom import build
from loom.action import APPLIED, OBJECT_EXISTS, REFUSED, VALIDATION_FAILED, ActionRuntime
from loom.catalog import open_catalogs
from loom.config import find_config, load_config
from loom.errors import Diagnostics, SpecErrors

pytest.importorskip("pyiceberg", reason="needs the [iceberg] extra")

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "facilities"

FUTURE = "2030-01-01T18:00:00Z"
LATER = "2030-01-01T19:00:00Z"


def _seed(target: Path, rooms: str | None = None):
    """A copy of the example, seeded. `rooms` replaces `data/rooms.ndjson` before the load, which is
    how a state the shipped drop does not contain — a hold that has already lapsed — gets tested
    without reaching past Loom to write one."""
    shutil.copytree(EXAMPLE, target, ignore=shutil.ignore_patterns(".warehouse"))
    if rooms is not None:
        (target / "data" / "rooms.ndjson").write_text(rooms)
    spec = importlib.util.spec_from_file_location("facilities_seed", target / "seed.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.seed(target)

    diag = Diagnostics()
    config = load_config(find_config(target / "ontology"), diag)
    ontology, _ = build(target / "ontology")
    diag.raise_if_errors()
    return ontology, config


@pytest.fixture
def seeded_facilities(tmp_path):
    return _seed(tmp_path / "facilities")


@pytest.fixture
def runtime(seeded_facilities):
    ontology, config = seeded_facilities
    return ActionRuntime(ontology=ontology, catalogs=open_catalogs(config))


def rows(config, table: str) -> list[dict]:
    """Straight off the table, through a fresh catalog handle, so nothing passes on a cached read."""
    return open_catalogs(config)["local"].scan(table).to_pylist()


# ---- the surface -------------------------------------------------------------------


def test_the_served_surface_is_fifteen_tools_with_five_of_them_writes(seeded_facilities):
    """What `mcp.writes: true` buys, counted. Nine read tools over three object types, one
    `traverse`, five `run_`. No `match_`: nothing in this spec declares `semantic:`."""
    from loom.mcp.server import build_server

    ontology, config = seeded_facilities
    server, _ = build_server(ontology, config)

    runs = sorted(n for n in server.tools if n.startswith("run_"))
    assert runs == [
        "run_book_room",
        "run_cancel_booking",
        "run_hold_room",
        "run_purge_booking",
        "run_release_room",
    ]
    assert len(server.tools) == 15
    assert not [n for n in server.tools if n.startswith("match_")]


def test_the_same_spec_read_only_serves_ten(seeded_facilities):
    """The surface is the deployment's, not the spec's: turn `writes` off and the five action tools
    go, while everything else keeps working. Asserted here because the README says it."""
    from dataclasses import replace

    from loom.mcp.server import build_server

    ontology, config = seeded_facilities
    read_only = replace(config, mcp=replace(config.mcp, writes=False, actor=None))
    server, _ = build_server(ontology, read_only)

    assert len(server.tools) == 10
    assert not [n for n in server.tools if n.startswith("run_")]


# ---- the preconditions that are real -----------------------------------------------


def test_a_second_hold_on_a_held_room_is_refused(runtime, seeded_facilities):
    _, config = seeded_facilities
    first = runtime.run("holdRoom", {"room": "r1", "employee": "e1", "until": FUTURE})
    assert first.status == APPLIED, first.failures

    second = runtime.run("holdRoom", {"room": "r1", "employee": "e2", "until": LATER})

    assert second.status == REFUSED
    assert [f.code for f in second.failures] == [VALIDATION_FAILED]
    assert "already held" in second.failures[0].message
    # A refusal changes nothing it was asked to change: the first employee still holds it.
    held = [r for r in rows(config, "facilities.rooms") if r["id"] == "r1"]
    assert held[0]["held_by"] == "e1"


def test_a_hold_that_has_lapsed_does_not_block_the_next_one(tmp_path):
    """The other half of `object.heldBy == null || object.heldUntil < now()`, and the reason it is
    written with `||` rather than as two rules: §5 refuses to *order* a null, so on a free room the
    left operand has to answer first."""
    lapsed = datetime.now(UTC) - timedelta(days=1)
    rooms = (
        '{"roomId": "r1", "name": "Nebula", "floor": 2, "capacity": 8, "avKit": "poly-studio", '
        f'"bookable": true, "heldBy": "e5", "heldUntil": "{lapsed.isoformat()}"}}\n'
    )
    ontology, config = _seed(tmp_path / "lapsed", rooms=rooms)
    runtime = ActionRuntime(ontology=ontology, catalogs=open_catalogs(config))

    result = runtime.run("holdRoom", {"room": "r1", "employee": "e1", "until": FUTURE})

    assert result.status == APPLIED, result.failures
    assert result.before["heldBy"] == "e5" and result.after["heldBy"] == "e1"


def test_a_room_out_of_service_cannot_be_held(runtime):
    """`bookable: false` is a property rather than a missing row, so the refusal is a rule and not
    an `object_not_found` — r4 is there, and the answer says why it cannot be claimed."""
    result = runtime.run("holdRoom", {"room": "r4", "employee": "e1", "until": FUTURE})

    assert result.status == REFUSED
    assert "out of service" in result.failures[0].message


def test_releasing_a_room_nobody_holds_is_refused_rather_than_a_write_that_changes_nothing(runtime):
    """Without the rule this would report `applied` for a run with no effect — and `applied` is the
    word the edit log keeps."""
    result = runtime.run("releaseRoom", {"room": "r1"})

    assert result.status == REFUSED
    assert "nothing to release" in result.failures[0].message


def test_a_booking_can_only_be_purged_once_something_cancelled_it(runtime, seeded_facilities):
    """Two actions sequencing each other with no feature for sequencing actions: the second one's
    precondition is the first one's effect."""
    _, config = seeded_facilities

    early = runtime.run("purgeBooking", {"booking": "b1"})
    assert early.status == REFUSED
    assert "cancel it first" in early.failures[0].message
    assert any(r["id"] == "b1" for r in rows(config, "facilities.bookings"))

    assert runtime.run("cancelBooking", {"booking": "b1"}).status == APPLIED
    assert runtime.run("purgeBooking", {"booking": "b1"}).status == APPLIED
    assert not any(r["id"] == "b1" for r in rows(config, "facilities.bookings"))


def test_every_broken_rule_is_reported_at_once(runtime):
    """A call that is wrong three times is told three things, so an agent does not discover them one
    round trip at a time."""
    result = runtime.run("bookRoom", {
        "bookingId": "bX", "room": "r1", "employee": "e1", "purpose": "",
        "startsAt": "2026-12-20T10:00:00Z", "endsAt": "2026-12-20T09:00:00Z", "attendees": 0,
    })

    assert result.status == REFUSED
    assert [f.code for f in result.failures] == [VALIDATION_FAILED] * 3
    assert {f.message for f in result.failures} == {
        "A booking must end after it starts",
        "A booking needs at least one attendee",
        "A booking needs a purpose",
    }


def test_a_booking_id_that_exists_is_the_one_collision_the_runtime_does_refuse(runtime):
    """And the reason the README points at composite keys: a double-booking *would* be refused like
    this if a slot could be part of the primary key. It cannot in v0 — the key is one property."""
    first = runtime.run("bookRoom", {
        "bookingId": "b9", "room": "r5", "employee": "e4", "purpose": "Quarterly review",
        "startsAt": "2026-12-15T09:00:00Z", "endsAt": "2026-12-15T10:00:00Z", "attendees": 9,
    })
    assert first.status == APPLIED, first.failures

    again = runtime.run("bookRoom", {
        "bookingId": "b9", "room": "r5", "employee": "e4", "purpose": "Same id",
        "startsAt": "2026-12-16T09:00:00Z", "endsAt": "2026-12-16T10:00:00Z", "attendees": 2,
    })

    assert again.status == REFUSED
    assert [f.code for f in again.failures] == [OBJECT_EXISTS]


# ---- and the precondition that is not real, kept visible ---------------------------


def test_the_example_ships_two_overlapping_bookings_because_no_rule_could_refuse_them(
    runtime, seeded_facilities
):
    """**The honesty test.** b3 and b4 are both in the Atrium on 2026-12-08, 09:00-10:30 and
    10:00-11:00. If somebody removes the overlap, the README stops describing the example."""
    _, config = seeded_facilities
    booked = {r["id"]: r for r in rows(config, "facilities.bookings")}

    b3, b4 = booked["b3"], booked["b4"]
    assert b3["room_id"] == b4["room_id"] == "r3"
    assert b3["starts_at"] < b4["starts_at"] < b3["ends_at"]

    # And a third one straight into the same stretch is still `applied` — the rules cannot see the
    # two rows that are already there, and `holdRoom`'s claim is about the room rather than the log.
    result = runtime.run("bookRoom", {
        "bookingId": "b30", "room": "r3", "employee": "e4", "purpose": "A third overlap",
        "startsAt": "2026-12-08T10:15:00Z", "endsAt": "2026-12-08T10:45:00Z", "attendees": 2,
    })
    assert result.status == APPLIED, result.failures


def test_a_rule_that_reaches_a_second_object_type_is_a_load_error(tmp_path):
    """The wall itself, rather than the workaround: `attendees <= room.capacity` is the rule a
    reader of `bookRoom` looks for, and §4 rule 6 means it cannot be written at all. A load error
    and not a runtime surprise — which is why the capacity check is the agent's job and the tool
    description does not imply otherwise."""
    (tmp_path / "booking.yaml").write_text(
        (EXAMPLE / "ontology" / "booking.yaml").read_text()
    )
    (tmp_path / "room.yaml").write_text((EXAMPLE / "ontology" / "room.yaml").read_text())
    (tmp_path / "employee.yaml").write_text((EXAMPLE / "ontology" / "employee.yaml").read_text())
    (tmp_path / "bad.yaml").write_text(textwrap.dedent("""
        action:
          apiName: bookTooMany
          description: Book a room for more people than it holds
          targetObjectType: Booking
          operation: create
          parameters:
            - { name: bookingId, type: string }
            - { name: room, type: objectRef, objectType: Room }
            - { name: attendees, type: long }
          validation:
            - { rule: "attendees <= room.capacity", message: Too many people }
          effects:
            - createObject:
                set:
                  bookingId: "{{ bookingId }}"
                  roomId: "{{ room }}"
                  employeeId: "'e1'"
                  purpose: "'x'"
                  startsAt: "now()"
                  endsAt: "now()"
                  attendees: "{{ attendees }}"
                  status: "'confirmed'"
    """))

    with pytest.raises(SpecErrors) as ei:
        build(tmp_path)

    messages = "\n".join(e.render() for e in ei.value.errors)
    assert "room.capacity" in messages
