#!/bin/bash
# Tear down a replicator Cloud Function and its DLQ resources.
#
# NOTE: Make sure you have an authenticated gcloud CLI on path.
#
# Usage:
#   delete-replicator.sh \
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
    --project)  PROJECT="$2"; shift 2;;
    --function) FUNCTION_NAME="$2"; shift 2;;
    --region)   REGION="$2"; shift 2;;
    *) echo "Unknown arg: $1"; exit 1;;
  esac
done

if [ -z "$PROJECT" ] || [ -z "$FUNCTION_NAME" ] || [ -z "$REGION" ]; then
  echo "Usage: $0 --project <PROJECT> --function <NAME> --region <REGION>"
  exit 1
fi

DLQ_TOPIC="${FUNCTION_NAME}-dlq"
DLQ_SUB="${FUNCTION_NAME}-dlq-sub"

echo ""
echo -e "${BOLD}Delete Replicator${RESET}"
echo -e "${DIM}Project:     ${PROJECT}${RESET}"
echo -e "${DIM}Function:    ${FUNCTION_NAME}${RESET}"
echo -e "${DIM}Region:      ${REGION}${RESET}"
echo -e "${DIM}DLQ:         ${DLQ_TOPIC}${RESET}"
echo ""

# Step 1: Delete the Cloud Function (Eventarc trigger + transport Pub/Sub go with it)
echo -e "${BOLD}[1/3] Deleting Cloud Function...${RESET}"

TRIGGER_NAME=""
TRANSPORT_SUB=""

if gcloud functions describe "$FUNCTION_NAME" \
  --region="$REGION" --project="$PROJECT" --gen2 >/dev/null 2>&1; then
  TRIGGER_FULL=$(gcloud functions describe "$FUNCTION_NAME" \
    --region="$REGION" --project="$PROJECT" --gen2 \
    --format="value(eventTrigger.trigger)" 2>/dev/null || true)
  TRIGGER_NAME="${TRIGGER_FULL##*/}"
  if [ -n "$TRIGGER_NAME" ]; then
    TRANSPORT_SUB=$(gcloud eventarc triggers describe "$TRIGGER_NAME" \
      --location="$REGION" --project="$PROJECT" \
      --format="value(transport.pubsub.subscription)" 2>/dev/null || true)
  fi

  gcloud functions delete "$FUNCTION_NAME" \
    --region="$REGION" --project="$PROJECT" --gen2 --quiet
  echo -e "${GREEN}  ✓ Function deleted${RESET}"
else
  echo "  Function not found: $FUNCTION_NAME"
fi

echo ""

# Step 2: Delete DLQ resources
echo -e "${BOLD}[2/3] Deleting DLQ resources...${RESET}"

if gcloud pubsub subscriptions describe "$DLQ_SUB" --project="$PROJECT" >/dev/null 2>&1; then
  gcloud pubsub subscriptions delete "$DLQ_SUB" --project="$PROJECT" --quiet
  echo "  Deleted subscription: $DLQ_SUB"
else
  echo "  Subscription not found: $DLQ_SUB"
fi

if gcloud pubsub topics describe "$DLQ_TOPIC" --project="$PROJECT" >/dev/null 2>&1; then
  gcloud pubsub topics delete "$DLQ_TOPIC" --project="$PROJECT" --quiet
  echo "  Deleted topic:        $DLQ_TOPIC"
else
  echo "  Topic not found:        $DLQ_TOPIC"
fi

echo -e "${GREEN}  ✓ DLQ cleanup done${RESET}"
echo ""

# Assertions
echo -e "${BOLD}[3/3] Verifying cleanup...${RESET}"

FAILED=0

if gcloud functions describe "$FUNCTION_NAME" \
  --region="$REGION" --project="$PROJECT" --gen2 >/dev/null 2>&1; then
  echo -e "  ${RED}✗${RESET} Cloud Function still exists: ${FUNCTION_NAME}"
  FAILED=1
else
  echo -e "  ${GREEN}✓${RESET} Cloud Function deleted"
fi

if [ -n "$TRIGGER_NAME" ] && gcloud eventarc triggers describe "$TRIGGER_NAME" \
  --location="$REGION" --project="$PROJECT" >/dev/null 2>&1; then
  echo -e "  ${RED}✗${RESET} Eventarc trigger still exists: ${TRIGGER_NAME}"
  FAILED=1
else
  echo -e "  ${GREEN}✓${RESET} Eventarc trigger deleted"
fi

if [ -n "$TRANSPORT_SUB" ] && gcloud pubsub subscriptions describe "$TRANSPORT_SUB" \
  --project="$PROJECT" >/dev/null 2>&1; then
  echo -e "  ${RED}✗${RESET} Transport subscription still exists: ${TRANSPORT_SUB##*/}"
  FAILED=1
else
  echo -e "  ${GREEN}✓${RESET} Transport subscription deleted"
fi

if gcloud pubsub subscriptions describe "$DLQ_SUB" --project="$PROJECT" >/dev/null 2>&1; then
  echo -e "  ${RED}✗${RESET} DLQ subscription still exists: ${DLQ_SUB}"
  FAILED=1
else
  echo -e "  ${GREEN}✓${RESET} DLQ subscription deleted"
fi

if gcloud pubsub topics describe "$DLQ_TOPIC" --project="$PROJECT" >/dev/null 2>&1; then
  echo -e "  ${RED}✗${RESET} DLQ topic still exists: ${DLQ_TOPIC}"
  FAILED=1
else
  echo -e "  ${GREEN}✓${RESET} DLQ topic deleted"
fi

echo ""
if [ $FAILED -eq 0 ]; then
  echo -e "${GREEN}${BOLD}All checks passed. Replicator removed.${RESET}"
else
  echo -e "${RED}${BOLD}Some checks failed. Investigate before proceeding.${RESET}"
  exit 1
fi
echo ""
