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

## Step 2: Deploy the replicator in paused state

Use the helper script to quickly set this up:

```bash
./scripts/deploy-paused-replicator.sh \
  --project $PROJECT_ID \
  --function $FUNCTION_NAME \
  --region $SOURCE_REGION \
  --source-db $SOURCE_DB \
  --replica-db $REPLICA_DB
```

You can now move to [Step 3](#step-3-export-the-primary-database), or follow the below sub-steps if you wanted to configure it manually without a script.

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

Two steps: clear the push endpoint (stops delivery immediately) then scale Cloud Run to zero.

```bash
# Get the subscription name
SUB=$(gcloud eventarc triggers describe \
  $(gcloud eventarc triggers list --location=$SOURCE_REGION --project=$PROJECT_ID \
    --filter="name:$FUNCTION_NAME" --format="value(name)") \
  --location=$SOURCE_REGION --project=$PROJECT_ID \
  --format="value(transport.pubsub.subscription)")

# 1. Clear push endpoint: converts to pull mode, messages queue silently
gcloud pubsub subscriptions modify-push-config "$SUB" \
  --push-endpoint="" --project=$PROJECT_ID

# 2. Scale to zero
gcloud run services update $FUNCTION_NAME \
  --region=$SOURCE_REGION --project=$PROJECT_ID \
  --scaling=0
```

### 2c. Set 7-day message retention on the Pub/Sub subscription

Eventarc creates the subscription with 1-day retention by default. Extend it to 7 days to cover the full export+import window.

```bash
gcloud pubsub subscriptions update "$SUB" \
  --message-retention-duration=7d \
  --project=$PROJECT_ID
```

## Step 3: Export the primary database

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
> You would also have to manually migrate TTL policies and Database settings if you had any configurations there. The steps till now assumed you had the default Firestore-native configuration with no TTL policies and custom settings.

## Step 6: Resume the replicator

> [!NOTE]
> Only move to this step once imports and indexes are set up.

Use the helper script to quickly resume our paused replicator:

```bash
./scripts/resume-paused-replicator.sh \
  --project $PROJECT_ID \
  --function $FUNCTION_NAME \
  --region $SOURCE_REGION
```

You can now move to [Step 7](#step-7-verify-its-processing), or follow the below sub-steps if you wanted to configure it manually without a script.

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

Get the Cloud Run URL and service account from the Eventarc trigger, then restore push delivery:

```bash
PUSH_URL=$(gcloud run services describe $FUNCTION_NAME \
  --region=$SOURCE_REGION --project=$PROJECT_ID \
  --format="value(status.url)")

SERVICE_ACCOUNT=$(gcloud eventarc triggers describe \
  $(gcloud eventarc triggers list --location=$SOURCE_REGION --project=$PROJECT_ID \
    --filter="name:$FUNCTION_NAME" --format="value(name)") \
  --location=$SOURCE_REGION --project=$PROJECT_ID \
  --format="value(serviceAccount)")

gcloud pubsub subscriptions modify-push-config "$SUB" \
  --push-endpoint="${PUSH_URL}?__GCP_CloudEventsMode=CE_PUBSUB_BINDING" \
  --push-auth-service-account=$SERVICE_ACCOUNT \
  --push-auth-token-audience="${PUSH_URL}" \
  --project=$PROJECT_ID
```

## Step 7: Verify it's processing

Checking logs of the cloud function:

```bash
gcloud logging read \
  "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"$FUNCTION_NAME\" AND textPayload:(\"upsert\" OR \"delete\")" \
  --project=$PROJECT_ID --limit=10 --freshness=5m \
  --format="table(timestamp, textPayload)"
```

You should see `upsert path=...` lines as the replicator drains the queue.

Once the replicator stops logging activity (queue drained), the replica is fully synced.

## Step 8: Verify sync

> [!NOTE]
> Make sure GOOGLE_APPLICATION_CREDENTIALS is set via env or cached locally via gcloud auth application-default login.

Once the queue is drained and it is processing live events, compare document counts across all collections:

```bash
python3 scripts/compare_doc_counts.py --project $PROJECT_ID --primary $SOURCE_DB --replica $REPLICA_DB
```

Small differences (1-2 documents) in high-churn collections are expected, they reflect real-time writes that happened between counting the two databases. You can try again later to verify.

You can verify replication behavior by running the test script that performs test operations and checks for replication and latencies:

```bash
python3 test/replication.py --project $PROJECT_ID --primary $SOURCE_DB --replica $REPLICA_DB
```

---
