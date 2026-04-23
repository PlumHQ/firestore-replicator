"""
workload/main.py
-----------------
Synthetic write workload for the sandbox drill.
Runs as a Cloud Run service. Writes N documents/second to the primary
Firestore database and tracks which region it's targeting via a flag doc.
"""
import os
import time
import threading
import logging
from flask import Flask, jsonify
from google.cloud import firestore

logging.basicConfig(level=logging.INFO)
_LOG = logging.getLogger("workload")
app = Flask(__name__)

PROJECT_ID     = os.environ["GCP_PROJECT_ID"]
PRIMARY_DB     = os.environ.get("PRIMARY_DB", "drpoc-south1")
DR_DB          = os.environ.get("DR_DB",      "drpoc-south2")
WRITES_PER_SEC = int(os.environ.get("WRITES_PER_SECOND", "2"))

_clients = {
    "south1": firestore.Client(project=PROJECT_ID, database=PRIMARY_DB),
    "south2": firestore.Client(project=PROJECT_ID, database=DR_DB),
}

_counter  = 0
_region   = "south1"
_running  = True


def _active_region() -> str:
    try:
        snap = _clients["south1"].document("_dr_config/flag").get()
        if snap.exists:
            return snap.to_dict().get("active_region", "south1")
    except Exception:
        pass
    return "south1"


def _writer():
    global _counter, _region
    while _running:
        _region = _active_region()
        db = _clients[_region]
        for _ in range(WRITES_PER_SEC):
            _counter += 1
            db.collection("synthetic_orders").add({
                "order_id":   _counter,
                "region":     _region,
                "updated_at": firestore.SERVER_TIMESTAMP,
            })
        time.sleep(1)


threading.Thread(target=_writer, daemon=True).start()


@app.route("/health")
def health():
    return jsonify({"status": "ok", "region": _region, "writes": _counter})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
