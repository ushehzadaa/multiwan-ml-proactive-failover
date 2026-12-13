#!/bin/bash
# Step 5: live dashboard on port 8503 (developer's dashboard uses 8502, so no clash)
cd "$(dirname "$0")" && ./real_wifi_stable.sh
IP=$(hostname -I | awk '{print $1}')
echo "Open on this laptop:     http://localhost:8503"
echo "Open from second laptop: http://$IP:8503   (same Wi-Fi/LAN)"
~/mwvenv/bin/streamlit run live_app.py --server.port 8503 --server.address 0.0.0.0 --browser.gatherUsageStats false
