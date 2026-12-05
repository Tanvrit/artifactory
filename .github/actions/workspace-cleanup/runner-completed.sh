#!/usr/bin/env bash
set -euo pipefail
hook_dir="$(cd -- "$(dirname -- "$0")" && pwd -P)"
exec "$hook_dir/../externals/node24/bin/node" "$hook_dir/cleanup.cjs" --runner-hook
