#!/bin/bash
# Step 4: same faults in reactive and ML-proactive mode (~28 min for 12 scenarios x 2 modes)
cd "$(dirname "$0")" && ./real_wifi_stable.sh && ~/mwvenv/bin/python -u compare.py --runs "${RUNS:-12}" "$@"
