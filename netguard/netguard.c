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
 * filter on itself that returns EAFNOSUPPORT for socket() calls with an
 * AF_INET or AF_INET6 domain, then execs the given command. Installing a
 * seccomp filter requires no privileges (PR_SET_NO_NEW_PRIVS +
 * PR_SET_SECCOMP are permitted under RuntimeDefault), the restriction is
 * enforced by the kernel, and it is inherited by every descendant of the
 * wrapped command. Unix sockets remain available for local IPC.
 *
 * The classic BPF filter language cannot inspect the sockaddr passed to
 * connect(), so loopback TCP is denied along with everything else; builds
 * that need local TCP servers do not work under netguard. fromager stages
 * build dependencies before invoking the PEP 517 backend, so wheel builds
 * do not need network even on loopback.
 *
 * io_uring_setup is denied as well: io_uring can create sockets
 * (IORING_OP_SOCKET) without a socket() syscall, and seccomp cannot
 * filter io_uring opcodes -- only syscalls. Without a ring, no io_uring
 * operation can run, which closes that bypass entirely.
 *
 * Uses raw BPF (no libseccomp) so the binary has no runtime library
 * dependencies. x86_64 only: syscall numbers and the audit architecture
 * are hardcoded, matching the task image's only supported platform.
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

#define __NR_socket 41        /* x86_64 */
#define __NR_io_uring_setup 425 /* x86_64 */

/* BPF instruction helpers */
#define LOAD_ARCH   BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, arch))
#define LOAD_NR     BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, nr))
#define LOAD_ARG(n) BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, args[(n)]))
#define RET(v)      BPF_STMT(BPF_RET | BPF_K, (v))
#define JEQ(v, jt, jf) BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (v), (jt), (jf))

int main(int argc, char **argv)
{
    if (argc < 2) {
        fprintf(stderr, "usage: %s command [args...]\n", argv[0]);
        return 2;
    }

    struct sock_filter filter[] = {
        LOAD_ARCH,                                  /* 0 */
        JEQ(AUDIT_ARCH_X86_64, 1, 0),              /* 1  match -> 3, else -> 2 */
        RET(SECCOMP_RET_KILL_PROCESS),             /* 2 */
        LOAD_NR,                                    /* 3 */
        JEQ(__NR_socket, 2, 0),                    /* 4  match -> 7, else -> 5 */
        JEQ(__NR_io_uring_setup, 6, 0),            /* 5  match -> 12, else -> 6 */
        RET(SECCOMP_RET_ALLOW),                     /* 6 */
        LOAD_ARG(0),                                /* 7  domain */
        JEQ(AF_INET, 2, 0),                        /* 8  match -> 11, else -> 9 */
        JEQ(AF_INET6, 1, 0),                       /* 9  match -> 11, else -> 10 */
        RET(SECCOMP_RET_ALLOW),                     /* 10 */
        RET(SECCOMP_RET_ERRNO | (EAFNOSUPPORT & SECCOMP_RET_DATA)), /* 11 */
        RET(SECCOMP_RET_ERRNO | (EPERM & SECCOMP_RET_DATA)),        /* 12 */
    };
    /* io_uring is denied because IORING_OP_SOCKET can create sockets
     * without a socket() syscall and seccomp cannot filter io_uring
     * opcodes; without a ring no io_uring operation can run at all. */
    struct sock_fprog prog = {
        .len = (unsigned short)(sizeof(filter) / sizeof(filter[0])),
        .filter = filter,
    };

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
