/* cosmo-compat poll member: poll()/pipe2() constant-space interposition.
 *
 * Built by gcc-linker-wrapper.py into compat-<arch>.a as its own archive
 * member (compat-poll-<arch>.o), separate from compat.c: only `poll` and
 * `pipe2` pull this member, so workloads that define their own waitid /
 * epoll shims (root xh, probe) keep linking exactly as before.
 *
 * Cosmopolitan's POLL* and O_* values are runtime symbols (extern const
 * populated at load time) whose numbers differ per host: winsock values
 * on Windows (POLLIN=768, ...), POSIX values on Linux/XNU. Rust's libc
 * — vanilla crates.io or libc-cosmo alike — hands out compile-time
 * Linux numbers instead, so a raw poll() interest mask or pipe2() flag
 * word from Rust means the wrong bits on Windows.
 *
 * gcc-linker-wrapper renames libcosmo's poll/pipe2 to cosmo_orig_poll /
 * cosmo_orig_pipe2 (see ensure_renamed_libcosmo), making this the
 * single chokepoint every Rust caller reaches through symbol
 * `poll`/`pipe2`; cosmo's own internal callers are rewritten by the
 * same rename to call the originals with runtime-space values,
 * untouched.
 *
 * The caller's pollfd array is never modified: mio's poll(2) selector
 * keeps a persistent fds vector and edits `events` relative to its own
 * Linux-space view, so the translation runs on a temporary copy.
 */
#include <poll.h>
#include <fcntl.h>
#include <errno.h>
#include <stdlib.h>
#include <stdint.h>

extern int cosmo_orig_poll(struct pollfd *, nfds_t, int);
extern int cosmo_orig_pipe2(int[2], int);

static short events_to_runtime(short ev) {
    short out = ev;
    if (ev & 0x0001)
        out = (short)((out & ~0x0001) | POLLIN);
    if (ev & 0x0002)
        out = (short)((out & ~0x0002) | POLLPRI);
    if (ev & 0x0004)
        out = (short)((out & ~0x0004) | POLLOUT);
    if (ev & 0x0008)
        out = (short)((out & ~0x0008) | POLLERR);
    if (ev & 0x0010)
        out = (short)((out & ~0x0010) | POLLHUP);
    if (ev & 0x0020)
        out = (short)((out & ~0x0020) | POLLNVAL);
    if (ev & 0x0040)
        out = (short)((out & ~0x0040) | POLLRDNORM);
    if (ev & 0x0080)
        out = (short)((out & ~0x0080) | POLLRDBAND);
    if (ev & 0x0100)
        out = (short)((out & ~0x0100) | POLLWRNORM);
    if (ev & 0x0200)
        out = (short)((out & ~0x0200) | POLLWRBAND);
    if (ev & 0x2000)
        out = (short)((out & ~0x2000) | POLLRDHUP);
    return out;
}

static short revents_to_linux(short re) {
    short out = 0;
    if (re & POLLIN)
        out |= 0x0001;
    if (re & POLLPRI)
        out |= 0x0002;
    if (re & POLLOUT)
        out |= 0x0004;
    if (re & POLLERR)
        out |= 0x0008;
    if (re & POLLHUP)
        out |= 0x0010;
    if (re & POLLNVAL)
        out |= 0x0020;
    if (re & POLLRDNORM)
        out |= 0x0040;
    if (re & POLLRDBAND)
        out |= 0x0080;
    if (re & POLLWRNORM)
        out |= 0x0100;
    if (re & POLLWRBAND)
        out |= 0x0200;
    if (re & POLLRDHUP)
        out |= 0x2000;
    return out;
}

int poll(struct pollfd *fds, nfds_t nfds, int timeout) {
    struct pollfd stackbuf[64];
    struct pollfd *tmp = stackbuf;
    nfds_t i;
    int r;
    if (nfds > 64) {
        tmp = (struct pollfd *)malloc((size_t)nfds * sizeof(*tmp));
        if (!tmp) {
            errno = ENOMEM;
            return -1;
        }
    }
    for (i = 0; i < nfds; ++i) {
        tmp[i] = fds[i];
        tmp[i].events = events_to_runtime(fds[i].events);
        tmp[i].revents = 0;
    }
    r = (int)cosmo_orig_poll(tmp, nfds, timeout);
    for (i = 0; i < nfds; ++i)
        fds[i].revents = (r > 0) ? revents_to_linux(tmp[i].revents) : 0;
    if (tmp != stackbuf)
        free(tmp);
    return r;
}

int pipe2(int fds[2], int flags) {
    /* Known Linux flag numbers: O_NONBLOCK=0x800, O_DIRECT=0x4000,
     * O_CLOEXEC=0x80000. Bits outside that set are passed through
     * unchanged, which is what runtime-space callers (std through
     * libc-cosmo's extern-static O_*) already hand us. */
    int out = flags & ~0x84800;
    if (flags & 0x00800)
        out |= O_NONBLOCK;
    if (flags & 0x4000)
        out |= O_DIRECT;
    if (flags & 0x80000)
        out |= O_CLOEXEC;
    return cosmo_orig_pipe2(fds, out);
}
