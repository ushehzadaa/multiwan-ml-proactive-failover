#!/bin/bash
# Step 0 (once): install system tools + Python packages in ~/mwvenv
set -e
sudo apt update
sudo apt install -y python3-venv python3-pip iproute2 iputils-ping curl
sudo apt install -y "linux-modules-extra-$(uname -r)" || echo "(linux-modules-extra not found - ok if netem already works)"
sudo modprobe sch_netem || true
python3 -m venv ~/mwvenv
~/mwvenv/bin/pip install --upgrade pip
~/mwvenv/bin/pip install pandas numpy scikit-learn joblib matplotlib scipy streamlit
echo "INSTALL DONE. Next: ./real_1_setup.sh"
