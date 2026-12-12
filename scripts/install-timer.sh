#!/usr/bin/env bash
# Installs a systemd timer that runs incremental ingestion periodically (default: hourly).
# Usage: sudo scripts/install-timer.sh [OnCalendar-spec]
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
CAL="${1:-hourly}"
cat >/etc/systemd/system/raginis-ingest.service <<UNIT
[Unit]
Description=raginis incremental ingestion
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
WorkingDirectory=${REPO}
ExecStart=${REPO}/scripts/ingest.sh
UNIT
cat >/etc/systemd/system/raginis-ingest.timer <<UNIT
[Unit]
Description=Run raginis ingestion (${CAL})

[Timer]
OnCalendar=${CAL}
RandomizedDelaySec=5m
Persistent=true

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now raginis-ingest.timer
systemctl list-timers raginis-ingest.timer --no-pager
