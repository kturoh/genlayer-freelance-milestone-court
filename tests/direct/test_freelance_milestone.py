"""Direct-mode tests for FreelanceMilestoneCourt (genlayer-test 0.30.1).

Toolchain notes — read before touching the harness (see also
``tests/direct/conftest.py``):

- genlayer-test 0.30.1 targets the GenVM v0.3 SDK layout; the v0.6 std
  moved modules under ``genlayer.py.*``. ``conftest.py`` rebinds the
  loader's helpers and its contract allocator to the v0.6 layout.
- The v0.6 std snapshots ``gl.message`` once, at contract import time,
  and the loader only injects the message then. ``_sync_message()``
  rebuilds that snapshot from the VM before every call, so sender /
  value / warp changes made by a test are actually seen by the contract.
- The loader never captures the ``run_nondet_unsafe`` validator in this
  version (its patch targets ``genlayer.vm``, which does not exist in the
  v0.6 std, and only covers ``run_nondet`` anyway).
  ``_install_nondet_shim()`` aliases ``genlayer.vm`` to
  ``genlayer.gl.vm`` and replaces ``run_nondet_unsafe`` with a direct
  executor that records the validator for ``vm.run_validator()``.
- ``emit_transfer`` is a no-op in direct mode (the mock has no handler
  for the transfer message) and a payable ``value`` is not deducted from
  the sender. These tests therefore assert the contract's own payout
  accounting (``freelancer_paid`` / ``client_paid`` / ``status`` /
  ``outcome``), not balances. Real value movement is only exercised on a
  live network / GenLayer Studio.
- Always run pytest with stdin from ``/dev/null``: the std reads the
  message context from fd 0 at import time, and a bare ``pytest`` run
  inherits a pipe that blocks forever on the first contract import.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

AMOUNT = 10 * 10**18  # 10 GEN milestone escrow, in atto units
T0 = "2026-11-30T00:00:00Z"
T0_EPOCH = int(datetime(2026, 11, 30, tzinfo=timezone.utc).timestamp())
DAY = 86400

FREELANCER_EVIDENCE = "Delivered: homepage redesign, Figma link + live staging URL, all 5 sections done."
CLIENT_CLAIM = "Homepage missing the pricing section and the contact form does not submit."
CLIENT_EVIDENCE = "Screenshots of the staging site: no pricing section, contact form error."
EVIDENCE_URL = "https://example.com/delivery-proof"
EVIDENCE_PAGE = "Delivery report: homepage redesign complete, staging link live."


# --------------------------------------------------------------------------
# harness helpers
# --------------------------------------------------------------------------


def _sync_message(vm):
    """Rebuild the v0.6 std's ``gl.message`` snapshot from the VM state.

    The std builds ``gl.message`` once at import from the dict decoded
    off fd 0; later ``vm.sender`` / ``vm.value`` / ``vm.warp`` changes
    are invisible to the contract unless this runs first.
    """
    import genlayer.gl as gl_mod
    import genlayer._internal.msg as msg_mod
    from genlayer.py.types import Address, u256

    raw = vm.get_message_raw()

    def _addr(a):
        return a if isinstance(a, Address) else Address(a)

    message_raw = msg_mod.message_raw
    message_raw.clear()
    message_raw.update(
        {
            "contract_address": _addr(raw["contract_address"]),
            "sender_address": _addr(raw["sender_address"]),
            "origin_address": _addr(raw["origin_address"]),
            "stack": raw["stack"],
            "value": u256(raw["value"]),
            "datetime": raw["datetime"],
            "is_init": raw["is_init"],
            "chain_id": u256(raw["chain_id"]),
            "create2": raw["create2"],
            "entry_kind": raw["entry_kind"],
            "entry_data": raw["entry_data"],
            "entry_stage_data": raw["entry_stage_data"],
        }
    )
    gl_mod.message = gl_mod.MessageType(
        contract_address=message_raw["contract_address"],
        sender_address=message_raw["sender_address"],
        origin_address=message_raw["origin_address"],
        value=u256(message_raw["value"]),
        chain_id=u256(message_raw["chain_id"]),
    )


def _install_nondet_shim(vm):
    """Make ``run_nondet_unsafe`` testable in direct mode.

    Aliases ``genlayer.vm`` (missing in the v0.6 std) to
    ``genlayer.gl.vm`` so ``vm.run_validator()`` can import it, and
    replaces ``run_nondet_unsafe`` with a direct executor that runs the
    leader immediately and records ``(result, leader, validator)`` for
    ``vm.run_validator()``.
    """
    import sys

    import genlayer.gl.vm as gl_vm
    from gltest.direct import wasi_mock

    sys.modules.setdefault("genlayer.vm", gl_vm)
    if getattr(gl_vm, "_direct_test_patched", False):
        return

    def _direct_run_nondet_unsafe(leader_fn, validator_fn, /):
        _vm = wasi_mock.get_vm()
        _vm._in_nondet = True
        try:
            result = leader_fn()
        finally:
            _vm._in_nondet = False
        _vm._captured_validators.append((result, leader_fn, validator_fn))
        return result

    gl_vm.run_nondet_unsafe = _direct_run_nondet_unsafe
    gl_vm._direct_test_patched = True


def _hex(addr) -> str:
    """Canonical checksummed-hex string for a test address."""
    from genlayer.py.types import Address

    return Address(addr).as_hex if not isinstance(addr, Address) else addr.as_hex


@pytest.fixture
def env(direct_vm, direct_deploy, direct_alice, direct_bob):
    contract = direct_deploy("contracts/freelance_milestone.py")
    _install_nondet_shim(direct_vm)
    direct_vm.warp(T0)
    _sync_message(direct_vm)
    return SimpleNamespace(
        vm=direct_vm, contract=contract, client=direct_alice, freelancer=direct_bob
    )


def _as(env, addr):
    """Act as ``addr`` for the next call(s)."""
    env.vm.sender = addr
    _sync_message(env.vm)


def _warp(env, iso):
    env.vm.warp(iso)
    _sync_message(env.vm)


def _create(env, amount=AMOUNT, delivery_days=30, dispute_days=7, freelancer=None):
    env.vm.deal(env.client, 100 * AMOUNT)
    _as(env, env.client)
    env.vm.value = amount
    _sync_message(env.vm)
    milestone_id = env.contract.create_milestone(
        freelancer if freelancer is not None else env.freelancer,
        "Homepage redesign",
        "Redesign the company homepage: 5 sections, responsive, contact form working.",
        delivery_days,
        dispute_days,
    )
    env.vm.value = 0
    _sync_message(env.vm)
    return milestone_id


def _record(env, milestone_id):
    return json.loads(env.contract.get_milestone(milestone_id))


def _deliver(env, milestone_id, evidence=FREELANCER_EVIDENCE, url=""):
    _as(env, env.freelancer)
    env.contract.submit_delivery(milestone_id, evidence, url)


def _confirm(env, milestone_id):
    _as(env, env.client)
    env.contract.confirm_delivery(milestone_id)


def _dispute(env, milestone_id, claim=CLIENT_CLAIM, evidence=CLIENT_EVIDENCE):
    _as(env, env.client)
    env.contract.open_dispute(milestone_id, claim, evidence)


def _disputed(env, with_url=False):
    milestone_id = _create(env)
    _deliver(env, milestone_id, url=EVIDENCE_URL if with_url else "")
    _dispute(env, milestone_id)
    return milestone_id


def _mock_verdict(vm, verdict, freelancer_bps=0, confidence=80, reasoning="Judged."):
    vm.mock_llm(
        "adjudicator",
        json.dumps(
            {
                "verdict": verdict,
                "freelancer_bps": freelancer_bps,
                "confidence": confidence,
                "reasoning": reasoning,
            }
        ),
    )


def _mock_page(vm, body=EVIDENCE_PAGE):
    vm.mock_web("example.com", {"body": body})


def _adjudicate(env, milestone_id):
    _as(env, env.client)
    env.contract.adjudicate(milestone_id)


# --------------------------------------------------------------------------
# creation
# --------------------------------------------------------------------------


def test_create_and_read_fields(env):
    milestone_id = _create(env)
    assert milestone_id == 0
    rec = _record(env, 0)
    assert rec["client"] == _hex(env.client)
    assert rec["freelancer"] == _hex(env.freelancer)
    assert rec["amount"] == AMOUNT
    assert rec["title"] == "Homepage redesign"
    assert rec["status"] == "FUNDED"
    assert rec["created_at"] == T0_EPOCH
    assert rec["delivery_deadline"] == T0_EPOCH + 30 * DAY
    assert rec["dispute_deadline"] == T0_EPOCH + 37 * DAY
    assert rec["delivery_evidence"] == ""
    assert rec["freelancer_paid"] == 0
    assert rec["client_paid"] == 0


def test_total_milestones_counts(env):
    _create(env)
    _create(env)
    assert env.contract.total_milestones() == 2


def test_create_rejects_zero_value(env):
    with env.vm.expect_revert("Milestone amount must be positive"):
        _create(env, amount=0)


def test_create_rejects_same_client_and_freelancer(env):
    with env.vm.expect_revert("Client and freelancer must differ"):
        _create(env, freelancer=env.client)


def test_create_rejects_zero_address_freelancer(env):
    zero = bytes(20)
    with env.vm.expect_revert("Freelancer address must be set"):
        _create(env, freelancer=zero)


@pytest.mark.parametrize("title", ["", "x" * 201])
def test_create_rejects_bad_title(env, title):
    env.vm.deal(env.client, 100 * AMOUNT)
    _as(env, env.client)
    env.vm.value = AMOUNT
    _sync_message(env.vm)
    with env.vm.expect_revert("Title must be"):
        env.contract.create_milestone(env.freelancer, title, "desc", 30, 7)


def test_create_rejects_empty_description(env):
    env.vm.deal(env.client, 100 * AMOUNT)
    _as(env, env.client)
    env.vm.value = AMOUNT
    _sync_message(env.vm)
    with env.vm.expect_revert("Description must be"):
        env.contract.create_milestone(env.freelancer, "title", "", 30, 7)


@pytest.mark.parametrize("delivery_days,dispute_days", [(0, 7), (181, 7), (30, 0), (30, 31)])
def test_create_rejects_bad_windows(env, delivery_days, dispute_days):
    with env.vm.expect_revert("window must be"):
        _create(env, delivery_days=delivery_days, dispute_days=dispute_days)


def test_unknown_milestone_id_rejected(env):
    with env.vm.expect_revert("Unknown milestone id"):
        env.contract.get_milestone(99)


# --------------------------------------------------------------------------
# happy path + role / state guards
# --------------------------------------------------------------------------


def test_happy_path_confirm_pays_freelancer_in_full(env):
    milestone_id = _create(env)
    _deliver(env, milestone_id)
    _confirm(env, milestone_id)
    rec = _record(env, milestone_id)
    assert rec["status"] == "CONFIRMED"
    assert rec["outcome"] == "release"
    assert rec["freelancer_bps"] == 10000
    assert rec["freelancer_paid"] == AMOUNT
    assert rec["client_paid"] == 0


def test_only_freelancer_can_submit_delivery(env):
    milestone_id = _create(env)
    _as(env, env.client)
    with env.vm.expect_revert("Only the freelancer can do this"):
        env.contract.submit_delivery(milestone_id, FREELANCER_EVIDENCE, "")


def test_only_client_can_confirm(env):
    milestone_id = _create(env)
    _deliver(env, milestone_id)
    _as(env, env.freelancer)
    with env.vm.expect_revert("Only the client can do this"):
        env.contract.confirm_delivery(milestone_id)


def test_confirm_requires_delivered_state(env):
    milestone_id = _create(env)
    _as(env, env.client)
    with env.vm.expect_revert("Only a delivered milestone can be confirmed"):
        env.contract.confirm_delivery(milestone_id)


def test_submit_delivery_twice_rejected(env):
    milestone_id = _create(env)
    _deliver(env, milestone_id)
    _as(env, env.freelancer)
    with env.vm.expect_revert("Only a funded milestone can be delivered"):
        env.contract.submit_delivery(milestone_id, FREELANCER_EVIDENCE, "")


def test_submit_rejects_empty_evidence_and_bad_url(env):
    milestone_id = _create(env)
    _as(env, env.freelancer)
    with env.vm.expect_revert("Delivery evidence must be"):
        env.contract.submit_delivery(milestone_id, "", "")
    with env.vm.expect_revert("Evidence URL must be an http(s) URL"):
        env.contract.submit_delivery(milestone_id, FREELANCER_EVIDENCE, "ftp://example.com/x")


def test_submit_after_delivery_deadline_rejected(env):
    milestone_id = _create(env)
    _warp(env, "2026-12-31T00:00:01Z")  # past 2026-12-30 delivery deadline
    _as(env, env.freelancer)
    with env.vm.expect_revert("Delivery deadline has passed"):
        env.contract.submit_delivery(milestone_id, FREELANCER_EVIDENCE, "")


def test_double_confirm_rejected(env):
    milestone_id = _create(env)
    _deliver(env, milestone_id)
    _confirm(env, milestone_id)
    _as(env, env.client)
    with env.vm.expect_revert("Only a delivered milestone can be confirmed"):
        env.contract.confirm_delivery(milestone_id)


def test_dispute_requires_delivered_state(env):
    milestone_id = _create(env)
    _as(env, env.client)
    with env.vm.expect_revert("Only a delivered milestone can be disputed"):
        env.contract.open_dispute(milestone_id, CLIENT_CLAIM, CLIENT_EVIDENCE)


# --------------------------------------------------------------------------
# timeouts
# --------------------------------------------------------------------------


def test_timeout_refund_after_delivery_deadline(env):
    milestone_id = _create(env)
    _warp(env, "2026-12-31T00:00:01Z")  # past 2026-12-30 delivery deadline
    _as(env, env.client)
    env.contract.claim_delivery_timeout_refund(milestone_id)
    rec = _record(env, milestone_id)
    assert rec["status"] == "REFUNDED"
    assert rec["outcome"] == "refund"
    assert rec["client_paid"] == AMOUNT
    assert rec["freelancer_paid"] == 0


def test_timeout_refund_before_deadline_rejected(env):
    milestone_id = _create(env)
    _as(env, env.client)
    with env.vm.expect_revert("Delivery deadline has not passed yet"):
        env.contract.claim_delivery_timeout_refund(milestone_id)


def test_refunded_milestone_is_final(env):
    milestone_id = _create(env)
    _warp(env, "2026-12-31T00:00:01Z")
    _as(env, env.client)
    env.contract.claim_delivery_timeout_refund(milestone_id)
    with env.vm.expect_revert("Only a funded, undelivered milestone can be refunded"):
        env.contract.claim_delivery_timeout_refund(milestone_id)
    _as(env, env.freelancer)
    with env.vm.expect_revert("Only a funded milestone can be delivered"):
        env.contract.submit_delivery(milestone_id, FREELANCER_EVIDENCE, "")


def test_silent_client_collect_after_dispute_window(env):
    milestone_id = _create(env)
    _deliver(env, milestone_id)
    _warp(env, "2027-01-07T00:00:01Z")  # past 2027-01-06 dispute deadline
    _as(env, env.freelancer)
    env.contract.claim_after_window(milestone_id)
    rec = _record(env, milestone_id)
    assert rec["status"] == "CONFIRMED"
    assert rec["outcome"] == "release"
    assert rec["freelancer_paid"] == AMOUNT
    assert rec["client_paid"] == 0


def test_collect_before_window_and_confirm_after_window_rejected(env):
    milestone_id = _create(env)
    _deliver(env, milestone_id)
    _as(env, env.freelancer)
    with env.vm.expect_revert("Dispute window has not closed yet"):
        env.contract.claim_after_window(milestone_id)
    _warp(env, "2027-01-07T00:00:01Z")
    _as(env, env.client)
    with env.vm.expect_revert("Dispute window has closed"):
        env.contract.confirm_delivery(milestone_id)


# --------------------------------------------------------------------------
# disputes
# --------------------------------------------------------------------------


def test_dispute_flow_and_second_dispute_rejected(env):
    milestone_id = _disputed(env)
    rec = _record(env, milestone_id)
    assert rec["status"] == "DISPUTED"
    assert rec["disputer"] == "client"
    assert rec["dispute_claim"] == CLIENT_CLAIM
    _as(env, env.client)
    with env.vm.expect_revert("Only a delivered milestone can be disputed"):
        env.contract.open_dispute(milestone_id, "again", "again")


def test_only_client_can_dispute(env, direct_charlie):
    milestone_id = _create(env)
    _deliver(env, milestone_id)
    _as(env, direct_charlie)
    with env.vm.expect_revert("Only the client can do this"):
        env.contract.open_dispute(milestone_id, CLIENT_CLAIM, CLIENT_EVIDENCE)


def test_dispute_rejects_empty_claim_or_evidence(env):
    milestone_id = _create(env)
    _deliver(env, milestone_id)
    _as(env, env.client)
    with env.vm.expect_revert("Dispute claim must be"):
        env.contract.open_dispute(milestone_id, "", CLIENT_EVIDENCE)
    with env.vm.expect_revert("Dispute evidence must be"):
        env.contract.open_dispute(milestone_id, CLIENT_CLAIM, "")


# --------------------------------------------------------------------------
# adjudication
# --------------------------------------------------------------------------


def test_adjudicate_release_pays_freelancer_in_full(env):
    milestone_id = _disputed(env)
    _mock_verdict(env.vm, "release", freelancer_bps=10000, confidence=90)
    _adjudicate(env, milestone_id)
    rec = _record(env, milestone_id)
    assert rec["status"] == "ADJUDICATED"
    assert rec["outcome"] == "release"
    assert rec["freelancer_bps"] == 10000
    assert rec["freelancer_paid"] == AMOUNT
    assert rec["client_paid"] == 0
    assert rec["confidence"] == 90
    assert env.vm.run_validator() is True


def test_adjudicate_refund(env):
    milestone_id = _disputed(env)
    _mock_verdict(env.vm, "refund", freelancer_bps=0, confidence=85)
    _adjudicate(env, milestone_id)
    rec = _record(env, milestone_id)
    assert rec["status"] == "ADJUDICATED"
    assert rec["outcome"] == "refund"
    assert rec["freelancer_paid"] == 0
    assert rec["client_paid"] == AMOUNT
    assert env.vm.run_validator() is True


def test_adjudicate_split(env):
    milestone_id = _disputed(env)
    _mock_verdict(env.vm, "split", freelancer_bps=6000, confidence=70)
    _adjudicate(env, milestone_id)
    rec = _record(env, milestone_id)
    assert rec["status"] == "ADJUDICATED"
    assert rec["outcome"] == "split"
    assert rec["freelancer_bps"] == 6000
    assert rec["freelancer_paid"] == 6 * 10**18
    assert rec["client_paid"] == 4 * 10**18
    assert env.vm.run_validator() is True


def test_adjudicate_with_evidence_url_uses_fetched_page(env):
    milestone_id = _disputed(env, with_url=True)
    _mock_page(env.vm)
    _mock_verdict(env.vm, "release", freelancer_bps=10000, confidence=95)
    _adjudicate(env, milestone_id)
    rec = _record(env, milestone_id)
    assert rec["outcome"] == "release"
    assert rec["freelancer_paid"] == AMOUNT


def test_adjudicate_tolerates_dead_evidence_url(env):
    # No web mock registered: the fetch fails, the text evidence alone
    # is still judged and adjudication must not block.
    milestone_id = _disputed(env, with_url=True)
    _mock_verdict(env.vm, "release", freelancer_bps=10000, confidence=60)
    _adjudicate(env, milestone_id)
    rec = _record(env, milestone_id)
    assert rec["status"] == "ADJUDICATED"
    assert rec["outcome"] == "release"


def test_adjudicate_rejects_unparsable_llm(env):
    milestone_id = _disputed(env)
    env.vm.mock_llm("adjudicator", "not json at all")
    with env.vm.expect_revert("[LLM_ERROR]"):
        _adjudicate(env, milestone_id)


def test_adjudicate_requires_disputed_state(env):
    milestone_id = _create(env)
    _mock_verdict(env.vm, "release", freelancer_bps=10000)
    with env.vm.expect_revert("Only a disputed milestone can be adjudicated"):
        _adjudicate(env, milestone_id)
    _deliver(env, milestone_id)
    _dispute(env, milestone_id)
    _adjudicate(env, milestone_id)
    with env.vm.expect_revert("Only a disputed milestone can be adjudicated"):
        _adjudicate(env, milestone_id)


def test_validator_disagrees_when_llm_changes(env):
    milestone_id = _disputed(env)
    _mock_verdict(env.vm, "release", freelancer_bps=10000, confidence=90)
    _adjudicate(env, milestone_id)
    # The validator re-runs the adjudication against the CURRENT mocks:
    # with a different verdict now, it must disagree.
    env.vm.clear_mocks()
    _mock_verdict(env.vm, "refund", freelancer_bps=0, confidence=90)
    assert env.vm.run_validator() is False


def test_validator_rejects_leader_error(env):
    import genlayer.gl.vm as gl_vm

    milestone_id = _disputed(env)
    _mock_verdict(env.vm, "release", freelancer_bps=10000, confidence=90)
    _adjudicate(env, milestone_id)
    # Leader errored, validator re-running the same work succeeds:
    # canonical handling says disagree (a new leader must be picked).
    assert (
        env.vm.run_validator(
            leader_error=gl_vm.UserError("[EXPECTED] simulated leader failure")
        )
        is False
    )


# --------------------------------------------------------------------------
# exact consensus (DESIGN FIX, 5 Dec 2026)
# --------------------------------------------------------------------------
# The Dec 4 rejection: the validator accepted splits within ±500 bps of
# its own verdict while the contract paid the leader's raw share, so
# validators agreeing on 50% could still settle at 45% or 55%. The fix
# requires the freelancer_bps to match EXACTLY (zero tolerance), so
# consensus binds the actual payout amounts. In direct mode the leader
# execution already writes the local state; ``run_validator() is False``
# is the signal that consensus rejects the outcome — on a live network
# that means NO settlement and NO payout.


@pytest.mark.parametrize("validator_bps", [4500, 5500])
def test_validator_rejects_split_within_500_bps(env, validator_bps):
    milestone_id = _disputed(env)
    _mock_verdict(env.vm, "split", freelancer_bps=5000, confidence=80)
    _adjudicate(env, milestone_id)
    # The validator re-runs against the CURRENT mocks: a 45% (or 55%)
    # re-run must disagree with the leader's 50%, even though it is
    # within the old ±500 tolerance.
    env.vm.clear_mocks()
    _mock_verdict(env.vm, "split", freelancer_bps=validator_bps, confidence=80)
    assert env.vm.run_validator() is False


def test_exact_consensus_split_2500_pays_exactly(env):
    milestone_id = _disputed(env)
    _mock_verdict(env.vm, "split", freelancer_bps=2500, confidence=80)
    _adjudicate(env, milestone_id)
    rec = _record(env, milestone_id)
    assert rec["status"] == "ADJUDICATED"
    assert rec["outcome"] == "split"
    assert rec["freelancer_bps"] == 2500
    # 10 GEN at 2500 bps pays the freelancer exactly 2.5 GEN, client 7.5 GEN.
    assert rec["freelancer_paid"] == 25 * 10**17
    assert rec["client_paid"] == 75 * 10**17
    assert rec["freelancer_paid"] + rec["client_paid"] == AMOUNT
    assert env.vm.run_validator() is True


def test_exact_consensus_release_pays_exactly(env):
    milestone_id = _disputed(env)
    _mock_verdict(env.vm, "release", freelancer_bps=10000, confidence=90)
    _adjudicate(env, milestone_id)
    rec = _record(env, milestone_id)
    assert rec["status"] == "ADJUDICATED"
    assert rec["outcome"] == "release"
    assert rec["freelancer_bps"] == 10000
    assert rec["freelancer_paid"] == AMOUNT
    assert rec["client_paid"] == 0
    assert env.vm.run_validator() is True


def test_exact_consensus_refund_pays_exactly(env):
    milestone_id = _disputed(env)
    _mock_verdict(env.vm, "refund", freelancer_bps=0, confidence=85)
    _adjudicate(env, milestone_id)
    rec = _record(env, milestone_id)
    assert rec["status"] == "ADJUDICATED"
    assert rec["outcome"] == "refund"
    assert rec["freelancer_bps"] == 0
    assert rec["freelancer_paid"] == 0
    assert rec["client_paid"] == AMOUNT
    assert env.vm.run_validator() is True


def test_exact_consensus_keeps_confidence_tolerance(env):
    # Confidence still tolerates ±20 (it does not affect the payout) as
    # long as the split itself matches exactly.
    milestone_id = _disputed(env)
    _mock_verdict(env.vm, "split", freelancer_bps=5000, confidence=80)
    _adjudicate(env, milestone_id)
    env.vm.clear_mocks()
    _mock_verdict(env.vm, "split", freelancer_bps=5000, confidence=95)
    assert env.vm.run_validator() is True
    env.vm.clear_mocks()
    _mock_verdict(env.vm, "split", freelancer_bps=5000, confidence=55)
    assert env.vm.run_validator() is False
