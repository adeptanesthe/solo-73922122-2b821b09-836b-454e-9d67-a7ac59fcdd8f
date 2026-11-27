"""Flask check page for the governance vote-power tally and DAO drill.

Endpoints
---------
GET  /                          the check page (tally + DAO disbursement drill)
GET  /healthz                   liveness probe for the container
GET  /api/sample                the built-in synthetic tally ledger
POST /api/tally                  {"records": [...], "snapshot_block", "deadline_block"}
GET  /api/dao/sample            built-in DAO proposals (ledgers + payee lists)
GET  /api/dao/proposals         published proposals and their Merkle roots
POST /api/dao/proposals         publish one proposal (exactly once)
GET  /api/dao/proof             ?proposal_id=&address= -> claim proof
GET  /api/dao/payees            ?proposal_id= -> payees with paid state
POST /api/dao/claims            {"address", "proofs"} -> one aggregated payment
GET  /api/dao/payments          payments recorded in the persistent store
POST /api/dao/reset             clear all DAO drill data (explicit user action)

The DAO store lives in SQLite.  Set ``DAO_DB_PATH`` (the compose file points it
at a volume) to keep payments across container restarts; without it a fresh
per-process temp database is used so a restart starts clean.

``records`` is required (the page sends the editable textarea contents).
The page calls ``/api/tally`` and renders the totals plus a per-holder list.
Clicking a holder shows the delegation path and where the power landed.
"""

from __future__ import annotations

import json
import os
import tempfile

from flask import Flask, jsonify, render_template, request

import dao
import tally

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE_PATH = os.path.join(BASE_DIR, "sample_ledger.json")
SAMPLE_DAO_PATH = os.path.join(BASE_DIR, "sample_dao.json")


def load_sample() -> dict:
    with open(SAMPLE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def load_sample_dao() -> dict:
    with open(SAMPLE_DAO_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def _json_body() -> tuple[dict | None, str | None]:
    payload = request.get_json(silent=True)
    if payload is None:
        try:
            payload = json.loads(request.get_data(as_text=True))
        except (ValueError, UnicodeDecodeError):
            return None, "请求体必须是 JSON"
    if not isinstance(payload, dict):
        return None, "请求体必须是 JSON 对象"
    return payload, None


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.json.sort_keys = False
    app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

    sample = load_sample()
    sample_dao = load_sample_dao()

    # Tests pass a path here; the running app uses DAO_DB_PATH (a compose
    # volume) or a per-process temp file so every start begins clean.
    if db_path is None:
        db_path = dao.default_db_path(BASE_DIR)
        if not os.environ.get("DAO_DB_PATH"):
            db_path = os.path.join(tempfile.mkdtemp(prefix="dao-drill-"), "dao.sqlite3")
    app.config["DAO_DB_PATH"] = db_path
    store = dao.Store(db_path)
    app.extensions["dao_store"] = store

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            sample_json=json.dumps(sample, ensure_ascii=False, indent=2),
            sample_dao_json=json.dumps(sample_dao, ensure_ascii=False, indent=2),
            limits={
                "addresses": tally.MAX_ADDRESSES,
                "records": tally.MAX_RECORDS,
                "dao_payees": dao.MAX_PAYEES,
                "dao_proofs": dao.MAX_PROOFS_PER_CLAIM,
            },
        )

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True})

    @app.get("/api/sample")
    def api_sample():
        return jsonify(sample)

    @app.post("/api/tally")
    def api_tally():
        payload = request.get_json(silent=True)
        if payload is None:
            # Tolerate a JSON body sent without the application/json header.
            try:
                payload = json.loads(request.get_data(as_text=True))
            except (ValueError, UnicodeDecodeError):
                return jsonify({"error": "请求体必须是 JSON"}), 400
        if not isinstance(payload, dict):
            return jsonify({"error": "请求体必须是含 records 的对象"}), 400
        if "records" not in payload:
            return jsonify({"error": "请求体缺少 records 数组"}), 400

        try:
            records = tally.parse_records(payload.get("records"))
            snapshot = tally.parse_block(payload.get("snapshot_block"), "快照块")
            deadline = tally.parse_block(payload.get("deadline_block"), "截止块")
            result = tally.tally(records, snapshot, deadline)
        except tally.LedgerError as exc:
            return jsonify({"error": str(exc)}), 400
        except (TypeError, ValueError, KeyError) as exc:
            # Defensive: malformed payloads must never surface as a 500.
            app.logger.exception("unexpected tally payload")
            return jsonify({"error": f"流水无法处理：{exc}"}), 400

        return jsonify(tally.result_to_dict(result))

    # -- DAO disbursement drill --------------------------------------------

    @app.get("/api/dao/sample")
    def api_dao_sample():
        return jsonify(sample_dao)

    @app.get("/api/dao/proposals")
    def api_dao_proposals():
        proposals = store.list_proposals()
        paid = {
            (item["proposal_id"], payment["address"])
            for payment in store.list_payments()
            for item in payment["items"]
        }
        for proposal in proposals:
            addresses = [payee.address for payee in store.payees_of(proposal["proposal_id"])]
            proposal["payee_count_paid"] = sum(
                1 for address in addresses
                if (proposal["proposal_id"], address) in paid
            )
        return jsonify({"proposals": proposals})

    @app.post("/api/dao/proposals")
    def api_dao_publish():
        payload, error = _json_body()
        if error:
            return jsonify({"error": error}), 400
        try:
            proposal = store.publish(
                payload.get("proposal_id"),
                payload.get("records"),
                payload.get("snapshot_block"),
                payload.get("deadline_block"),
                payload.get("payees"),
            )
        except dao.DaoConflict as exc:
            return jsonify({"error": str(exc)}), 409
        except dao.DaoError as exc:
            return jsonify({"error": str(exc)}), 400
        except (TypeError, ValueError, KeyError) as exc:
            app.logger.exception("unexpected publish payload")
            return jsonify({"error": f"提案无法处理：{exc}"}), 400
        return jsonify(proposal), 201

    @app.get("/api/dao/proof")
    def api_dao_proof():
        proposal_id = request.args.get("proposal_id")
        address = request.args.get("address")
        if proposal_id is None or address is None:
            return jsonify({"error": "需要 proposal_id 和 address 查询参数"}), 400
        try:
            proof = store.proof(proposal_id, address)
        except dao.DaoError as exc:
            return jsonify({"error": str(exc)}), 404
        return jsonify(proof)

    @app.get("/api/dao/payees")
    def api_dao_payees():
        proposal_id = request.args.get("proposal_id")
        if proposal_id is None:
            return jsonify({"error": "需要 proposal_id 查询参数"}), 400
        try:
            payees = store.payee_status(proposal_id)
        except dao.DaoError as exc:
            return jsonify({"error": str(exc)}), 404
        return jsonify({"proposal_id": proposal_id, "payees": payees})

    @app.post("/api/dao/claims")
    def api_dao_claim():
        payload, error = _json_body()
        if error:
            return jsonify({"error": error}), 400
        proofs = payload.get("proofs")
        if proofs is None and payload.get("proof") is not None:
            proofs = [payload["proof"]]
        try:
            payment = store.claim(payload.get("address"), proofs)
        except dao.DaoConflict as exc:
            return jsonify({"error": str(exc), "rejected": True, "consumed": False}), 409
        except dao.DaoError as exc:
            return jsonify({"error": str(exc), "rejected": True, "consumed": False}), 400
        except (TypeError, ValueError, KeyError) as exc:
            app.logger.exception("unexpected claim payload")
            return jsonify({"error": f"领取无法处理：{exc}", "rejected": True,
                            "consumed": False}), 400
        return jsonify(payment), 201

    @app.get("/api/dao/payments")
    def api_dao_payments():
        return jsonify({"payments": store.list_payments()})

    @app.post("/api/dao/reset")
    def api_dao_reset():
        store.reset()
        return jsonify({"ok": True, "message": "已清空本次演练的提案与付款记录"})

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
