"""Flask check page for the governance vote-power tally.

Endpoints
---------
GET  /              the check page (pre-filled with the built-in ledger)
GET  /healthz       liveness probe for the container
GET  /api/sample    the built-in synthetic ledger
POST /api/tally     {"records": [...], "snapshot_block": 5, "deadline_block": 9}
                    -> 200 with the tally, or 400 {"error": "..."}

``records`` is required (the page sends the editable textarea contents).

The page calls ``/api/tally`` and renders the totals plus a per-holder list.
Clicking a holder shows the delegation path and where the power landed.
"""

from __future__ import annotations

import json
import os

from flask import Flask, jsonify, render_template, request

import tally

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE_PATH = os.path.join(BASE_DIR, "sample_ledger.json")


def load_sample() -> dict:
    with open(SAMPLE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def create_app() -> Flask:
    app = Flask(__name__)
    app.json.sort_keys = False
    app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

    sample = load_sample()

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            sample_json=json.dumps(sample, ensure_ascii=False, indent=2),
            limits={
                "addresses": tally.MAX_ADDRESSES,
                "records": tally.MAX_RECORDS,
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

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
