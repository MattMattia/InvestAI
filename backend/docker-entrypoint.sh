#!/bin/sh
# Prepares the Prometheus multiprocess directory and runs the container command (L-04, D7).
# Secrets are validated by app.core.config.Settings, not here (D15).
set -eu

if [ -n "${PROMETHEUS_MULTIPROC_DIR:-}" ]; then
    mkdir -p "$PROMETHEUS_MULTIPROC_DIR"
    rm -rf "${PROMETHEUS_MULTIPROC_DIR:?}"/*
fi

exec "$@"
