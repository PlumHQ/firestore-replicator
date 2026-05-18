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

Deploy command:

  gcloud functions deploy <FUNCTION_NAME> \
    --gen2 --region=<REGION> --runtime=python311 \
    --source=./replicator --entry-point=replicate \
    --trigger-event-filters="type=google.cloud.firestore.document.v1.written" \
    --trigger-event-filters="database=(default)" \
    --trigger-event-filters-path-pattern="document=**" \
    --trigger-location=<REGION> \
    --set-env-vars='^;;^GCP_PROJECT=<PROJECT_ID>;;DEST_DB=<REPLICA_DB>' \
    --memory=512Mi --timeout=60s --max-instances=100 --retry \
    --project=<PROJECT_ID>

Pause (events queue in Pub/Sub):

  gcloud run services update <FUNCTION_NAME> \
    --region=<REGION> --project=<PROJECT_ID> --scaling=0

Resume:

  gcloud run services update <FUNCTION_NAME> \
    --region=<REGION> --project=<PROJECT_ID> --scaling=auto
  gcloud run services update-traffic <FUNCTION_NAME> \
    --region=<REGION> --project=<PROJECT_ID> --to-latest

Set 7-day retention on the Pub/Sub subscription (Eventarc defaults to 1 day):

  SUB=$(gcloud eventarc triggers describe <TRIGGER_NAME> \
    --location=<REGION> --project=<PROJECT_ID> \
    --format="value(transport.pubsub.subscription)")
  gcloud pubsub subscriptions update "$SUB" \
    --message-retention-duration=7d --project=<PROJECT_ID>

Full setup procedure: docs/replica-setup.md
"""
import os
import base64
import logging
from datetime import datetime
import google.cloud.logging
import functions_framework
from cloudevents.http import CloudEvent
from google.cloud import firestore
from google.cloud.firestore_v1._helpers import decode_dict
from google.events.cloud import firestore as firestore_events

google.cloud.logging.Client().setup_logging()

PROJECT_ID  = os.environ["GCP_PROJECT"]
DEST_DB     = os.environ["DEST_DB"]
_DEST_DB_PREFIX = f"projects/{PROJECT_ID}/databases/{DEST_DB}"

_META_COLLECTION = "_replicator_metadata"

_SKIP_COLLECTIONS = {_META_COLLECTION}
_SKIP_COLLECTIONS.update(
    c.strip() for c in os.environ.get("SKIP_COLLECTIONS", "").split(",") if c.strip()
)

_dest: firestore.Client | None = None


def _client() -> firestore.Client:
    global _dest
    if _dest is None:
        _dest = firestore.Client(project=PROJECT_ID, database=DEST_DB)
    return _dest


def _meta_ref(doc_path: str):
    doc_id = base64.urlsafe_b64encode(doc_path.encode()).decode()
    return _client().collection(_META_COLLECTION).document(doc_id)


def _should_skip(doc_path: str) -> tuple[bool, str]:
    top = doc_path.split("/", 1)[0]
    if top in _SKIP_COLLECTIONS:
        return True, "collection_blocklisted"
    return False, ""


def _rewrite_refs(value_pb):
    """Rewrite reference_value fields in-place to point to the destination database."""
    which = value_pb.WhichOneof("value_type")
    if which == "reference_value":
        ref = value_pb.reference_value
        docs_idx = ref.find("/documents/")
        if docs_idx != -1:
            value_pb.reference_value = _DEST_DB_PREFIX + ref[docs_idx:]
    elif which == "array_value":
        for item in value_pb.array_value.values:
            _rewrite_refs(item)
    elif which == "map_value":
        for v in value_pb.map_value.fields.values():
            _rewrite_refs(v)


def _is_stale(txn, doc_path, incoming_ts):
    """Return True if incoming_ts is stale; otherwise record it as latest.

    Firestore guarantees unique commit timestamps for writes to the same
    document (serializable isolation by commit time), so strict `>` is safe.
    """
    m_ref = _meta_ref(doc_path)
    meta_snap = m_ref.get(transaction=txn)
    if meta_snap.exists:
        existing_ts = meta_snap.to_dict().get("latest_ts")
        if existing_ts and existing_ts > incoming_ts:
            return True
    txn.set(m_ref, {"latest_ts": incoming_ts})
    return False


@functions_framework.cloud_event
def replicate(cloud_event: CloudEvent) -> None:
    payload = firestore_events.DocumentEventData()
    payload._pb.ParseFromString(cloud_event.data)

    # NOTE: cloud_event["time"] was tested to match the commit timestamp of the DB operation
    commit_ts = datetime.fromisoformat(cloud_event["time"])

    resource = payload.value.name or payload.old_value.name
    doc_path = resource.split("/documents/", 1)[1]

    skip, reason = _should_skip(doc_path)
    if skip:
        logging.debug("skip path=%s reason=%s", doc_path, reason)
        return

    # NOTE: `payload.value.*` is only populated for write operations, its absence indicates a delete operation.
    if payload.value.name:
        # Write operation
        @firestore.transactional
        def _txn_upsert(txn, doc_path, commit_ts, incoming_data):
            if _is_stale(txn, doc_path, commit_ts):
                logging.debug("skip-stale-upsert path=%s incoming=%s", doc_path, commit_ts)
                return
            txn.set(_client().document(doc_path), incoming_data)
            logging.info("upsert path=%s", doc_path)

        for v in payload.value._pb.fields.values():
            _rewrite_refs(v)
        data = decode_dict(payload.value._pb.fields, _client())
        _txn_upsert(_client().transaction(), doc_path, commit_ts, data)
    else:
        # Delete operation
        @firestore.transactional
        def _txn_delete(txn, doc_path, commit_ts):
            if _is_stale(txn, doc_path, commit_ts):
                logging.debug("skip-stale-delete path=%s incoming=%s", doc_path, commit_ts)
                return
            txn.delete(_client().document(doc_path))
            logging.info("delete path=%s", doc_path)

        _txn_delete(_client().transaction(), doc_path, commit_ts)
