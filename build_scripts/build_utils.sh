#!/bin/bash
# Helper utilities for build


# use all flags used by ubuntu 20.04 for hardening builds, dpkg-buildflags --export
# other flags mentioned in https://wiki.ubuntu.com/ToolChain/CompilerFlags can't be
# used because the distros used here are too old
MANYLINUX_CPPFLAGS="-Wdate-time -D_FORTIFY_SOURCE=2"
MANYLINUX_CFLAGS="-g -O2 -Wall -fdebug-prefix-map=/=. -fstack-protector-strong -Wformat -Werror=format-security"
MANYLINUX_CXXFLAGS="-g -O2 -Wall -fdebug-prefix-map=/=. -fstack-protector-strong -Wformat -Werror=format-security"
MANYLINUX_LDFLAGS="-Wl,-Bsymbolic-functions -Wl,-z,relro -Wl,-z,now"

export BASE_POLICY=manylinux
PACKAGE_MANAGER=dnf
OS_ID_LIKE=rhel

# Containerfile defaults PLATFORM/AUDITWHEEL_ARCH to x86_64. Native multi-arch
# builds (buildah --platform / MPC VMs) run on the target CPU, so correct the
# arch from uname when the default does not match the host. Explicit non-x86_64
# PLATFORM values are left alone (including linux32 cross cases).
if [ "${AUDITWHEEL_ARCH:-}" = "x86_64" ]; then
	_manylinux_host_arch="$(uname -m)"
	case "${_manylinux_host_arch}" in
		aarch64|s390x|ppc64le)
			export AUDITWHEEL_ARCH="${_manylinux_host_arch}"
			if [ -n "${AUDITWHEEL_POLICY:-}" ]; then
				export AUDITWHEEL_PLAT="${AUDITWHEEL_POLICY}_${AUDITWHEEL_ARCH}"
			fi
			;;
	esac
	unset _manylinux_host_arch
fi

function check_var {
	if [ -z "$1" ]; then
		echo "required variable not defined"
		exit 1
	fi
}


function fetch_source {
	# When Konflux prefetched the generic artifacts (artifacts.lock.yaml),
	# they are mounted read-only at ${PREFETCH_DIR}/deps/generic/<filename>;
	# use those instead of an extra upstream fetch. $3 overrides the
	# prefetched filename for arch-specific entries (e.g. rustup-init).
	local file=$1
	check_var "${file}"
	local url=$2
	check_var "${url}"
	local prefetch_name="${3:-${file}}"
	local prefetch_dir="${PREFETCH_DIR:-/prefetch/output}"
	# Software Heritage raw URLs are complete file URLs (content-addressed
	# by sha256), not directory prefixes; use them verbatim.
	local full_url="${url}/${file}"
	if [[ "${url}" == *"/api/1/content/sha256:"* ]]; then
		full_url="${url}"
	fi
	if [ -f "${prefetch_dir}/deps/generic/${prefetch_name}" ]; then
		echo "using prefetched ${prefetch_name}"
		cp "${prefetch_dir}/deps/generic/${prefetch_name}" "${file}"
	elif [ -f "${file}" ]; then
		echo "${file} exists, skipping fetch"
	else
		# curl's own --retry only covers a narrow error class (timeouts, 5xx);
		# connect failures (exit 7) and TLS handshake blips (exit 35) abort
		# immediately and have killed full CI builds on one-off network flakes.
		# Retry the whole curl invocation so transient network errors of any
		# class get another chance. The base image's curl (7.61) predates
		# --retry-all-errors, so the loop must live in the shell.
		local attempt=1
		until curl -fsSL --retry 10 -o "${file}" "${full_url}"; do
			if [ "${attempt}" -ge 5 ]; then
				echo "fetch of ${file} failed after ${attempt} attempts" >&2
				return 1
			fi
			echo "fetch of ${file} failed (attempt ${attempt}/5), retrying in $((attempt * 10))s" >&2
			sleep $((attempt * 10))
			attempt=$((attempt + 1))
		done
	fi
}


function check_sha256sum {
	local fname=$1
	check_var "${fname}"
	local sha256=$2
	check_var "${sha256}"

	echo "${sha256}  ${fname}" > "${fname}.sha256"
	sha256sum -c "${fname}.sha256"
	rm -f "${fname}.sha256"
}

# shellcheck disable=SC2120 # optional arguments
function do_standard_install {
	./configure "$@" CPPFLAGS="${MANYLINUX_CPPFLAGS}" CFLAGS="${MANYLINUX_CFLAGS}" "CXXFLAGS=${MANYLINUX_CXXFLAGS}" LDFLAGS="${MANYLINUX_LDFLAGS}" > /dev/null
	make > /dev/null
	make install > /dev/null
}

function get_memory_safe_jobs {
	# Caps parallel make jobs to what the container's cgroup memory limit can
	# sustain. nproc reports the node's total core count, not the pod's actual
	# CPU/memory allocation, so "make -j$(nproc)" can spawn far more parallel
	# compiler jobs than a tight memory limit supports -- particularly for
	# memory-heavy compiles (e.g. OpenBLAS's Fortran LAPACK test suite), which
	# get OOM-killed by the cgroup partway through.
	local mb_per_job=$1
	check_var "${mb_per_job}"
	local jobs
	jobs=$(nproc)

	local mem_limit_bytes=""
	if [ -f /sys/fs/cgroup/memory.max ]; then
		mem_limit_bytes=$(cat /sys/fs/cgroup/memory.max)
	elif [ -f /sys/fs/cgroup/memory/memory.limit_in_bytes ]; then
		mem_limit_bytes=$(cat /sys/fs/cgroup/memory/memory.limit_in_bytes)
	fi

	if [ -n "${mem_limit_bytes}" ] && [ "${mem_limit_bytes}" != "max" ]; then
		local mem_jobs=$(( mem_limit_bytes / (mb_per_job * 1024 * 1024) ))
		if [ "${mem_jobs}" -lt 1 ]; then
			mem_jobs=1
		fi
		if [ "${mem_jobs}" -lt "${jobs}" ]; then
			jobs="${mem_jobs}"
		fi
	fi

	echo "${jobs}"
}

function strip_ {
	# Strip what we can -- and ignore errors, because this just attempts to strip
	# *everything*, including non-ELF files:
	find "$1" -type f -print0 | xargs -0 -n1 strip --strip-unneeded 2>/dev/null || true
}

function clean_pyc {
	find "$1" -type f -a \( -name '*.pyc' -o -name '*.pyo' \) -delete
}

function manylinux_pkg_install {
	dnf -y install --setopt install_weak_deps=0 --allowerasing "$@"
}

function manylinux_pkg_remove {
	dnf erase -y "$@"
}

function manylinux_pkg_clean {
	dnf clean all
	rm -rf /var/cache/dnf
}
