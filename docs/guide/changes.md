# Hearing about changes

A program that waits for something, such as an agent that keeps a ticket open until it is solved, can
ask Loom what changed since it last asked. It is off unless `loom.yaml` says otherwise:

```yaml
mcp:
  events: true
```

`loom serve` then offers MCP's [events extension](https://modelcontextprotocol.io/seps/3415-events-extension),
with one event, `object.changed`, and one way to get it: asking with `events/poll`. No tool is added,
so models see what they saw before. The client has to speak MCP revision 2026-07-28 or later.

## Asking

The first question has no cursor. It returns no events, only the place to start from:

```json
{"method": "events/poll",
 "params": {"name": "object.changed", "arguments": {"objectType": "Order", "keys": ["o1", "o2"]}}}
```

Later ones pass the last `cursor` and get what came after it, oldest first:

```json
{"events": [
   {"eventId": "…", "name": "object.changed", "timestamp": "2026-12-30T09:00:00.000Z",
    "data": {"objectType": "Order", "key": "o1", "change": "changed", "properties": ["status"],
             "source": {"kind": "action", "editId": "…"}}}],
 "cursor": "…", "truncated": false, "hasMore": false, "nextPollMs": 10000}
```

- `keys` is optional and takes up to 200. Without it you hear about every object of the type.
- `change` is `created`, `changed` or `removed`. The event names the properties that differ and never
  gives their values: read the object for those.
- `source.kind` is `action`, `load`, `outside` for any other program that writes to the table, or
  `several` when many commits were compared at once. `editId` is what the `run_` tool returned, so a
  program can skip the changes it made itself.
- With `hasMore`, ask again straight away. Otherwise wait `nextPollMs`.
- **With `truncated`, something may have been missed.** Read the objects you follow again, and carry
  on from the new cursor.

Save the cursor only once you have dealt with the events. Loom keeps no list of subscribers, so asking
again with an old cursor gives the same events again, and `eventId` tells you which you have seen.

## What a caller hears

The policies that apply to reading apply here. A row that a caller may not see makes no event, and a
masked property is not named. An object that leaves a caller's sight counts as `removed`, and one
that enters it as `created`.

## What it cannot tell

- **Only what reached the table.** A change in a system you load from shows up with the next load.
- **Not every state in between.** Commits by other programs that follow each other directly are told
  as one change, and so is everything when a subscriber is more than 20 steps behind.
- **Nothing older than the history.** The feed compares versions of a table, so
  [`loom compact --expire`](./upkeep.md) also decides how long a subscriber may be away. After that it
  gets `truncated`.
- **Nothing larger than `engine.options.max_scan`.** A change that takes more than that to compare is
  skipped, with `truncated`.
