#!/bin/bash
# Starts nr-ue (registration, then the PDU session) and returns at once; nr-ue writes to the pod log.
set -eu
UERANSIM_DIR=${UERANSIM_DIR:-/ueransim}
HM_LOG=${HM_LOG:-/proc/1/fd/1}
PIDFILE=${PIDFILE:-/tmp/nr-ue.pid}
alive() { [ -r "/proc/$1/status" ] && ! grep -q '^State:.*Z' "/proc/$1/status"; }
if [ -f "$PIDFILE" ] && alive "$(cat "$PIDFILE")"; then
  echo "HM start: nr-ue already runs"
  exit 0
fi
echo "HM start $(date +%s%3N)" >> "$HM_LOG"
cd "$UERANSIM_DIR"
nohup "$UERANSIM_DIR/nr-ue" -c "${UE_CONFIG:-/hm/config/ue.yaml}" >> "$HM_LOG" 2>&1 < /dev/null &
echo $! > "$PIDFILE"
echo "HM start: nr-ue pid $!"
