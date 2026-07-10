#!/usr/bin/env bash
# Back-compat wrapper → single control plane
cd "$(dirname "$0")/.."
exec ./scripts/forgecad up "$@"
