#!/usr/bin/env bash
# setup/02_drill.sh -- Run the 15-minute DR drill
set -euo pipefail
cd "$(dirname "$0")"
source ./.env

log()  { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }
ok()   { printf '\n\033[1;32mv\033[0m  %s\n' "$*"; }
fail() { printf '\n\033[1;31mXX\033[0m  %s\n' "$*" >&2; exit 1; }

DRILL_ID="run-$(date +%Y%m%d-%H%M%S)"
DRILL_DIR="/tmp/${DRILL_ID}"
mkdir -p "$DRILL_DIR"
log "Drill $DRILL_ID starting"

log "Pre-flight: testing replication"
python3 - <<PY
import os, time
from google.cloud import firestore
c1 = firestore.Client(project=os.environ['PROJECT_ID'], database=os.environ['PRIMARY_DB'])
c2 = firestore.Client(project=os.environ['PROJECT_ID'], database=os.environ['DR_DB'])
doc_id = 'preflight-check'
c1.collection('_dr_probe_stg').document(doc_id).set({'ok': True})
time.sleep(15)
snap = c2.collection('_dr_probe_stg').document(doc_id).get()
assert snap.exists, 'Replication not working -- abort drill'
print('Replication OK')
c1.collection('_dr_probe_stg').document(doc_id).delete()
c2.collection('_dr_probe_stg').document(doc_id).delete()
PY

DRILL_START_ISO=$(date -u +%Y-%m-%dT%H:%M:%SZ)
PROJECT_ID=$PROJECT_ID PRIMARY_DB=$PRIMARY_DB DR_DB=$DR_DB \
  python3 ../scripts/drill_probe.py --direction s1-to-s2 --interval 5 \
  > "$DRILL_DIR/probes.ndjson" 2>&1 &
PROBE_PID=$!
trap "kill $PROBE_PID 2>/dev/null || true" EXIT

log "Simulating disaster -- flipping to south2"
python3 - <<PY
import os
from google.cloud import firestore
c = firestore.Client(project=os.environ['PROJECT_ID'], database=os.environ['PRIMARY_DB'])
c.document('_dr_config/flag').set({'active_region': 'south2'})
print('Flag flipped to south2')
PY

FLIP_TIME=$(date -u +%Y-%m-%dT%H:%M:%SZ)
log "Soaking for 15 minutes on south2..."
sleep 900

log "Rolling back to south1"
python3 - <<PY
import os
from google.cloud import firestore
c = firestore.Client(project=os.environ['PROJECT_ID'], database=os.environ['PRIMARY_DB'])
c.document('_dr_config/flag').set({'active_region': 'south1'})
print('Flag flipped back to south1')
PY

DRILL_END_ISO=$(date -u +%Y-%m-%dT%H:%M:%SZ)
kill $PROBE_PID 2>/dev/null || true

log "Reconciling"
PROJECT_ID=$PROJECT_ID PRIMARY_DB=$PRIMARY_DB DR_DB=$DR_DB \
  python3 ../scripts/drill_reconcile.py \
    --drill-start "$FLIP_TIME" \
    --drill-end   "$DRILL_END_ISO" \
    --collections synthetic_orders \
    --mode report \
    --report-file "$DRILL_DIR/reconcile.json"

echo
echo "Drill $DRILL_ID complete. Results: $DRILL_DIR/"
