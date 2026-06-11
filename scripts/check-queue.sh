#!/bin/bash
# Check replication queue for a Cloud Function's Eventarc subscription.
#
# NOTE: Make sure you have an authenticated gcloud CLI on path.
#
# Usage:
#   check-queue.sh --project <PROJECT_ID> --function <FUNCTION_NAME> --region <REGION>

set -euo pipefail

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

if [[ -z "$PROJECT" || -z "$FUNCTION_NAME" || -z "$REGION" ]]; then
  echo "Usage: $0 --project <PROJECT> --function <FUNCTION_NAME> --region <REGION>"
  exit 1
fi

# Resolve subscription from function trigger
TRIGGER_FULL=$(gcloud functions describe "$FUNCTION_NAME" \
  --region="$REGION" --project="$PROJECT" \
  --format="value(eventTrigger.trigger)" 2>/dev/null)

if [[ -z "$TRIGGER_FULL" ]]; then
  echo "ERROR: Could not find trigger for function ${FUNCTION_NAME}" >&2
  exit 1
fi

TRIGGER_NAME="${TRIGGER_FULL##*/}"

SUB=$(gcloud eventarc triggers describe "$TRIGGER_NAME" \
  --location="$REGION" --project="$PROJECT" \
  --format="value(transport.pubsub.subscription)" 2>/dev/null)

if [[ -z "$SUB" ]]; then
  echo "ERROR: Could not find subscription for trigger ${TRIGGER_NAME}" >&2
  exit 1
fi

SUB_SHORT="${SUB##*/}"

# Query Cloud Monitoring API
ACCESS_TOKEN=$(gcloud auth print-access-token 2>/dev/null)
NOW=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
FIVE_MIN_AGO=$(date -u -v-5M +"%Y-%m-%dT%H:%M:%SZ" 2>/dev/null || date -u -d "5 minutes ago" +"%Y-%m-%dT%H:%M:%SZ" 2>/dev/null)

echo "Function:     ${FUNCTION_NAME}"
echo "Trigger:      ${TRIGGER_NAME}"
echo "Subscription: ${SUB_SHORT}"
echo ""

# num_undelivered_messages
UNDELIVERED_RESPONSE=$(curl -s -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  "https://monitoring.googleapis.com/v3/projects/${PROJECT}/timeSeries?filter=metric.type%3D%22pubsub.googleapis.com%2Fsubscription%2Fnum_undelivered_messages%22+AND+resource.labels.subscription_id%3D%22${SUB_SHORT}%22&interval.startTime=${FIVE_MIN_AGO}&interval.endTime=${NOW}&view=FULL" 2>/dev/null)

UNDELIVERED=$(echo "$UNDELIVERED_RESPONSE" | grep -o '"int64Value"[[:space:]]*:[[:space:]]*"[0-9]*"' | head -1 | sed 's/.*"\([0-9]*\)"$/\1/')

# oldest_unacked_message_age
AGE_RESPONSE=$(curl -s -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  "https://monitoring.googleapis.com/v3/projects/${PROJECT}/timeSeries?filter=metric.type%3D%22pubsub.googleapis.com%2Fsubscription%2Foldest_unacked_message_age%22+AND+resource.labels.subscription_id%3D%22${SUB_SHORT}%22&interval.startTime=${FIVE_MIN_AGO}&interval.endTime=${NOW}&view=FULL" 2>/dev/null)

OLDEST_AGE=$(echo "$AGE_RESPONSE" | grep -o '"int64Value"[[:space:]]*:[[:space:]]*"[0-9]*"' | head -1 | sed 's/.*"\([0-9]*\)"$/\1/')

echo "num_undelivered_messages:   ${UNDELIVERED:-0}"
echo "oldest_unacked_message_age: ${OLDEST_AGE:-0}s"
