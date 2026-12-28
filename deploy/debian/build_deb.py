#!/usr/bin/env python3
"""Build the independently versioned MVArtwork Debian package."""
import argparse
import hashlib
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
FILES = {"mvartwork/__init__.py", "mvartwork/__main__.py", "mvartwork/service.py",
         "mvartwork/backup.py", "deploy/install.py", "README.md"}


def put(root, name, data, mode=0o644):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)
    path.chmod(mode)


def build(version, api_min, archive, expected, output):
    for number in (version, api_min):
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", number):
            raise ValueError("Exact Stable version required")
    if archive.name != f"mvartwork-{version}.tar.gz":
        raise ValueError("Incorrect artifact name")
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or hashlib.sha256(archive.read_bytes()).hexdigest() != expected:
        raise ValueError("Exact verified artwork archive SHA256 required")
    with tempfile.TemporaryDirectory(prefix="mv-artwork-deb-") as temp:
        root = Path(temp) / "root"
        app = root / "opt/mvartwork/current"
        app.mkdir(parents=True)
        with tarfile.open(archive, "r:gz") as source:
            members = source.getmembers()
            if len(members) != len(FILES) or {m.name for m in members} != FILES:
                raise ValueError("Unexpected or incomplete artwork archive")
            for member in members:
                if not member.isfile() or member.size > 500000:
                    raise ValueError("Unsafe artwork archive")
            for member in members:
                if member.name == "deploy/install.py":
                    continue  # native updater is excluded from the Debian installation
                path = app / member.name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(source.extractfile(member).read())
                path.chmod(0o644)
        if f"__version__ = '{version}'" not in (app / "mvartwork/__init__.py").read_text():
            raise ValueError("Native artwork version mismatch")
        put(root, "opt/mvartwork/.mv-debian-package", "mvartwork\n")
        put(root, "usr/lib/systemd/system/mvartwork.service", (HERE / "mvartwork.service").read_text())
        put(root, "usr/lib/mvartwork/ensure_token.py", (HERE / "ensure_token.py").read_text(), 0o755)
        for script in ("preinst", "postinst", "prerm", "postrm"):
            put(root, "DEBIAN/" + script, (HERE / script).read_text(), 0o755)
        put(root, "usr/share/doc/mvartwork/README.Debian", (HERE / "README.Debian").read_text())
        put(root, "usr/share/doc/mvartwork/copyright",
            "MVArtwork; official upstream project: https://github.com/zemerdon/mvartwork\n"
            "See upstream README and corresponding source.\n")
        put(root, "DEBIAN/control", f"""Package: mvartwork
Version: {version}
Architecture: all
Maintainer: Media Vision maintainers
Section: video
Priority: optional
Depends: media-vision-api (>= {api_min}), python3, ca-certificates, init-system-helpers
Homepage: https://github.com/zemerdon/mvartwork
Description: Optional Media Vision artwork cache for Debian 13
 Independent artwork service using the local Media Vision API for administration.
""")
        output.mkdir(parents=True, exist_ok=True)
        path = output / f"mvartwork_{version}_all.deb"
        if path.exists():
            raise FileExistsError(path)
        for d in [root, *[p for p in root.rglob("*") if p.is_dir()]]:
            d.chmod(0o755)
        subprocess.run(["dpkg-deb", "--root-owner-group", "-Zgzip", "-z6",
                        "--build", str(root), str(path)], check=True)
        return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", required=True)
    ap.add_argument("--api-min", required=True)
    ap.add_argument("--archive", type=Path, required=True)
    ap.add_argument("--sha256", required=True)
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    print(build(args.version, args.api_min, args.archive, args.sha256, args.output))


if __name__ == "__main__":
    main()
