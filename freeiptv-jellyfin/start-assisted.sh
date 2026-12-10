#!/usr/bin/env bash
# Compatibility entry point; the worker directory is the canonical build context.
set -euo pipefail
exec bash "$(dirname -- "${BASH_SOURCE[0]}")/worker/start-assisted.sh" "$@"
