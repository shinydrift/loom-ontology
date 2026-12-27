[← Guide index](./README.md)

# Keeping tables quick

Every action is one Iceberg commit in the table it changes and one more in the edit log. Each commit
leaves a small file and a snapshot behind, and reads and writes slow down as they add up. `loom
compact` tidies them:

```
$ loom compact examples/retail/ontology --dry-run
$ loom compact examples/retail/ontology --yes
$ loom compact examples/retail/ontology --expire 30d --yes
```

It covers the tables your object types and links are backed by, and Loom's own `_loom_meta` tables.
No row changes. It is a command for an operator or a nightly job, and never a tool an agent can call.

**Merging files** happens on every run, and is what makes reads quick again. Small files (under
16 MB) are merged where five or more sit in one partition. Loom can keep serving meanwhile: if an
action commits first, the merge is planned again from the table as it is then.

**`--expire AGE`** also drops snapshots older than `AGE` from each table's history, and is what makes
edits quick again. It is off unless you ask, because it gives something up: you can no longer read the
table as it was back then. Two kinds of old snapshot are always kept:

- the current one of every branch, and every tagged one;
- one stamped with an edit or a load that is missing from Loom's log, since that stamp is then the
  only record of it.

Expiring shortens the history and does not delete the old data files from storage. If space matters,
run your engine's orphan file cleanup as well.

On a small table after about 150 edits, merging took a single read from 137 ms to 20 ms, and expiring
took an edit from about 580 ms to 83 ms. Nightly is a sensible start for a table that agents write to.

---

Next: [an app on top of it →](./dashboard.md)
