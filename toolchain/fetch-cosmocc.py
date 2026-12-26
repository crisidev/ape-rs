#!/usr/bin/env python3
import os
import sys
import urllib.request
import zipfile

def main():
    version = "4.0.2"
    url = f"https://github.com/jart/cosmopolitan/releases/download/{version}/cosmocc-{version}.zip"
    dest = os.path.join(os.getcwd(), f"cosmocc-{version}")
    if os.path.exists(dest):
        print("already present:", dest)
        return 0
    zip_path = os.path.join(os.getcwd(), f"cosmocc-{version}.zip")
    print("downloading", url)
    urllib.request.urlretrieve(url, zip_path)
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(dest)
    os.remove(zip_path)
    print("extracted to", dest)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
