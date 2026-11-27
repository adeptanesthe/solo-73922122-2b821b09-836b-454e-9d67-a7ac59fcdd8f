"""DAO disbursement drill: proposals, Merkle proofs and atomic batch claims.

A proposal is published by finance with:

* a unique proposal id,
* the synthetic tally ledger plus its snapshot/deadline blocks,
* a disbursement list of ``address -> amount`` (positive integer, token's
  smallest unit, at most :data:`MAX_PAYEES` distinct addresses).

Publication reuses :mod:`tally` unchanged: the proposal may only be published
when the tally's *for* power is strictly greater than its *against* power.  The
disbursement list is sorted by address, hashed into a deterministic Merkle tree
and the root is stored.  Every address gets a proof that binds proposal id,
address and amount.

A payee may submit proofs for the same address from up to
:data:`MAX_PROOFS_PER_CLAIM` **different** proposals.  All proofs are checked
against each proposal's stored root and the address must not have been paid by
that proposal yet.  If every item passes, the amounts are aggregated into one
payment for the address.  Any failure rejects the whole batch and consumes no
authorisation, so the still-valid proofs remain individually claimable.

The state lives in SQLite.  Batch claims use ``BEGIN IMMEDIATE`` plus a unique
``(proposal_id, address)`` key on ``payment_items``, so two concurrent batches
that touch the same authorisation can never both be credited -- even across
gunicorn workers -- and the ledger survives a service restart.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import tally

MAX_PAYEES = 500
MAX_PROOFS_PER_CLAIM = 8
MAX_PROOF_STEPS = 32
MAX_PROPOSAL_ID_LENGTH = 128
MAX_AMOUNT = tally.MAX_SAFE_INTEGER

# Domain separation keeps leaf hashes and internal node hashes disjoint.
LEAF_PREFIX = b"dao-disbursement-leaf-v1:"
NODE_PREFIX = b"dao-disbursement-node-v1:"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    proposal_id TEXT PRIMARY KEY,
    snapshot_block INTEGER NOT NULL,
    deadline_block INTEGER NOT NULL,
    for_votes INTEGER NOT NULL,
    against_votes INTEGER NOT NULL,
    not_counted INTEGER NOT NULL,
    total_power INTEGER NOT NULL,
    merkle_root TEXT NOT NULL,
    payee_count INTEGER NOT NULL,
    total_disbursement INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    ledger_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payees (
    proposal_id TEXT NOT NULL,
    address TEXT NOT NULL,
    amount INTEGER NOT NULL,
    leaf_index INTEGER NOT NULL,
    PRIMARY KEY (proposal_id, address),
    FOREIGN KEY (proposal_id) REFERENCES proposals(proposal_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS payments (
    payment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    address TEXT NOT NULL,
    total INTEGER NOT NULL,
    items_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- One row per consumed (proposal, address) authorisation.  The primary key is
-- the double-spend guard: a second claim can never insert the same item.
CREATE TABLE IF NOT EXISTS payment_items (
    proposal_id TEXT NOT NULL,
    address TEXT NOT NULL,
    payment_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    PRIMARY KEY (proposal_id, address),
    FOREIGN KEY (payment_id) REFERENCES payments(payment_id)
);

CREATE INDEX IF NOT EXISTS idx_payments_address ON payments(address);
"""


class DaoError(ValueError):
    """Malformed input or a proof that cannot be accepted."""


class DaoConflict(DaoError):
    """A proposal id or a disbursement authorisation is already used."""


# --------------------------------------------------------------------------
# Parsing / validation
# --------------------------------------------------------------------------


def _as_address(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DaoError(f"{what}: 地址需要非空字符串，收到 {value!r}")
    return value.strip()


def _as_proposal_id(value: Any, what: str = "提案编号") -> str:
    if not isinstance(value, str) or not value.strip():
        raise DaoError(f"{what}: 需要非空字符串，收到 {value!r}")
    proposal_id = value.strip()
    if len(proposal_id) > MAX_PROPOSAL_ID_LENGTH:
        raise DaoError(f"{what}: 最多 {MAX_PROPOSAL_ID_LENGTH} 个字符")
    if any(ord(char) < 32 for char in proposal_id):
        raise DaoError(f"{what}: 不能包含控制字符")
    return proposal_id


def _positive_amount(value: Any, what: str) -> int:
    amount = tally.parse_block(value, what)
    if amount <= 0:
        raise DaoError(f"{what}: 需要正整数（代币最小单位），收到 {amount}")
    return amount


@dataclass(frozen=True)
class Payee:
    address: str
    amount: int


def parse_payees(raw: Any) -> List[Payee]:
    """Parse the disbursement list, then sort it into canonical address order.

    Accepted shapes::

        [{"address": "a", "amount": 10}, ...]
        {"a": 10, ...}
        {"payees": [...]}          # tolerated wrapper

    Every address appears once, every amount is a positive integer in the
    token's smallest unit, and the list holds 1..:data:`MAX_PAYEES` addresses.
    """
    if isinstance(raw, dict) and "payees" in raw:
        raw = raw["payees"]
    if isinstance(raw, dict):
        entries: Iterable[Any] = [
            {"address": address, "amount": amount}
            for address, amount in raw.items()
        ]
    elif isinstance(raw, list):
        entries = raw
    else:
        raise DaoError("拨款名单必须是地址+金额的数组，或地址到金额的对象")

    entries = list(entries)
    if not entries:
        raise DaoError("拨款名单至少需要 1 个地址")
    if len(entries) > MAX_PAYEES:
        raise DaoError(f"拨款名单最多 {MAX_PAYEES} 个地址，收到 {len(entries)} 个")

    payees: List[Payee] = []
    seen = set()
    total = 0
    for index, entry in enumerate(entries):
        where = f"拨款名单第 {index + 1} 项"
        if not isinstance(entry, dict):
            raise DaoError(f"{where}不是对象")
        address = _as_address(entry.get("address"), f"{where} address")
        if address in seen:
            raise DaoError(f"拨款名单地址重复：{address}（每个地址只能有一笔金额）")
        seen.add(address)
        amount = _positive_amount(entry.get("amount"), f"{where} amount")
        total += amount
        payees.append(Payee(address, amount))

    if total > MAX_AMOUNT:
        raise DaoError(f"拨款名单合计金额超出安全整数范围（上限 {MAX_AMOUNT}）")
    return sorted(payees, key=lambda payee: payee.address)


# --------------------------------------------------------------------------
# Merkle tree
# --------------------------------------------------------------------------


def canonical_leaf(proposal_id: str, address: str, amount: int) -> str:
    """The exact bytes a leaf binds: proposal id, address and amount."""
    return json.dumps(
        {"proposal_id": proposal_id, "address": address, "amount": amount},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def leaf_hash(proposal_id: str, address: str, amount: int) -> str:
    payload = LEAF_PREFIX + canonical_leaf(proposal_id, address, amount).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _node_hash(left: str, right: str) -> str:
    payload = NODE_PREFIX + bytes.fromhex(left) + bytes.fromhex(right)
    return hashlib.sha256(payload).hexdigest()


def _merkle_levels(proposal_id: str, payees: Sequence[Payee]) -> List[List[str]]:
    """Bottom-up layers; an odd layer duplicates its last node deterministically."""
    leaf_level = [leaf_hash(proposal_id, payee.address, payee.amount) for payee in payees]
    levels = [leaf_level]
    while len(leaf_level) > 1:
        if len(leaf_level) % 2:
            leaf_level = leaf_level + [leaf_level[-1]]
        leaf_level = [
            _node_hash(leaf_level[i], leaf_level[i + 1])
            for i in range(0, len(leaf_level), 2)
        ]
        levels.append(leaf_level)
    return levels


def merkle_root(proposal_id: str, payees: Sequence[Payee]) -> str:
    ordered = sorted(payees, key=lambda payee: payee.address)
    if not ordered:
        raise DaoError("拨款名单为空，无法生成 Merkle 根")
    return _merkle_levels(proposal_id, ordered)[-1][0]


def merkle_proof(proposal_id: str, payees: Sequence[Payee], address: str) -> Dict[str, Any]:
    """Build a proof binding proposal id, address and amount to the root."""
    ordered = sorted(payees, key=lambda payee: payee.address)
    addresses = [payee.address for payee in ordered]
    if address not in addresses:
        raise DaoError(f"地址 {address} 不在提案 {proposal_id} 的拨款名单中")
    index = addresses.index(address)
    payee = ordered[index]
    levels = _merkle_levels(proposal_id, ordered)
    steps: List[Dict[str, str]] = []
    cursor = index
    for level in levels[:-1]:
        sibling = cursor ^ 1
        position = "left" if sibling < cursor else "right"
        steps.append({"hash": level[sibling], "position": position})
        cursor //= 2
    return {
        "proposal_id": proposal_id,
        "address": payee.address,
        "amount": payee.amount,
        "leaf_index": index,
        "merkle_root": levels[-1][0],
        "proof": steps,
    }


def parse_proof_steps(raw: Any, where: str) -> List[Dict[str, str]]:
    if not isinstance(raw, list):
        raise DaoError(f"{where}: proof 需要数组")
    if len(raw) > MAX_PROOF_STEPS:
        raise DaoError(f"{where}: proof 最多 {MAX_PROOF_STEPS} 步")
    steps: List[Dict[str, str]] = []
    for index, step in enumerate(raw):
        step_where = f"{where} proof 第 {index + 1} 步"
        if not isinstance(step, dict):
            raise DaoError(f"{step_where}不是对象")
        digest = step.get("hash")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise DaoError(f"{step_where}: hash 需要 64 位十六进制字符串")
        position = step.get("position")
        if not isinstance(position, str) or position.strip().lower() not in ("left", "right"):
            raise DaoError(f"{step_where}: position 需要 left/right")
        steps.append({"hash": digest.lower(), "position": position.strip().lower()})
    return steps


def verify_merkle_proof(
    proposal_id: str,
    address: str,
    amount: int,
    steps: Sequence[Dict[str, str]],
    expected_root: str,
) -> bool:
    """Recompute the root from the leaf and the supplied sibling path."""
    digest = leaf_hash(proposal_id, address, amount)
    for step in steps:
        if step["position"] == "left":
            digest = _node_hash(step["hash"], digest)
        else:
            digest = _node_hash(digest, step["hash"])
    return digest == expected_root


# --------------------------------------------------------------------------
# Claim payload
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ClaimItem:
    proposal_id: str
    address: str
    amount: int
    steps: Tuple[Dict[str, str], ...]


def _parse_claim_proof(raw: Any, where: str) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise DaoError(f"{where}不是对象")
    proposal_id = _as_proposal_id(
        raw.get("proposal_id", raw.get("proposal")), f"{where} proposal_id"
    )
    address = _as_address(raw.get("address"), f"{where} address")
    amount = _positive_amount(raw.get("amount"), f"{where} amount")
    steps = parse_proof_steps(raw.get("proof", raw.get("merkle_proof")), where)
    return {"proposal_id": proposal_id, "address": address,
            "amount": amount, "steps": steps}


def parse_claim_payload(address_raw: Any, proofs_raw: Any) -> Tuple[str, List[ClaimItem]]:
    """Validate the batch shape before touching the database.

    All proofs must name the same address; at most one proof per proposal and
    at most :data:`MAX_PROOFS_PER_CLAIM` proposals.  The claimed address is
    optional when every proof carries the same address.
    """
    if isinstance(proofs_raw, dict) and isinstance(proofs_raw.get("proofs"), list):
        proofs_raw = proofs_raw["proofs"]
    elif isinstance(proofs_raw, dict) and proofs_raw.get("proposal_id") is not None:
        proofs_raw = [proofs_raw]
    if not isinstance(proofs_raw, list):
        raise DaoError("领取证明需要数组（或含 proofs 数组的对象）")
    if not 1 <= len(proofs_raw) <= MAX_PROOFS_PER_CLAIM:
        raise DaoError(
            f"一次领取需要 1–{MAX_PROOFS_PER_CLAIM} 项证明，收到 {len(proofs_raw)} 项"
        )

    parsed = [
        _parse_claim_proof(raw, f"领取证明第 {index + 1} 项")
        for index, raw in enumerate(proofs_raw)
    ]
    addresses = {item["address"] for item in parsed}
    if len(addresses) != 1:
        raise DaoError("同一批领取只能使用同一个地址的证明")
    proof_address = addresses.pop()

    if address_raw is None or (isinstance(address_raw, str) and not address_raw.strip()):
        claim_address = proof_address
    else:
        claim_address = _as_address(address_raw, "领取地址")
        if claim_address != proof_address:
            raise DaoError(
                f"领取地址 {claim_address} 与证明中的地址 {proof_address} 不一致"
            )

    proposal_ids = [item["proposal_id"] for item in parsed]
    if len(set(proposal_ids)) != len(proposal_ids):
        duplicates = sorted({pid for pid in proposal_ids if proposal_ids.count(pid) > 1})
        raise DaoError(
            "同一提案只能在一批中出现一次，重复：" + "、".join(duplicates)
        )

    items = [
        ClaimItem(
            proposal_id=item["proposal_id"],
            address=claim_address,
            amount=item["amount"],
            steps=tuple(item["steps"]),
        )
        for item in parsed
    ]
    total = sum(item.amount for item in items)
    if total > MAX_AMOUNT:
        raise DaoError(f"本批合计金额超出安全整数范围（上限 {MAX_AMOUNT}）")
    return claim_address, items


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Persistent store
# --------------------------------------------------------------------------


class Store:
    """SQLite-backed proposal and payment ledger.

    Every operation opens its own connection, so the same ``Store`` (and the
    same database file) can safely be used from multiple Flask/gunicorn
    workers and threads.
    """

    def __init__(self, path: str):
        if not isinstance(path, str) or not path.strip():
            raise DaoError("DAO 数据库路径不能为空")
        self.path = path
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _init_schema(self) -> None:
        # Workers may start at the same instant; retry the one-time WAL/schema
        # setup instead of failing a worker on a transient "database is locked".
        last_error: Optional[Exception] = None
        for attempt in range(8):
            connection: Optional[sqlite3.Connection] = None
            try:
                connection = self._connect()
                connection.execute("PRAGMA journal_mode = WAL")
                connection.executescript(_SCHEMA)
                return
            except sqlite3.OperationalError as exc:
                last_error = exc
                time.sleep(0.05 * (attempt + 1))
            finally:
                if connection is not None:
                    connection.close()
        raise DaoError(f"无法初始化 DAO 数据库：{last_error}")

    # -- proposals ---------------------------------------------------------

    def publish(
        self,
        proposal_id: Any,
        records_raw: Any,
        snapshot_block: Any,
        deadline_block: Any,
        payees_raw: Any,
    ) -> Dict[str, Any]:
        """Validate a proposal, compute its root and persist it exactly once."""
        proposal_id = _as_proposal_id(proposal_id)
        if self.get_proposal(proposal_id) is not None:
            raise DaoConflict(f"提案 {proposal_id} 已发布，同一提案只能发布一次")

        payees = parse_payees(payees_raw)
        try:
            records = tally.parse_records(records_raw)
            snapshot = tally.parse_block(snapshot_block, "快照块")
            deadline = tally.parse_block(deadline_block, "截止块")
            result = tally.tally(records, snapshot, deadline)
        except tally.LedgerError as exc:
            raise DaoError(f"提案流水无效：{exc}") from exc

        for_power = result.totals["for"]
        against_power = result.totals["against"]
        if for_power <= against_power:
            raise DaoError(
                f"提案 {proposal_id} 不能发布：赞成票权必须多于反对票权"
                f"（赞成 {for_power}，反对 {against_power}）"
            )

        root = merkle_root(proposal_id, payees)
        total_disbursement = sum(payee.amount for payee in payees)
        created_at = _now()
        ledger_json = json.dumps(records_raw, ensure_ascii=False, separators=(",", ":"))
        proposal = {
            "proposal_id": proposal_id,
            "snapshot_block": snapshot,
            "deadline_block": deadline,
            "totals": {
                "for": for_power,
                "against": against_power,
                "not_counted": result.totals["not_counted"],
            },
            "total_power": result.total_power,
            "merkle_root": root,
            "payee_count": len(payees),
            "total_disbursement": total_disbursement,
            "created_at": created_at,
        }

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "INSERT INTO proposals (proposal_id, snapshot_block, deadline_block,"
                    " for_votes, against_votes, not_counted, total_power, merkle_root,"
                    " payee_count, total_disbursement, created_at, ledger_json)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        proposal_id,
                        snapshot,
                        deadline,
                        for_power,
                        against_power,
                        result.totals["not_counted"],
                        result.total_power,
                        root,
                        len(payees),
                        total_disbursement,
                        created_at,
                        ledger_json,
                    ),
                )
                connection.executemany(
                    "INSERT INTO payees (proposal_id, address, amount, leaf_index)"
                    " VALUES (?, ?, ?, ?)",
                    [
                        (proposal_id, payee.address, payee.amount, index)
                        for index, payee in enumerate(payees)
                    ],
                )
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        except sqlite3.IntegrityError as exc:
            raise DaoConflict(
                f"提案 {proposal_id} 已发布，同一提案只能发布一次"
            ) from exc
        finally:
            connection.close()
        return proposal

    def get_proposal(self, proposal_id: Any) -> Optional[Dict[str, Any]]:
        try:
            proposal_id = _as_proposal_id(proposal_id)
        except DaoError:
            return None
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,)
            ).fetchone()
        finally:
            connection.close()
        return None if row is None else self._row_to_proposal(row)

    def list_proposals(self) -> List[Dict[str, Any]]:
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT * FROM proposals ORDER BY created_at, proposal_id"
            ).fetchall()
        finally:
            connection.close()
        return [self._row_to_proposal(row) for row in rows]

    @staticmethod
    def _row_to_proposal(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "proposal_id": row["proposal_id"],
            "snapshot_block": row["snapshot_block"],
            "deadline_block": row["deadline_block"],
            "totals": {
                "for": row["for_votes"],
                "against": row["against_votes"],
                "not_counted": row["not_counted"],
            },
            "total_power": row["total_power"],
            "merkle_root": row["merkle_root"],
            "payee_count": row["payee_count"],
            "total_disbursement": row["total_disbursement"],
            "created_at": row["created_at"],
        }

    def _payees_of(self, connection: sqlite3.Connection, proposal_id: str) -> List[Payee]:
        rows = connection.execute(
            "SELECT address, amount FROM payees WHERE proposal_id = ?"
            " ORDER BY leaf_index",
            (proposal_id,),
        ).fetchall()
        return [Payee(row["address"], row["amount"]) for row in rows]

    def payees_of(self, proposal_id: Any) -> List[Payee]:
        """Published payee list, in canonical (leaf index) order."""
        proposal_id = _as_proposal_id(proposal_id)
        connection = self._connect()
        try:
            if connection.execute(
                "SELECT 1 FROM proposals WHERE proposal_id = ?", (proposal_id,)
            ).fetchone() is None:
                raise DaoError(f"提案不存在：{proposal_id}")
            payees = self._payees_of(connection, proposal_id)
        finally:
            connection.close()
        return payees

    def proof(self, proposal_id: Any, address: Any) -> Dict[str, Any]:
        proposal_id = _as_proposal_id(proposal_id)
        address = _as_address(address, "地址")
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT merkle_root FROM proposals WHERE proposal_id = ?",
                (proposal_id,),
            ).fetchone()
            if row is None:
                raise DaoError(f"提案不存在：{proposal_id}")
            payees = self._payees_of(connection, proposal_id)
        finally:
            connection.close()

        proof = merkle_proof(proposal_id, payees, address)
        if proof["merkle_root"] != row["merkle_root"]:
            raise DaoError(f"提案 {proposal_id} 保存的 Merkle 根与名单不一致")

        connection = self._connect()
        try:
            used = connection.execute(
                "SELECT payment_id FROM payment_items"
                " WHERE proposal_id = ? AND address = ?",
                (proposal_id, address),
            ).fetchone()
        finally:
            connection.close()
        proof["paid"] = used is not None
        proof["payment_id"] = used["payment_id"] if used is not None else None
        return proof

    # -- claims ------------------------------------------------------------

    def _verify_claim(self, address: str, items: Sequence[ClaimItem]) -> None:
        """Check every proof against its stored root before any write."""
        connection = self._connect()
        try:
            for item in items:
                row = connection.execute(
                    "SELECT merkle_root FROM proposals WHERE proposal_id = ?",
                    (item.proposal_id,),
                ).fetchone()
                if row is None:
                    raise DaoError(f"领取证明指向不存在的提案：{item.proposal_id}")
                payee = connection.execute(
                    "SELECT amount FROM payees WHERE proposal_id = ? AND address = ?",
                    (item.proposal_id, address),
                ).fetchone()
                if payee is None:
                    raise DaoError(
                        f"地址 {address} 不在提案 {item.proposal_id} 的拨款名单中"
                    )
                if payee["amount"] != item.amount:
                    raise DaoError(
                        f"金额与提案 {item.proposal_id} 的拨款名单不符"
                    )
                if not verify_merkle_proof(
                    item.proposal_id,
                    address,
                    item.amount,
                    item.steps,
                    row["merkle_root"],
                ):
                    raise DaoError(
                        f"证明无法核对到提案 {item.proposal_id} 的 Merkle 根"
                    )
        finally:
            connection.close()

    def claim(self, address_raw: Any, proofs_raw: Any) -> Dict[str, Any]:
        """Atomically aggregate all proofs into one payment for one address."""
        address, items = parse_claim_payload(address_raw, proofs_raw)
        self._verify_claim(address, items)
        total = sum(item.amount for item in items)
        created_at = _now()
        item_dicts = [
            {"proposal_id": item.proposal_id, "amount": item.amount}
            for item in items
        ]
        items_json = json.dumps(item_dicts, ensure_ascii=False, separators=(",", ":"))

        connection = self._connect()
        payment: Optional[Dict[str, Any]] = None
        try:
            # BEGIN IMMEDIATE takes the write lock before the paid-check, so a
            # concurrent batch either commits first (then we see its rows) or
            # waits for us; it can never slip a second payment in between.
            connection.execute("BEGIN IMMEDIATE")
            try:
                conflicts: List[str] = []
                for item in items:
                    used = connection.execute(
                        "SELECT 1 FROM payment_items"
                        " WHERE proposal_id = ? AND address = ?",
                        (item.proposal_id, address),
                    ).fetchone()
                    if used is not None:
                        conflicts.append(item.proposal_id)
                if conflicts:
                    raise DaoConflict(
                        f"整批拒绝：地址 {address} 已在提案 "
                        + "、".join(conflicts)
                        + " 领取；本批未消耗任何授权"
                    )

                cursor = connection.execute(
                    "INSERT INTO payments (address, total, items_json, created_at)"
                    " VALUES (?, ?, ?, ?)",
                    (address, total, items_json, created_at),
                )
                payment_id = int(cursor.lastrowid)
                connection.executemany(
                    "INSERT INTO payment_items (proposal_id, address, payment_id, amount)"
                    " VALUES (?, ?, ?, ?)",
                    [
                        (item.proposal_id, address, payment_id, item.amount)
                        for item in items
                    ],
                )
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        except sqlite3.IntegrityError as exc:
            raise DaoConflict(
                f"整批拒绝：地址 {address} 的某项授权已被使用；本批未消耗任何授权"
            ) from exc
        finally:
            connection.close()

        payment = {
            "payment_id": payment_id,
            "address": address,
            "total": total,
            "items": item_dicts,
            "proposal_ids": [item["proposal_id"] for item in item_dicts],
            "created_at": created_at,
        }
        return payment

    def payee_status(self, proposal_id: Any) -> List[Dict[str, Any]]:
        """Payee list with per-address paid state for the UI."""
        proposal_id = _as_proposal_id(proposal_id)
        connection = self._connect()
        try:
            if connection.execute(
                "SELECT 1 FROM proposals WHERE proposal_id = ?", (proposal_id,)
            ).fetchone() is None:
                raise DaoError(f"提案不存在：{proposal_id}")
            payees = self._payees_of(connection, proposal_id)
            paid = {
                row["address"]: row["payment_id"]
                for row in connection.execute(
                    "SELECT address, payment_id FROM payment_items"
                    " WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchall()
            }
        finally:
            connection.close()
        return [
            {
                "address": payee.address,
                "amount": payee.amount,
                "paid": payee.address in paid,
                "payment_id": paid.get(payee.address),
            }
            for payee in payees
        ]

    def reset(self) -> None:
        """Clear all drill data (proposals, authorisations, payments).

        Explicitly user-triggered only; the drill's persistence guarantee is
        about surviving restarts, not about being undeletable.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("DELETE FROM payment_items")
                connection.execute("DELETE FROM payments")
                connection.execute("DELETE FROM payees")
                connection.execute("DELETE FROM proposals")
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        finally:
            connection.close()

    def list_payments(self) -> List[Dict[str, Any]]:
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT * FROM payments ORDER BY payment_id"
            ).fetchall()
        finally:
            connection.close()
        return [self._row_to_payment(row) for row in rows]

    @staticmethod
    def _row_to_payment(row: sqlite3.Row) -> Dict[str, Any]:
        items = json.loads(row["items_json"])
        return {
            "payment_id": row["payment_id"],
            "address": row["address"],
            "total": row["total"],
            "items": items,
            "proposal_ids": [item["proposal_id"] for item in items],
            "created_at": row["created_at"],
        }


def default_db_path(base_dir: str) -> str:
    """Environment override for the container volume, local file otherwise."""
    configured = os.environ.get("DAO_DB_PATH")
    if configured and configured.strip():
        return configured.strip()
    return os.path.join(base_dir, "dao_state.sqlite3")
