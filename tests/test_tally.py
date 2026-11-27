"""Unit tests for the vote-power tally (no Flask needed)."""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tally  # noqa: E402

SAMPLE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "sample_ledger.json")


def load_sample():
    with open(SAMPLE, encoding="utf-8") as handle:
        return tally.parse_records(json.load(handle))


def build(*records):
    """Parse hand-written records; seq defaults to list order."""
    return tally.parse_records(list(records))


def bal(block, address, amount):
    return {"block": block, "kind": "balance", "address": address, "amount": amount}


def dele(block, address, delegate):
    return {"block": block, "kind": "delegate", "address": address, "delegate": delegate}


def vote(block, address, choice):
    return {"block": block, "kind": "vote", "address": address, "choice": choice}


def withdraw(block, address):
    return {"block": block, "kind": "withdraw", "address": address}


def outcomes(result):
    return {item.holder: (item.amount, item.outcome, item.beneficiary)
            for item in result.attributions}


class ValidationTests(unittest.TestCase):
    def test_rejects_amount_beyond_safe_integer(self):
        with self.assertRaises(tally.LedgerError):
            build(bal(1, "a", tally.MAX_SAFE_INTEGER + 1))

    def test_rejects_total_power_beyond_safe_integer(self):
        half = tally.MAX_SAFE_INTEGER // 2 + 1
        records = build(bal(1, "a", half), bal(1, "b", half))
        with self.assertRaises(tally.LedgerError):
            tally.tally(records, 1, 1)

    def test_accepts_safe_integer_boundary(self):
        records = build(bal(1, "a", tally.MAX_SAFE_INTEGER))
        result = tally.tally(records, 1, 1)
        self.assertEqual(result.total_power, tally.MAX_SAFE_INTEGER)

    def test_rejects_negative_balance(self):
        with self.assertRaises(tally.LedgerError):
            build(bal(1, "a", -1))

    def test_rejects_float_amount(self):
        with self.assertRaises(tally.LedgerError):
            build({"block": 1, "kind": "balance", "address": "a", "amount": 1.5})

    def test_rejects_bool_amount(self):
        with self.assertRaises(tally.LedgerError):
            build({"block": 1, "kind": "balance", "address": "a", "amount": True})

    def test_rejects_unknown_kind(self):
        with self.assertRaises(tally.LedgerError):
            build({"block": 1, "kind": "transfer", "address": "a"})

    def test_rejects_duplicate_seq(self):
        with self.assertRaises(tally.LedgerError):
            build({"seq": 1, "block": 1, "kind": "vote", "address": "a", "choice": "for"},
                  {"seq": 1, "block": 2, "kind": "vote", "address": "a", "choice": "for"})

    def test_rejects_deadline_before_snapshot(self):
        records = build(bal(1, "a", 10))
        with self.assertRaises(tally.LedgerError):
            tally.tally(records, 5, 4)

    def test_rejects_too_many_records(self):
        records = [bal(1, "a", 1)] * (tally.MAX_RECORDS + 1)
        with self.assertRaises(tally.LedgerError):
            tally.parse_records(records)

    def test_rejects_too_many_addresses(self):
        records = [bal(1, f"addr{i}", 1) for i in range(tally.MAX_ADDRESSES + 1)]
        with self.assertRaises(tally.LedgerError):
            tally.parse_records(records)

    def test_accepts_limit_boundaries(self):
        records = [bal(1, f"addr{i}", 1) for i in range(tally.MAX_ADDRESSES)]
        self.assertEqual(len(tally.parse_records(records)), tally.MAX_ADDRESSES)

    def test_accepts_bare_records_object(self):
        records = tally.parse_records({"records": [bal(1, "a", 5)]})
        self.assertEqual(len(records), 1)


class SnapshotTests(unittest.TestCase):
    def test_balance_latest_in_window_wins(self):
        records = build(bal(1, "a", 10), bal(2, "a", 25), bal(3, "a", 4))
        result = tally.tally(records, 2, 3)
        self.assertEqual(result.attributions[0].amount, 25)

    def test_same_block_uses_input_order(self):
        records = build(bal(5, "a", 10), bal(5, "a", 20))
        self.assertEqual(tally.tally(records, 5, 5).attributions[0].amount, 20)
        records = build(bal(5, "a", 20), bal(5, "a", 10))
        self.assertEqual(tally.tally(records, 5, 5).attributions[0].amount, 10)

    def test_records_are_ordered_by_block_then_seq(self):
        # Explicit seq values place the block-2 update before the block-1 one.
        raw = [
            {"seq": 9, "block": 2, "kind": "balance", "address": "a", "amount": 2},
            {"seq": 1, "block": 1, "kind": "balance", "address": "a", "amount": 1},
        ]
        result = tally.tally(tally.parse_records(raw), 2, 2)
        self.assertEqual(result.attributions[0].amount, 2)

    def test_post_snapshot_balance_ignored(self):
        records = build(bal(1, "a", 10), bal(6, "a", 999))
        self.assertEqual(tally.tally(records, 5, 9).attributions[0].amount, 10)

    def test_balance_at_snapshot_block_included(self):
        records = build(bal(5, "a", 10))
        self.assertEqual(tally.tally(records, 5, 9).attributions[0].amount, 10)

    def test_latest_delegation_in_snapshot_wins(self):
        records = build(
            bal(1, "a", 10), bal(1, "b", 1), bal(1, "c", 1),
            vote(6, "b", "for"), vote(6, "c", "against"),
            dele(2, "a", "b"), dele(3, "a", "c"),
        )
        result = tally.tally(records, 5, 9)
        self.assertEqual(outcomes(result)["a"], (10, "against", "c"))

    def test_delegation_after_snapshot_ignored(self):
        records = build(
            bal(1, "a", 10), bal(1, "b", 1),
            vote(6, "b", "for"),
            dele(3, "a", "b"), dele(6, "a", "b"),
        )
        result = tally.tally(records, 5, 9)
        self.assertEqual(outcomes(result)["a"], (10, "for", "b"))

    def test_self_delegation_is_a_cycle(self):
        # a -> a revisits an address that has not voted: not counted.
        records = build(
            bal(1, "a", 10), bal(1, "b", 1),
            vote(6, "b", "for"),
            dele(2, "a", "b"), dele(3, "a", "a"),
        )
        result = tally.tally(records, 5, 9)
        self.assertEqual(outcomes(result)["a"], (10, "not_counted", None))
        self.assertEqual(result.by_holder()["a"].reason, tally.STOP_CYCLE)

    def test_unknown_delegate_is_dangling(self):
        records = build(bal(1, "a", 10), dele(2, "a", "ghost"))
        result = tally.tally(records, 5, 9)
        item = result.attributions[0]
        self.assertEqual(item.outcome, "not_counted")
        self.assertEqual(item.reason, tally.STOP_NO_DELEGATE)
        self.assertEqual([hop.address for hop in item.path], ["a", "ghost"])

    def test_holder_vote_short_circuits_dangling_delegate(self):
        records = build(bal(1, "a", 10), vote(6, "a", "for"), dele(2, "a", "ghost"))
        self.assertEqual(outcomes(tally.tally(records, 5, 9))["a"], (10, "for", "a"))


class ReceiptTests(unittest.TestCase):
    def test_vote_in_window_counts(self):
        records = build(bal(1, "a", 10), vote(6, "a", "for"))
        self.assertEqual(outcomes(tally.tally(records, 5, 9))["a"], (10, "for", "a"))

    def test_vote_at_snapshot_block_ignored(self):
        # Only receipts strictly after the snapshot block count.
        records = build(bal(1, "a", 10), vote(5, "a", "for"))
        self.assertEqual(outcomes(tally.tally(records, 5, 9))["a"], (10, "not_counted", None))

    def test_vote_after_deadline_ignored(self):
        records = build(bal(1, "a", 10), vote(10, "a", "for"))
        self.assertEqual(outcomes(tally.tally(records, 5, 9))["a"], (10, "not_counted", None))

    def test_vote_at_deadline_counts(self):
        records = build(bal(1, "a", 10), vote(9, "a", "against"))
        self.assertEqual(outcomes(tally.tally(records, 5, 9))["a"], (10, "against", "a"))

    def test_last_receipt_wins(self):
        records = build(
            bal(1, "a", 10),
            vote(6, "a", "for"), vote(7, "a", "against"),
        )
        self.assertEqual(outcomes(tally.tally(records, 5, 9))["a"], (10, "against", "a"))

    def test_last_receipt_wins_within_same_block(self):
        records = build(
            bal(1, "a", 10),
            vote(6, "a", "for"), vote(6, "a", "against"),
        )
        self.assertEqual(outcomes(tally.tally(records, 5, 9))["a"], (10, "against", "a"))

    def test_withdraw_after_vote_means_not_voted(self):
        records = build(bal(1, "a", 10), vote(6, "a", "for"), withdraw(7, "a"))
        result = tally.tally(records, 5, 9)
        self.assertEqual(outcomes(result)["a"], (10, "not_counted", None))
        self.assertEqual(result.attributions[0].reason, tally.STOP_WITHDRAWN)

    def test_vote_after_withdraw_counts(self):
        records = build(bal(1, "a", 10), withdraw(6, "a"), vote(7, "a", "for"))
        self.assertEqual(outcomes(tally.tally(records, 5, 9))["a"], (10, "for", "a"))

    def test_withdraw_outside_window_ignored(self):
        records = build(bal(1, "a", 10), vote(6, "a", "for"), withdraw(10, "a"))
        self.assertEqual(outcomes(tally.tally(records, 5, 9))["a"], (10, "for", "a"))

    def test_snapshot_vote_alone_is_not_counted(self):
        # Specification: only post-snapshot receipts are read.
        records = build(bal(1, "a", 10), vote(4, "a", "for"))
        self.assertEqual(outcomes(tally.tally(records, 5, 9))["a"], (10, "not_counted", None))


class ChainTests(unittest.TestCase):
    def test_multi_hop_delegation(self):
        records = build(
            bal(1, "a", 10), bal(1, "b", 1), bal(1, "c", 1),
            dele(2, "a", "b"), dele(2, "b", "c"),
            vote(6, "c", "for"),
        )
        result = tally.tally(records, 5, 9)
        self.assertEqual(outcomes(result)["a"], (10, "for", "c"))
        item = result.by_holder()["a"]
        self.assertEqual([hop.address for hop in item.path], ["a", "b", "c"])

    def test_holder_vote_beats_delegate(self):
        records = build(
            bal(1, "a", 10), bal(1, "b", 1),
            dele(2, "a", "b"),
            vote(6, "a", "against"), vote(6, "b", "for"),
        )
        self.assertEqual(outcomes(tally.tally(records, 5, 9))["a"], (10, "against", "a"))

    def test_chain_end_without_vote_not_counted(self):
        records = build(bal(1, "a", 10), bal(1, "b", 1), dele(2, "a", "b"))
        result = tally.tally(records, 5, 9)
        item = result.by_holder()["a"]
        self.assertEqual(item.outcome, "not_counted")
        self.assertEqual(item.reason, tally.STOP_NO_DELEGATE)
        self.assertEqual([hop.address for hop in item.path], ["a", "b"])

    def test_self_cycle_is_not_counted(self):
        records = build(bal(1, "a", 10), dele(2, "a", "a"))
        result = tally.tally(records, 5, 9)
        item = result.attributions[0]
        self.assertEqual((item.outcome, item.reason), ("not_counted", tally.STOP_CYCLE))

    def test_cycle_between_two_holders(self):
        records = build(
            bal(1, "a", 10), bal(1, "b", 20),
            dele(2, "a", "b"), dele(2, "b", "a"),
        )
        result = tally.tally(records, 5, 9)
        a, b = result.by_holder()["a"], result.by_holder()["b"]
        self.assertEqual((a.outcome, a.reason), ("not_counted", tally.STOP_CYCLE))
        self.assertEqual(a.cycle_to_hop, 1)  # a -> b -> a
        self.assertEqual((b.outcome, b.reason), ("not_counted", tally.STOP_CYCLE))
        self.assertEqual(b.cycle_to_hop, 1)

    def test_cycle_does_not_hide_earlier_vote(self):
        records = build(
            bal(1, "a", 10), bal(1, "b", 20),
            dele(3, "a", "b"), dele(3, "b", "a"),
            vote(6, "b", "for"),
        )
        result = tally.tally(records, 5, 9)
        self.assertEqual(outcomes(result)["a"], (10, "for", "b"))
        self.assertEqual(outcomes(result)["b"], (20, "for", "b"))

    def test_cycle_after_three_hops(self):
        records = build(
            bal(1, "a", 1), bal(1, "b", 1), bal(1, "c", 1),
            dele(2, "a", "b"), dele(2, "b", "c"), dele(2, "c", "a"),
        )
        result = tally.tally(records, 5, 9)
        item = result.by_holder()["a"]
        self.assertEqual(item.reason, tally.STOP_CYCLE)
        self.assertEqual(item.cycle_to_hop, 1)
        self.assertEqual([hop.address for hop in item.path], ["a", "b", "c"])

    def test_withdraw_at_beneficiary_cascades_to_not_counted(self):
        records = build(
            bal(1, "a", 10), bal(1, "b", 5),
            dele(2, "a", "b"),
            vote(6, "b", "for"), withdraw(7, "b"),
        )
        result = tally.tally(records, 5, 9)
        self.assertEqual(outcomes(result)["a"], (10, "not_counted", None))
        self.assertEqual(outcomes(result)["b"], (5, "not_counted", None))

    def test_zero_balance_holder_still_listed(self):
        records = build(bal(1, "a", 0))
        result = tally.tally(records, 5, 9)
        self.assertEqual(outcomes(result)["a"], (0, "not_counted", None))
        self.assertEqual(result.total_power, 0)


class TotalsTests(unittest.TestCase):
    def test_totals_reconcile_with_snapshot_power(self):
        records = load_sample()
        for snapshot, deadline in [(5, 9), (0, 0), (3, 9), (1, 1), (9, 9), (5, 6)]:
            result = tally.tally(records, snapshot, deadline)
            self.assertEqual(sum(result.totals.values()), result.total_power)
            self.assertEqual(result.total_power,
                             sum(item.amount for item in result.attributions))
            self.assertLessEqual(deadline, 9)

    def test_tally_is_deterministic_regardless_of_input_order(self):
        records = load_sample()
        forward = tally.result_to_dict(tally.tally(records, 5, 9))
        shuffled = sorted(records, key=lambda rec: -rec.seq)
        backward = tally.result_to_dict(tally.tally(shuffled, 5, 9))
        self.assertEqual(forward, backward)

    def test_builtin_sample_totals(self):
        records = load_sample()
        result = tally.tally(records, 5, 9)
        self.assertEqual(result.totals, {"for": 360, "against": 490, "not_counted": 3635})
        self.assertEqual(result.total_power, 4485)
        self.assertEqual(result.record_count, 45)
        self.assertEqual(result.address_count, 18)

    def test_builtin_sample_paths_and_beneficiaries(self):
        records = load_sample()
        result = tally.tally(records, 5, 9)
        holders = result.by_holder()
        self.assertEqual(holders["carol"].outcome, "not_counted")       # carol -> bob -> alice, alice withdrew
        self.assertEqual([h.address for h in holders["carol"].path], ["carol", "bob", "alice"])
        self.assertEqual(holders["heidi"].beneficiary, "judy")          # heidi -> ivan -> judy
        self.assertEqual([h.address for h in holders["heidi"].path], ["heidi", "ivan", "judy"])
        self.assertEqual(holders["dave"].reason, tally.STOP_CYCLE)      # dave <-> erin
        self.assertEqual(holders["mallory"].reason, tally.STOP_CYCLE)   # mallory -> oscar -> peggy -> mallory
        self.assertEqual(holders["trent"].reason, tally.STOP_WITHDRAWN) # trent -> wendy, wendy withdrew
        self.assertEqual(holders["walter"].reason, tally.STOP_NO_DELEGATE)


if __name__ == "__main__":
    unittest.main()
