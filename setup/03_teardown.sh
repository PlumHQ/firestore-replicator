#!/usr/bin/env bash
# setup/03_teardown.sh -- Destroy all sandbox resources
set -euo pipefail
cd "$(dirname "$0")"
source ./.env

warn() { printf '\n\033[1;33m!!\033[0m  %s\n' "$*"; }
log()  { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }

echo
read -rp "Destroy ALL resources in $PROJECT_ID with prefix '$RESOURCE_PREFIX'? [yes/NO]: " c
[[ "$c" == "yes" ]] || { echo "Aborted."; exit 0; }

log "Deleting Cloud Functions"
gcloud functions delete "${RESOURCE_PREFIX}replicate-south1-to-south2" --region="$PRIMARY_REGION" --gen2 --quiet || warn "CF fwd not found"
gcloud functions delete "${RESOURCE_PREFIX}replicate-south2-to-south1" --region="$DR_REGION"      --gen2 --quiet || warn "CF rev not found"

log "Deleting Cloud Run workload"
gcloud run services delete "$WL_SVC" --region="$PRIMARY_REGION" --quiet || warn "Cloud Run not found"

log "Deleting Firestore databases"
gcloud firestore databases delete --database="$PRIMARY_DB" --quiet || warn "$PRIMARY_DB not found"
gcloud firestore databases delete --database="$DR_DB"      --quiet || warn "$DR_DB not found"

log "Deleting Artifact Registry"
gcloud artifacts repositories delete "$REPO_NAME" --location="$PRIMARY_REGION" --quiet || warn "Repo not found"

log "Deleting service accounts"
gcloud iam service-accounts delete "$SA"    --quiet || warn "SA not found"
gcloud iam service-accounts delete "$WL_SA" --quiet || warn "SA not found"

rm -f ./.env
echo "Teardown complete."
