/*
 * netguard: unprivileged per-process network denial via a self-imposed
 * seccomp filter (LWLP-1290).
 *
 * Fromager's default network isolation uses unshare(1) to create network
 * namespaces. That requires the 'unshare'/'clone' syscalls, which the
 * restricted SCC enforced on Konflux tenant pods (seccompProfile
 * RuntimeDefault) blocks -- so fromager's isolation can never engage there
 * and, with --network-isolation passed, every build fails instead.
 *
 * netguard replaces the namespace approach: the process installs a seccomp
 * filter on itself, then execs the given command. Installing a seccomp
 * filter requires no privileges (PR_SET_NO_NEW_PRIVS + PR_SET_SECCOMP are
 * permitted under RuntimeDefault), the restriction is enforced by the
 * kernel, and it is inherited by every descendant of the wrapped command.
 *
 * The filter denies, for the wrapped process and its descendants:
 *   - socket() for every address family except AF_UNIX (allowlist), so
 *     local IPC keeps working while no network socket can be created;
 *   - io_uring_setup: io_uring can create sockets (IORING_OP_SOCKET)
 *     without a socket() syscall, and seccomp cannot filter io_uring
 *     opcodes -- without a ring no io_uring operation can run;
 *   - pidfd_getfd and ptrace: a wrapped process must not steal file
 *     descriptors from or inject code into its unfiltered parent (this
 *     also blocks process_vm_readv/writev, which require ptrace access);
 *   - process_vm_readv/writev and process_madvise: these perform their
 *     own kernel-side PTRACE_MODE_ATTACH check and are NOT blocked by
 *     denying ptrace, so they are denied explicitly;
 *   - the x32 ABI on x86_64 (syscall numbers with bit 30 set), which
 *     would otherwise skip the number checks above;
 *   - any unsupported CPU architecture is killed rather than allowed to
 *     run unfiltered (fail closed).
 *
 * The filter is arch-aware: syscall numbers differ between architectures,
 * so each supported architecture has its own dispatch block with identical
 * rules. Adding an architecture means adding its audit constant and syscall
 * numbers and one more ARCH_BLOCK -- the image-build gate then exercises
 * it on real hardware.
 *
 * Residual paths, documented rather than closed: a wrapped process can
 * still connect() to Unix sockets that already exist (a local proxy would
 * be an egress path if one ran in the pod), network sockets inherited
 * across exec from the parent are not covered, and /proc/<pid>/mem of the
 * same-uid parent remains open (seccomp cannot filter file paths; Yama
 * ptrace_scope and the container profile are the mitigations there).
 * None of these exist as practical egress paths in the build-task pods
 * today; fromager passes no such descriptors.
 *
 * The classic BPF filter language cannot inspect the sockaddr passed to
 * connect(), so loopback TCP is denied along with everything else; builds
 * that need local TCP servers do not work under netguard. fromager stages
 * build dependencies before invoking the PEP 517 backend, so wheel builds
 * do not need network even on loopback.
 *
 * Uses raw BPF (no libseccomp) so the binary has no runtime library
 * dependencies.
 */
#include <errno.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <unistd.h>

/* Syscall numbers per architecture. These differ, so they are named per
 * arch rather than shared. io_uring_setup, pidfd_getfd and process_madvise
 * happen to share the asm-generic numbering on both supported arches. */
#define X86_64_NR_socket 41
#define X86_64_NR_io_uring_setup 425
#define X86_64_NR_pidfd_getfd 438
#define X86_64_NR_ptrace 101
#define X86_64_NR_process_vm_readv 310
#define X86_64_NR_process_vm_writev 311
#define X86_64_NR_process_madvise 440
#define AARCH64_NR_socket 198
#define AARCH64_NR_io_uring_setup 425
#define AARCH64_NR_pidfd_getfd 438
#define AARCH64_NR_ptrace 117
#define AARCH64_NR_process_vm_readv 270
#define AARCH64_NR_process_vm_writev 271
#define AARCH64_NR_process_madvise 440

/* The x32 ABI flag: x32 syscall numbers arrive as nr | 0x40000000 on
 * x86_64 kernels, which would skip the number checks below entirely. */
#define X32_ABI_MASK 0x40000000

/* BPF instruction helpers */
#define LOAD_ARCH   BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, arch))
#define LOAD_NR     BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, nr))
#define LOAD_ARG(n) BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, args[(n)]))
#define RET(v)      BPF_STMT(BPF_RET | BPF_K, (v))
#define JEQ(v, jt, jf) BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (v), (jt), (jf))
#define JGE(v, jt, jf) BPF_JUMP(BPF_JMP | BPF_JGE | BPF_K, (v), (jt), (jf))

/* One architecture's rule block. Entry: syscall number already loaded.
 *
 *   nr has the x32 ABI bit set -> kill (x86_64 x32 bypass)
 *   nr == socket              -> arg 0 must be AF_UNIX (allowlist):
 *                                  AF_UNIX            -> allow
 *                                  anything else      -> EAFNOSUPPORT
 *   nr == io_uring_setup      -> EPERM  (io_uring can create sockets
 *                                        without socket(); seccomp cannot
 *                                        filter io_uring opcodes)
 *   nr == pidfd_getfd         -> EPERM  (steal FDs from the unfiltered
 *                                        parent)
 *   nr == ptrace              -> EPERM  (inspect/inject into the parent)
 *   nr == process_vm_readv    -> EPERM  (read/write the parent's memory;
 *   nr == process_vm_writev   /        these do their own kernel-side
 *                                       PTRACE_MODE_ATTACH check and are
 *                                       NOT blocked by denying ptrace)
 *   nr == process_madvise     -> EPERM  (also gated on ptrace access)
 *   anything else             -> allow
 *
 * Jump offsets are relative to the *next* instruction and stay inside the
 * block, so the block can be instantiated for each architecture without
 * its position mattering. Block length (16 instructions) is asserted below
 * because the architecture gate jumps over the first block.
 */
#define ARCH_BLOCK(nr_socket, nr_io_uring_setup, nr_pidfd_getfd, nr_ptrace,          \
                   nr_process_vm_readv, nr_process_vm_writev, nr_process_madvise)    \
    LOAD_NR,                                        /* b0  */                        \
    JGE(X32_ABI_MASK, 13, 0),                       /* b1  x32      -> b15 */        \
    JEQ(nr_socket, 8, 0),                           /* b2  socket   -> b11 */        \
    JEQ(nr_io_uring_setup, 6, 0),                   /* b3  io_uring -> b10 */        \
    JEQ(nr_pidfd_getfd, 5, 0),                      /* b4  pidfd    -> b10 */        \
    JEQ(nr_ptrace, 4, 0),                           /* b5  ptrace   -> b10 */        \
    JEQ(nr_process_vm_readv, 3, 0),                 /* b6  vm_readv -> b10 */        \
    JEQ(nr_process_vm_writev, 2, 0),                /* b7  vm_writev-> b10 */        \
    JEQ(nr_process_madvise, 1, 0),                  /* b8  madvise  -> b10, else b9 */ \
    RET(SECCOMP_RET_ALLOW),                         /* b9  other    -> allow */      \
    RET(SECCOMP_RET_ERRNO | (EPERM & SECCOMP_RET_DATA)), /* b10 */                    \
    LOAD_ARG(0),                                    /* b11 domain */                 \
    JEQ(AF_UNIX, 1, 0),                             /* b12 unix     -> b14 */        \
    RET(SECCOMP_RET_ERRNO | (EAFNOSUPPORT & SECCOMP_RET_DATA)), /* b13 */            \
    RET(SECCOMP_RET_ALLOW),                         /* b14 unix     -> allow */      \
    RET(SECCOMP_RET_KILL_PROCESS)                   /* b15 x32      -> kill */

int main(int argc, char **argv)
{
    if (argc < 2) {
        fprintf(stderr, "usage: %s command [args...]\n", argv[0]);
        return 2;
    }

    struct sock_filter filter[] = {
        /* Architecture gate: dispatch to this architecture's rule block.
         * Any unsupported architecture falls through to KILL_PROCESS --
         * fail closed, never run unfiltered. */
        LOAD_ARCH,                                  /* 0  */
        JEQ(AUDIT_ARCH_X86_64, 2, 0),               /* 1  x86_64   -> 4 */
        JEQ(AUDIT_ARCH_AARCH64, 17, 0),             /* 2  aarch64  -> 20 */
        RET(SECCOMP_RET_KILL_PROCESS),              /* 3  other    -> kill */

        ARCH_BLOCK(X86_64_NR_socket, X86_64_NR_io_uring_setup, X86_64_NR_pidfd_getfd, X86_64_NR_ptrace, X86_64_NR_process_vm_readv, X86_64_NR_process_vm_writev, X86_64_NR_process_madvise),  /* 4..19 */
        ARCH_BLOCK(AARCH64_NR_socket, AARCH64_NR_io_uring_setup, AARCH64_NR_pidfd_getfd, AARCH64_NR_ptrace, AARCH64_NR_process_vm_readv, AARCH64_NR_process_vm_writev, AARCH64_NR_process_madvise), /* 20..35 */
    };
    struct sock_fprog prog = {
        .len = (unsigned short)(sizeof(filter) / sizeof(filter[0])),
        .filter = filter,
    };

    /* The aarch64 gate jump (offset 17 from instruction 2) must land on
     * the second block; keep this in sync when editing ARCH_BLOCK. */
    _Static_assert(sizeof(filter) / sizeof(filter[0]) == 36,
                   "ARCH_BLOCK length changed: update the gate jump offsets");

    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        perror("netguard: prctl(PR_SET_NO_NEW_PRIVS)");
        return 1;
    }
    if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &prog, 0, 0) != 0) {
        perror("netguard: prctl(PR_SET_SECCOMP)");
        return 1;
    }

    execvp(argv[1], &argv[1]);
    perror("netguard: execvp");
    return 1;
}
