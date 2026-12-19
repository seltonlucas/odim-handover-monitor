#!/bin/bash
# PID 1 of the UE pod. Keeps the pod up and, while nr-ue holds a PDU session (uesimtun0), reports the session
# address to the collector through that session. The pipeline starts and stops nr-ue with start.sh and stop.sh.
set -u
TUN_DEVICE=${TUN_DEVICE:-/dev/net/tun}
if [ ! -e "$TUN_DEVICE" ]; then
  mkdir -p "$(dirname "$TUN_DEVICE")"
  mknod "$TUN_DEVICE" c 10 200
fi
interval=$(awk -v ms="${REPORT_INTERVAL_MS:-500}" 'BEGIN { printf "%.3f", ms / 1000 }')
rounds=${HM_AGENT_ROUNDS:-0}
echo "HM agent imsi=$IMSI vim=$VIM collector=$COLLECTOR_URL interval_ms=${REPORT_INTERVAL_MS:-500}"
seq=0
round=0
last=""
while true; do
  address=$(ip -4 -o addr show dev uesimtun0 2>/dev/null | awk '{ split($4, part, "/"); print part[1]; exit }')
  if [ -n "$address" ]; then
    seq=$((seq + 1))
    if curl -fs -o /dev/null --max-time 1 --interface uesimtun0 "$COLLECTOR_URL/report?imsi=$IMSI&ue_ip=$address&vim=$VIM&seq=$seq&ue_time=$(date +%s%3N)"; then
      state="reporting $address"
    else
      state="report failed $address"
    fi
  else
    state="no session"
  fi
  if [ "$state" != "$last" ]; then
    echo "HM agent $(date +%s%3N) $state"
    last=$state
  fi
  round=$((round + 1))
  if [ "$rounds" -gt 0 ] && [ "$round" -ge "$rounds" ]; then
    exit 0
  fi
  sleep "$interval"
done
