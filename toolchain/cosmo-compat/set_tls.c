/* aarch64 cosmo TLS init: mirror x28 into tpidr_el0.
 *
 * Cosmopolitan on aarch64 keeps its own thread pointer in x28 (set by
 * __set_tls to TIB+0x400 = start of the per-thread TLS image, see tls.h:
 * __adj_tls(tib) = tib + 1, __get_tls() = x28 - 1) but never writes
 * tpidr_el0 — the register rustc's aarch64 local-exec TLS codegen reads
 * (mrs xN, tpidr_el0). Left uninitialized, tpidr_el0 is whatever the host
 * left it at, so every #[thread_local] access lands on garbage memory.
 *
 * This is a separate translation unit (set_tls-<arch>.o), linked directly
 * on the command line — NOT via compat-<arch>.a. An archive member is only
 * pulled when one of its symbols is already undefined at scan time, and
 * nothing references __set_tls before -lcosmo is scanned, so an archived
 * copy would never preempt libcosmo's set_tls.o.
 *
 * There is no "real" alias to call — libcosmo exposes no __real_set_tls —
 * so we reproduce cosmo's exact body (add x28, x0, #0x400; ret) in global
 * asm and mirror x28 into tpidr_el0. Written in a global asm block, not a
 * C function: x28 must survive the epilogue untouched, which no inline-asm
 * clobber contract can promise.
 *
 * The value matches rustc's codegen: it emits tpidr_el0 + <positive
 * offset> for TLSLE (verified: X at tpidr+0x10, Y at tpidr+0x18 in a real
 * linked binary), and tdata sits 16 bytes past TIB+0x400 (TIB is
 * 0x400-aligned, tdata is 16-aligned), so tpidr = TIB+0x400 lands X
 * exactly at +0x10.
 */
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include <libc/nt/dll.h>

extern const int __hostos;


struct cosmo_cert_context {
    uint32_t dwCertEncodingType;
    const unsigned char *pbCertEncoded;
    uint32_t cbCertEncoded;
    void *pCertInfo;
    void *hCertStore;
};

/* The cosmo toolchain uses the SysV ABI on every host; DLL entry points
 * called through GetProcAddress use the Windows ABI (ms_abi on x86_64). */
#if defined(__x86_64__)
#define COSMO_WINAPI __attribute__((ms_abi))
#else
#define COSMO_WINAPI
#endif

typedef void *(*COSMO_WINAPI cosmo_cert_open_store_fn)(const char *, uint32_t, void *,
                                                       uint32_t, const void *);
typedef const struct cosmo_cert_context *(*COSMO_WINAPI cosmo_cert_enum_fn)(
    void *, const struct cosmo_cert_context *);
typedef int (*COSMO_WINAPI cosmo_cert_close_store_fn)(void *, uint32_t);

static char cosmo_ca_bundle_path[512];

__attribute__((destructor)) static void cosmo_ca_bundle_cleanup(void) {
    if (cosmo_ca_bundle_path[0] != '\0') {
        unlink(cosmo_ca_bundle_path);
        cosmo_ca_bundle_path[0] = '\0';
    }
}

static int cosmo_write_all(int fd, const char *buf, size_t len) {
    while (len > 0) {
        ssize_t n = write(fd, buf, len);
        if (n <= 0) return -1;
        buf += n;
        len -= (size_t)n;
    }
    return 0;
}

static int cosmo_write_pem_cert(int fd, const unsigned char *der, uint32_t len) {
    static const char b64[] =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    static const char hdr[] = "-----BEGIN CERTIFICATE-----\n";
    static const char ftr[] = "-----END CERTIFICATE-----\n";
    char line[66];
    size_t col = 0;
    uint32_t i = 0;
    if (cosmo_write_all(fd, hdr, sizeof(hdr) - 1) != 0) return -1;
    while (i + 3 <= len) {
        uint32_t v = ((uint32_t)der[i] << 16) | ((uint32_t)der[i + 1] << 8) |
                     (uint32_t)der[i + 2];
        line[col++] = b64[(v >> 18) & 63];
        line[col++] = b64[(v >> 12) & 63];
        line[col++] = b64[(v >> 6) & 63];
        line[col++] = b64[v & 63];
        i += 3;
        if (col == 64) {
            line[col++] = '\n';
            if (cosmo_write_all(fd, line, col) != 0) return -1;
            col = 0;
        }
    }
    if (i < len) {
        uint32_t v = (uint32_t)der[i] << 16;
        line[col++] = b64[(v >> 18) & 63];
        line[col++] = b64[(v >> 12) & 63];
        if (i + 1 < len) {
            v |= (uint32_t)der[i + 1] << 8;
            line[col++] = b64[(v >> 6) & 63];
            line[col++] = '=';
        } else {
            line[col++] = '=';
            line[col++] = '=';
        }
    }
    if (col > 0) {
        line[col++] = '\n';
        if (cosmo_write_all(fd, line, col) != 0) return -1;
    }
    return cosmo_write_all(fd, ftr, sizeof(ftr) - 1);
}

/* rustls-native-certs / rustls-platform-verifier compile for target_os=linux
 * and therefore search /etc/ssl/certs. On a Windows host those paths do not
 * exist; export the native ROOT stores to a private PEM bundle and point
 * SSL_CERT_FILE at it (only when the caller has not chosen a bundle). */
__attribute__((constructor)) static void cosmo_ca_bundle_init(void) {
    if ((__hostos & 4) == 0) return;
    if (getenv("SSL_CERT_FILE") != NULL || getenv("SSL_CERT_DIR") != NULL) return;

    int64_t mod = LoadLibraryA("crypt32.dll");
    if (mod == 0) return;
    cosmo_cert_open_store_fn open_store = (cosmo_cert_open_store_fn)GetProcAddress(
        mod, "CertOpenStore");
    cosmo_cert_enum_fn enum_certs = (cosmo_cert_enum_fn)GetProcAddress(
        mod, "CertEnumCertificatesInStore");
    cosmo_cert_close_store_fn close_store = (cosmo_cert_close_store_fn)GetProcAddress(
        mod, "CertCloseStore");
    if (open_store == NULL || enum_certs == NULL || close_store == NULL) return;
    const char *dir = getenv("TMPDIR");
    if (dir == NULL || *dir == '\0') dir = getenv("TEMP");
    if (dir == NULL || *dir == '\0') dir = getenv("TMP");
    if (dir == NULL || *dir == '\0') dir = "/tmp";
    char path[sizeof(cosmo_ca_bundle_path)];
    int n = snprintf(path, sizeof(path), "%s/ape-rs-ca-XXXXXX", dir);
    if (n <= 0 || (size_t)n >= sizeof(path)) return;
    for (char *p = path; *p != '\0'; p++) {
        if (*p == '\\') *p = '/';
    }
    int fd = mkstemp(path);
    if (fd < 0) return;

    static const uint32_t home_locations[2] = {0x00010000u, 0x00020000u};
    uint32_t certs = 0;
    for (size_t s = 0; s < sizeof(home_locations) / sizeof(home_locations[0]); s++) {
        void *store = open_store((const char *)(uintptr_t)9, 0, NULL,
                                 home_locations[s], "ROOT");
        if (store == NULL) continue;
        const struct cosmo_cert_context *ctx = NULL;
        while ((ctx = enum_certs(store, ctx)) != NULL) {
            if (ctx->pbCertEncoded != NULL && ctx->cbCertEncoded > 0 &&
                cosmo_write_pem_cert(fd, ctx->pbCertEncoded, ctx->cbCertEncoded) == 0) {
                certs++;
            }
        }
        close_store(store, 0);
    }
    if (close(fd) != 0 || certs == 0) {
        unlink(path);
        return;
    }
    if (setenv("SSL_CERT_FILE", path, 0) != 0) {
        unlink(path);
        return;
    }
    strncpy(cosmo_ca_bundle_path, path, sizeof(cosmo_ca_bundle_path) - 1);
    cosmo_ca_bundle_path[sizeof(cosmo_ca_bundle_path) - 1] = '\0';
}

#ifdef __aarch64__
__asm__(
    ".globl __set_tls\n"
    ".type __set_tls, %function\n"
    "__set_tls:\n"
    "    add x28, x0, #0x400\n"
    "    msr tpidr_el0, x28\n"
    "    ret\n"
    ".size __set_tls, .-__set_tls\n");
#else
/* x86_64: nothing to do (fs-base is handled by rusttlsfix.py); keep the
 * object non-empty so the assembler doesn't emit a warning. */
__asm__(".globl cosmo_compat_set_tls_placeholder\n"
        "cosmo_compat_set_tls_placeholder:\n"
        "    ret\n");
#endif
