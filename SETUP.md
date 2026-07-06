# Setup

> **Aim**: Have a fully synced read-replica in another region.

## Prerequisites

Make sure you have an authenticated + authorized `gcloud` CLI, and Python installed along with the [required dependencies](./requirements.txt).

Fill in these variables before we start running commands:

| Variable | Description | Example |
|----------|-------------|---------|
| `PROJECT_ID` | GCP project ID | `my-project` |
| `FUNCTION_NAME` | Cloud Function / Cloud Run service name | `replicate-to-south2` |
| `SOURCE_REGION` | Region of the primary database | `asia-south1` |
| `REPLICA_REGION` | Region of the replica database | `asia-south2` |
| `SOURCE_DB` | Primary Firestore database name | `(default)` |
| `REPLICA_DB` | Replica Firestore database name | `default-replica` |
| `SERVICE_ACCOUNT` | Service account for the replicator (optional, see [Step 2](#step-2-deploy-the-replicator-in-paused-state)) | `replicator@my-project.iam.gserviceaccount.com` |

---

## Step 1: Create the replica database

Use the helper script to create a database that inherits settings from the source database:

```bash
./scripts/create-db-from-ref.sh \
  --project $PROJECT_ID \
  --ref-db $SOURCE_DB \
  --new-db $REPLICA_DB \
  --location $REPLICA_REGION
```

## Step 2: Deploy the replicator in paused state

Use the helper script to set this up:

```bash
./scripts/deploy-paused-replicator.sh \
  --project $PROJECT_ID \
  --function $FUNCTION_NAME \
  --region $SOURCE_REGION \
  --source-db $SOURCE_DB \
  --replica-db $REPLICA_DB \
  --service-account $SERVICE_ACCOUNT
```

The `--service-account` flag is optional. If omitted, the project's default compute SA is used. Make sure the service account has the following roles:

- `roles/datastore.user`
- `roles/eventarc.eventReceiver`
- `roles/run.invoker`

You can optionally pass the `--dlq-max-attempts` flag to set the number of attempts on failed messages before it is dumped to the DLQ. See [Monitoring](#monitoring) to understand what it is for.

> [!TIP]
> You can use the following command to check if the queue has started accumulating events:
> 
> ```bash
> ./scripts/check-queue.sh --project $PROJECT_ID --function $FUNCTION_NAME --region $SOURCE_REGION
> ```
>
> If `num_undelivered_messages` is non-zero, queue has started accumulating the events.

## Step 3: Export the primary database

> [!IMPORTANT]
> The deployment script you ran above would have printed the timestamp for which you need to strictly wait before you start the export.
> This is to ensure you don't miss the baseline on top of which we would applying the queued events on. It is advised to give lenient margin even after the timestamp (2-5 minutes) so we are sure that we are not missing any events older than the baseline in our export.

```bash
gcloud firestore export \
  gs://YOUR_BUCKET/export-$(date -u '+%Y-%m-%dT%H%M%SZ') \
  --database=$SOURCE_DB \
  --project=$PROJECT_ID
```

Monitor progress in the GCP Console under Firestore > Import/Export.

## Step 4: Copy export to the replica's region

Firestore requires the GCS bucket to be in a compatible region.

```bash
# Create a bucket in the replica's region (skip this if you are using an existing bucket)
gcloud storage buckets create gs://TARGET_BUCKET \
  --location=$REPLICA_REGION --project=$PROJECT_ID

# Copy the export
gcloud storage cp -r \
  gs://YOUR_BUCKET/EXPORT_FOLDER \
  gs://TARGET_BUCKET/ \
  --project=$PROJECT_ID
```

## Step 5a: Import into the replica

```bash
gcloud firestore import \
  gs://TARGET_BUCKET/EXPORT_FOLDER \
  --database=$REPLICA_DB \
  --project=$PROJECT_ID
```

The import path must point to the folder containing `.overall_export_metadata`.

## Step 5b: Copy indexes to the replica

The export/import only covers document data, composite indexes and single-field exemptions must be copied separately.

Use the helper script to do this:

```bash
python3 scripts/copy_indexes.py --project <PROJECT> --source-db <SOURCE_DB> --dest-db <DEST_DB>
```

Monitor progress in the GCP Console under Firestore > Indexes.

> [!IMPORTANT]
> Make sure to NOT copy TTL policies from source to replica. TTL policies generates the required delete events and will be applied by the replicator.

## Step 6: Resume the replicator

> [!NOTE]
> Only move to this step once imports and indexes are set up.

Use the helper script to resume our paused replicator:

```bash
./scripts/resume-paused-replicator.sh \
  --project $PROJECT_ID \
  --function $FUNCTION_NAME \
  --region $SOURCE_REGION
```

## Step 7: Verify it's processing

Checking logs of the cloud function:

```bash
gcloud logging read \
  "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"$FUNCTION_NAME\" AND textPayload:(\"upsert\" OR \"delete\")" \
  --project=$PROJECT_ID --limit=10 --freshness=5m \
  --format="table(timestamp, textPayload)"
```

You should see `upsert path=...` and other log lines as the replicator drains the queue.

> [!NOTE]
> You might see error logs if you are using the replicator on a highly volatile database. These usually happen because of Firestore rejecting transactions during high contention. This is expected and will self-heal automatically once the rejected transactions are retried. We have the mechanism to handle transactional integrity so this is nothing to panic about.

Once the replicator catches up and the queue backlog is drained, the replica is fully synced.

## Step 8: Verify sync

> [!NOTE]
> Make sure GOOGLE_APPLICATION_CREDENTIALS is set via env or cached locally via gcloud auth application-default login.

You can verify replication behavior by running the test script that performs test operations and checks for replication and latencies:

```bash
python3 test/replication.py --project $PROJECT_ID --primary $SOURCE_DB --replica $REPLICA_DB
```

Once the queue is drained for the moment, you can compare document counts across all collections for a sanity check:

```bash
python3 test/compare_doc_counts.py --project $PROJECT_ID --primary $SOURCE_DB --replica $REPLICA_DB
```

This script gives accurate results only when no writes are in progress, since the two databases are counted non-atomically. For high-churn databases, use the Pub/Sub subscription's `num_undelivered_messages` metric (should be 0) as the primary sync indicator instead.

## Monitoring

Our replicator deployment script also provisions a dead-letter queue to store failed messages. Ideally this should **ALWAYS** be zero.

- **Topic**: `${FUNCTION_NAME}-dlq`
- **Subscription**: `${FUNCTION_NAME}-dlq-sub`

You can plug it to your observability pipelines as needed.

> [!NOTE]
> By default, a message is declared as failed after `100` failed attempts. This is a very generous ceiling and can take hours before publishing it to the DLQ. If you want replication failures to surface much quicker, you would configure this via the `--dlq-max-attempts` flag in the deployment script in [Step 2](#step-2-deploy-the-replicator-in-paused-state). Keeping it much lower would increase the risk of valid messages being classified as a failed message just because it ended up facing errors due to downstream contention. Hence, it is recommended to keep it as generous as possible.

Inspect dead-lettered messages (without acking, so they stay in the DLQ):

```bash
gcloud pubsub subscriptions pull ${FUNCTION_NAME}-dlq-sub \
  --project=$PROJECT_ID --limit=10 --format=json
```

Each message carries the original Firestore event, so the diverged document path is recoverable for manual reconciliation.

> [!IMPORTANT]
> The DLQ subscription retains messages for at most **7 days**, and should be acted upon before it is lost forever.

You can set up a metric based alert on the following PromQL metric to monitor failures:

```promql
pubsub_googleapis_com:subscription_num_undelivered_messages{subscription_id="${FUNCTION_NAME}-dlq-sub"} > 0
```

## Cleanup

The replicator maintains an internal Firestore collection on the replica database named `_replicator_metadata` which is an ever-growing collection of metadata around all documents ever touched by the replicator. This can grow large very fast. The metadata itself is very light and only stores two timestamps, but if you still wish to have cleanup mechanism, the replicator tags each metadata with an `expire_at` field, which by default is 30 days of inactivity on the document. You can attach a TTL policy on the replica to auto-clean these documents:

```bash
gcloud firestore fields ttls update expire_at \
  --collection-group=_replicator_metadata \
  --database=$REPLICA_DB \
  --enable-ttl \
  --project=$PROJECT_ID
```

Firestore lazily removes expired documents within 24-72 hours of their `expire_at`. Verify the policy is active:

```bash
gcloud firestore fields ttls list --database=$REPLICA_DB --project=$PROJECT_ID
```

To delete the replicator and its resources, use the helper script:

```bash
./scripts/delete-replicator.sh \
  --project $PROJECT_ID \
  --function $FUNCTION_NAME \
  --region $SOURCE_REGION
```

This doesn't delete the replica database, you must manually do that yourself.

---
