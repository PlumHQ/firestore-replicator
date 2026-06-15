"""
Cloud Function entry point for one-way cross-region Firestore replication.

Deploy:
    gcloud functions deploy <NAME> --gen2 --runtime=python311 \
        --source=./replicator --entry-point=replicate \
        --trigger-event-filters="type=google.cloud.firestore.document.v1.written" \
        --trigger-event-filters="database=<SOURCE_DB>" \
        --trigger-event-filters-path-pattern="document=**" \
        --set-env-vars='^;;^GCP_PROJECT=<PROJECT>;;DEST_DB=<REPLICA_DB>' \
        --trigger-location=<SOURCE_DB_REGION> --project=<PROJECT> --retry \
        ...other flags as needed

Env vars:
    GCP_PROJECT        GCP project ID
    DEST_DB            Target Firestore database name
    SKIP_COLLECTIONS   Comma-separated collections to exclude (optional)
    METADATA_TTL_DAYS  Days until a dormant metadata doc's `expire_at` for TTL (optional, default 30)
    START_FROM_TS      ISO-8601 bootstrap cutoff gate timestamp (optional)
"""

import os
import hashlib
import logging
from datetime import datetime, timedelta, timezone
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

# NOTE: Make sure it exceeds Pub/Sub retention for safer TTL behavior.
_METADATA_TTL_DAYS = int(os.environ.get("METADATA_TTL_DAYS", "30"))

_SKIP_COLLECTIONS = {_META_COLLECTION}
_SKIP_COLLECTIONS.update(
    c.strip() for c in os.environ.get("SKIP_COLLECTIONS", "").split(",") if c.strip()
)

_START_FROM_RAW = os.environ.get("START_FROM_TS")
_START_FROM_TS = datetime.fromisoformat(_START_FROM_RAW) if _START_FROM_RAW else None

_dest: firestore.Client | None = None


def _client() -> firestore.Client:
    """Initialize the Firestore client for the destination database."""
    global _dest
    if _dest is None:
        _dest = firestore.Client(project=PROJECT_ID, database=DEST_DB)
    return _dest


def _meta_ref(doc_path: str) -> firestore.DocumentReference:
    """Get a reference to the metadata document for the given document path.

    Args:
        doc_path (str): The path to the document.
    """
    doc_id = hashlib.sha256(doc_path.encode()).hexdigest()
    return _client().collection(_META_COLLECTION).document(doc_id)


def _should_skip(doc_path: str) -> tuple[bool, str]:
    """Check if the document path should be skipped.

    Args:
        doc_path (str): The path to the document.

    Returns:
        tuple[bool, str]: A tuple containing a boolean indicating if the document path should be skipped and the reason.
    """
    top = doc_path.split("/", 1)[0]
    if top in _SKIP_COLLECTIONS:
        return True, "collection_blocklisted"
    return False, ""


def _rewrite_refs(value_pb) -> None:
    """Rewrite reference_value fields in-place to point to the destination database.

    Args:
        value_pb: The value protobuf.
    """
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


def _is_stale(txn: firestore.Transaction, doc_path: str, incoming_ts: datetime) -> bool:
    """Check if the incoming document is stale.

    # NOTE: Firestore guarantees unique commit timestamps per transaction, hence this is a valid check.
    # Ref: https://firebase.google.com/docs/firestore/transaction-data-contention#serializable_isolation_by_commit_time

    Args:
        txn (firestore.Transaction): The transaction reference.
        doc_path (str): The path to the document.
        incoming_ts (datetime): The timestamp of the incoming document.
    """
    m_ref = _meta_ref(doc_path)
    meta_snap = m_ref.get(transaction=txn)
    if meta_snap.exists:
        existing_ts = meta_snap.to_dict().get("latest_ts")
        if existing_ts and existing_ts > incoming_ts:
            txn.update(m_ref, {
                "expire_at": datetime.now(timezone.utc) + timedelta(days=_METADATA_TTL_DAYS),
            })
            return True
    txn.set(m_ref, {
        "latest_ts": incoming_ts,
        "expire_at": datetime.now(timezone.utc) + timedelta(days=_METADATA_TTL_DAYS),
    })
    return False


@functions_framework.cloud_event
def replicate(cloud_event: CloudEvent) -> None:
    """Entrypoint cloud event handler."""

    payload = firestore_events.DocumentEventData()
    payload._pb.ParseFromString(cloud_event.data)

    # WARNING: cloud_event["time"] was tested to match the commit timestamp of the DB operation, and isn't documented truth.
    commit_ts = datetime.fromisoformat(cloud_event["time"])

    resource = payload.value.name or payload.old_value.name
    doc_path = resource.split("/documents/", 1)[1]

    # Bootstrap gate: drop events older than the cutoff by commit time.
    # This sets the safe baseline that can be used to ensure that all source commits after this timestamp are available
    # and wasn't lost due to out of order delivery before the trigger was set up.
    if _START_FROM_TS is not None and commit_ts < _START_FROM_TS:
        logging.debug("skip-pre-gate path=%s incoming=%s gate=%s", doc_path, commit_ts, _START_FROM_TS)
        return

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
