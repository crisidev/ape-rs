#!/usr/bin/env python3
import argparse
import os
import subprocess
import sys

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--release", action="store_true")
    args = parser.parse_args()

    cosmo = os.environ.get("COSMO")
    if not cosmo:
        print("set COSMO to the cosmocc release tree", file=sys.stderr)
        return 2

    os.environ["PATH"] = os.path.join(cosmo, "bin") + os.pathsep + os.environ.get("PATH", "")
    profile = "release" if args.release else "debug"
    cargo_extra = ["--release"] if args.release else []

    here = os.path.dirname(os.path.abspath(__file__))
    x_spec = os.path.join(here, "x86_64-unknown-linux-cosmo.json")
    a_spec = os.path.join(here, "aarch64-unknown-linux-cosmo.json")

    for arch, spec in (("x86_64", x_spec), ("aarch64", a_spec)):
        env = dict(os.environ)
        env["ARCH"] = arch
        subprocess.run(
            ["cargo", "+nightly", "build", *cargo_extra, "--target", spec, "-Z", "json-target-spec"],
            check=True, env=env, cwd=here,
        )

    subprocess.run([
        os.path.join(cosmo, "bin", "apelink"),
        "-l", os.path.join(cosmo, "bin", "ape-x86_64.elf"),
        "-l", os.path.join(cosmo, "bin", "ape-aarch64.elf"),
        "-M", os.path.join(cosmo, "bin", "ape-m1.c"),
        "-o", os.path.join(here, "probe.com"),
        os.path.join(here, "target", "x86_64-unknown-linux-cosmo", profile, "probe.com.dbg"),
        os.path.join(here, "target", "aarch64-unknown-linux-cosmo", profile, "probe.com.dbg"),
    ], check=True, cwd=here)

    print("built", os.path.join(here, "probe.com"))

if __name__ == "__main__":
    raise SystemExit(main())
