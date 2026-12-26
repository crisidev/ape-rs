/* cosmo-compat: shim symbols that some Rust crates (and std) reference
 * but that Cosmopolitan libc does not export under their standard libc
 * names.
 *
 * Built automatically by gcc-linker-wrapper.py into compat-<arch>.a and
 * linked just before -lcosmo on the final link.
 *
 * Currently provided:
 *   prlimit  — only works for the current process (getrlimit/setrlimit);
 *              targeting other pids returns EPERM (would need ptrace).
 *   waitid   — passes through to the Linux waitid(2) syscall when the
 *              host kernel supports it; otherwise emulated with wait4
 *              (WNOWAIT is not honoured in the fallback path).
 *   epoll_*, timerfd_*, eventfd*
 *            — thin wrappers over Cosmopolitan's internal sys_epoll_* /
 *              sys_timerfd_* / sys_eventfd* raw syscall slots, which
 *              already translate errno and return -1 on failure just
 *              like the public libc wrappers would. libcosmo.a only
 *              exposes these under the sys_ prefix (and only pulls them
 *              in if something references that exact name), so crates
 *              using the standard epoll_create1()/epoll_ctl()/... names
 *              (e.g. rustix's libc backend, polling, mio) fail to link
 *              without these shims.
 *
 * poll()/pipe2() live in their own translation unit (compat_poll.c, a
 * separate member of compat-<arch>.a) so that only `poll`/`pipe2`
 * references pull them — workloads that define their own waitid/epoll
 * shims (root xh, probe) would otherwise collide with this member.
 */
#include <sys/types.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include <sys/syscall.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <poll.h>
#include <pthread.h>
#include <fcntl.h>
#include <signal.h>
#include <unistd.h>
#include <errno.h>
#include <string.h>
#include <stdint.h>
#include <stdlib.h>

extern int sys_epoll_create(int);
extern int sys_epoll_create1(int);
extern int sys_epoll_ctl(int, int, int, void *);
extern int sys_epoll_wait(int, void *, int, int);
extern int sys_epoll_pwait(int, void *, int, int, const void *);
extern int sys_timerfd_create(int, int);
extern int sys_timerfd_settime(int, int, const void *, void *);
extern int sys_eventfd(unsigned int);
extern int sys_eventfd2(unsigned int, int);
extern const int __hostos;

#ifndef P_ALL
#define P_ALL 0
#endif
#ifndef P_PID
#define P_PID 1
#endif
#ifndef P_PGID
#define P_PGID 2
#endif

int prlimit(pid_t pid, int resource, const struct rlimit *n,
            struct rlimit *o) {
    if (pid != 0 && pid != getpid()) {
        errno = EPERM;
        return -1;
    }
    if (o && getrlimit(resource, o) != 0)
        return -1;
    if (n && setrlimit(resource, n) != 0)
        return -1;
    return 0;
}

int waitid(int idtype, unsigned int id, siginfo_t *info, int options) {
#if defined(SYS_waitid)
    {
        long r = syscall(SYS_waitid, idtype, (long)id, info, options, 0L);
        if (r != -1 || errno != ENOSYS)
            return (int)r;
    }
#endif
    {
        int wo = 0;
        pid_t p;
        int st = 0;
        if (options & WNOHANG)
            wo |= WNOHANG;
        if (options & WUNTRACED)
            wo |= WUNTRACED;
#ifdef WCONTINUED
        if (options & WCONTINUED)
            wo |= WCONTINUED;
#endif
        switch (idtype) {
        case P_ALL:
            p = -1;
            break;
        case P_PID:
            p = (pid_t)id;
            break;
        case P_PGID:
            p = -(pid_t)id;
            break;
        default:
            errno = EINVAL;
            return -1;
        }
        p = wait4(p, &st, wo, 0);
        if (p < 0)
            return -1;
        if (info) {
            memset(info, 0, sizeof(*info));
            info->si_pid = p;
            info->si_signo = SIGCHLD;
            if (WIFEXITED(st)) {
                info->si_code = CLD_EXITED;
                info->si_status = WEXITSTATUS(st);
            } else if (WIFSIGNALED(st)) {
                info->si_code = CLD_KILLED;
                info->si_status = WTERMSIG(st);
            } else if (WIFSTOPPED(st)) {
                info->si_code = CLD_STOPPED;
                info->si_status = WSTOPSIG(st);
#ifdef CLD_CONTINUED
            } else if (WIFCONTINUED(st)) {
                info->si_code = CLD_CONTINUED;
#endif
            }
        }
        return 0;
    }
}

int epoll_create(int size) {
    return sys_epoll_create(size);
}

int epoll_create1(int flags) {
    return sys_epoll_create1(flags);
}

int epoll_ctl(int epfd, int op, int fd, void *event) {
    return sys_epoll_ctl(epfd, op, fd, event);
}

int epoll_wait(int epfd, void *events, int maxevents, int timeout) {
    return sys_epoll_wait(epfd, events, maxevents, timeout);
}

int epoll_pwait(int epfd, void *events, int maxevents, int timeout,
                const void *sigmask) {
    return sys_epoll_pwait(epfd, events, maxevents, timeout, sigmask);
}

int timerfd_create(int clockid, int flags) {
    return sys_timerfd_create(clockid, flags);
}

int timerfd_settime(int fd, int flags, const void *new_value,
                    void *old_value) {
    return sys_timerfd_settime(fd, flags, new_value, old_value);
}

int eventfd(unsigned int initval) {
    return sys_eventfd(initval);
}

int eventfd2(unsigned int initval, int flags) {
    return sys_eventfd2(initval, flags);
}
