# Changelog

Versions follow [semantic versioning](https://semver.org). Before 1.0, a minor version (0.1 to 0.2)
may change behaviour and says so under **Before you upgrade**; a patch version (0.1.0 to 0.1.1) only
fixes. The names, inputs and descriptions of the generated tools count as behaviour.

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
