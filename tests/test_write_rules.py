"""`writes:` — what a caller may leave behind, as opposed to what they may see or reach.

A `rows:` policy keeps a caller away from other people's rows and says nothing about the row they
write, so on its own it lets an agent create an entry for somebody else. These tests are about the
rule that closes it: held against the row as it would be afterwards, refused as `not_permitted`,
the same in a preview, and no obstacle to a read.
"""

from dataclasses import replace
from pathlib import Path

import pytest

from loom import build
from loom.action import (
    APPLIED,
    NOT_PERMITTED,
    PREVIEWED,
    REFUSED,
    ActionError,
    EditLog,
    bind_writes,
    build_runtime,
)
from loom.auth import ClaimType, Principal
from loom.config import LoomConfig, McpAuth, McpConfig
from loom.errors import Diagnostics, SourceLoc
from loom.expr import parse as parse_expr
from loom.governance import Policy, PolicyError, bind_policies, parse_policies
from loom.mcp.server import build_server
from loom.resolver import bind_reads
from test_action import CUSTOMERS, FakeRowCatalog

VALID = Path(__file__).parent / "fixtures" / "valid"
CLAIMS = {"tier": ClaimType("string"), "groups": ClaimType("string", array=True)}


@pytest.fixture
def ontology():
    built, _ = build(VALID)
    return built


def _rule(text: str, object_type: str = "Customer", name: str = "own", **more) -> Policy:
    return Policy(name=name, object_type=object_type, writes=parse_expr(text), **more)


def _runtime(ontology, *policies):
    catalog = FakeRowCatalog(rows=CUSTOMERS)
    return catalog, build_runtime(ontology, LoomConfig(policies=policies), {"rest_main": catalog})


def _config(*policies, writes=True) -> LoomConfig:
    auth = McpAuth("https://issuer.test", "aud", "https://issuer.test/jwks", claims=CLAIMS)
    return LoomConfig(
        policies=policies, mcp=McpConfig(transport="http", writes=writes, auth=auth)
    )


def _principal(subject="alice", **claims) -> Principal:
    return Principal(
        subject=subject,
        issuer="https://issuer.test",
        client_id="client",
        claims={"sub": subject, "iss": "https://issuer.test", **claims},
    )


def _codes(result) -> list[str]:
    return [f.code for f in result.failures]


# ---- which row is judged ---------------------------------------------------------------


def test_a_modify_is_judged_by_the_row_it_would_leave(ontology):
    catalog, runtime = _runtime(ontology, _rule("object.tier != 'gold'"))
    refused = runtime.run("upgradeTier", {"customer": "c2", "newTier": "gold"})
    assert refused.status == REFUSED and _codes(refused) == [NOT_PERMITTED]
    assert catalog.writes == []

    # c1 *is* gold, and leaving gold is what the rule asks for: the row as it was is not judged.
    assert runtime.run("upgradeTier", {"customer": "c1", "newTier": "silver"}).status == APPLIED


def test_a_rule_may_be_about_a_property_the_action_does_not_set(ontology):
    """The row as read, with the effect on top."""
    catalog, runtime = _runtime(ontology, _rule("object.customerId == 'c1'"))
    assert _codes(runtime.run("upgradeTier", {"customer": "c2", "newTier": "gold"})) == [NOT_PERMITTED]
    assert runtime.run("upgradeTier", {"customer": "c1", "newTier": "silver"}).ok


def test_a_create_is_judged_too(ontology):
    order = {"orderId": "o9", "customerId": "c1", "total": "10.00"}
    catalog, runtime = _runtime(ontology, _rule("object.customerId == 'c2'", "Order"))
    assert _codes(runtime.run("createOrder", order)) == [NOT_PERMITTED]
    assert catalog.writes == []
    assert runtime.run("createOrder", {**order, "customerId": "c2"}).status == APPLIED


def test_a_rule_that_cannot_be_decided_does_not_hold(ontology):
    """`ltv` is null on c2. Ordering a null is undecided, and undecided writes nothing."""
    _, runtime = _runtime(ontology, _rule("object.ltv > 0"))
    assert _codes(runtime.run("upgradeTier", {"customer": "c2", "newTier": "gold"})) == [NOT_PERMITTED]


def test_a_delete_leaves_no_row_to_judge(ontology):
    catalog, runtime = _runtime(ontology, _rule("object.customerId == 'nobody'"))
    assert runtime.run("forgetCustomer", {"customer": "c1"}).status == APPLIED


def test_every_rule_must_hold_and_each_that_does_not_is_named(ontology):
    _, runtime = _runtime(
        ontology,
        _rule("object.tier != 'gold'", name="no-gold"),
        _rule("object.customerId == 'c1'", name="only-c1"),
        _rule("object.customerId != 'c9'", name="fine"),
    )
    result = runtime.run("upgradeTier", {"customer": "c2", "newTier": "gold"})
    assert [f.detail["policy"] for f in result.failures] == ["no-gold", "only-c1"]


# ---- how it says no ---------------------------------------------------------------------


def test_a_preview_refuses_what_the_run_would(ontology):
    catalog, runtime = _runtime(ontology, _rule("object.tier != 'gold'"))
    assert _codes(runtime.preview("upgradeTier", {"customer": "c2", "newTier": "gold"})) == [NOT_PERMITTED]
    assert runtime.preview("upgradeTier", {"customer": "c1", "newTier": "silver"}).status == PREVIEWED


def test_the_refusal_names_the_policy_and_no_value(ontology):
    _, runtime = _runtime(ontology, _rule("object.customerId == 'somebody-else'"))
    [failure] = runtime.run("upgradeTier", {"customer": "c2", "newTier": "gold"}).failures
    assert "'own'" in failure.message and failure.retryable is False
    assert "somebody-else" not in failure.message + repr(failure.detail)


def test_the_attempt_is_recorded(ontology):
    """Who tried to write what they may not is the question an edit log is for."""
    catalog, runtime = _runtime(ontology, _rule("object.tier != 'gold'"))
    result = runtime.run("upgradeTier", {"customer": "c2", "newTier": "gold"}, principal="iss#alice")
    [entry] = EditLog(catalog=catalog, writer=None).history()
    assert (entry["edit_id"], entry["status"], entry["principal"]) == (result.edit_id, REFUSED, "iss#alice")


# ---- a rule that names the caller ----------------------------------------------------------


def test_two_callers_may_write_different_rows(ontology):
    policy = _rule("object.tier == principal.tier")
    catalog = FakeRowCatalog(rows=CUSTOMERS)
    binding = bind_writes(ontology, _config(policy), {"rest_main": catalog})
    change = ("upgradeTier", {"customer": "c1", "newTier": "silver"})
    assert _codes(binding.for_(_principal(tier="gold")).run(*change)) == [NOT_PERMITTED]
    # A token without the claim is not a token that matches a null.
    assert _codes(binding.for_(_principal()).run(*change)) == [NOT_PERMITTED]
    assert binding.for_(_principal(tier="silver")).run(*change).status == APPLIED


def test_a_guard_says_whom_a_rule_is_for(ontology):
    policy = _rule("object.tier != 'gold'", when=parse_expr("principal.groups contains 'trainee'"))
    binding = bind_writes(ontology, _config(policy), {"rest_main": FakeRowCatalog(rows=CUSTOMERS)})
    change = ("upgradeTier", {"customer": "c2", "newTier": "gold"})
    assert _codes(binding.for_(_principal(groups=["trainee"])).run(*change)) == [NOT_PERMITTED]
    assert _codes(binding.for_(_principal()).run(*change)) == [NOT_PERMITTED]
    assert binding.for_(_principal(groups=["staff"])).run(*change).status == APPLIED


def test_a_surface_with_no_caller_may_not_write_and_may_still_read(ontology):
    """`loom run` cannot say who it is, so it refuses. `loom query` is unaffected: what a caller may
    write has no bearing on what they may read."""
    config = _config(_rule("object.tier == principal.tier"))
    catalogs = {"rest_main": FakeRowCatalog(rows=CUSTOMERS)}
    with pytest.raises(PolicyError, match="own names the caller"):
        build_runtime(ontology, config, catalogs)
    assert bind_reads(ontology, config, catalogs).for_(None).policies.predicate_for("Customer") is None


def test_a_rows_rule_that_names_the_caller_still_stops_a_read_without_one(ontology):
    policy = _rule("object.tier == 'gold'", rows=parse_expr("object.tier == principal.tier"))
    with pytest.raises(PolicyError, match="own names the caller"):
        bind_reads(ontology, _config(policy), {"rest_main": FakeRowCatalog()}).for_(None)


def test_a_stdio_server_needs_a_caller_only_if_it_can_write(ontology):
    policy = _rule("object.tier == principal.tier")
    catalogs = {"rest_main": FakeRowCatalog(rows=CUSTOMERS)}
    config = _config(policy)
    stdio = replace(config, mcp=replace(config.mcp, transport="stdio", writes=False))
    assert build_server(ontology, stdio, catalogs)
    with pytest.raises(PolicyError, match="own names the caller"):
        build_server(ontology, replace(stdio, mcp=replace(stdio.mcp, writes=True)), catalogs)


def test_a_runtime_nobody_was_selected_for_cannot_create(ontology):
    """A create reads no row, so this is the only place that would notice."""
    binding = bind_writes(
        ontology, _config(_rule("object.customerId == principal.sub", "Order")),
        {"rest_main": FakeRowCatalog(rows=CUSTOMERS)},
    )
    with pytest.raises(ActionError, match="never decided"):
        binding.announcing().run("createOrder", {"orderId": "o9", "customerId": "c1", "total": "1"})


# ---- what is refused before anything runs ------------------------------------------------------


@pytest.mark.parametrize(
    "text, reason",
    [
        ("object.tierr == 'gold'", "tierr"),
        ("object.tier == principal.teir", "teir"),
        ("lower(object.tier) == 'gold'", "lower"),
        ("principal.tier == 'gold'", "names no property"),
    ],
)
def test_a_rule_that_does_not_fit_the_spec_is_refused(ontology, text, reason):
    with pytest.raises(PolicyError, match=reason):
        bind_policies(ontology, [_rule(text)], CLAIMS)


def test_a_rule_about_a_masked_property_is_refused_in_either_order(ontology):
    """Whether a change was refused would say something about the value the mask withholds."""
    mask = Policy(name="hide", object_type="Customer", mask=("ltv",))
    rule = _rule("object.ltv > 100")
    for policies in ([mask, rule], [rule, mask]):
        with pytest.raises(PolicyError, match="'hide' masks"):
            bind_policies(ontology, policies)


def _parse(entry):
    diag = Diagnostics()
    return parse_policies([entry], SourceLoc("loom.yaml"), diag), [e.message for e in diag.errors]


def test_the_key_is_read_from_a_config():
    [policy], errors = _parse(
        {"name": "p", "objectType": "Customer", "writes": "object.tier == principal.tier"}
    )
    assert errors == [] and policy.writes.raw == "object.tier == principal.tier"
    assert policy.conditional and policy.rows is None

    [policy], errors = _parse(
        {"name": "p", "objectType": "Customer", "when": "principal.x == 'a'", "writes": "object.tier == 'gold'"}
    )
    assert errors == [] and policy.when is not None


@pytest.mark.parametrize("value", ["", 3, "object.tier =="])
def test_a_rule_that_is_not_an_expression_is_refused(value):
    policies, errors = _parse({"name": "p", "objectType": "Customer", "writes": value})
    assert policies == () and "'writes'" in errors[0]


# ---- what the surface says -------------------------------------------------------------------------


def test_only_the_tools_a_rule_touches_mention_it(ontology):
    catalogs = {"rest_main": FakeRowCatalog(rows=CUSTOMERS)}
    plain, _ = build_server(ontology, _config(), catalogs)
    ruled, _ = build_server(ontology, _config(_rule("object.tier == principal.tier")), catalogs)
    changed = {n for n, t in ruled.tools.items() if t.description != plain.tools[n].description}
    assert changed == {"run_upgrade_tier"}
    assert "not_permitted" in ruled.tools["run_upgrade_tier"].description
    assert all(t.input_schema == plain.tools[n].input_schema for n, t in ruled.tools.items())


def test_the_banner_tells_the_operator(ontology):
    from loom.cli import _governance_mode

    resolver = bind_reads(ontology, _config(_rule("object.tier == principal.tier")), {"rest_main": None})
    line, scope = _governance_mode(resolver.announcing())
    assert "limit what may be written to Customer (by own)" in line
    assert "reads are not affected" in scope
