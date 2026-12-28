"""The logical plan node set — the engine-agnostic read IR.

Deliberately *not* a general relational algebra. There are exactly four shapes a read can take
in Loom — fetch one object by key, filter a set of objects, walk one link, rank a set by meaning —
and each is a node here. That bound is the point: it's what guarantees an engine adapter is a few
hundred lines rather than a query planner, and it's what makes "the LLM never gets raw SQL" a
property of the type system instead of a promise.

**It was three for nine milestones, and the fourth is worth saying why it had to be a node.** A
`Match` is not a `Search` with an extra filter: the other three *decide* rows, each one true or
false, with `order_by` pinned to the primary key so a page means something. A similarity clause
decides nothing — it **ranks**, which needs an ordering the caller did not give and a `k` this
grammar has nowhere to put. Spelling it as a comparison would also make `{similar} AND {tier: gold}`
have two answers, rank-then-filter and filter-then-rank, with nothing in the node set to choose
between them. A node makes the choice structural: the filters are the conjunction they always were,
and the ranking happens over what survives them.

Every plan is rooted in a `Project`, which is where ontology *property* names re-enter — nodes
below it speak only physical columns.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class TableRef:
    """A physical table, the alias it gets in the compiled query, and the rows of it this
    deployment will read.

    That last clause is M5's, and it is why the governance predicate hangs *here* rather than on
    the three source nodes. `Resolver._table` is the one place an object type becomes a table, so
    attaching the predicate there governs the anchor end and the landing end of a `Traverse` with
    the same line of code, and governs `GetByKey` without anybody remembering to. The alternative —
    a `predicate` field on `GetByKey`, `Search` and `Traverse` — is three places to remember and,
    for a traverse, two ends to forget one of. *You cannot search a customer but you can traverse to
    one* is then not a rule anybody has to keep: there is nowhere to write it.

    A `ThroughRef`'s mapping table carries none, and correctly: it stands for no object type, so no
    policy names it.

    A `TableRef` with a predicate is a **view**, which is the read-path twin of a projection that
    never selects a masked column: rows are withheld by not being in the table, properties by not
    being asked for."""

    catalog: str
    table: str
    alias: str
    predicate: Predicate | None = None


@dataclass(frozen=True)
class Column:
    """A projected column: physical `alias.column` surfaced under an ontology property name."""

    alias: str
    column: str
    output: str


# ---- a comparison, wherever it came from ---------------------------------------
#
# One node set for the six comparisons, read by both grammars above this layer — a caller's
# `filter` argument (`filters.py`) and a deployment's `rows:` predicate (`predicate.py`).
#
# **This block used to be two, and the correction is worth stating rather than quietly making.**
# v0 predicted "ranges arrive with the filter grammar"; M5 shipped ranges in `Compare` for
# governance and corrected the prediction to "the two are deliberately *not* one node set". Ranges
# then arrived a **second** time, in a caller's hands, which is where that correction turned out to
# have over-generalised from the one node it was true of. What the two grammars actually are:
#
#   - the filter grammar has `Contains` (ILIKE) and `In`, and no negation and no composition *of
#     predicates* — `In` disjoins values, which is why it is a node here rather than a tree;
#   - the policy grammar has `&& || !` and no ILIKE;
#   - they overlap **exactly on the six comparisons**, where they already agreed node for node —
#     v0's `Eq(col, None)` compiled to `IS NULL`, which is what `Compare('==', col, null)` compiles
#     to, and for a bound non-null parameter `=` and `IS NOT DISTINCT FROM` select the same rows.
#
# So the merge is the overlap, and the difference stays: `Contains` and `In` are filter-only,
# `And`/`Or`/`Not` are policy-only. What made a governance predicate un-advisory was never the node *type* — it is
# the **field**: a predicate hangs on `TableRef.predicate`, which an adapter compiles into `WHERE`.
# `policy_hints()` below may repeat part of it as a scan hint, to read less; the `WHERE` still holds
# all of it.
#
# One thing does not transfer with the merge: the *lowerable subset* rule. A policy's expression is
# answered twice (SQL and in process) and must mean the same thing both times; a caller's filter is
# answered once, which is why `Contains` may exist at all in a grammar that refuses `contains`.


@dataclass(frozen=True)
class ColumnRef:
    alias: str
    column: str


@dataclass(frozen=True)
class Const:
    """A literal — the policy author's, or the caller's, already coerced to the property's type.
    Distinct from `ColumnRef` so an adapter binds it as a parameter rather than interpolating it,
    and so `null` is recognisable at lowering time."""

    value: object


Operand = ColumnRef | Const


@dataclass(frozen=True)
class Compare:
    """One comparison of the expression language, in the expression language's own spelling.

    **`==` and `!=` on this node are null-safe.** This is not SQL's `=`: `Compare('==', x, null)`
    is true when `x` is null, because §5 says null is a value and a policy is written in §5. An
    adapter that lowers it to `=` will pass every test whose data has no nulls and be wrong exactly
    where governance matters, so the differential test in `test_predicate.py` fixes it against an
    in-process evaluator over a table full of them.

    The four ordering operators are *not* lifted: §5 refuses to order a null and SQL yields
    unknown, and `predicate.admits` is written to agree with that. A caller's filter inherits both
    answers and needs no second rule — see `filters.py` on why the two grammars cannot disagree
    about a null while one of them has no negation."""

    op: str
    left: Operand
    right: Operand


# ---- the filter surface --------------------------------------------------------


@dataclass(frozen=True)
class Contains:
    """Case-insensitive substring — the one thing a caller can say that a policy cannot.

    Filter-only, and it stays that way for the reason `predicate.NOT_LOWERABLE` gives: inside
    `rows:` it would need a second evaluator agreeing with it forever, and here it needs none,
    because nothing evaluates a caller's filter off the read path."""

    alias: str
    column: str
    value: str


@dataclass(frozen=True)
class In:
    """Membership in a caller's list of values — filter-only, and **null-safe**.

    This node is the reason `in` shipped before the `or` it is usually described as sugar for. A
    disjunction of *predicates* needs a tree; this disjoins *values*, against one column, all of
    them constants — so it is one element of `Search.filters`' flat conjunction, exactly where
    `Contains` sits, and the tuple stays a tuple.

    **Not SQL's `IN`.** `x IN (a, b)` is `x = a OR x = b` over SQL's `=`, which answers unknown for
    a null `x` and can never match a null in the list. `Compare('==')` here is null-safe because §5
    says null is a value, so `{"in": [null]}` selects the rows `{"eq": null}` selects and a
    one-element list selects the rows the `eq` it abbreviates would. The alternative makes this the
    one place in the grammar where an abbreviation is not one, and it would be invisible: the two
    spellings agree on every row of any table with no nulls in the filtered column.

    Never empty — `filters.lower` refuses `[]` before this node is built, so no adapter has to
    decide what `IN ()` means."""

    alias: str
    column: str
    values: tuple[object, ...]


Comparison = Compare | Contains | In


@dataclass(frozen=True)
class Eq:
    """A traverse's anchor: one column, one value, always the source row's primary key.

    **Not a filter node.** It was one in v0 and stopped being one when the comparisons merged, and
    it survives because an anchor is structurally narrower than a comparison — exactly one column
    against exactly one non-null key — which is what `_compile_traverse` reads it as. `Compare`
    could spell it and would also spell `Const == Const`, which is not a join anchor."""

    alias: str
    column: str
    value: object


def pushdown_hints(filters: Sequence[Comparison]) -> tuple[tuple[str, object], ...]:
    """The `(column, value)` equality hints a caller's filters imply, for `ScanRequest.predicates`.

    A hint may be ignored, so the compiled `WHERE` applies every filter again. A policy has a function
    of its own, `policy_hints`, which is stricter about what it passes on.

    Equality only, because the channel is a `(column, value)` pair by shape — a range has no
    spelling in it. That costs an Iceberg scan some pruning it could do and costs correctness
    nothing, since every filter is in the `WHERE` clause regardless. A null is included: the
    catalog's `_row_filter` maps it to `IsNull`, which is what `Compare('==', col, null)` means.

    An `In` yields nothing, and that one is a *correctness* requirement rather than a channel too
    narrow to carry it: the pairs are **ANDed** (`_row_filter` folds them with `And`), so emitting
    one per value would prune a membership test to the rows matching every value at once — an empty
    scan, and a silently wrong answer rather than a slow one. A disjunction has no spelling here for
    the same reason a range has none, and the `WHERE` clause is what answers both."""
    return tuple(
        (f.left.column, f.right.value)
        for f in filters
        if isinstance(f, Compare)
        and f.op == "=="
        and isinstance(f.left, ColumnRef)
        and isinstance(f.right, Const)
    )


# ---- the governance predicate --------------------------------------------------
#
# What a policy's `rows:` expression lowers to: `Compare` above, plus the composition a caller has
# no spelling for. Built only by `predicate.lower()`, never from anything a caller sent.


@dataclass(frozen=True)
class And:
    left: Predicate
    right: Predicate


@dataclass(frozen=True)
class Or:
    left: Predicate
    right: Predicate


@dataclass(frozen=True)
class Not:
    term: Predicate


Predicate = Compare | And | Or | Not


def policy_hints(pred: Predicate | None) -> tuple[tuple[str, object], ...]:
    """The `(column, value)` pairs every row a policy admits must have, so a scan can skip the rest.

    **To read less, never to enforce.** The compiled `WHERE` still carries the whole predicate, so an
    adapter that ignores these returns the same rows. Without them, a deployment whose policy gives
    each caller a small share of a table reads all of it for every one of them.

    Only what stands alone or under `&&` counts: one side of an `||`, or anything under a `!`, is not
    something every admitted row has. Only text and booleans, because those mean the same to a
    catalog as to SQL; a policy's number is written without regard to the column's scale or width."""
    if isinstance(pred, And):
        return policy_hints(pred.left) + policy_hints(pred.right)
    if isinstance(pred, Compare) and pred.op == "==":
        for column, const in ((pred.left, pred.right), (pred.right, pred.left)):
            if isinstance(column, ColumnRef) and isinstance(const, Const) and isinstance(const.value, str | bool):
                return ((column.column, const.value),)
    return ()


def predicate_columns(pred: Predicate | None) -> set[tuple[str, str]]:
    """Every `(alias, column)` a predicate reads.

    An adapter needs it because a governed column has to be *scanned* even when it is not
    projected: a policy may legitimately filter on a property it also masks — that is Loom
    filtering rather than the caller, and the result is an absent row rather than an answer."""
    if pred is None:
        return set()
    if isinstance(pred, Compare):
        return {(o.alias, o.column) for o in (pred.left, pred.right) if isinstance(o, ColumnRef)}
    if isinstance(pred, Not):
        return predicate_columns(pred.term)
    return predicate_columns(pred.left) | predicate_columns(pred.right)


# ---- source nodes --------------------------------------------------------------


@dataclass(frozen=True)
class GetByKey:
    """Exactly one row, addressed by primary key. Distinct from a `Search` with an equality
    filter because it is the one read an engine can always answer with a pruned single-row scan,
    and because "no such object" is a meaningful result rather than an empty set."""

    table: TableRef
    key_column: str
    key_value: object


@dataclass(frozen=True)
class Search:
    """A filtered set of objects. `filters` is a **conjunction** — that flat tuple is why AND costs
    the filter grammar no node, and why `or` is a shape this IR does not have yet rather than a
    spelling `filters.py` declined to offer."""

    table: TableRef
    filters: tuple[Comparison, ...] = ()
    # Physical columns on the projected table. Not cosmetic: LIMIT/OFFSET without a total order
    # makes page 2 of a paginated tool call unrelated to page 1, so the resolver always sets this.
    order_by: tuple[str, ...] = ()
    limit: int | None = None
    offset: int = 0


@dataclass(frozen=True)
class Traverse:
    """One hop along a link: rows of `to_table` joined to the `from_table` row(s) identified by
    `anchor`. `through` carries the many-to-many mapping table when the link declares one.

    Only one hop, by design — multi-hop graph walking is an agent composing calls, not a plan
    the engine builds, which keeps the cost of any single tool call bounded and predictable.
    """

    from_table: TableRef
    to_table: TableRef
    from_column: str
    to_column: str
    anchor: Eq
    through: ThroughRef | None = None
    order_by: tuple[str, ...] = ()  # physical columns on `to_table`; see Search.order_by
    limit: int | None = None
    offset: int = 0


@dataclass(frozen=True)
class ThroughRef:
    table: TableRef
    from_column: str
    to_column: str


@dataclass(frozen=True)
class VectorRef:
    """The sidecar side of a `Match`: where this object type's vectors live, and what makes one
    comparable to the query vector.

    **It carries no predicate, and that is `ThroughRef`'s answer rather than a second one.** A
    mapping table stands for no object type, so no policy names it; neither does a sidecar. What
    governs a ranked read is the predicate on `Match.table`, at the one point a type becomes a table
    — a governed row does not lose the ranking, it *does not exist* for that caller, so there is
    nothing for a policy on this end to add.

    **`model`, `dims` and `property` are the comparability guard, and it is neither a filter nor a
    policy.** A vector produced by a different model, at a different width, or *from a different
    property* is not a worse match: the arithmetic over it denotes nothing. So a row that is not
    provably about the same text, embedded the same way, is not a candidate at all. Slice 2 wrote all
    three columns for exactly this reader — `model` so a swap is a fact rather than an inference,
    `dims` so a truncated vector is visible without loading the model that produced it, and
    `property` for the case a spec moves `semantic:` from one column to another — and the guard is
    load-bearing twice over: without the width, a sidecar holding two of them makes the distance
    function *raise* rather than answer.

    The `property` half closes the narrowest window and the least visible one: between a deploy that
    re-points `semantic:` and the reconcile that follows it, the sidecar holds vectors of the *old*
    text under the new spec, and without this clause they would be ranked, silently, under an
    envelope naming the new property.

    This docstring used to add *"re-pointing `semantic:` changes every `source_hash`, so a reconcile
    fixes it"*, and that was true of re-pointing and false of renaming. An apiName edit that keeps
    the column moves no data, so `loom plan` said *No changes*, every hash still matched, and `loom
    embed` reported every row current — while this guard withheld all of them. The window was not
    narrow, it was permanent, and the reconcile named as the cure could not see it. `source_hash`
    now folds the property in alongside `model` and `dims`, so the sentence is true because the four
    columns this guard compares are the four the hash is built from.

    The column names arrive from above rather than being known here, for `ThroughRef`'s reason: this
    layer speaks physical columns and never spells one itself."""

    table: TableRef
    key_column: str
    vector_column: str
    model_column: str
    dims_column: str
    property_column: str
    model: str
    property: str


@dataclass(frozen=True)
class LinkFilter:
    """One hop's **existential** test: keep a near row only if some row on the far end matches.

    **A fragment carried on `Match`, not a fifth source node**, and the rule the two entries produce
    together is worth stating once: *a read whose result shape is unchanged does not get a node*.
    `Match` earned one because it returns something the other three do not — an ordering the caller
    never gave, and a score belonging to no table. This returns the same objects the same `Match`
    already returned, in the same order, and only fewer of them. That is what a filter is, so it goes
    where `filters` goes.

    It is deliberately **not** a field on `Search`. `search_` can already say *belonging to a
    gold-tier customer* by traversing from the customer, and a field nothing populates is
    `loom.managed` a second time — a column written and never read is a check nobody is doing. The
    day a `search_` wants it, this fragment is what it gets, unchanged.

    **Existential always, stated because on a to-one link it is invisible.** *Orders whose customer
    is gold* reads the same either way when a link is many-to-one; on a to-many link the two readings
    diverge and only one of them is a filter — *some order over 500* narrows the customers, *every
    order over 500* is a quantifier this grammar has no spelling for and `traverse` answers by
    handing the caller the rows. An empty `filters` is therefore an existence test rather than a
    no-op: *orders that have a customer at all*.

    **`table` is the far end and carries its own predicate**, which is the whole of how a hop is
    governed: it comes from `Resolver._table` exactly as the near end does. Where it is *placed* is
    the adapter's problem and not the same question — see `DuckDBEngine._compile_match`, which
    corrects the roadmap's claim that this came for free.

    `through` carries the mapping table when the link declares one, as `Traverse` does, and for the
    same reason: a many-to-many hop has a table in the middle that stands for no object type."""

    table: TableRef
    near_column: str  # on the `Match`'s own table — the near end of the link
    far_column: str  # on `table`
    filters: tuple[Comparison, ...] = ()
    through: ThroughRef | None = None


@dataclass(frozen=True)
class Match:
    """Rows of `table`, ranked by how near their stored vector is to `query`.

    The one read in Loom that returns an ordering the caller did not name, which is why `score_as` is
    a field: the score is a column of no table, so a plan has to say what to call it. `Project`
    cannot carry it — that maps physical columns to property names, and this is neither.

    **`filters` narrows before the ranking, always, and that is a rule rather than a heuristic.**
    Choosing per query by estimated selectivity is a query planner and Loom does not have one. The
    consequence is stated rather than hidden: the distance is computed over every surviving row, so
    the *arithmetic* is linear in the filtered set. That is also why there is no index —
    pre-filtering means brute-forcing the survivors anyway, and the case an HNSW index helps is the
    unfiltered one. The *I/O* is a different size and is stated where an adapter can see it: see
    `DuckDBEngine._compile_match` on why a filter cannot narrow what the sidecar reads.

    `order_by` is the **tie-break**, not the order: the score comes first and these follow, which is
    what makes the total order total. Without them two rows at the same distance would swap between
    calls, and page 2 of a ranking would be unrelated to page 1 — `Search.order_by`'s argument,
    reached by the same route."""

    table: TableRef
    vectors: VectorRef
    key_column: str  # the object's own primary-key column, joined to `vectors.key_column`
    query: tuple[float, ...]
    score_as: str
    filters: tuple[Comparison, ...] = ()
    links: tuple[LinkFilter, ...] = ()
    """Cross-object narrowing, ANDed with `filters` and with each other — `LinkFilter` says why it
    is a field here rather than a node of its own. Several hops along one link name it once each,
    because the argument above is keyed by link name; several *different* links are several
    entries."""
    order_by: tuple[str, ...] = ()  # physical columns on `table`; the tie-break, after the score
    limit: int | None = None
    offset: int = 0


@dataclass(frozen=True)
class WordSearch:
    """Rows of `table` that hold any of `terms`, ranked by BM25 over the whole of their text.

    **The statistics are taken over the rows this read may see**: how rare a word is, and how long a
    text usually is, are counted after governance and `filters`. Counting over the table instead
    would let a caller learn how many withheld documents hold a word by watching a score move.

    They come back on every row, because the caller goes on to rank parts of these texts and has to
    weigh a word as this did: `documents_as` is how many rows there were, and `holding_as` how many
    held each term, in the order of `terms`. Like `Match.score_as`, they are columns of no table."""

    table: TableRef
    key_column: str
    text_columns: tuple[str, ...]
    """Read as one text, in this order. Nulls are skipped."""
    terms: tuple[str, ...]
    """Lower-case runs of letters and digits, at least one: `passages.words.terms` makes them."""
    score_as: str
    documents_as: str
    holding_as: tuple[str, ...]
    filters: tuple[Comparison, ...] = ()
    limit: int = 50


Source = GetByKey | Search | Traverse | Match | WordSearch


def tables_of(source: Source) -> tuple[TableRef, ...]:
    """Every table a source node reads, in the order it names them.

    One function so an adapter has one way to ask "what am I reading?", which is what makes *every
    governed end of every plan is filtered* a claim a compiler can keep rather than a list a
    compiler author has to. A `Traverse` names two, and forgetting the anchor end is precisely the
    hole this exists to close. A `Match` names two as well, and only one of them can be governed —
    see `VectorRef` — plus two per hop of `links`, which is the same hole reopened one join further
    out: a `via` whose far table went unnamed here would be an ungoverned read of a type the caller
    may not be allowed to see the rows of.

    **Naming a table here is not the same as saying where its predicate goes.** A hop's is rendered
    inside its own subquery, because the alias is out of scope in the top-level `WHERE` — so an
    adapter reports back which aliases it has already governed and `_governance` covers the rest.
    That split is `DuckDBEngine._compile_match`'s to explain; what this function still owes is the
    complete list, and it is complete."""
    if isinstance(source, GetByKey):
        return (source.table,)
    if isinstance(source, (Search, WordSearch)):
        return (source.table,)
    if isinstance(source, Match):
        return (source.table, source.vectors.table) + tuple(
            t
            for link in source.links
            for t in ((link.table,) + ((link.through.table,) if link.through else ()))
        )
    tables = (source.to_table, source.from_table)
    return tables + ((source.through.table,) if source.through is not None else ())


@dataclass(frozen=True)
class Project:
    """The root of every plan: physical columns -> ontology property names."""

    source: Source
    columns: tuple[Column, ...]


Plan = Project
