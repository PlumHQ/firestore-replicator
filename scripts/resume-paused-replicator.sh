#!/bin/bash
# Resume a paused replicator.
#
# NOTE:Make sure you have an authenticated gcloud CLI on path.
#
# Usage:
#   resume-paused-replicator.sh \
#     --project <PROJECT_ID> \
#     --function <FUNCTION_NAME> \
#     --region <SOURCE_REGION>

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

while [[ $# -gt 0 ]]; do
  case $1 in
    --project)   PROJECT="$2"; shift 2;;
    --function)  FUNCTION_NAME="$2"; shift 2;;
    --region)    REGION="$2"; shift 2;;
    *) echo "Unknown arg: $1"; exit 1;;
  esac
done

if [ -z "$PROJECT" ] || [ -z "$FUNCTION_NAME" ] || [ -z "$REGION" ]; then
  echo "Usage: $0 --project <PROJECT> --function <NAME> --region <REGION>"
  exit 1
fi

echo ""
echo -e "${BOLD}Resume Paused Replicator${RESET}"
echo -e "${DIM}Project:   ${PROJECT}${RESET}"
echo -e "${DIM}Function:  ${FUNCTION_NAME}${RESET}"
echo -e "${DIM}Region:    ${REGION}${RESET}"
echo ""

# Step 6a: Restore Cloud Run scaling and traffic
echo -e "${BOLD}[1/4] Restoring Cloud Run scaling...${RESET}"
gcloud run services update "$FUNCTION_NAME" \
  --region="$REGION" --project="$PROJECT" \
  --scaling=auto 2>/dev/null
echo -e "${GREEN}  ✓ Scaling set to auto${RESET}"

echo -n "  Routing traffic to latest... "
gcloud run services update-traffic "$FUNCTION_NAME" \
  --region="$REGION" --project="$PROJECT" \
  --to-latest 2>/dev/null
echo "done"
echo ""

# Step 6b: Restore the push endpoint
echo -e "${BOLD}[2/4] Restoring push endpoint...${RESET}"

PUSH_URL=$(gcloud run services describe "$FUNCTION_NAME" \
  --region="$REGION" --project="$PROJECT" \
  --format="value(status.url)" 2>/dev/null)

if [ -z "$PUSH_URL" ]; then
  echo -e "  ${RED}✗ Could not get Cloud Run URL${RESET}"
  exit 1
fi
echo -e "  ${DIM}Cloud Run URL: ${PUSH_URL}${RESET}"

TRIGGER_NAME=$(gcloud eventarc triggers list \
  --location="$REGION" --project="$PROJECT" \
  --filter="name:$FUNCTION_NAME" --format="value(name)" 2>/dev/null)

SUB=$(gcloud eventarc triggers describe "$TRIGGER_NAME" \
  --location="$REGION" --project="$PROJECT" \
  --format="value(transport.pubsub.subscription)" 2>/dev/null)

SERVICE_ACCOUNT=$(gcloud eventarc triggers describe "$TRIGGER_NAME" \
  --location="$REGION" --project="$PROJECT" \
  --format="value(serviceAccount)" 2>/dev/null)

if [ -z "$SERVICE_ACCOUNT" ]; then
  echo -e "  ${RED}✗ Could not auto-detect service account from Eventarc trigger${RESET}"
  exit 1
fi

echo -e "  ${DIM}Subscription:    ${SUB}${RESET}"
echo -e "  ${DIM}Service Account: ${SERVICE_ACCOUNT}${RESET}"

gcloud pubsub subscriptions modify-push-config "$SUB" \
  --push-endpoint="${PUSH_URL}?__GCP_CloudEventsMode=CE_PUBSUB_BINDING" \
  --push-auth-service-account="$SERVICE_ACCOUNT" \
  --push-auth-token-audience="${PUSH_URL}" \
  --project="$PROJECT" 2>/dev/null

echo -e "${GREEN}  ✓ Push endpoint restored${RESET}"
echo ""

# Step 6c: Verify it's processing
echo -e "${BOLD}[3/4] Waiting 30s for first events to process...${RESET}"
sleep 30

echo -e "${BOLD}[4/4] Checking recent logs...${RESET}"
LOGS=$(gcloud logging read \
  "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"$FUNCTION_NAME\" AND textPayload:(\"upsert\" OR \"delete\")" \
  --project="$PROJECT" --limit=5 --freshness=2m \
  --format="table(timestamp, textPayload)" 2>/dev/null)

if [ -n "$LOGS" ]; then
  echo -e "${GREEN}  ✓ Replicator is processing events:${RESET}"
  echo "$LOGS" | head -10 | sed 's/^/    /'
else
  echo -e "  ${DIM}No upsert/delete logs yet. This is normal if the queue is empty or still starting.${RESET}"
  echo -e "  ${DIM}Check manually: gcloud logging read ... --freshness=5m${RESET}"
fi

echo ""

# Assertions
SCALING_MODE=$(gcloud run services describe "$FUNCTION_NAME" \
  --region="$REGION" --project="$PROJECT" \
  --format="value(metadata.annotations['run.googleapis.com/scalingMode'])" 2>/dev/null)

PUSH_CONFIG=$(gcloud pubsub subscriptions describe "$SUB" \
  --project="$PROJECT" --format="value(pushConfig.pushEndpoint)" 2>/dev/null)

FAILED=0

# Assert scaling is restored
if [ "$SCALING_MODE" == "automatic" ]; then
  echo -e "  ${GREEN}✓${RESET} Cloud Run scaling = automatic"
else
  echo -e "  ${RED}✗${RESET} Cloud Run scalingMode = ${SCALING_MODE} (expected automatic)"
  FAILED=1
fi

# Assert push endpoint is restored
if [ -n "$PUSH_CONFIG" ]; then
  echo -e "  ${GREEN}✓${RESET} Push endpoint active"
else
  echo -e "  ${RED}✗${RESET} Push endpoint still empty"
  FAILED=1
fi

echo ""
if [ $FAILED -eq 0 ]; then
  echo -e "${GREEN}${BOLD}Replicator resumed successfully.${RESET}"
  echo -e "${DIM}It will now drain the Pub/Sub queue and catch up to the primary.${RESET}"
else
  echo -e "${RED}${BOLD}Some checks failed. Investigate before proceeding.${RESET}"
  exit 1
fi
echo ""
