#!/bin/sh
# Runs the lab suite in a throwaway rootless podman container, all its data goes with the container
set -eu

repo=$(cd "$(dirname "$0")/../.." && pwd)

exec podman run --rm --privileged --security-opt label=disable -v "$repo":/src:ro docker.io/library/debian:stable bash /src/tests/lab/suite.sh
