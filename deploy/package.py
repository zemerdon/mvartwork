#!/usr/bin/env python3
"""Deterministic versioned addon bundle builder; does not publish releases."""
from pathlib import Path
import gzip
import hashlib
import io
import json
import tarfile
import argparse
import subprocess
root = Path(__file__).resolve().parents[1]
paths = [Path("mvartwork/__init__.py"),Path("mvartwork/__main__.py"),
         Path("mvartwork/service.py"),Path("mvartwork/backup.py"),Path("deploy/install.py"),Path("README.md")]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("output", nargs="?", type=Path, default=root/"dist")
parser.add_argument("--deb", type=Path, help="Exact tested Debian release asset")
args = parser.parse_args()
out = args.output
if args.deb is not None:
    if args.deb.name != "mvartwork_0.3.2_all.deb" or not args.deb.is_file() or args.deb.is_symlink():
        raise ValueError("Missing or unsafe MVArtwork Debian asset")
    for field, expected in (("Package", "mvartwork"), ("Version", "0.3.2"), ("Architecture", "all")):
        actual = subprocess.check_output(["dpkg-deb", "-f", str(args.deb), field], text=True).strip()
        if actual != expected:
            raise ValueError("Debian artifact identity mismatch: " + field)
out.mkdir(parents=True,exist_ok=True)
bundle=out/"mvartwork-0.3.2.tar.gz"
with bundle.open("wb") as raw, gzip.GzipFile(fileobj=raw,mode="wb",mtime=0,filename="") as gz:
    with tarfile.open(fileobj=gz,mode="w") as tar:
        for rel in paths:
            source = rel
            data=(root/source).read_bytes()
            info=tarfile.TarInfo(rel.as_posix())
            info.size=len(data);info.mtime=0;info.mode=0o644
            info.uid=info.gid=0;info.uname=info.gname=""
            tar.addfile(info,io.BytesIO(data))
digest=hashlib.sha256(bundle.read_bytes()).hexdigest()
manifest={"name":"mvartwork","version":"0.3.2","file":bundle.name,
          "sha256":digest,"size":bundle.stat().st_size,
          "release":True}
if args.deb is not None:
    manifest["debian"] = {"file": args.deb.name, "sha256": hashlib.sha256(args.deb.read_bytes()).hexdigest(),
                          "size": args.deb.stat().st_size, "architecture": "all"}
(out/"mvartwork-manifest.json").write_text(json.dumps(manifest,indent=2)+"\n")
print("Local-only addon bundle:",bundle.name,"SHA256:",digest)
