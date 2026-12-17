#!/bin/sh
# Same unprivileged network namespace as the existing userspace tailscaled.
# Bind only the memory Docker gateway. Never listen on a wildcard or LAN IP.
set -eu
dir=$(dirname "$0")
(
    while :; do
        nc -lk -s 172.27.0.1 -p 12152 -e /bin/sh "$dir/dial-mac.sh" 2>/dev/null || :
        sleep 5
    done
) </dev/null >/dev/null 2>&1 &
exec /usr/local/bin/containerboot
