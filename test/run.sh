#!/bin/bash
# Test the qemu-server patch in a throwaway container. Never touches a cluster node.
#   test/run.sh <image> [<image>...]   (images with qemu-server installed, see test/Dockerfile)
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
rc=0
for image in "$@"; do
    echo "=== $image"
    docker run --rm --network none --add-host testnode:127.0.0.1 -v "$repo:/repo:ro" "$image" bash /repo/test/in-container.sh || rc=1
done
exit $rc
