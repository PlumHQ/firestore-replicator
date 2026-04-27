"""
replicator/main.py
------------------
Cloud Function entry point for one-way cross-region Firestore replication.

Deployed ONCE: primary DB -> replica DB.
After cutover, tear down and redeploy in the opposite direction.

Environment variables (set via --set-env-vars on deploy):
  GCP_PROJECT          GCP project ID (required)
  DEST_DB              Target Firestore database name (required)
  SKIP_COLLECTIONS     Comma-separated top-level collections to exclude (optional)
  LOG_LEVEL            DEBUG | INFO | WARNING | ERROR (optional, default: INFO)
"""
import os
import logging
import functions_framework
from cloudevents.http import CloudEvent
from google.cloud import firestore
from google.cloud.firestore_v1._helpers import decode_dict
from google.events.cloud import firestore as firestore_events

_LOG = logging.getLogger("dr_replicator")
_LOG.setLevel(getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO))

PROJECT_ID = os.environ["GCP_PROJECT"]
DEST_DB    = os.environ["DEST_DB"]

_SKIP_COLLECTIONS = {
    c.strip() for c in os.environ.get("SKIP_COLLECTIONS", "").split(",") if c.strip()
}

_dest: firestore.Client | None = None


def _client() -> firestore.Client:
    global _dest
    if _dest is None:
        _dest = firestore.Client(project=PROJECT_ID, database=DEST_DB)
    return _dest


def _should_skip(doc_path: str) -> tuple[bool, str]:
    top = doc_path.split("/", 1)[0]
    if top in _SKIP_COLLECTIONS:
        return True, "collection_blocklisted"
    return False, ""



@functions_framework.cloud_event
def replicate(cloud_event: CloudEvent) -> None:
    payload = firestore_events.DocumentEventData()
    payload._pb.ParseFromString(cloud_event.data)

    resource = payload.value.name or payload.old_value.name
    doc_path = resource.split("/documents/", 1)[1]
    dest_ref = _client().document(doc_path)

    skip, reason = _should_skip(doc_path)
    if skip:
        _LOG.debug("skip path=%s reason=%s", doc_path, reason)
        return

    if not payload.value.name:
        delete_ts = payload.old_value.update_time

        @firestore.transactional
        def _txn_delete(txn, ref, del_ts):
            snap = ref.get(transaction=txn)
            if not snap.exists:
                return "already_gone"
            txn.delete(ref)
            return "deleted"

        txn = _client().transaction()
        result = _txn_delete(txn, dest_ref, delete_ts)
        _LOG.info("delete path=%s result=%s", doc_path, result)
        return

    data = decode_dict(payload.value._pb.fields, _client())
    dest_ref.set(data)
    _LOG.info("upsert path=%s", doc_path)
