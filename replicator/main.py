"""
replicator/main.py
------------------
Cloud Function entry point for cross-region Firestore replication.

Deployed TWICE per environment:
  forward:  primary (asia-south1) -> DR (asia-south2)  -- always on, max-instances=100
  reverse:  DR (asia-south2) -> primary (asia-south1)  -- active during rollback, max-instances=1

Environment variables (set via --set-env-vars on deploy):
  GCP_PROJECT    GCP project ID
  DEST_DB        Target Firestore database name
  SOURCE_REGION  "south1" or "south2" -- used for loop prevention

Loop prevention:
  Every replicated document gets _dr_source_region stamped.
  If incoming event has _dr_source_region != SOURCE_REGION, skip it.

Key fix:
  proto-plus does not expose WhichOneof(). Must use ._pb to access raw
  protobuf before calling WhichOneof("value_type"). Without this, the
  replicator crashes silently on every invocation and copies zero data.
"""
import os
import logging
import functions_framework
from cloudevents.http import CloudEvent
from google.cloud import firestore
from google.cloud.firestore_v1._helpers import decode_dict
from google.events.cloud import firestore as firestore_events

_LOG = logging.getLogger("dr_replicator")
_LOG.setLevel(logging.INFO)

PROJECT_ID    = os.environ["GCP_PROJECT"]
DEST_DB       = os.environ["DEST_DB"]
SOURCE_REGION = os.environ["SOURCE_REGION"]

# Collections that must NEVER be replicated.
# _dr_* are infrastructure probe/config collections.
# Replicating them would cause infinite loops or break the cutover mechanism.
_SKIP_COLLECTIONS = {
    "_dr_probes",
    "_dr_probes_app",
    "_dr_config",
    "_dr_probe_stg",
    "dr_replication_log",
}

_dest: firestore.Client | None = None


def _client() -> firestore.Client:
    global _dest
    if _dest is None:
        _dest = firestore.Client(project=PROJECT_ID, database=DEST_DB)
    return _dest


def _should_skip(doc_path: str, data: dict | None) -> tuple[bool, str]:
    top = doc_path.split("/", 1)[0]
    if top in _SKIP_COLLECTIONS:
        return True, "collection_blocklisted"
    if data is not None:
        origin = data.get("_dr_source_region")
        if origin and origin != SOURCE_REGION:
            return True, f"already_replicated_from_{origin}"
    return False, ""



@functions_framework.cloud_event
def replicate(cloud_event: CloudEvent) -> None:
    payload = firestore_events.DocumentEventData()
    payload._pb.ParseFromString(cloud_event.data)

    resource = payload.value.name or payload.old_value.name
    doc_path = resource.split("/documents/", 1)[1]
    dest_ref = _client().document(doc_path)

    # Deletion
    if not payload.value.name:
        skip, reason = _should_skip(doc_path, None)
        if skip:
            _LOG.info("skip_delete path=%s reason=%s", doc_path, reason)
            return
        dest_ref.delete()
        _LOG.info("delete path=%s", doc_path)
        return

    # Upsert
    data = decode_dict(payload.value._pb.fields, _client())
    skip, reason = _should_skip(doc_path, data)
    if skip:
        _LOG.info("skip_upsert path=%s reason=%s", doc_path, reason)
        return

    data["_dr_source_region"] = SOURCE_REGION
    data["_dr_replicated_at"] = firestore.SERVER_TIMESTAMP
    data["_dr_source_commit"] = (
        payload.value.update_time.ToJsonString()
        if payload.value.update_time else None
    )
    dest_ref.set(data, merge=False)
    _LOG.info("upsert path=%s source=%s", doc_path, SOURCE_REGION)
