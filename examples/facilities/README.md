# `examples/facilities` — the write plane, and what an action can really promise

A second worked ontology, deliberately not a second retail. `examples/retail` is the read example:
four object types, a materialized aggregate, semantic search, governance, a dashboard. This one is
about the **kinetic layer** — five actions over three object types — and about one question that
only shows up once you try to write a real precondition:

> *Can an action refuse a double-booking?*

The answer is **no**, and the shape of that no is the most useful thing in this directory.

## What it is

Three object types, two links, five actions.

| | |
|---|---|
| `Room` | A meeting room, plus the hold it is currently under |
| `Employee` | Who can hold and book |
| `Booking` | A room reserved for a stretch of time |
| `inRoom` / `bookedBy` | `Booking` → `Room`, `Booking` → `Employee`, both with a `bookings` reverse route |
| `bookRoom` | `create` a Booking |
| `cancelBooking` | `modify` it to `cancelled` |
| `purgeBooking` | `delete` it — but only once it is cancelled |
| `holdRoom` | `modify` a Room to claim it until a stated time |
| `releaseRoom` | `modify` it to give the claim up |

`loom serve` turns that into **15 tools**: `get_`/`search_`/`list_` for each of the three types,
one `traverse`, and five `run_` tools because this deployment sets `mcp.writes: true`.

## Run it

```bash
pip install -e ".[dev,iceberg,duckdb,mcp]"
python examples/facilities/seed.py

loom validate --physical examples/facilities/ontology
loom query Room examples/facilities/ontology --key r1
loom query Room examples/facilities/ontology --key r1 --link bookings
```

The write plane, which is what the example is for:

```bash
# claim a room …
loom run holdRoom examples/facilities/ontology \
    --param room=r1 --param employee=e1 --param until=2030-01-01T18:00:00Z
# … and watch somebody fail to claim it from under you
loom run holdRoom examples/facilities/ontology \
    --param room=r1 --param employee=e2 --param until=2030-01-01T19:00:00Z
#   refused · validation_failed · This room is already held — release it, or wait for the hold to lapse

# r4 is out of service, which is a property rather than a missing row
loom run holdRoom examples/facilities/ontology \
    --param room=r4 --param employee=e1 --param until=2030-01-01T18:00:00Z
#   refused · validation_failed · This room is out of service and cannot be held

loom run releaseRoom examples/facilities/ontology --param room=r1

# two actions that sequence each other, with no feature for sequencing actions:
# the second one's precondition is the first one's effect
loom run purgeBooking examples/facilities/ontology --param booking=b1
#   refused · validation_failed · Only a cancelled booking can be purged — cancel it first
loom run cancelBooking examples/facilities/ontology --param booking=b1
loom run purgeBooking examples/facilities/ontology --param booking=b1

loom serve examples/facilities/ontology
```

Every refusal above is a `refused` status with `isError: false` on the MCP surface, carrying the
spec's own `message` verbatim — and it is **recorded in `_loom_meta.edits` anyway**, because a
refusal is a decision somebody asked for. `loom run` prints the `editId` of both outcomes.

## The thing this example is actually about

Look at `data/bookings.ndjson`. Rows `b3` and `b4` are both in the Atrium on 2026-12-08 —
09:00–10:30 and 10:00–11:00. They overlap. **Nothing refused them, and no spec you could write in
v0 would have.**

Two separate walls, both load-time rather than runtime:

- **A rule cannot see another row.** `validation[].rule` may reference the action's parameters and
  `object.<prop>`, the target row, and nothing else (§4 rule 6, §5). *Does any other booking
  overlap this one* is a question about a set of rows, asked in a language that can only see one.
- **A rule cannot see another object type.** `bookRoom` takes `room` as an `objectRef`, and still
  cannot compare `attendees` against that room's `capacity`: the single-object boundary is a hard
  load error, not a convention (§4 rule 2). And on a `create` there is no `object.` at all.

So the example does the honest thing twice over. `bookRoom`'s rules are the three that are genuinely
about the call — ends after it starts, at least one attendee, a non-empty purpose — and the
capacity check is left to the agent, which has `get_room` right there. And the claim that *is*
enforceable has been moved onto the row that can answer it: a room carries its own hold, so
`holdRoom` is a `modify` on `Room` and its precondition is about `Room`'s own columns.

That one is real. It is evaluated against the row the write read, and the write asserts that row's
snapshot **inside the Iceberg commit** — so two agents racing for the same room do not both win.
The run that loses comes back `refused` with `conflict`, having changed nothing.

### What the hold is not

A lock with a lapse, not a calendar. It serialises *claiming* a room; it says nothing about the
booking log, where `bookRoom` still cannot see a single other booking. Closing that properly needs
one of:

- a **uniqueness constraint over a derived slot key** — make `roomId + start-of-slot` the primary
  key and a double-booking becomes the `object_exists` the runtime already refuses (it does: try
  `bookRoom` twice with the same `bookingId`). v0's primary key is single-property, so this is not
  expressible today;
- a **multi-row precondition** — some way to say *no row matching this predicate exists*, which is
  a feature with a race to answer rather than a rule to write. See `docs/roadmap/backlog.md`.

Until then, the surface says what it does and does not do, which is the whole of what this example
is demonstrating.

## Try the governance half

`loom.yaml` carries two commented-out policies. `live-bookings-only` is the one worth flipping on,
because it changes the *write* plane too: cancel a booking and the row leaves every read, after
which `purgeBooking` refuses it as `object_not_found` — a row predicate is evaluated in process on
the write path precisely so an agent cannot act on a row it cannot see.
