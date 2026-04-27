# Creating a Fully Synced Firestore Replica

Step-by-step procedure to create a zero-data-loss replica of a Firestore database in another region.

Fill in these variables before running any commands:

| Variable | Description | Example |
|----------|-------------|---------|
| `PROJECT_ID` | GCP project ID | `my-project` |
| `FUNCTION_NAME` | Cloud Function / Cloud Run service name | `replicate-to-south2` |
| `SOURCE_REGION` | Region of the primary database | `asia-south1` |
| `REPLICA_REGION` | Region of the replica database | `asia-south2` |
| `SOURCE_DB` | Primary Firestore database name | `(default)` |
| `REPLICA_DB` | Replica Firestore database name | `default-replica` |
| `SERVICE_ACCOUNT` | Compute service account email | `123456-compute@developer.gserviceaccount.com` |

---

## Overview

1. Create an empty replica database
2. Deploy the replicator Cloud Function (paused — events queue up)
3. Export the primary database
4. Import into the replica
5. Resume the replicator (drains the queue, catches up)

The replicator is paused during export+import so that any writes to the primary that happen in that window are captured in the Pub/Sub queue. Once the import is done and the replicator resumes, it applies those queued events on top of the imported snapshot — zero data loss.

---

## Step 1: Create the replica database

```bash
gcloud firestore databases create \
  --database=$REPLICA_DB \
  --location=$REPLICA_REGION \
  --type=firestore-native \
  --project=$PROJECT_ID
```

Match the security rules and settings of your primary database.

## Step 2: Deploy the replicator (paused)

### 2a. Deploy the Cloud Function

This creates the Eventarc trigger and Pub/Sub topic+subscription.

```bash
gcloud functions deploy $FUNCTION_NAME \
  --gen2 --region=$SOURCE_REGION --runtime=python311 \
  --source=./replicator --entry-point=replicate \
  --trigger-event-filters="type=google.cloud.firestore.document.v1.written" \
  --trigger-event-filters="database=$SOURCE_DB" \
  --trigger-event-filters-path-pattern="document=**" \
  --trigger-location=$SOURCE_REGION \
  --set-env-vars="^;;^GCP_PROJECT=$PROJECT_ID;;DEST_DB=$REPLICA_DB;;LOG_LEVEL=INFO" \
  --memory=512Mi --timeout=60s --max-instances=100 --retry \
  --project=$PROJECT_ID
```

### 2b. Pause the replicator

Two steps: clear the push endpoint (stops delivery immediately) then scale Cloud Run to zero (safety net).

> **Note:** `gcloud functions deploy` has no `--scaling` flag.
> These must be separate commands after deploy.

```bash
# Get the subscription name
SUB=$(gcloud eventarc triggers describe \
  $(gcloud eventarc triggers list --location=$SOURCE_REGION --project=$PROJECT_ID \
    --filter="name:$FUNCTION_NAME" --format="value(name)") \
  --location=$SOURCE_REGION --project=$PROJECT_ID \
  --format="value(transport.pubsub.subscription)")

# 1. Clear push endpoint — converts to pull mode, messages queue silently
gcloud pubsub subscriptions modify-push-config "$SUB" \
  --push-endpoint="" --project=$PROJECT_ID

# 2. Scale to zero — safety net, no instances can spin up
gcloud run services update $FUNCTION_NAME \
  --region=$SOURCE_REGION --project=$PROJECT_ID \
  --scaling=0
```

Verify pause is in effect:

```bash
# Check scaling
gcloud run services describe $FUNCTION_NAME \
  --region=$SOURCE_REGION --project=$PROJECT_ID \
  --format="value(metadata.annotations['run.googleapis.com/scalingMode'],metadata.annotations['run.googleapis.com/manualInstanceCount'])"
# Expected: manual  0

# Check push endpoint is cleared
gcloud pubsub subscriptions describe "$SUB" \
  --project=$PROJECT_ID --format="yaml(pushConfig)"
# Expected: pushConfig: {}
```

### 2c. Set 7-day message retention on the Pub/Sub subscription

Eventarc creates the subscription with 1-day retention by default. Extend it to 7 days to cover the full export+import window.

```bash
gcloud pubsub subscriptions update "$SUB" \
  --message-retention-duration=7d \
  --project=$PROJECT_ID
```

### 2d. Verify events are queueing

Write a test document to the primary, wait for Eventarc to publish, then count messages using streaming pull.

> **Why streaming pull?** The regular `pull()` API returns a random subset of messages and is unreliable for counting. Cloud Monitoring metrics have minutes of lag. Streaming pull opens a persistent connection and collects all available messages — it's the only reliable way to get the exact queue size.

```bash
python3 << 'PYEOF'
from google.cloud import firestore, pubsub_v1
from google.cloud.pubsub_v1.types import FlowControl
from concurrent.futures import TimeoutError
import time

PROJECT = '<PROJECT_ID>'
SUB_ID = '<SUBSCRIPTION_ID>'
SUB_PATH = f'projects/{PROJECT}/subscriptions/{SUB_ID}'

# Write a test doc
db = firestore.Client(project=PROJECT, database='<SOURCE_DB>')
db.collection('_dr_test').document('verify_queue').set({'test': True})
print('Test doc written, waiting 30s for Eventarc...')
time.sleep(30)

# Streaming pull — collects ALL messages, nacks them back (nothing consumed)
sub_client = pubsub_v1.SubscriberClient()
collected = {}

def callback(message):
    collected[message.message_id] = message.publish_time
    message.nack()

streaming = sub_client.subscribe(
    SUB_PATH,
    callback=callback,
    flow_control=FlowControl(max_messages=1000),
)

print('Streaming pull for 15s...')
try:
    streaming.result(timeout=15)
except TimeoutError:
    streaming.cancel()
    try:
        streaming.result()
    except Exception:
        pass

print(f'\nQueue size: {len(collected)} messages')
for mid, pub_time in sorted(collected.items(), key=lambda x: x[1]):
    print(f'  msg_id={mid}  published={pub_time}')
PYEOF
```

If the count is >0, events are queueing. Proceed with the export.

## Step 3: Export the primary database

```bash
gcloud firestore export \
  gs://YOUR_BUCKET/export-$(date -u '+%Y-%m-%dT%H%M%SZ') \
  --database=$SOURCE_DB \
  --project=$PROJECT_ID
```

Monitor progress in the GCP Console under Firestore > Import/Export.

## Step 4: Copy export to the replica's region (if needed)

Firestore requires the GCS bucket to be in a compatible region. If your export bucket is in `asia-south1` and the replica is in `asia-south2`, copy it:

```bash
# Create a bucket in the replica's region (one-time)
gcloud storage buckets create gs://YOUR_BUCKET-replica-region \
  --location=$REPLICA_REGION --project=$PROJECT_ID

# Copy the export
gcloud storage cp -r \
  gs://YOUR_BUCKET/EXPORT_FOLDER \
  gs://YOUR_BUCKET-replica-region/ \
  --project=$PROJECT_ID
```

## Step 5: Import into the replica

```bash
gcloud firestore import \
  gs://YOUR_BUCKET-replica-region/EXPORT_FOLDER \
  --database=$REPLICA_DB \
  --project=$PROJECT_ID
```

The import path must point to the folder containing `.overall_export_metadata`.

For ~6GB (staging): ~1 hour. For ~180GB (production): several hours.

## Step 6: Resume the replicator

### 6a. Restore Cloud Run scaling and traffic

```bash
gcloud run services update $FUNCTION_NAME \
  --region=$SOURCE_REGION --project=$PROJECT_ID \
  --scaling=auto

gcloud run services update-traffic $FUNCTION_NAME \
  --region=$SOURCE_REGION --project=$PROJECT_ID \
  --to-latest
```

### 6b. Restore the push endpoint

Get the Cloud Run URL and restore push delivery with authentication:

```bash
PUSH_URL=$(gcloud run services describe $FUNCTION_NAME \
  --region=$SOURCE_REGION --project=$PROJECT_ID \
  --format="value(status.url)")

gcloud pubsub subscriptions modify-push-config "$SUB" \
  --push-endpoint="${PUSH_URL}?__GCP_CloudEventsMode=CE_PUBSUB_BINDING" \
  --push-auth-service-account=$SERVICE_ACCOUNT \
  --push-auth-token-audience="${PUSH_URL}" \
  --project=$PROJECT_ID
```

### 6c. Verify it's processing

```bash
gcloud logging read \
  "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"$FUNCTION_NAME\" AND textPayload:(\"upsert\" OR \"delete\")" \
  --project=$PROJECT_ID --limit=10 --freshness=5m \
  --format="table(timestamp, textPayload)"
```

You should see `upsert path=...` lines as the replicator drains the queue.

Once the replicator stops logging activity (queue drained), the replica is fully synced.

---

## How it works (no data loss)

```
Timeline:
─────────────────────────────────────────────────────────►

  Deploy replicator     Start export        Import done     Resume
  (paused, scaling=0)   │                   │               │
  │                     │                   │               │
  ▼                     ▼                   ▼               ▼
  ├─── events queue ────┼─── events queue ──┼── events queue┤
  │    in Pub/Sub       │    in Pub/Sub     │   in Pub/Sub  │
  │                     │                   │               │
  │                     │    Export captures │               │
  │                     │    full snapshot   │               │
  │                     │    at this point   │               │
  │                     │                   │               │
  │                     │                   │  Import loads  │
  │                     │                   │  snapshot into │
  │                     │                   │  replica       │
  │                     │                   │               │
  │                     │                   │               ├── Replicator
  │                     │                   │               │   drains queue,
  │                     │                   │               │   applies events
  │                     │                   │               │   on top of
  │                     │                   │               │   imported data
  │                     │                   │               │
  │                     │                   │               ▼
  │                     │                   │            Replica fully
  │                     │                   │            synced
```

**Why no data loss:** Every write to the primary after the replicator is deployed generates an Eventarc event. While the replicator is paused (scaling=0 + push endpoint cleared), these events queue silently in Pub/Sub (7-day retention). The export captures a point-in-time snapshot. The import loads that snapshot. The replicator then replays all queued events — including any that happened during the export/import window. The `_dr_source_ts` transactional guard prevents stale overwrites if an event is older than what the import already wrote.

**Why duplicate events are harmless:** The replicator writes full documents (not patches) with a `_dr_source_ts` timestamp guard. If the same event is delivered twice, the second write sees an equal timestamp and skips. If an older event arrives after a newer one, it also skips.

**Why both clearing the push endpoint and scaling=0?**
- Clearing the push endpoint is the primary mechanism. It converts the subscription from push to pull mode. Pub/Sub immediately stops all delivery attempts — no 503 errors, no retries, no noise. Messages accumulate silently. You can also `pull` to inspect the queue without consuming (nack messages back).
- `--scaling=0` is the safety net. If someone accidentally restores the push endpoint, zero instances means nothing can process messages.
- Clear the push endpoint **first** (immediate effect), then scale to zero.
- On resume, restore in reverse: scaling set to `auto`, traffic routed to latest, then push endpoint reconfigured.

---

## Step 7: Verify sync

Compare document counts across all collections in both databases:

```bash
python3 << 'PYEOF'
from google.cloud import firestore

PROJECT = "<PROJECT_ID>"
PRIMARY_DB = "<SOURCE_DB>"
REPLICA_DB = "<REPLICA_DB>"

def count_all(db_name):
    db = firestore.Client(project=PROJECT, database=db_name)
    counts = {}
    for c in db.collections():
        result = c.count().get()
        counts[c.id] = result[0][0].value
    return counts

print("Counting primary...")
primary = count_all(PRIMARY_DB)
print("Counting replica...")
replica = count_all(REPLICA_DB)

all_cols = sorted(set(list(primary.keys()) + list(replica.keys())))
p_total, r_total, mismatches = 0, 0, 0

print(f"\n{'Collection':<40} {'Primary':>10} {'Replica':>10}")
print("=" * 62)
for c in all_cols:
    p, r = primary.get(c, 0), replica.get(c, 0)
    p_total += p
    r_total += r
    flag = " ✗" if p != r else ""
    if p != r:
        mismatches += 1
    print(f"{c:<40} {p:>10,} {r:>10,}{flag}")

print("=" * 62)
print(f"{'TOTAL':<40} {p_total:>10,} {r_total:>10,}")
print(f"{'Collections':<40} {len(primary):>10} {len(replica):>10}")
print(f"{'Mismatches':<40} {mismatches:>10}")
PYEOF
```

Small differences (1-2 documents) in high-churn collections like `auth_codes` are expected — they reflect real-time writes that happened between counting the two databases. Zero mismatches or single-digit differences means the replica is in sync.

---

## Utility: Check queue size

Standalone script to get the exact number of unacked messages in the subscription. Only works while paused (push endpoint cleared).

```bash
python3 << 'PYEOF'
from google.cloud import pubsub_v1
from google.cloud.pubsub_v1.types import FlowControl
from concurrent.futures import TimeoutError

SUB_PATH = 'projects/<PROJECT_ID>/subscriptions/<SUBSCRIPTION_ID>'

sub_client = pubsub_v1.SubscriberClient()
collected = {}

def callback(message):
    collected[message.message_id] = message.publish_time
    message.nack()

streaming = sub_client.subscribe(
    SUB_PATH,
    callback=callback,
    flow_control=FlowControl(max_messages=10000),
)

try:
    streaming.result(timeout=15)
except TimeoutError:
    streaming.cancel()
    try:
        streaming.result()
    except Exception:
        pass

print(f'Queue size: {len(collected)}')
PYEOF
```

---

## Quick reference

| Action | Command |
|--------|---------|
| Pause replicator (step 1) | `gcloud pubsub subscriptions modify-push-config $SUB --push-endpoint="" --project=$PROJECT_ID` |
| Pause replicator (step 2) | `gcloud run services update $FUNCTION_NAME --region=$SOURCE_REGION --project=$PROJECT_ID --scaling=0` |
| Resume replicator (step 1) | `gcloud run services update $FUNCTION_NAME ... --scaling=auto && gcloud run services update-traffic $FUNCTION_NAME ... --to-latest` |
| Resume replicator (step 2) | `gcloud pubsub subscriptions modify-push-config $SUB --push-endpoint="$URL?__GCP_CloudEventsMode=CE_PUBSUB_BINDING" --push-auth-service-account=$SERVICE_ACCOUNT --push-auth-token-audience=$URL --project=$PROJECT_ID` |
| Check queue size (while paused) | Streaming pull: `sub_client.subscribe()` with `message.nack()` — see Step 2d for full script |
| Check replicator logs | `gcloud logging read "resource.labels.service_name=\"$FUNCTION_NAME\" ..." --project=$PROJECT_ID --limit=10 --freshness=5m` |
