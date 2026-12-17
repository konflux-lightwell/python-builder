#!/bin/bash

# Stop at any error, show all commands
set -exuo pipefail

# Get script directory
MY_DIR=$(dirname "${BASH_SOURCE[0]}")

ABI_TAG=$1
DOWNLOAD_URL=$2
SHA256=$3

PREFIX="/opt/_internal/${ABI_TAG}"

case ${DOWNLOAD_URL} in
  *.tar) COMP=;;
  *.tar.gz) COMP=z;;
  *.tar.bz2) COMP=j;;
  *.tar.xz) COMP=J;;
  *) echo "unsupported archive"; exit 1;;
esac

mkdir "${PREFIX}"

# Use the prefetched artifact (artifacts.lock.yaml) when available; it is
# mounted read-only at ${PREFETCH_DIR}/deps/generic/<basename(url)>.
PREFETCH_GENERIC="${PREFETCH_DIR:-/prefetch/output}/deps/generic"
BASENAME="${DOWNLOAD_URL##*/}"
if [ -f "${PREFETCH_GENERIC}/${BASENAME}" ]; then
	echo "using prefetched ${BASENAME}"
	echo "${SHA256}  ${PREFETCH_GENERIC}/${BASENAME}" | sha256sum -c - >&2
	tar -C "${PREFIX}" --strip-components 1 -x${COMP}f "${PREFETCH_GENERIC}/${BASENAME}"
else
	curl -fsSL "${DOWNLOAD_URL}" | tee >(tar -C "${PREFIX}" --strip-components 1 -x${COMP}f -) | sha256sum -c <(echo "${SHA256} -")
fi

# remove debug symbols if any
find "${PREFIX}/bin" -name '*.debug' -delete

"${MY_DIR}/finalize-one.sh" "${PREFIX}"
