#!/bin/bash
# Step 6: CONTINUOUS live mode for the mock presentation.
# Starts the control daemon (runs forever, records every fault, retrains after each fault)
# and the live dashboard on port 8503. Ctrl+C stops both and restores the network.
cd "$(dirname "$0")" && ./real_wifi_stable.sh
mkdir -p logs
if [ -f live/daemon.pid ] && kill -0 "$(cat live/daemon.pid)" 2>/dev/null; then
  echo "Already running (pid $(cat live/daemon.pid)) - not starting a second copy."; exit 0
fi
[ -f logs/daemon.log ] && mv logs/daemon.log logs/daemon.prev.log
echo "MultiWAN continuous mode v6 (shadow mode + connection-preserving switching)"
~/mwvenv/bin/python -u daemon.py > logs/daemon.log 2>&1 &
DPID=$!
cleanup() { kill "$DPID" 2>/dev/null; wait "$DPID" 2>/dev/null; ./real_restore_network.sh; }
trap cleanup EXIT
sleep 3
grep -q "waiting" logs/daemon.log 2>/dev/null && tail -2 logs/daemon.log
if ! kill -0 "$DPID" 2>/dev/null; then echo "Daemon failed to start:"; tail -20 logs/daemon.log; exit 1; fi
IP=$(hostname -I | awk '{print $1}')
echo "Daemon running (pid $DPID, log: logs/daemon.log)"
echo "Open on this laptop:     http://localhost:8503"
echo "Open from second laptop: http://$IP:8503"
~/mwvenv/bin/streamlit run live_dashboard.py --server.port 8503 --server.address 0.0.0.0 --browser.gatherUsageStats false
