[← Guide index](./README.md)

# Keeping tables quick

Every action is one Iceberg commit in the table it changes and one more in the edit log. Each commit
leaves a small file and a snapshot behind, and reads and writes slow down as they add up. `loom
compact` tidies them:

```
$ loom compact examples/retail/ontology --dry-run
$ loom compact examples/retail/ontology --yes
$ loom compact examples/retail/ontology --expire 30d --yes
$ loom compact examples/retail/ontology --expire 30d --delete-unused --yes
```

It covers the tables your object types and links are backed by, and Loom's own `_loom_meta` tables.
No row changes. It is a command for an operator or a nightly job, and never a tool an agent can call.

**Merging files** happens on every run, and is what makes reads quick again. Small files (under
16 MB) are merged where five or more sit in one partition. Loom can keep serving meanwhile: if an
action commits first, the merge is planned again from the table as it is then.

**`--expire AGE`** also drops snapshots older than `AGE` from each table's history, and is what makes
edits quick again. It is off unless you ask, because it gives something up: you can no longer read the
table as it was back then, and a program that [asks what changed](./changes.md) can be away no longer
than that. Two kinds of old snapshot are always kept:

- the current one of every branch, and every tagged one;
- one stamped with an edit or a load that is missing from Loom's log, since that stamp is then the
  only record of it.

Expiring shortens the history and does not free any space: the files it no longer needs stay in
storage.

**`--expire AGE --delete-unused`** deletes those files. In the `data` and `metadata` folders of each
table it looks for Parquet, Avro and metadata files older than `AGE` that no version of the table
needs any more. That includes what a failed write left behind. It is for good, so look at the
numbers `--dry-run` gives first. A file is kept while

- any snapshot the table still has needs it, which includes every branch and tag;
- the table needed it at any time in the last hour, because a read that began then may still be
  using it. So what one run merges or expires, **the next run deletes**.

Nothing is deleted from a table that sets `gc.enabled` to `false`, that changed more often in the last
hour than it keeps versions (100 unless you set otherwise), or whose files are not all where it says
they are. The preview says which. Do not use it on a folder that two tables or two catalogs share,
such as a table registered a second time under another name: each would delete what only the other
needs. If you back up by copying the catalog and the files, finish a copy before a run starts.

On a small table after about 150 edits, merging took a single read from 137 ms to 20 ms, and expiring
took an edit from about 580 ms to 83 ms. Nightly is a sensible start for a table that agents write to.

---

Next: [an app on top of it →](./dashboard.md)
