#!/bin/bash
# Download the settings' offload_models (CanESM, Dec 2026) from a node that can reach their
# data node, in a loop, alongside the PBS job chain (which skips them and keeps writing the
# catalog and site). Run on data-access.ucar.edu:
#   nohup scripts/offload_loop.sh [UNTIL=YYYY-MM-DD] [WAIT_FOR_LOG=path] > /dev/null 2>&1 &
# Stop it with:  touch logs/STOP_OFFLOAD   (it stops after the current round)
set -u
REPO=/glade/u/home/islas/python/CMIP7_hackathon_2027_DATA
cd "$REPO"
UNTIL=${1:-2027-01-01}
WAIT_FOR_LOG=${2:-}
MODELS=$(/glade/u/apps/opt/conda/envs/npl/bin/python -c "
from cmip7arch.config import load_settings; print(','.join(load_settings().offload_models))")
LOG=logs/offload_$(date +%Y%m%d_%H%M).log
echo "offload loop on $(hostname), pid $$, models $MODELS, until $UNTIL" >> "$LOG"
# Optionally wait for an older PBS run (that still downloads these models) to finish first
if [ -n "$WAIT_FOR_LOG" ]; then
    echo "$(date +%T) waiting for 'cmip7arch exit code' in $WAIT_FOR_LOG" >> "$LOG"
    until grep -q "cmip7arch exit code" "$WAIT_FOR_LOG" 2>/dev/null; do sleep 120; done
fi
while [ "$(date +%F)" \< "$UNTIL" ] && [ ! -e logs/STOP_OFFLOAD ]; do
    echo "$(date '+%F %T') round start" >> "$LOG"
    bin/cmip7arch update --wishlist all --models "$MODELS" --max-hours 6 >> "$LOG" 2>&1
    echo "$(date '+%F %T') round exit code $?" >> "$LOG"
    sleep 300
done
echo "$(date '+%F %T') offload loop done" >> "$LOG"
