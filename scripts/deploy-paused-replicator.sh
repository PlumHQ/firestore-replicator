#!/bin/bash
# Deploy the replicator Cloud Function in a paused state.
# Events queue in Pub/Sub while the replicator is paused.
#
# NOTE: Make sure you have an authenticated gcloud CLI on path.
#
# Usage:
#   deploy-paused-replicator.sh \
#     --project <PROJECT_ID> \
#     --function <FUNCTION_NAME> \
#     --region <SOURCE_REGION> \
#     --source-db <SOURCE_DB> \
#     --replica-db <REPLICA_DB> \
#     [--service-account <SA_EMAIL>] \
#     [--dlq-max-attempts <N>]  # 5-100 (default: 100)

set -euo pipefail

RED='\033[91m'
GREEN='\033[92m'
BOLD='\033[1m'
DIM='\033[2m'
RESET='\033[0m'

# Args:
PROJECT=""
FUNCTION_NAME=""
REGION=""
SOURCE_DB=""
REPLICA_DB=""
SERVICE_ACCOUNT=""
DLQ_MAX_ATTEMPTS=100

while [[ $# -gt 0 ]]; do
  case $1 in
    --project)          PROJECT="$2"; shift 2;;
    --function)         FUNCTION_NAME="$2"; shift 2;;
    --region)           REGION="$2"; shift 2;;
    --source-db)        SOURCE_DB="$2"; shift 2;;
    --replica-db)       REPLICA_DB="$2"; shift 2;;
    --service-account)  SERVICE_ACCOUNT="$2"; shift 2;;
    --dlq-max-attempts) DLQ_MAX_ATTEMPTS="$2"; shift 2;;
    *) echo "Unknown arg: $1"; exit 1;;
  esac
done

if [ -z "$PROJECT" ] || [ -z "$FUNCTION_NAME" ] || [ -z "$REGION" ] || [ -z "$SOURCE_DB" ] || [ -z "$REPLICA_DB" ]; then
  echo "Usage: $0 --project <PROJECT> --function <NAME> --region <REGION> --source-db <DB> --replica-db <DB> [--service-account <SA>] [--dlq-max-attempts <N>]"
  exit 1
fi

DLQ_TOPIC="${FUNCTION_NAME}-dlq"
DLQ_SUB="${FUNCTION_NAME}-dlq-sub"

# Bootstrap gate (START_FROM_TS): the replicator skips source commits older than
# this. Set a few minutes ahead of the trigger going live so out-of-order,
# late-published pre-trigger writes are dropped.
# WARNING: Uses system time which should be fine as we are setting a 10 minute buffer.
GATE_BUFFER_MINUTES=10
GATE_EPOCH=$(( $(date +%s) + GATE_BUFFER_MINUTES * 60 ))
GATE_TS=$(date -u -r "$GATE_EPOCH" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null \
  || date -u -d "@$GATE_EPOCH" +%Y-%m-%dT%H:%M:%SZ)
GATE_LOCAL=$(date -r "$GATE_EPOCH" "+%a %b %d %Y, %I:%M %p %Z" 2>/dev/null \
  || date -d "@$GATE_EPOCH" "+%a %b %d %Y, %I:%M %p %Z")

echo ""
echo -e "${BOLD}Deploy Paused Replicator${RESET}"
echo -e "${DIM}Project:     ${PROJECT}${RESET}"
echo -e "${DIM}Function:    ${FUNCTION_NAME}${RESET}"
echo -e "${DIM}Region:      ${REGION}${RESET}"
echo -e "${DIM}Source DB:   ${SOURCE_DB}${RESET}"
echo -e "${DIM}Replica DB:  ${REPLICA_DB}${RESET}"
echo -e "${DIM}Service Acc: ${SERVICE_ACCOUNT:-"(default compute)"}${RESET}"
echo -e "${DIM}DLQ:         ${DLQ_TOPIC} (max ${DLQ_MAX_ATTEMPTS} attempts)${RESET}"
echo -e "${DIM}Gate:        START_FROM_TS=${GATE_TS} (now + ${GATE_BUFFER_MINUTES}m, UTC)${RESET}"
echo ""

# Step 2a: Deploy the Cloud Function
echo -e "${BOLD}[1/4] Deploying Cloud Function...${RESET}"
DEPLOY_CMD=(gcloud functions deploy "$FUNCTION_NAME"
  --gen2 --region="$REGION" --runtime=python311
  --source=./replicator --entry-point=replicate
  --trigger-event-filters="type=google.cloud.firestore.document.v1.written"
  --trigger-event-filters="database=$SOURCE_DB"
  --trigger-event-filters-path-pattern="document=**"
  --trigger-location="$REGION"
  --set-env-vars="^;;^GCP_PROJECT=${PROJECT};;DEST_DB=${REPLICA_DB};;START_FROM_TS=${GATE_TS}"
  --memory=512Mi --timeout=60s --max-instances=100 --retry
  --ingress-settings=internal-only
  --project="$PROJECT"
)

if [ -n "$SERVICE_ACCOUNT" ]; then
  DEPLOY_CMD+=(--service-account="$SERVICE_ACCOUNT")
fi

"${DEPLOY_CMD[@]}"

echo -e "${GREEN}  ✓ Function deployed${RESET}"
echo ""

# Step 2b: Pause
echo -e "${BOLD}[2/4] Pausing replicator...${RESET}"

TRIGGER_FULL=$(gcloud functions describe "$FUNCTION_NAME" \
  --region="$REGION" --project="$PROJECT" \
  --format="value(eventTrigger.trigger)" 2>/dev/null)
TRIGGER_NAME="${TRIGGER_FULL##*/}"

SUB=$(gcloud eventarc triggers describe "$TRIGGER_NAME" \
  --location="$REGION" --project="$PROJECT" \
  --format="value(transport.pubsub.subscription)")

echo "  Subscription: $SUB"

echo -n "  Clearing push endpoint... "
gcloud pubsub subscriptions modify-push-config "$SUB" \
  --push-endpoint="" --project="$PROJECT" 2>/dev/null
echo "done"

echo -n "  Scaling Cloud Run to zero... "
gcloud run services update "$FUNCTION_NAME" \
  --region="$REGION" --project="$PROJECT" \
  --scaling=0 2>/dev/null
echo "done"

echo -e "${GREEN}  ✓ Replicator paused${RESET}"
echo ""

# Step 2c: Configure subscription (retention + dead-letter queue)
echo -e "${BOLD}[3/4] Configuring subscription...${RESET}"

gcloud pubsub subscriptions update "$SUB" \
  --message-retention-duration=7d \
  --project="$PROJECT" 2>/dev/null
echo "  Retention set to 7 days"

# Pub/Sub's own service agent does the dead-letter forwarding.
# Ensure it exists and resolve its email to grant it access.
gcloud beta services identity create \
  --service=pubsub.googleapis.com --project="$PROJECT" >/dev/null 2>&1 || true
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT" --format="value(projectNumber)")
PUBSUB_SA="service-${PROJECT_NUMBER}@gcp-sa-pubsub.iam.gserviceaccount.com"

if ! gcloud pubsub topics describe "$DLQ_TOPIC" --project="$PROJECT" >/dev/null 2>&1; then
  gcloud pubsub topics create "$DLQ_TOPIC" --project="$PROJECT" >/dev/null
  echo "  Created topic:        $DLQ_TOPIC"
else
  echo "  Topic exists:         $DLQ_TOPIC"
fi

if ! gcloud pubsub subscriptions describe "$DLQ_SUB" --project="$PROJECT" >/dev/null 2>&1; then
  gcloud pubsub subscriptions create "$DLQ_SUB" \
    --topic="$DLQ_TOPIC" --message-retention-duration=7d \
    --project="$PROJECT" >/dev/null
  echo "  Created subscription: $DLQ_SUB"
else
  echo "  Subscription exists:  $DLQ_SUB"
fi

gcloud pubsub topics add-iam-policy-binding "$DLQ_TOPIC" \
  --member="serviceAccount:${PUBSUB_SA}" \
  --role="roles/pubsub.publisher" --project="$PROJECT" >/dev/null
gcloud pubsub subscriptions add-iam-policy-binding "$SUB" \
  --member="serviceAccount:${PUBSUB_SA}" \
  --role="roles/pubsub.subscriber" --project="$PROJECT" >/dev/null
echo "  Granted service agent publisher (DLQ) + subscriber (source sub)"

gcloud pubsub subscriptions update "$SUB" \
  --dead-letter-topic="$DLQ_TOPIC" \
  --max-delivery-attempts="$DLQ_MAX_ATTEMPTS" \
  --project="$PROJECT" >/dev/null
echo -e "${GREEN}  ✓ DLQ configured (max ${DLQ_MAX_ATTEMPTS} attempts)${RESET}"
echo ""

# Assertions
echo -e "${BOLD}[4/4] Verifying paused state...${RESET}"

INSTANCE_COUNT=$(gcloud run services describe "$FUNCTION_NAME" \
  --region="$REGION" --project="$PROJECT" \
  --format="value(metadata.annotations['run.googleapis.com/manualInstanceCount'])" 2>/dev/null)

SCALING_MODE=$(gcloud run services describe "$FUNCTION_NAME" \
  --region="$REGION" --project="$PROJECT" \
  --format="value(metadata.annotations['run.googleapis.com/scalingMode'])" 2>/dev/null)

PUSH_CONFIG=$(gcloud pubsub subscriptions describe "$SUB" \
  --project="$PROJECT" --format="value(pushConfig.pushEndpoint)" 2>/dev/null)

RETENTION=$(gcloud pubsub subscriptions describe "$SUB" \
  --project="$PROJECT" --format="value(messageRetentionDuration)" 2>/dev/null)

DLQ_TOPIC_SET=$(gcloud pubsub subscriptions describe "$SUB" \
  --project="$PROJECT" --format="value(deadLetterPolicy.deadLetterTopic)" 2>/dev/null)

DLQ_MAX_SET=$(gcloud pubsub subscriptions describe "$SUB" \
  --project="$PROJECT" --format="value(deadLetterPolicy.maxDeliveryAttempts)" 2>/dev/null)

GATE_SET=$(gcloud functions describe "$FUNCTION_NAME" \
  --region="$REGION" --project="$PROJECT" \
  --format="value(serviceConfig.environmentVariables.START_FROM_TS)" 2>/dev/null)

FAILED=0

# Assert manual scaling with 0 instances
if [ "$SCALING_MODE" == "manual" ] && [ "$INSTANCE_COUNT" == "0" ]; then
  echo -e "  ${GREEN}✓${RESET} Cloud Run scaling = manual (0 instances)"
else
  echo -e "  ${RED}✗${RESET} Cloud Run scaling: mode=${SCALING_MODE}, instances=${INSTANCE_COUNT} (expected manual, 0)"
  FAILED=1
fi

# Assert push endpoint is empty
if [ -z "$PUSH_CONFIG" ]; then
  echo -e "  ${GREEN}✓${RESET} Push endpoint cleared (pull mode)"
else
  echo -e "  ${RED}✗${RESET} Push endpoint still set: ${PUSH_CONFIG}"
  FAILED=1
fi

# Assert retention is 7 days (604800s)
if [ "$RETENTION" == "604800s" ]; then
  echo -e "  ${GREEN}✓${RESET} Message retention = 7 days"
else
  echo -e "  ${RED}✗${RESET} Message retention = ${RETENTION} (expected 604800s)"
  FAILED=1
fi

# Assert the dead-letter policy is attached
if [[ "$DLQ_TOPIC_SET" == *"/topics/${DLQ_TOPIC}" ]]; then
  echo -e "  ${GREEN}✓${RESET} Dead-letter topic = ${DLQ_TOPIC}"
else
  echo -e "  ${RED}✗${RESET} Dead-letter topic = ${DLQ_TOPIC_SET:-"(unset)"} (expected .../topics/${DLQ_TOPIC})"
  FAILED=1
fi

# Assert max delivery attempts matches the requested value
if [ "$DLQ_MAX_SET" == "$DLQ_MAX_ATTEMPTS" ]; then
  echo -e "  ${GREEN}✓${RESET} Max delivery attempts = ${DLQ_MAX_ATTEMPTS}"
else
  echo -e "  ${RED}✗${RESET} Max delivery attempts = ${DLQ_MAX_SET:-"(unset)"} (expected ${DLQ_MAX_ATTEMPTS})"
  FAILED=1
fi

# Assert the bootstrap gate landed on the deployed function
if [ "$GATE_SET" == "$GATE_TS" ]; then
  echo -e "  ${GREEN}✓${RESET} Bootstrap gate START_FROM_TS = ${GATE_TS}"
else
  echo -e "  ${RED}✗${RESET} START_FROM_TS = ${GATE_SET:-"(unset)"} (expected ${GATE_TS})"
  FAILED=1
fi

echo ""
if [ $FAILED -eq 0 ]; then
  echo -e "${GREEN}${BOLD}All checks passed. Replicator is deployed and paused.${RESET}"
  echo -e "${DIM}Events are now queuing in Pub/Sub.${RESET}"
  echo ""
  echo -e "${BOLD}IMPORTANT:${RESET} Start the database export after around 10 minutes. Strictly after ${BOLD}${GATE_LOCAL}${RESET} (${GATE_TS})."
else
  echo -e "${RED}${BOLD}Some checks failed. Investigate before proceeding.${RESET}"
  exit 1
fi
echo ""
