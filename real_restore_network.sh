#!/bin/bash
# Emergency restore: remove netem from both WANs and the extra metric-10 default routes.
cd "$(dirname "$0")"
~/mwvenv/bin/python -c "from realwan import RealWAN; RealWAN().close()" && echo "Network restored."
ip route show default
