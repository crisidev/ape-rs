#!/usr/bin/env python3
"""Linker wrapper for the cosmo Rust target.

Invokes cosmocc's physical cross-gcc (x86_64-linux-cosmo-gcc or
aarch64-linux-cosmo-gcc) with the same recipe the cosmocc shell script
uses, so linking works on Windows, Linux and macOS without needing a
POSIX shell:

    gcc <args> -nostartfiles  ape.o crt.o <ldflags> <user args> -lcosmo

x86_64 cosmo TLS: Cosmopolitan never points %fs at its thread information
block on Windows, so rustc's default local-exec TLS model faults at ~0.
After a successful link, rusttlsfix.py rewrites every fs-relative access
into a call through Cosmopolitan's morphable thread-pointer idiom (see
toolchain/cosmo-compat/rusttlsfix.py), which is what makes the binary
survive on Windows.

Environment:
    COSMO  root of the cosmocc toolchain (auto-detected if unset)
    ARCH   target architecture: x86_64 or aarch64 (auto-detected)
"""
import os
import shutil
import subprocess
import sys


def find_cosmo():
    override = os.environ.get("COSMO")
    if override:
        return override
    # Walk up from this script looking for toolchain/cosmocc-*.
    here = os.path.dirname(os.path.abspath(__file__))
    for base in [here] + list(_ancestors(here)):
        cand = os.path.join(base, "toolchain")
        if os.path.isdir(cand):
            for name in sorted(os.listdir(cand)):
                if name.startswith("cosmocc"):
                    p = os.path.join(cand, name)
                    if os.path.isdir(p):
                        return p
    return "/opt/cosmo"


def _ancestors(path):
    while True:
        parent = os.path.dirname(path)
        if parent == path:
            return
        yield parent
        path = parent


def find_compat_dir():
    """Locate toolchain/cosmo-compat next to the cosmocc toolchain."""
    here = os.path.dirname(os.path.abspath(__file__))
    for base in [here] + list(_ancestors(here)):
        cand = os.path.join(base, "toolchain", "cosmo-compat")
        if os.path.isfile(os.path.join(cand, "compat.c")):
            return cand
    return None


def compat_work_dir():
    compat_dir = find_compat_dir()
    if not compat_dir:
        return os.path.join(os.getcwd(), ".ape-rs-tmp")
    return compat_dir


def ensure_compat(arch, cosmo):
    """Build (once) and return the path of compat-<arch>.a, or None.

    Cosmopolitan libc lacks a few symbols that Rust code references
    (waitid, prlimit). toolchain/cosmo-compat/*.c shims them on top
    of the primitives cosmo does provide; without the archive the final
    link dies with undefined references. Each C file becomes its own
    archive member so `poll`/`pipe2` references (compat_poll.c) never
    drag in waitid/epoll (compat.c) — some workloads define their own
    waitid/epoll shims and would collide.
    """
    compat_dir = find_compat_dir()
    if not compat_dir:
        return None
    srcs = [
        os.path.join(compat_dir, "compat.c"),
        os.path.join(compat_dir, "compat_poll.c"),
    ]
    srcs = [s for s in srcs if os.path.isfile(s)]
    if not srcs:
        return None
    lib = os.path.join(compat_dir, f"compat-{arch}.a")
    if os.path.isfile(lib) and all(
        os.path.getmtime(lib) >= os.path.getmtime(s) for s in srcs
    ):
        return lib
    gcc = os.path.join(cosmo, "bin", f"{arch}-linux-cosmo-gcc")
    ar = os.path.join(cosmo, "bin", f"{arch}-linux-cosmo-ar")
    inc = os.path.join(cosmo, "include")
    objs = []
    try:
        for src in srcs:
            obj = os.path.join(
                compat_dir, os.path.basename(src).replace(".c", f"-{arch}.o")
            )
            r = subprocess.call(
                [
                    gcc,
                    "-O2",
                    "-fno-pie",
                    "-nostdinc",
                    "-isystem",
                    inc,
                    "-include",
                    "libc/integral/normalize.inc",
                    "-c",
                    src,
                    "-o",
                    obj,
                ]
            )
            if r != 0:
                sys.stderr.write("cosmo-compat: compile failed; linking without it\n")
                return None
            objs.append(obj)
        tmp = lib + ".tmp"
        r = subprocess.call([ar, "rcs", tmp] + objs)
        if r != 0:
            sys.stderr.write("cosmo-compat: ar failed; linking without it\n")
            return None
        os.replace(tmp, lib)
        for obj in objs:
            try:
                os.unlink(obj)
            except OSError:
                pass
        return lib
    except OSError as e:
        sys.stderr.write(f"cosmo-compat: cannot build shim: {e}\n")
        return None


def ensure_set_tls(arch, cosmo):
    """Build (once) and return the path of set_tls-<arch>.o, or None.

    toolchain/cosmo-compat/set_tls.c interposes __set_tls on aarch64 to
    mirror x28 into tpidr_el0 (rustc's local-exec TLS reads tpidr_el0;
    cosmo only maintains x28 — memory #89/#97/#98). It must be a plain
    object on the link line, not an archive member: nothing references
    __set_tls before -lcosmo is scanned, so ld would never pull it out of
    compat-<arch>.a and libcosmo's set_tls.o would win.
    """
    compat_dir = find_compat_dir()
    if not compat_dir:
        return None
    src = os.path.join(compat_dir, "set_tls.c")
    if not os.path.isfile(src):
        return None
    obj = os.path.join(compat_dir, f"set_tls-{arch}.o")
    if os.path.isfile(obj) and os.path.getmtime(obj) >= os.path.getmtime(src):
        return obj
    gcc = os.path.join(cosmo, "bin", f"{arch}-linux-cosmo-gcc")
    inc = os.path.join(cosmo, "include")
    tmp = obj + ".tmp"
    try:
        r = subprocess.call(
            [
                gcc,
                "-O2",
                "-fno-pie",
                "-nostdinc",
                "-isystem",
                inc,
                "-include",
                "libc/integral/normalize.inc",
                "-c",
                src,
                "-o",
                tmp,
            ]
        )
        if r != 0:
            sys.stderr.write(
                "cosmo-compat: set_tls compile failed; linking without it\n"
            )
            return None
        os.replace(tmp, obj)
        return obj
    except OSError as e:
        sys.stderr.write(f"cosmo-compat: cannot build set_tls shim: {e}\n")
        return None


def ensure_renamed_libcosmo(arch, cosmo):
    """Return a libcosmo.a copy with poll/pipe2 renamed to cosmo_orig_*.

    compat.c defines bare poll()/pipe2() interposers that translate
    Rust's compile-time Linux POLL*/O_* numbers into Cosmopolitan's
    per-host runtime values (winsock numbers on Windows). libcosmo.a
    also exports poll/pipe2, so those definitions are renamed here —
    the archive copy carries the rename through cosmo's own internal
    references — and the copy is linked in place of -lcosmo: Rust's
    undefined `poll` binds to the interposer, while libcosmo's internals
    call the renamed originals with runtime-space values, untouched.
    """
    compat_dir = find_compat_dir()
    src = os.path.join(cosmo, f"{arch}-linux-cosmo", "lib", "libcosmo.a")
    if not compat_dir or not os.path.isfile(src):
        return None
    dst = os.path.join(compat_dir, f"libcosmo-{arch}-nointerpose.a")
    if os.path.isfile(dst) and os.path.getmtime(dst) >= os.path.getmtime(src):
        return dst
    objcopy = os.path.join(cosmo, "bin", f"{arch}-linux-cosmo-objcopy")
    if not os.path.isfile(objcopy):
        return None
    if os.name == "nt":
        # The toolchain's objcopy is an extensionless APE, which
        # CreateProcess refuses to launch; a .exe-suffixed copy runs.
        cached = os.path.join(compat_dir, f"objcopy-{arch}.exe")
        if (not os.path.isfile(cached) or os.path.getmtime(objcopy)
                > os.path.getmtime(cached)):
            shutil.copyfile(objcopy, cached)
        objcopy = cached
    symfile = dst + ".syms"
    tmp = dst + ".tmp"
    try:
        with open(symfile, "w", encoding="utf-8") as f:
            f.write("poll cosmo_orig_poll\npipe2 cosmo_orig_pipe2\n")
        r = subprocess.call([objcopy, "--redefine-syms=" + symfile, src, tmp])
        if r != 0:
            sys.stderr.write(
                "cosmo-compat: libcosmo poll/pipe2 rename failed\n"
            )
            return None
        os.replace(tmp, dst)
        return dst
    except OSError as e:
        sys.stderr.write(f"cosmo-compat: cannot rename libcosmo.a: {e}\n")
        return None
    finally:
        for stale in (symfile,):
            try:
                os.unlink(stale)
            except OSError:
                pass


def detect_arch():
    if os.environ.get("ARCH"):
        return os.environ["ARCH"]
    if sys.platform == "darwin":
        return "aarch64"
    return "x86_64"


def expand_response_files(args):
    """Expand @file arguments written by rustc when the link line is long.

    Windows command lines are limited to ~32K characters, so rustc writes
    the linker arguments into a response file and passes @<path>. Python
    does not understand that syntax, so expand it here.
    """
    out = []
    for arg in args:
        if not arg.startswith("@") or len(arg) < 2:
            out.append(arg)
            continue
        with open(arg[1:], "r", encoding="utf-8") as f:
            data = f.read()
        token = ""
        in_quote = False
        for ch in data:
            if ch == '"':
                in_quote = not in_quote
            elif ch in " \t\r\n" and not in_quote:
                if token:
                    out.append(token)
                    token = ""
            else:
                token += ch
        if token:
            out.append(token)
    return out


def run_link(cmd, extra_args=None):
    """Run gcc with `cmd`, optionally appending `extra_args`.

    Windows command lines are capped at ~32K characters. Large builds
    (ripgrep-sized dependency trees) overflow that even after rustc's
    own response file, so hand the expanded args to gcc through a
    response file of our own — the gcc driver understands @file.
    """
    full = list(cmd) + list(extra_args or [])
    rsp_path = None
    if os.name == "nt" and sum(len(a) + 3 for a in full) > 25000:
        import tempfile

        with tempfile.NamedTemporaryFile(
            "w", suffix=".rsp", delete=False, encoding="utf-8"
        ) as rsp:
            for a in full[1:]:
                # gcc treats backslash as an escape character inside
                # response files; Windows accepts forward slashes.
                a = a.replace("\\", "/")
                if " " in a or "\t" in a:
                    rsp.write('"%s"\n' % a.replace('"', '\\"'))
                else:
                    rsp.write(a + "\n")
            rsp_path = rsp.name
        full = [full[0], "@" + rsp_path]
    try:
        return subprocess.call(full)
    finally:
        if rsp_path:
            try:
                os.unlink(rsp_path)
            except OSError:
                pass


def output_path_of(args):
    for i, arg in enumerate(args):
        if arg == "-o" and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith("-o") and len(arg) > 2:
            return arg[2:]
    return None


def _load_rusttlsfix():
    compat_dir = find_compat_dir()
    if not compat_dir:
        return None
    path = os.path.join(compat_dir, "rusttlsfix.py")
    if not os.path.isfile(path):
        return None
    import importlib.util

    spec = importlib.util.spec_from_file_location("rusttlsfix", path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def rust_tls_fix(arch, elf_path, relink, gcc, log=print):
    """Rewrite fs-relative TLS accesses so they survive on Windows.

    Cosmopolitan never points %fs at its thread information block on
    Windows, so rustc's `mov %fs:<tpoff>` local-exec TLS faults at ~0.
    rusttlsfix emits per-site thunks that go through the same morphable
    thread-pointer placeholder cosmo patches for its own C code, then
    turns each access into a call.  Only the final linked image has the
    thread-pointer offsets resolved, so this runs after the link and
    re-links once with the thunks included.
    """
    if arch != "x86_64" or not os.path.isfile(elf_path):
        return 0
    mod = _load_rusttlsfix()
    if not mod:
        return 0
    return mod.fix_binary(
        elf_path, relink, gcc, compat_work_dir(), log=sys.stderr.write
    )


def main():
    arch = detect_arch()
    cosmo = find_cosmo()
    arch_cosmo_gcc = os.path.join(cosmo, "bin", f"{arch}-linux-cosmo-gcc")
    lib = os.path.join(cosmo, f"{arch}-linux-cosmo", "lib")

    # Architecture-specific CRT objects and linker flags, mirroring the
    # cosmocc shell script.
    if arch == "x86_64":
        crt = [os.path.join(lib, "ape.o"), os.path.join(lib, "crt.o")]
        lds = os.path.join(lib, "ape.lds")
        page = ["-Wl,-z,common-page-size=4096", "-Wl,-z,max-page-size=16384"]
    else:
        crt = [os.path.join(lib, "crt.o")]
        lds = os.path.join(lib, "aarch64.lds")
        page = ["-Wl,-z,common-page-size=16384", "-Wl,-z,max-page-size=16384"]

    ldflags = [
        "-fuse-ld=bfd",
        "-nostartfiles",
        "-Wl,-z,noexecstack",
        "-Wl,-z,norelro",
        "-Wl,--gc-sections",
        "-Wl,-T," + lds,
    ] + page

    args = expand_response_files(sys.argv[1:])
    filtered = []
    skip_next = False
    for i, arg in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if arg == "-lunwind":
            continue
        if arg == "-pg" or arg == "-mnop-mcount":
            continue
        if arg == "-Wl,-plugin-opt=extra-passes":
            skip_next = True
            continue
        if arg.startswith("-Wl,-plugin-opt=") and "extra-passes" in arg:
            continue
        filtered.append(arg)

    # Insert -L paths right after the program name position (gcc accepts
    # them anywhere), and append CRT objects before user args, the
    # set_tls TLS-init object (always linked, not archived — see
    # ensure_set_tls), the cosmo-compat shim archive, then the
    # poll/pipe2-renamed libcosmo.a (see ensure_renamed_libcosmo) —
    # mirroring cosmocc's link ordering. compat.a must precede the
    # renamed libcosmo: the shim's bodies reference cosmo symbols
    # (cosmo_orig_poll, WUNTRACED, __wifstopped, ...), and ld resolves
    # archive members in a single left-to-right pass, so libcosmo has
    # to be scanned after the shim pulls those in.
    compat = ensure_compat(arch, cosmo)
    set_tls = ensure_set_tls(arch, cosmo)
    libcosmo = ensure_renamed_libcosmo(arch, cosmo)
    if libcosmo is None:
        # Without the rename the compat archive's poll/pipe2 would
        # clash with libcosmo's own definitions at link time.
        sys.stderr.write("cosmo-compat: cannot prepare libcosmo.a\n")
        sys.exit(1)
    tail = ([set_tls] if set_tls else []) + ([compat] if compat else []) + [
        libcosmo
    ]
    cmd = (
        [arch_cosmo_gcc]
        + filtered
        + ["-static", "-no-pie", "-L" + lib]
        + ldflags
        + crt
        + tail
    )
    rc = run_link(cmd)
    if rc == 0 and os.environ.get("APE_TLS_FIX", "1") != "0":
        out = output_path_of(filtered)

        def relink(extra):
            # `strip = true` profiles put -Wl,--strip-all on the link; the
            # TLS-fix relink must keep the symbol table so the final
            # .com.dbg passes apelink/fixupobj downstream.
            base = [
                a
                for a in cmd
                if a not in ("-Wl,--strip-all", "-Wl,--strip-debug", "-Wl,-s")
            ]
            return run_link(base, extra)

        if out:
            rc = rust_tls_fix(arch, out, relink, arch_cosmo_gcc)
    sys.exit(rc)


if __name__ == "__main__":
    main()
