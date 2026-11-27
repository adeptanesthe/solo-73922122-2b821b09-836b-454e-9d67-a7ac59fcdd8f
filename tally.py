"""Deterministic vote-power tally for on-chain governance proposals.

The input is a synthetic block ledger.  A tally run is defined by two block
heights:

* **snapshot block** -- balances and delegations are read from the state after
  that block has been fully applied.  Records are applied in ledger order
  (block, then input sequence), so records in the same block follow the order
  they were entered.
* **deadline block** -- for each address only its *last* receipt (vote or
  withdrawal) with ``snapshot_block < block <= deadline_block`` counts.  A
  withdrawal means "not voting" (撤回后视为未投).

Every snapshot balance is then walked from its holder along the snapshot
delegation chain to the first address on the chain that holds a counted vote.
If the chain ends (no delegate, no vote) or revisits an address (cycle), the
power is **not counted**.  Delegations are snapshotted, and an address has at
most one delegate at any time (the latest delegation wins).

This module is plain Python (Flask is only used by ``app.py``), so it can be
unit tested and reused from the command line.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

MAX_ADDRESSES = 500
MAX_RECORDS = 2000
# The page renders numbers in JavaScript; stay inside the exact-integer range
# so the displayed values never silently lose precision.
MAX_SAFE_INTEGER = 2 ** 53 - 1

# Every unit of snapshot power ends up in exactly one of these buckets, so the
# buckets always reconcile with the total snapshot power.
OUTCOMES = ("for", "against", "not_counted")

STATUS_LABELS = {
    "for": "赞成",
    "against": "反对",
    "not_counted": "未计入",
}

# Why a chain stopped.  Used by the drill-down explanation in the UI.
STOP_VOTED = "voted"
STOP_WITHDRAWN = "withdrawn"
STOP_NO_DELEGATE = "no_delegate"
STOP_CYCLE = "cycle"

STOP_LABELS = {
    STOP_VOTED: "链上第一个有有效投票的地址",
    STOP_WITHDRAWN: "链尾地址最后一条回执是撤回（视为未投）",
    STOP_NO_DELEGATE: "委托链在此结束，且该地址在回执窗口内没有有效投票",
    STOP_CYCLE: "委托链绕回已走过的地址（循环）",
}

RECORD_KINDS = ("balance", "delegate", "vote", "withdraw")


class LedgerError(ValueError):
    """Raised when the ledger or the block window is malformed."""


# --------------------------------------------------------------------------
# Parsing / validation
# --------------------------------------------------------------------------


def parse_block(value: Any, what: str) -> int:
    """Validate a block height (used by both the CLI and the web API)."""
    return _as_int(value, what)


def _as_int(value: Any, what: str) -> int:
    """Parse a non-negative integer; reject bools, floats and junk.

    Python integers are unbounded, so no upper limit is imposed on balances or
    block heights.  A string longer than Python's int-parsing limit raises
    ``ValueError``; turn that into a ledger error instead of a 500.
    """
    if isinstance(value, bool):
        raise LedgerError(f"{what}: 布尔值不是有效整数")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"\s*\+?\d+\s*", value):
        try:
            number = int(value)
        except (ValueError, MemoryError):
            raise LedgerError(f"{what}: 整数过大，无法解析") from None
    else:
        raise LedgerError(f"{what}: 需要非负整数，收到 {value!r}")
    if number < 0:
        raise LedgerError(f"{what}: 需要非负整数，收到 {number}")
    if number > MAX_SAFE_INTEGER:
        raise LedgerError(f"{what}: 超出安全整数范围（上限 {MAX_SAFE_INTEGER}）")
    return number


def _as_address(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise LedgerError(f"{what}: 地址需要非空字符串，收到 {value!r}")
    return value.strip()


def _as_choice(value: Any, what: str) -> str:
    aliases = {"for": "for", "yes": "for", "against": "against", "no": "against"}
    choice = aliases.get(value.strip().lower()) if isinstance(value, str) else None
    if choice is None:
        raise LedgerError(f"{what}: 需要 for/against，收到 {value!r}")
    return choice


@dataclass(frozen=True)
class Record:
    seq: int
    block: int
    kind: str                 # balance | delegate | vote | withdraw
    address: str
    amount: Optional[int] = None
    delegate: Optional[str] = None
    choice: Optional[str] = None


def parse_records(raw: Any) -> List[Record]:
    """Validate and parse raw ledger records.

    Accepted shapes (``kind`` may also be spelled ``type``)::

        {"block": 5, "kind": "balance",  "address": "a", "amount": 10}
        {"block": 6, "kind": "delegate", "address": "a", "delegate": "b"}
        {"block": 7, "kind": "vote",     "address": "a", "choice": "for"}
        {"block": 8, "kind": "withdraw", "address": "a"}

    ``seq`` is optional; when omitted the record's position in the list is its
    sequence.  Explicit ``seq`` values must be unique.  Records are later
    ordered by ``(block, seq)``, never by wall-clock or list position alone.
    """
    if isinstance(raw, dict):
        raw = raw.get("records")
    if not isinstance(raw, list):
        raise LedgerError("流水必须是记录数组（或含 records 数组的对象）")
    if len(raw) > MAX_RECORDS:
        raise LedgerError(f"流水最多 {MAX_RECORDS} 条记录，收到 {len(raw)} 条")

    records: List[Record] = []
    seen_seq = set()
    for index, item in enumerate(raw):
        where = f"第 {index + 1} 条记录"
        if not isinstance(item, dict):
            raise LedgerError(f"{where}不是对象")
        block = _as_int(item.get("block"), f"{where} block")
        seq = _as_int(item["seq"], f"{where} seq") if "seq" in item else index
        if seq in seen_seq:
            raise LedgerError(f"{where}: seq {seq} 重复")
        seen_seq.add(seq)

        kind = item.get("kind", item.get("type"))
        if not isinstance(kind, str):
            raise LedgerError(f"{where}: 缺少 kind/type")
        kind = kind.strip().lower()
        address = _as_address(item.get("address"), f"{where} address")

        if kind == "balance":
            records.append(Record(seq, block, kind, address,
                                  amount=_as_int(item.get("amount"), f"{where} amount")))
        elif kind == "delegate":
            records.append(Record(seq, block, kind, address,
                                  delegate=_as_address(item.get("delegate"), f"{where} delegate")))
        elif kind == "vote":
            records.append(Record(seq, block, kind, address,
                                  choice=_as_choice(item.get("choice"), f"{where} choice")))
        elif kind in ("withdraw", "unvote", "revoke"):
            records.append(Record(seq, block, "withdraw", address))
        else:
            raise LedgerError(
                f"{where}: 未知类型 {kind!r}（支持 {'/'.join(RECORD_KINDS)}）"
            )

    addresses = {rec.address for rec in records}
    addresses.update(rec.delegate for rec in records if rec.delegate)
    if len(addresses) > MAX_ADDRESSES:
        raise LedgerError(f"流水最多 {MAX_ADDRESSES} 个地址，收到 {len(addresses)} 个")
    return records


# --------------------------------------------------------------------------
# Replay
# --------------------------------------------------------------------------


def _ordered(records: Iterable[Record]) -> List[Record]:
    """Ledger order: block first, then the order records were entered."""
    return sorted(records, key=lambda rec: (rec.block, rec.seq))


def snapshot_state(
    records: Iterable[Record], snapshot_block: int
) -> Tuple[Dict[str, int], Dict[str, str]]:
    """Replay ``block <= snapshot_block`` and return (balances, delegates).

    A balance record is an absolute non-negative balance update, so the last
    one in the window wins.  A delegation is a single pointer per address, so
    the last ``delegate`` record in the window wins; an address can have at
    most one delegate at a time.  Votes are deliberately *not* taken from
    here -- the spec reads vote receipts only from after the snapshot.
    """
    balances: Dict[str, int] = {}
    delegates: Dict[str, str] = {}
    for rec in _ordered(records):
        if rec.block > snapshot_block:
            break
        if rec.kind == "balance":
            balances[rec.address] = rec.amount
        elif rec.kind == "delegate":
            delegates[rec.address] = rec.delegate
    return balances, delegates


def receipt_votes(
    records: Iterable[Record], snapshot_block: int, deadline_block: int
) -> Tuple[Dict[str, str], set]:
    """Last receipt per address in ``(snapshot_block, deadline_block]``.

    Returns ``(votes, withdrawn)`` where ``votes`` maps address → for/against
    and ``withdrawn`` holds addresses whose last receipt was a withdrawal.
    """
    if deadline_block < snapshot_block:
        raise LedgerError("截止块不能早于快照块")
    votes: Dict[str, str] = {}
    withdrawn: set = set()
    for rec in _ordered(records):
        if rec.block > deadline_block:
            break
        if rec.block <= snapshot_block:
            continue
        if rec.kind == "vote":
            votes[rec.address] = rec.choice
            withdrawn.discard(rec.address)
        elif rec.kind == "withdraw":
            votes.pop(rec.address, None)
            withdrawn.add(rec.address)
    return votes, withdrawn


@dataclass
class ChainHop:
    """One address visited while resolving a snapshot balance."""

    address: str
    voted: Optional[str]              # for/against, or None
    next_address: Optional[str]       # snapshot delegate of this address
    withdrawn: bool = False           # last post-snapshot receipt was a withdraw


@dataclass
class Attribution:
    holder: str
    amount: int
    outcome: str                      # for/against/not_counted
    beneficiary: Optional[str]        # None when not counted
    reason: str                       # STOP_* constant
    path: List[ChainHop] = field(default_factory=list)
    cycle_to_hop: int = 0             # 1-based hop the chain loops back to


def resolve_chain(
    holder: str,
    delegates: Dict[str, str],
    votes: Dict[str, str],
    withdrawn: set,
) -> Tuple[Optional[str], str, List[ChainHop], int]:
    """Walk the snapshot delegation chain starting at *holder*.

    Returns ``(beneficiary, reason, path, cycle_to_hop)``.  ``beneficiary`` is
    the first address on the chain with a counted vote, or ``None``.  On a
    cycle, ``cycle_to_hop`` is the 1-based hop the chain loops back to (0
    otherwise), so the UI can mark the closing edge.
    """
    path: List[ChainHop] = []
    visited: Dict[str, int] = {}
    current: Optional[str] = holder
    while current is not None:
        if current in visited:
            return None, STOP_CYCLE, path, visited[current]
        visited[current] = len(path) + 1
        vote = votes.get(current)
        nxt = delegates.get(current)
        path.append(ChainHop(address=current, voted=vote, next_address=nxt,
                             withdrawn=current in withdrawn))
        if vote is not None:
            return current, STOP_VOTED, path, 0
        current = nxt

    last = path[-1].address if path else holder
    if last in withdrawn:
        return None, STOP_WITHDRAWN, path, 0
    return None, STOP_NO_DELEGATE, path, 0


# --------------------------------------------------------------------------
# Tally
# --------------------------------------------------------------------------


@dataclass
class TallyResult:
    snapshot_block: int
    deadline_block: int
    totals: Dict[str, int]
    attributions: List[Attribution]
    record_count: int
    address_count: int

    @property
    def total_power(self) -> int:
        return sum(item.amount for item in self.attributions)

    def by_holder(self) -> Dict[str, Attribution]:
        return {item.holder: item for item in self.attributions}


def tally(
    records: Iterable[Record],
    snapshot_block: int,
    deadline_block: int,
) -> TallyResult:
    """Compute the deterministic tally for the given block window."""
    records = list(records)
    if deadline_block < snapshot_block:
        raise LedgerError("截止块不能早于快照块")

    balances, delegates = snapshot_state(records, snapshot_block)
    votes, withdrawn = receipt_votes(records, snapshot_block, deadline_block)

    if sum(balances.values()) > MAX_SAFE_INTEGER:
        raise LedgerError("快照总票权超出安全整数范围，无法在页面上精确显示")

    totals = {outcome: 0 for outcome in OUTCOMES}
    attributions: List[Attribution] = []
    for holder in sorted(balances):
        amount = balances[holder]
        beneficiary, reason, path, cycle_to = resolve_chain(
            holder, delegates, votes, withdrawn
        )
        if beneficiary is None:
            outcome = "not_counted"
        else:
            outcome = votes[beneficiary]
            if outcome not in ("for", "against"):
                raise LedgerError("内部错误：归属地址没有有效投票")
        totals[outcome] += amount
        attributions.append(
            Attribution(
                holder=holder,
                amount=amount,
                outcome=outcome,
                beneficiary=beneficiary,
                reason=reason,
                path=path,
                cycle_to_hop=cycle_to,
            )
        )

    return TallyResult(
        snapshot_block=snapshot_block,
        deadline_block=deadline_block,
        totals=totals,
        attributions=attributions,
        record_count=len(records),
        address_count=len({rec.address for rec in records}
                          | {rec.delegate for rec in records if rec.delegate}),
    )


def result_to_dict(result: TallyResult) -> Dict[str, Any]:
    """Serialise a tally for the JSON API / click-to-inspect on the page."""
    holders = {}
    for item in result.attributions:
        holders[item.holder] = {
            "holder": item.holder,
            "amount": item.amount,
            "outcome": item.outcome,
            "outcome_label": STATUS_LABELS[item.outcome],
            "beneficiary": item.beneficiary,
            "reason": item.reason,
            "reason_label": STOP_LABELS[item.reason],
            "cycle_to_hop": item.cycle_to_hop,
            "path": [
                {
                    "hop": index,
                    "address": hop.address,
                    "voted": hop.voted,
                    "next_address": hop.next_address,
                    "withdrawn": hop.withdrawn,
                }
                for index, hop in enumerate(item.path, start=1)
            ],
        }
    return {
        "snapshot_block": result.snapshot_block,
        "deadline_block": result.deadline_block,
        "total_power": result.total_power,
        "totals": result.totals,
        "status_labels": STATUS_LABELS,
        "stop_labels": STOP_LABELS,
        "holders": holders,
        "addresses": sorted(holders),
        "record_count": result.record_count,
        "address_count": result.address_count,
    }


# --------------------------------------------------------------------------
# Command-line self-check (same code path as the web page)
# --------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:
    """``python3 tally.py LEDGER.json --snapshot 5 --deadline 9 [--json]``."""
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(
        description="按快照块/截止块核算治理提案票权",
    )
    parser.add_argument("ledger", help="流水 JSON 文件")
    parser.add_argument("--snapshot", type=int, help="快照块（默认用文件里的 defaults）")
    parser.add_argument("--deadline", type=int, help="截止块（默认用文件里的 defaults）")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = parser.parse_args(argv)

    try:
        with open(args.ledger, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError) as exc:
        print(f"无法读取流水：{exc}", file=sys.stderr)
        return 2

    defaults = raw.get("defaults", {}) if isinstance(raw, dict) else {}
    snapshot = args.snapshot if args.snapshot is not None else defaults.get("snapshot_block")
    deadline = args.deadline if args.deadline is not None else defaults.get("deadline_block")
    if snapshot is None or deadline is None:
        print("缺少快照块/截止块：请用 --snapshot/--deadline 指定", file=sys.stderr)
        return 2

    try:
        records = parse_records(raw)
        result = tally(records, parse_block(snapshot, "快照块"),
                       parse_block(deadline, "截止块"))
    except LedgerError as exc:
        print(f"流水无效：{exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result_to_dict(result), ensure_ascii=False, indent=2))
        return 0

    print(f"快照块 {result.snapshot_block} / 截止块 {result.deadline_block}")
    for outcome in OUTCOMES:
        print(f"  {STATUS_LABELS[outcome]}：{result.totals[outcome]}")
    print(f"  快照总票权：{result.total_power}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
