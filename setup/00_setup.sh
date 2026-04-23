#!/usr/bin/env bash
#
# setup/00_setup.sh
# -----------------
# Creates the entire Firestore DR sandbox in a GCP project.
# Run once, then use 02_drill.sh to run the drill.
#
# Required env:
#   PROJECT_ID   GCP project ID (must already exist)
#
set -euo pipefail
cd "$(dirname "$0")"

: "${PROJECT_ID:?must set PROJECT_ID}"
: "${PRIMARY_REGION:=asia-south1}"
: "${DR_REGION:=asia-south2}"
: "${PRIMARY_DB:=drpoc-south1}"
: "${DR_DB:=drpoc-south2}"
: "${RESOURCE_PREFIX:=drpoc-}"

SA_NAME="${RESOURCE_PREFIX}replicator"
SA="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
WL_SA_NAME="${RESOURCE_PREFIX}workload"
WL_SA="${WL_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
REPO_NAME="${RESOURCE_PREFIX}repo"
WL_IMAGE="${PRIMARY_REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/workload:latest"
WL_SVC="${RESOURCE_PREFIX}workload"

log()  { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\n\033[1;33m!!\033[0m  %s\n' "$*"; }

gcloud config set project "$PROJECT_ID" >/dev/null

cat > .env <<EOF
export PROJECT_ID=$PROJECT_ID
export PRIMARY_REGION=$PRIMARY_REGION
export DR_REGION=$DR_REGION
export PRIMARY_DB=$PRIMARY_DB
export DR_DB=$DR_DB
export RESOURCE_PREFIX=$RESOURCE_PREFIX
export SA=$SA
export WL_SA=$WL_SA
export REPO_NAME=$REPO_NAME
export WL_IMAGE=$WL_IMAGE
export WL_SVC=$WL_SVC
EOF

log "Enabling APIs"
gcloud services enable firestore.googleapis.com cloudfunctions.googleapis.com \
  cloudbuild.googleapis.com eventarc.googleapis.com run.googleapis.com \
  pubsub.googleapis.com artifactregistry.googleapis.com iam.googleapis.com \
  logging.googleapis.com monitoring.googleapis.com
sleep 5

log "Creating Firestore databases"
for pair in "$PRIMARY_DB:$PRIMARY_REGION" "$DR_DB:$DR_REGION"; do
  db="${pair%%:*}"; region="${pair##*:}"
  gcloud firestore databases describe --database="$db" >/dev/null 2>&1 \
    && warn "$db exists" \
    || gcloud firestore databases create --database="$db" --location="$region" --type=firestore-native
done

for db in "$PRIMARY_DB" "$DR_DB"; do
  gcloud firestore databases update --database="$db" --enable-pitr \
    || warn "PITR on $db may already be enabled"
done

log "Creating service accounts"
for pair in "$SA_NAME:DR replicator" "$WL_SA_NAME:Synthetic workload"; do
  name="${pair%%:*}"
  gcloud iam service-accounts describe "${name}@${PROJECT_ID}.iam.gserviceaccount.com" >/dev/null 2>&1 \
    && warn "$name exists" \
    || gcloud iam service-accounts create "$name" --display-name="${pair##*:}"
done

log "Granting IAM roles"
for role in roles/datastore.user roles/eventarc.eventReceiver roles/run.invoker roles/logging.logWriter roles/monitoring.metricWriter; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:${SA}" --role="$role" --condition=None >/dev/null
done
for role in roles/datastore.user roles/logging.logWriter; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:${WL_SA}" --role="$role" --condition=None >/dev/null
done
PN=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:service-${PN}@gcp-sa-firestore.iam.gserviceaccount.com" \
  --role=roles/eventarc.eventReceiver --condition=None >/dev/null 2>&1 || true

log "Building workload image"
gcloud artifacts repositories describe "$REPO_NAME" --location="$PRIMARY_REGION" >/dev/null 2>&1 \
  || gcloud artifacts repositories create "$REPO_NAME" --repository-format=docker --location="$PRIMARY_REGION"
( cd ../workload && gcloud builds submit --tag "$WL_IMAGE" --region="$PRIMARY_REGION" )

log "Deploying replicators"
deploy() {
  local name=$1 region=$2 src=$3 dst=$4 src_r=$5 max=$6
  gcloud functions deploy "$name" --gen2 --region="$region" --runtime=python311 \
    --source=../replicator --entry-point=replicate \
    --trigger-event-filters="type=google.cloud.firestore.document.v1.written" \
    --trigger-event-filters="database=${src}" \
    --trigger-event-filters-path-pattern="document=**" \
    --trigger-location="$region" --service-account="$SA" \
    --set-env-vars="GCP_PROJECT=${PROJECT_ID},DEST_DB=${dst},SOURCE_REGION=${src_r}" \
    --memory=512Mi --timeout=60s --max-instances="$max" --retry
}
deploy "${RESOURCE_PREFIX}replicate-south1-to-south2" "$PRIMARY_REGION" "$PRIMARY_DB" "$DR_DB"      south1 100
deploy "${RESOURCE_PREFIX}replicate-south2-to-south1" "$DR_REGION"      "$DR_DB"      "$PRIMARY_DB" south2 1

log "Deploying workload"
gcloud run deploy "$WL_SVC" --image="$WL_IMAGE" --region="$PRIMARY_REGION" \
  --service-account="$WL_SA" --no-allow-unauthenticated \
  --set-env-vars="GCP_PROJECT_ID=${PROJECT_ID},PRIMARY_DB=${PRIMARY_DB},DR_DB=${DR_DB},WRITES_PER_SECOND=2" \
  --min-instances=1 --max-instances=1 --cpu=1 --memory=512Mi

echo
echo "Setup complete. Run: bash 02_drill.sh"
