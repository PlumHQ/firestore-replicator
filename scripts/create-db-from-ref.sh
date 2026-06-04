#!/bin/bash
# Create a new Firestore database with settings copied from a reference database.
#
# NOTE: Make sure you have an authenticated gcloud CLI on path.
#
# Usage:
#   create-db-from-ref.sh \
#     --project <PROJECT_ID> \
#     --ref-db <REFERENCE_DB> \
#     --new-db <NEW_DB_NAME> \
#     --location <REGION>

set -euo pipefail

RED='\033[91m'
GREEN='\033[92m'
BOLD='\033[1m'
DIM='\033[2m'
RESET='\033[0m'

PROJECT=""
REF_DB=""
NEW_DB=""
LOCATION=""

while [[ $# -gt 0 ]]; do
  case $1 in
    --project)   PROJECT="$2";  shift 2 ;;
    --ref-db)    REF_DB="$2";   shift 2 ;;
    --new-db)    NEW_DB="$2";   shift 2 ;;
    --location)  LOCATION="$2"; shift 2 ;;
    *) echo -e "${RED}Unknown arg: $1${RESET}"; exit 1 ;;
  esac
done

if [[ -z "$PROJECT" || -z "$REF_DB" || -z "$NEW_DB" || -z "$LOCATION" ]]; then
  echo -e "${RED}Missing required args.${RESET}"
  echo "Usage: $0 --project <PROJECT> --ref-db <REF_DB> --new-db <NEW_DB> --location <REGION>"
  exit 1
fi

echo -e "\n${BOLD}Create Database from Reference${RESET}"
echo -e "${DIM}Project:   ${PROJECT}${RESET}"
echo -e "${DIM}Reference: ${REF_DB}${RESET}"
echo -e "${DIM}New DB:    ${NEW_DB}${RESET}"
echo -e "${DIM}Location:  ${LOCATION}${RESET}\n"

# --- Step 1: Describe the reference database ---
echo -e "  [1/2] Reading settings from ${BOLD}${REF_DB}${RESET}..."

REF_SETTINGS=$(gcloud firestore databases describe \
  --database="$REF_DB" --project="$PROJECT" --format=json 2>/dev/null)

if [[ -z "$REF_SETTINGS" ]]; then
  echo -e "  ${RED}✗ Failed to describe reference database '${REF_DB}'${RESET}"
  exit 1
fi

DB_TYPE=$(echo "$REF_SETTINGS" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('type','FIRESTORE_NATIVE'))")
DELETE_PROTECTION=$(echo "$REF_SETTINGS" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('deleteProtectionState','DELETE_PROTECTION_DISABLED'))")
PITR=$(echo "$REF_SETTINGS" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('pointInTimeRecoveryEnablement','POINT_IN_TIME_RECOVERY_DISABLED'))")
EDITION=$(echo "$REF_SETTINGS" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('databaseEdition','STANDARD').lower())")
CONCURRENCY=$(echo "$REF_SETTINGS" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('concurrencyMode','PESSIMISTIC'))")

# Map type value
case "$DB_TYPE" in
  FIRESTORE_NATIVE) TYPE_FLAG="firestore-native" ;;
  DATASTORE_MODE)   TYPE_FLAG="datastore-mode" ;;
  *)                TYPE_FLAG="firestore-native" ;;
esac

echo -e "  ${DIM}Type:              ${TYPE_FLAG}${RESET}"
echo -e "  ${DIM}Edition:           ${EDITION}${RESET}"
echo -e "  ${DIM}Delete protection: ${DELETE_PROTECTION}${RESET}"
echo -e "  ${DIM}PITR:              ${PITR}${RESET}"
echo -e "  ${DIM}Concurrency:       ${CONCURRENCY}${RESET}"
echo ""

# --- Step 2: Create the new database ---
echo -e "  [2/2] Creating ${BOLD}${NEW_DB}${RESET} in ${LOCATION}..."

CREATE_CMD="gcloud firestore databases create \
  --database=${NEW_DB} \
  --location=${LOCATION} \
  --type=${TYPE_FLAG} \
  --edition=${EDITION} \
  --project=${PROJECT}"

if [[ "$DELETE_PROTECTION" == "DELETE_PROTECTION_ENABLED" ]]; then
  CREATE_CMD+=" --delete-protection"
fi

if [[ "$PITR" == "POINT_IN_TIME_RECOVERY_ENABLED" ]]; then
  CREATE_CMD+=" --enable-pitr"
fi

eval "$CREATE_CMD" 2>&1

if [[ $? -eq 0 ]]; then
  echo -e "\n  ${GREEN}${BOLD}✓ Database '${NEW_DB}' created successfully in ${LOCATION}${RESET}"
else
  echo -e "\n  ${RED}✗ Failed to create database${RESET}"
  exit 1
fi

# --- Post-create: set concurrency mode if non-default ---
if [[ "$CONCURRENCY" != "PESSIMISTIC" ]]; then
  echo -e "  Setting concurrency mode to ${CONCURRENCY}..."
  gcloud firestore databases update \
    --database="$NEW_DB" --project="$PROJECT" \
    --concurrency-mode="$CONCURRENCY" 2>/dev/null
fi

echo ""
