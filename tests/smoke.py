#!/usr/bin/env python3
"""Smoke-test the ape-rs cosmo toolchain against real workloads.

For each workload this builds the crate for a cosmo target with the plain
nightly cargo (build-std comes from the workload's .cargo/config.toml),
wraps the linked .com.dbg into a runnable APE with fixupobj+apelink, and
runs a trivial command to prove the binary starts on this host.

Runs from plain cmd/PowerShell on Windows, and from any POSIX shell on
Linux/macOS.  Nothing here touches the upstream sources of a workload.

    python tests/smoke.py                     # all workloads, x86_64 release
    python tests/smoke.py --only ripgrep xh-clean
    python tests/smoke.py --arch aarch64 --no-run
    python tests/smoke.py --profile debug --clean-after
"""

import argparse
import os
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(ROOT, "tests", "logs")
ARCHES = ("x86_64", "aarch64")

# name, relative dir, binary name, argv, expected stdout substring (or None)
WORKLOADS = [
    ("probe", "probe", "probe", [], "CAT"),
    ("ripgrep", "ripgrep", "rg", ["--version"], "ripgrep"),
    ("dog", "dog", "dog", ["--version"], "dog"),
    ("xh", "xh", "xh", ["--version"], "xh"),
    ("xh-clean", os.path.join("workloads", "xh-clean"), "xh", ["--version"], "xh"),
    ("starship", os.path.join("workloads", "starship"), "starship", ["--version"], "starship"),
    ("rust-ape-example", "rust-ape-example", "hello", [], "Hello"),
]


def say(msg):
    print(msg, flush=True)


def find_cosmo():
    override = os.environ.get("COSMO")
    if override:
        return override
    cand = os.path.join(ROOT, "toolchain")
    if os.path.isdir(cand):
        for name in sorted(os.listdir(cand)):
            if name.startswith("cosmocc"):
                p = os.path.join(cand, name)
                if os.path.isdir(p):
                    return p
    return None


def host_can_run(arch):
    """Only the host's own architecture can execute a single-arch APE."""
    machine = os.environ.get("PROCESSOR_ARCHITECTURE", "").lower()
    if sys.platform == "win32":
        return arch == ("aarch64" if "arm" in machine else "x86_64")
    if sys.platform == "darwin":
        return arch == ("aarch64" if platform_is_arm_mac() else "x86_64")
    import platform

    return arch == ("aarch64" if platform.machine() in ("arm64", "aarch64") else "x86_64")


def platform_is_arm_mac():
    import platform

    return platform.machine() in ("arm64", "aarch64")


def run_logged(cmd, cwd, log_path, env=None):
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as log:
        log.write("$ " + " ".join(cmd) + "\n\n")
        log.flush()
        proc = subprocess.run(
            cmd, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT
        )
    return proc.returncode


def tail(path, lines=25):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-lines:])
    except OSError:
        return "(no log)"


def du_mb(path):
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for fn in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return total / (1024 * 1024)


def free_gb():
    try:
        usage = shutil.disk_usage(ROOT)
        return usage.free / (1024 ** 3)
    except OSError:
        return None


def build_one(name, rel_dir, bin_name, args, expect, arch, profile, cosmo, no_run,
              no_build=False):
    """Returns (ok, detail)."""
    workdir = os.path.join(ROOT, rel_dir)
    spec = os.path.join(workdir, f"{arch}-unknown-linux-cosmo.json")
    if not os.path.isfile(spec):
        return False, f"missing target spec {spec}"
    os.makedirs(LOG_DIR, exist_ok=True)

    env = dict(os.environ)
    env["ARCH"] = arch
    env["COSMO"] = cosmo
    cargo_profile = ["--release"] if profile == "release" else []
    build_log = os.path.join(LOG_DIR, f"{name}-{arch}-{profile}-build.log")

    t0 = time.time()
    if not no_build:
        say(f"[{name}] build ({arch}/{profile}) ...")
        rc = run_logged(
            [
                "cargo", "+nightly", "build", *cargo_profile,
                "--target", spec, "-Z", "json-target-spec",
                "--bin", bin_name,
            ],
            cwd=workdir, log_path=build_log, env=env,
        )
        if rc != 0:
            return False, f"cargo failed ({rc}); log: {build_log}\n{tail(build_log)}"

    dbg = os.path.join(
        workdir, "target", f"{arch}-unknown-linux-cosmo", profile, f"{bin_name}.com.dbg"
    )
    if not os.path.isfile(dbg):
        return False, f"expected {dbg} after a successful build"

    # Turn the rustc-linked ELF into a runnable APE. fixupobj first: rustc's
    # output has no zip EOCD trailer, which apelink requires (memory #23).
    dist = os.path.join(workdir, "dist")
    os.makedirs(dist, exist_ok=True)
    ape = os.path.join(dist, f"{bin_name}-{arch}-smoke.com")
    link_log = os.path.join(LOG_DIR, f"{name}-{arch}-{profile}-link.log")
    fixup = os.path.join(cosmo, "bin", "fixupobj")
    apelink = os.path.join(cosmo, "bin", "apelink")
    elf = os.path.join(cosmo, "bin", f"ape-{arch}.elf")

    with open(link_log, "w", encoding="utf-8") as log:
        log.write(f"$ {fixup} {dbg}\n")
        r1 = subprocess.run([fixup, dbg], stdout=log, stderr=subprocess.STDOUT)
        log.write(f"\n$ {apelink} -l {elf} -o {ape} {dbg}\n")
        r2 = subprocess.run(
            [apelink, "-l", elf, "-o", ape, dbg], stdout=log, stderr=subprocess.STDOUT
        )
    if r1.returncode != 0 or r2.returncode != 0:
        return False, f"link failed; log: {link_log}\n{tail(link_log)}"
    if not os.path.isfile(ape):
        return False, f"apelink produced no {ape}"

    if no_run:
        return True, f"built {ape} ({time.time()-t0:.0f}s, run skipped)"
    if not host_can_run(arch):
        return True, f"built {ape} ({time.time()-t0:.0f}s, host cannot execute {arch})"

    say(f"[{name}] run ...")
    try:
        proc = subprocess.run(
            [ape] + args, capture_output=True, timeout=120, cwd=workdir
        )
    except subprocess.TimeoutExpired:
        return False, f"{os.path.basename(ape)} timed out after 120s"
    out = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    if proc.returncode != 0:
        return False, (
            f"exit {proc.returncode}; output:\n"
            + "\n".join(out.splitlines()[-15:])
        )
    if expect and expect not in out:
        return False, f"expected {expect!r} in output; got:\n" + out[:800]
    return True, f"ok ({time.time()-t0:.0f}s)"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--arch", choices=ARCHES, default="x86_64")
    ap.add_argument("--profile", choices=("release", "debug"), default="release")
    ap.add_argument("--only", nargs="+", metavar="NAME",
                    help="subset of workload names")
    ap.add_argument("--no-build", action="store_true", help="only run existing APEs")
    ap.add_argument("--no-run", action="store_true", help="only build and link")
    ap.add_argument("--clean-after", action="store_true",
                    help="delete each workload's target/ dir after its smoke run")
    ap.add_argument("--list", action="store_true", help="list workloads and exit")
    opts = ap.parse_args()

    if opts.list:
        for name, rel, bin_name, args, _ in WORKLOADS:
            print(f"{name:16} {rel}  bin={bin_name}  args={args}")
        return 0

    selected = WORKLOADS
    if opts.only:
        wanted = set(opts.only)
        selected = [w for w in WORKLOADS if w[0] in wanted]
        missing = wanted - {w[0] for w in selected}
        if missing:
            print(f"unknown workload(s): {', '.join(sorted(missing))}", file=sys.stderr)
            return 2

    cosmo = find_cosmo()
    if not cosmo:
        print("cannot find toolchain/cosmocc-*; set COSMO", file=sys.stderr)
        return 2

    free = free_gb()
    if free is not None:
        say(f"free disk: {free:.1f} GB")
        if free < 3.0:
            say("WARNING: under 3 GB free; a cold multi-workload run may run out of disk")

    results = []
    for name, rel, bin_name, args, expect in selected:
        workdir = os.path.join(ROOT, rel)
        ok, detail = build_one(
            name, rel, bin_name, args, expect,
            opts.arch, opts.profile, cosmo, opts.no_run,
            no_build=opts.no_build,
        )
        results.append((name, "PASS" if ok else "FAIL", detail))
        if ok and opts.clean_after:
            tdir = os.path.join(workdir, "target")
            if os.path.isdir(tdir):
                shutil.rmtree(tdir, ignore_errors=True)
                say(f"[{name}] removed {tdir}")

    say("")
    say(f"{'workload':16} {'result':6} detail")
    say("-" * 72)
    failed = 0
    for name, status, detail in results:
        if status == "FAIL":
            failed += 1
        first = detail.splitlines()[0] if detail else ""
        say(f"{name:16} {status:6} {first}")
    say("")
    if failed:
        say(f"{failed} workload(s) failed; full detail above / in {LOG_DIR}")
        return 1
    say(f"all {len(results)} workload(s) passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
