#!/usr/bin/env python3
import os
import shutil
import subprocess
import sys


def find_patch():
    override = os.environ.get("PATCH")
    if override:
        return override
    found = shutil.which("patch")
    if found:
        return found
    candidates = [
        r"C:\Program Files\Git\usr\bin\patch.exe",
        r"C:\Program Files (x86)\Git\usr\bin\patch.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\usr\bin\patch.exe"),
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return None


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    patches_dir = os.path.join(here, "std")

    std_root = sys.argv[1] if len(sys.argv) > 1 else None
    if std_root is None:
        sysroot = subprocess.check_output(
            ["rustc", "+nightly", "--print", "sysroot"], text=True
        ).strip()
        std_root = os.path.join(sysroot, "lib", "rustlib", "src", "rust", "library")

    patch = find_patch()
    if patch is None:
        print("ERROR: `patch` not found; set PATCH=/path/to/patch", file=sys.stderr)
        return 1

    for name in sorted(os.listdir(patches_dir)):
        if not name.endswith(".patch"):
            continue
        path = os.path.join(patches_dir, name)
        if name == "Cargo.patch":
            # The Cargo patch contains a machine-specific path placeholder;
            # revert by regenerating pristine from the .orig backup if present.
            orig = os.path.join(std_root, "std", "Cargo.toml.orig")
            if os.path.exists(orig):
                import shutil as _shutil

                _shutil.copy(orig, os.path.join(std_root, "std", "Cargo.toml"))
                print(f"reverted (from .orig): {name}")
                continue
            print(f"skipped (no .orig): {name}", file=sys.stderr)
            continue
        proc = subprocess.run(
            [patch, "-d", std_root, "-p2", "--reverse", "--batch", "-i", path]
        )
        if proc.returncode != 0:
            print(f"failed: {name}", file=sys.stderr)
            return proc.returncode
        print(f"reverted: {name}")

    for dirpath, dirnames, filenames in os.walk(std_root):
        dirnames[:] = [d for d in dirnames if d not in ("vendor", "tests")]
        for fname in filenames:
            if not fname.endswith(".orig-cosmo"):
                continue
            backup = os.path.join(dirpath, fname)
            target = backup[: -len(".orig-cosmo")]
            shutil.copyfile(backup, target)
            rel = os.path.relpath(target, std_root)
            print(f"reverted (from .orig-cosmo): {rel}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
