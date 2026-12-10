#!/usr/bin/env bash
set -euo pipefail
project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
exec "$project_dir/.runtime/gns3-3.1/venv/bin/gns3server" \
  --config "$project_dir/.runtime/gns3-3.1/config/gns3_server.conf" \
  --local --logfile "$project_dir/.runtime/gns3-3.1/server.log" "$@"
