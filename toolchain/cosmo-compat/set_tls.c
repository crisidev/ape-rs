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
