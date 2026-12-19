#!/usr/bin/env bash
# Installs a systemd timer that runs incremental ingestion periodically (default: 00/3:17:00).
# Usage: sudo scripts/install-timer.sh [OnCalendar-spec]
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
CAL="${1:-00/3:17:00}"
cat >/etc/systemd/system/raginis-ingest.service <<UNIT
[Unit]
Description=raginis incremental ingestion
After=docker.service
Requires=docker.service

[Service]
Type=simple
WorkingDirectory=${REPO}
ExecStart=${REPO}/scripts/ingest.sh
UNIT
cat >/etc/systemd/system/raginis-ingest.timer <<UNIT
[Unit]
Description=Run raginis ingestion (${CAL})

[Timer]
OnCalendar=${CAL}
RandomizedDelaySec=15m
Persistent=true

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now raginis-ingest.timer
systemctl list-timers raginis-ingest.timer --no-pager
