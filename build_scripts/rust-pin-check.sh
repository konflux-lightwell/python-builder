#!/bin/bash
# Refuse to build when a crate pins a Rust toolchain newer than the builder image.
#
# Usage: rust-pin-check.sh <image-rust-version>
#
# The cargo and rustc wrappers select the image toolchain through RUSTUP_TOOLCHAIN
# instead of letting rustup install whatever a rust-toolchain(.toml) file pins (the
# build has no network, so that download cannot work). Rust is backward compatible,
# so building with an image toolchain that is the same as or newer than the pin is
# fine. A pin newer than the image is not: the build would silently use an older
# compiler than the crate asks for. This check turns that case into a clear failure.
#
# The nearest rust-toolchain.toml (or legacy rust-toolchain) at or above the current
# directory is checked, the same lookup rustup does. Exit status:
#   0  no pin, or the pin is the same as or older than the image toolchain
#   1  the pin is newer than the image, or cannot be compared (beta, nightly, ...)
#   2  bad usage or an unparsable image version
set -euo pipefail

image_version="${1:-}"
if [ -z "${image_version}" ]; then
    echo "usage: $0 <image-rust-version>" >&2
    exit 2
fi

# Print "major minor patch" for X.Y or X.Y.Z, optionally followed by a -<suffix>
# (a target triple). A missing patch counts as 0. Returns 1 if it does not parse.
parse_version() {
    local re='^([0-9]+)\.([0-9]+)(\.([0-9]+))?(-.*)?$'
    if [[ "$1" =~ ${re} ]]; then
        echo "${BASH_REMATCH[1]} ${BASH_REMATCH[2]} ${BASH_REMATCH[4]:-0}"
    else
        return 1
    fi
}

find_pin_file() {
    local dir="${PWD}" name
    while true; do
        for name in rust-toolchain.toml rust-toolchain; do
            if [ -f "${dir}/${name}" ]; then
                echo "${dir}/${name}"
                return 0
            fi
        done
        [ "${dir}" = "/" ] && return 1
        dir="$(dirname "${dir}")"
    done
}

# Read the channel from a rust-toolchain.toml, or from a legacy rust-toolchain file,
# which holds either the same TOML or just the channel on one line.
read_channel() {
    local file="$1" channel
    channel="$(sed -n -E "s/^[[:space:]]*channel[[:space:]]*=[[:space:]]*[\"']([^\"']+)[\"'].*/\\1/p" "${file}" | head -n 1)"
    if [ -z "${channel}" ] && [ "$(basename "${file}")" = "rust-toolchain" ]; then
        channel="$(sed -n -E '/^[[:space:]]*(#|\[|$)/d; s/^[[:space:]]*([^[:space:]#]+).*/\1/p' "${file}" | head -n 1)"
    fi
    echo "${channel}"
}

pin_file="$(find_pin_file)" || exit 0
channel="$(read_channel "${pin_file}")"
# A file without a channel (components or targets only) pins no version.
[ -n "${channel}" ] || exit 0

# "stable" resolves to the image toolchain here, so there is nothing newer to ask for.
[ "${channel}" = "stable" ] && exit 0

if ! image_parts="$(parse_version "${image_version}")"; then
    echo "rust-pin-check: cannot parse the image Rust version '${image_version}'" >&2
    exit 2
fi

if ! pin_parts="$(parse_version "${channel}")"; then
    echo "rust-pin-check: ${pin_file} pins toolchain channel '${channel}', which cannot be" >&2
    echo "rust-pin-check: compared with the image toolchain ${image_version}. Only stable and" >&2
    echo "rust-pin-check: numeric versions are supported; beta and nightly pins are refused." >&2
    exit 1
fi

read -r image_major image_minor image_patch <<<"${image_parts}"
read -r pin_major pin_minor pin_patch <<<"${pin_parts}"

# 10# forces base 10 so a component such as 08 is not read as octal.
image_key=$(( 10#${image_major} * 1000000 + 10#${image_minor} * 1000 + 10#${image_patch} ))
pin_key=$(( 10#${pin_major} * 1000000 + 10#${pin_minor} * 1000 + 10#${pin_patch} ))

if [ "${pin_key}" -gt "${image_key}" ]; then
    echo "rust-pin-check: ${pin_file} pins Rust ${channel}, but the builder image only" >&2
    echo "rust-pin-check: provides ${image_version}. Rust is backward compatible, so the image" >&2
    echo "rust-pin-check: toolchain must be the same as or newer than the pin. Update the Rust" >&2
    echo "rust-pin-check: version in the builder image (RUST_VERSION in the Containerfile)." >&2
    exit 1
fi
