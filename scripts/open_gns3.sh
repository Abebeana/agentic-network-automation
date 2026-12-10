#!/usr/bin/env bash
set -euo pipefail
umask 077
systemctl --user start gns3.service
launcher_path="$(readlink -f -- "${BASH_SOURCE[0]}")"
project_dir="$(cd -- "$(dirname -- "$launcher_path")/.." && pwd)"
exec "$project_dir/.runtime/gns3-3.1/venv/bin/gns3" \
  --config /home/abe/.config/GNS3/3.1/gns3_gui.conf "$@"
