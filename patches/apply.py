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
    std_patches = os.path.join(here, "std")

    std_root = sys.argv[1] if len(sys.argv) > 1 else None
    if std_root is None:
        sysroot = subprocess.check_output(
            ["rustc", "+nightly", "--print", "sysroot"], text=True
        ).strip()
        std_root = os.path.join(sysroot, "lib", "rustlib", "src", "rust", "library")

    libc_cosmo = (
        sys.argv[2]
        if len(sys.argv) > 2
        else os.path.abspath(os.path.join(here, "..", "libc-cosmo"))
    )

    patch = find_patch()
    if patch is None:
        print("ERROR: `patch` not found; set PATCH=/path/to/patch", file=sys.stderr)
        return 1

    if not os.path.isdir(os.path.join(std_root, "std")):
        print(f"ERROR: {std_root} doesn't look like a rust library/ tree", file=sys.stderr)
        return 1
    if not os.path.isdir(libc_cosmo):
        print(f"ERROR: {libc_cosmo} is not a directory", file=sys.stderr)
        return 1

    print(f"STD_ROOT=        {std_root}")
    print(f"LIBC_COSMO_PATH= {libc_cosmo}")
    print(f"PATCH=           {patch}")

    for name in sorted(os.listdir(std_patches)):
        if not name.endswith(".patch"):
            continue
        path = os.path.join(std_patches, name)
        cmd = [patch, "-d", std_root, "-p2", "--forward", "--batch", "-b"]
        if name == "Cargo.patch":
            # The libc version in std/Cargo.toml drifts between nightlies,
            # breaking the literal hunk context. The version-agnostic rewrite
            # pass below handles std/Cargo.toml along with the rest of the
            # std workspace; just preserve a pristine backup for revert.py.
            cargo_toml = os.path.join(std_root, "std", "Cargo.toml")
            orig = cargo_toml + ".orig"
            if not os.path.exists(orig):
                shutil.copyfile(cargo_toml, orig)
            print("deferred to libc path pass: Cargo.patch")
            continue
        proc = subprocess.run(cmd + ["-i", path])
        if proc.returncode != 0:
            print(f"failed: {name}", file=sys.stderr)
            return proc.returncode
        print(f"applied: {name}")

    # Redirect every remaining registry libc dependency in the std
    # workspace (unwind, panic_abort, std_detect, ...) to libc-cosmo.
    import re

    libc_path = libc_cosmo.replace("\\", "/")
    # Match a libc inline table (possibly spanning lines) that still has
    # a version key; rewrite it to a single-line path dep. TOML inline
    # tables must stay on one line.
    pat = re.compile(r'^(\s*libc\s*=\s*)\{([^}]*)\}', re.M | re.S)

    def rewrite(match):
        inner = match.group(2)
        if "version" not in inner:
            return match.group(0)
        parts = []
        for piece in inner.split(","):
            piece = piece.strip()
            if not piece or piece.startswith("version"):
                continue
            parts.append(piece)
        inner2 = ", ".join(parts)
        return f'{match.group(1)}{{ path = "{libc_path}", {inner2} }}'

    for dirpath, dirnames, filenames in os.walk(std_root):
        dirnames[:] = [d for d in dirnames if d not in ("vendor", "tests")]
        for fname in filenames:
            if fname != "Cargo.toml":
                continue
            fpath = os.path.join(dirpath, fname)
            with open(fpath, encoding="utf-8") as f:
                text = f.read()
            new_text = pat.sub(rewrite, text)
            if new_text != text:
                std_cargo = os.path.join(std_root, "std", "Cargo.toml")
                if fpath != std_cargo:
                    backup = fpath + ".orig-cosmo"
                    if not os.path.exists(backup):
                        shutil.copyfile(fpath, backup)
                with open(fpath, "w", encoding="utf-8", newline="\n") as f:
                    f.write(new_text)
                rel = os.path.relpath(fpath, std_root)
                print(f"rewrote libc dep: {rel}")

    print("done")
    return 0


def stdroot_helper(sysroot):
    return sysroot


def stdroot_join(path):
    return path


if __name__ == "__main__":
    raise SystemExit(main())
