#!/bin/sh
# Build (and optionally push) the FreeBSD-native OCI image with buildah.
#
# Usage: ./deploy/freecore/build.sh [version] [build] [--push]
#   version defaults to pager_mcp/__init__.py, build to 0.
#   --push pushes to docker.io/ofloo/pagermcp-freebsd:<version> (and :latest).
set -eu

here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
root=$(CDPATH= cd -- "${here}/../.." && pwd)
version="${1:-$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "${root}/pager_mcp/__init__.py")}"
build="${2:-0}"
push=0
for arg in "$@"; do [ "$arg" = "--push" ] && push=1; done

image="localhost/pagermcp:${version}"
# RUN steps need the host network: the default private net cannot reach the
# DNS resolver (the host resolves via unbound on 127.0.0.1).
buildah bud --no-hosts --squash --network host \
    --build-arg "PAGER_VERSION=${version}" \
    --build-arg "PAGER_BUILD=${build}" \
    -t "${image}" -f "${here}/Containerfile" "${here}"
echo "built ${image}"

if [ "${push}" = "1" ]; then
    authfile="${PAGER_PUSH_AUTHFILE:-/root/.docker/config.json}"
    buildah push --authfile "${authfile}" "${image}" "docker://docker.io/ofloo/pagermcp-freebsd:${version}"
    buildah push --authfile "${authfile}" "${image}" "docker://docker.io/ofloo/pagermcp-freebsd:latest"
    echo "pushed docker.io/ofloo/pagermcp-freebsd:${version} (+ latest)"
fi
