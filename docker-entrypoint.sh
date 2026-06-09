#!/bin/bash
# Ensure bind-mounted /data dirs are writable by the app user (HOST_UID:HOST_GID).
set -euo pipefail

APP_UID="${HOST_UID:-1000}"
APP_GID="${HOST_GID:-1000}"

for dir in /data/images /data/models /data/logs; do
  mkdir -p "${dir}"
  chown -R "${APP_UID}:${APP_GID}" "${dir}"
done

exec gosu "${APP_UID}:${APP_GID}" "$@"
