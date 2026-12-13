#!/bin/bash
# Step 1: allow tc/ip without password prompts, write wan_config.json, run all checks.
# Change the two names below if your interfaces are different (see: ip -br addr)
PRIMARY=${PRIMARY:-wlx502b73b9001c}   # Fiber Wi-Fi (USB adapter)
BACKUP=${BACKUP:-wlp0s20f3}           # Zain 5G Wi-Fi (built-in card)
set -e
cd "$(dirname "$0")"
TC=$(type -P tc); IP=$(type -P ip); TRUE=$(type -P true)
RULE="$USER ALL=(root) NOPASSWD: $TC, $IP, $TRUE"
TMP=$(mktemp)
echo "$RULE" > "$TMP"
# validate BEFORE installing, so a bad rule can never break sudo
if sudo visudo -cf "$TMP" >/dev/null; then
  sudo install -m 440 -o root -g root "$TMP" /etc/sudoers.d/multiwan
  echo "sudo rule installed: $RULE"
else
  echo "sudo rule invalid, not installed: $RULE"; rm -f "$TMP"; exit 1
fi
rm -f "$TMP"
~/mwvenv/bin/python setup_wan.py --primary "$PRIMARY" --backup "$BACKUP" "$@"
