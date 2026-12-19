#!/bin/bash
# Deregisters the UE (switch-off) so the core releases its context and PDU session, stops nr-ue and waits until
# uesimtun0 is gone.
set -u
UERANSIM_DIR=${UERANSIM_DIR:-/ueransim}
HM_LOG=${HM_LOG:-/proc/1/fd/1}
PIDFILE=${PIDFILE:-/tmp/nr-ue.pid}
alive() { [ -r "/proc/$1/status" ] && ! grep -q '^State:.*Z' "/proc/$1/status"; }
if [ ! -f "$PIDFILE" ]; then
  echo "HM stop: nr-ue does not run"
  exit 0
fi
pid=$(cat "$PIDFILE")
echo "HM stop $(date +%s%3N)" >> "$HM_LOG"
timeout 5 "$UERANSIM_DIR/nr-cli" "$IMSI" -e "deregister switch-off" >> "$HM_LOG" 2>&1 \
  || echo "HM stop: the deregistration command failed" >> "$HM_LOG"
for _ in $(seq 1 30); do
  alive "$pid" || break
  sleep 0.1
done
if alive "$pid"; then
  kill "$pid" 2>/dev/null
  sleep 0.5
  kill -9 "$pid" 2>/dev/null
fi
rm -f "$PIDFILE"
for _ in $(seq 1 30); do
  ip link show uesimtun0 > /dev/null 2>&1 || break
  sleep 0.1
done
echo "HM stopped $(date +%s%3N)" >> "$HM_LOG"
echo "HM stop: done"
