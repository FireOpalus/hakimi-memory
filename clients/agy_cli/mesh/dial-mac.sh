#!/bin/sh
# No request-specified target or command. Forward only encrypted TLS records.
exec /usr/bin/timeout -k 5 1230 /usr/local/bin/tailscale --socket=/tmp/tailscaled.sock nc 100.64.0.3 12152 2>/dev/null
