#!/bin/bash
# Step 2: collect labelled telemetry from the real WANs (~35 min for 30 runs). Do not use the internet meanwhile.
cd "$(dirname "$0")" && ./real_wifi_stable.sh && ~/mwvenv/bin/python -u collect.py --runs "${RUNS:-30}" "$@"
