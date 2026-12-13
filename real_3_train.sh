#!/bin/bash
# Step 3: train + compare LogisticRegression / RandomForest (+XGBoost if installed) vs threshold rule
cd "$(dirname "$0")" && ~/mwvenv/bin/python train.py "$@"
