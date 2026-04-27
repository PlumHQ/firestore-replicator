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

Deploy command:

  gcloud functions deploy <FUNCTION_NAME> \
    --gen2 --region=<REGION> --runtime=python311 \
    --source=./replicator --entry-point=replicate \
    --trigger-event-filters="type=google.cloud.firestore.document.v1.written" \
    --trigger-event-filters="database=(default)" \
    --trigger-event-filters-path-pattern="document=**" \
    --trigger-location=<REGION> \
    --set-env-vars='^;;^GCP_PROJECT=<PROJECT_ID>;;DEST_DB=<REPLICA_DB>;;LOG_LEVEL=INFO' \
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
import functions_framework
from cloudevents.http import CloudEvent
from google.cloud import firestore
from google.cloud.firestore_v1._helpers import decode_dict
from google.events.cloud import firestore as firestore_events

_LOG = logging.getLogger("dr_replicator")
_LOG.setLevel(getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO))

PROJECT_ID = os.environ["GCP_PROJECT"]
DEST_DB    = os.environ["DEST_DB"]

_SKIP_COLLECTIONS = {_META_COLLECTION}
_SKIP_COLLECTIONS.update(
    c.strip() for c in os.environ.get("SKIP_COLLECTIONS", "").split(",") if c.strip()
)

_META_COLLECTION = "_replicator_metadata"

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



@functions_framework.cloud_event
def replicate(cloud_event: CloudEvent) -> None:
    payload = firestore_events.DocumentEventData()
    payload._pb.ParseFromString(cloud_event.data)

    resource = payload.value.name or payload.old_value.name
    doc_path = resource.split("/documents/", 1)[1]
    dest_ref = _client().document(doc_path)
    meta_ref = _meta_ref(doc_path)

    skip, reason = _should_skip(doc_path)
    if skip:
        _LOG.debug("skip path=%s reason=%s", doc_path, reason)
        return

    if not payload.value.name:
        delete_ts = payload.old_value.update_time

        @firestore.transactional
        def _txn_delete(txn, ref, m_ref, del_ts):
            meta_snap = m_ref.get(transaction=txn)
            if meta_snap.exists:
                existing_ts = meta_snap.to_dict().get("latest_ts")
                if existing_ts and existing_ts > del_ts:
                    return "skip_stale"

            doc_snap = ref.get(transaction=txn)
            if doc_snap.exists:
                txn.delete(ref)

            txn.set(m_ref, {"latest_ts": del_ts})
            return "deleted" if doc_snap.exists else "already_gone"

        txn = _client().transaction()
        result = _txn_delete(txn, dest_ref, meta_ref, delete_ts)
        if result == "skip_stale":
            _LOG.info("skip-stale-delete path=%s (metadata has newer ts)", doc_path)
        else:
            _LOG.info("delete path=%s result=%s", doc_path, result)
        return

    source_ts = payload.value.update_time
    data = decode_dict(payload.value._pb.fields, _client())

    @firestore.transactional
    def _txn_write(txn, ref, m_ref, incoming_ts, incoming_data):
        meta_snap = m_ref.get(transaction=txn)
        if meta_snap.exists:
            existing_ts = meta_snap.to_dict().get("latest_ts")
            if existing_ts and existing_ts >= incoming_ts:
                _LOG.info("skip-stale path=%s existing=%s incoming=%s",
                          doc_path, existing_ts, incoming_ts)
                return False
        txn.set(ref, incoming_data)
        txn.set(m_ref, {"latest_ts": incoming_ts})
        return True

    txn = _client().transaction()
    written = _txn_write(txn, dest_ref, meta_ref, source_ts, data)
    if written:
        _LOG.info("upsert path=%s", doc_path)
