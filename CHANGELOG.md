# Changelog

Versions follow [semantic versioning](https://semver.org). Before 1.0, a minor version (0.1 to 0.2)
may change behaviour and says so under **Before you upgrade**; a patch version (0.1.0 to 0.1.1) only
fixes. The names, inputs and descriptions of the generated tools count as behaviour.

## Unreleased

### Before you upgrade

- `mcp` must be 2.4 or newer.
- `search_<object>_passages` returns passages in another order, so the first ones may differ from before.
  See **Changed**.
- No tool changed its name, inputs or description, unless you switch on `mcp.history`.
- `_loom_meta.edits` gets the optional column `reason`, before the first change that is recorded or, with
  `governance.edit_log: required`, at the start. So the catalog has to let Loom add a column to it. 0.2.0
  can go on writing to that table.

### Fixed

- A text holding a character such as U+2028, common in text copied from the web, no longer makes
  `loom ingest` refuse a valid NDJSON file.
- Searching passages by words is several times faster on many documents, with the same results. It uses
  every processor core rather than one, and counts a word only in the texts that contain it.

### Changed

- A passage search counts a match by words double when it merges it with the matches by meaning, and
  puts at most two passages of a document ahead of the rest. The right document comes up more often,
  above all where a question needs several.

### Added

- `mcp.events: true` lets a program ask what changed since it last asked, with `events/poll` of MCP's
  events extension. It covers actions, loads and other programs that write to the same tables, follows
  the caller's policies, and needs no new table. See [the guide](docs/guide/changes.md). Off by default.
- Changes say who made them and why. `events/poll` names the action or load, the program, the attested
  caller and the reason, and `mcp.history: true` adds a tool, `list_object_changes`, that does so for
  what happened to one object before. With it, `run_` tools take an optional `reason`, and so does
  `loom run --reason`. See [the guide](docs/guide/changes.md#who-changed-it-and-why). Off by default.
- A log from before there was attested identity gets its `principal` column by itself, where Loom refused
  to start until somebody added it.
- `engine.options.large_scans` limits how many reads may load more than 10 MB at the same time. With it,
  `mcp.concurrent_reads` can be high without the memory for as many large searches, and lookups no longer
  wait behind those. See [the spec](docs/spec/06-project-config.md). Unset, nothing changes.
- `ChangeReader`, an optional port for catalogs, is what the feed reads through. A catalog without it
  works as before, unless `mcp.events` is on.

## 0.2.0 (2026-12-28)

### Before you upgrade

- No tool changed its name, inputs or description, and no table has to change. 0.1.0 can read and
  write what 0.2.0 wrote.
- `UpkeepWriter` has a new method, `unused_files`, for anyone who implements it.

### Fixed

- `engine.options.max_scan` stops a read before the memory is used rather than after. Pyiceberg
  decodes a file well ahead of its reader, so a limit of 150 MB still let one read take 1.2 GB. Exact
  filters on large files take far less memory as well.
- A policy that gives each caller their own rows, such as `object.agent == principal.agent`, no longer
  reads everybody's. Its exact matches reach the scan as hints, and the query still enforces them.
- Reads no longer slow down with every single write in between two runs of `loom compact`. Loom's
  commits now gather a table's manifests once there are twenty. A table that sets
  `commit.manifest-merge.enabled` itself keeps what it says.

### Added

- `loom compact --expire AGE --delete-unused` deletes files that no table needs any more, which is
  what frees disk space.

## 0.1.0 (2026-12-27)

The first numbered release. Until now a deployment pinned a commit; everything before this is in the
git history, and `d990f80` is the last commit before the changes below.

### Before you upgrade

- `pyiceberg` must be 0.11 or 0.12. Older versions could not create a table's namespace.
- An unknown or malformed `engine.options` entry in `loom.yaml` now stops Loom from starting. It used
  to be ignored.
- `loom serve` over HTTP writes a line per call to stderr. `mcp.request_log: false` turns it off.
- A client that lists every failure code should add `write_unknown`.
- No existing tool changed its name, inputs or description.

### Fixed

- A write that landed is no longer reported as `failed` because the catalog's reply was lost. Loom
  looks in the table's history first, and says `write_unknown` when even that cannot settle it. (#49)
- Two creates of the same key at the same moment can no longer both land. (#49)
- `engine.options` is applied. It used to be read and ignored. (#51)

### Added

- `loom compact` merges the small files that edits leave behind, and with `--expire` shortens a
  table's history. (#50)
- `engine.options.max_scan` stops a read that would load too much into memory. (#51)
- A request log, `/healthz`, `/readyz` and, with `mcp.metrics: true`, `/metrics`. (#52)
- A warning when a public address is served without `mcp.auth`. (#52)
- `constraints.txt`, the exact dependency versions a release was tested with. (#53)
