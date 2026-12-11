#!/bin/sh
# Blocks Nginx startup until the API reports readiness (L-04, D12). A timeout exits non-zero so
# the restart policy tries again.
set -eu

url="http://backend:8000/health/readiness"
deadline=$(($(date +%s) + 60))

until wget -q -T 2 -O /dev/null "$url"; do
    if [ "$(date +%s)" -ge "$deadline" ]; then
        echo "backend readiness not reached within 60 s: $url" >&2
        exit 1
    fi
    sleep 2
done
