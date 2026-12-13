#!/bin/bash
# Keep both Wi-Fi adapters awake during tests (power saving can drop a USB Wi-Fi adapter).
# Temporary: a reboot returns the normal settings.
cd "$(dirname "$0")"
for IF in $(~/mwvenv/bin/python -c "import json;c=json.load(open('wan_config.json'));print(c['primary']['iface'],c['backup']['iface'])"); do
  sudo iw dev "$IF" set power_save off 2>/dev/null && echo "power_save off: $IF"
done
echo -1 | sudo tee /sys/module/usbcore/parameters/autosuspend >/dev/null && echo "USB autosuspend off"
exit 0
