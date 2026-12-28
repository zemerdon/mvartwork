#!/usr/bin/env python3
"""Preserve the Artwork cache and existing loopback API pairing token."""
import os
from pathlib import Path
import pwd
import secrets
import stat

def main():
    account = pwd.getpwnam("media-vision-api")
    uid, gid = account.pw_uid, account.pw_gid
    os.umask(0o077)
    data = Path("/var/lib/mvartwork")
    api_data = Path("/var/lib/media-vision-api")
    for path in (api_data, data):
        if path.is_symlink():
            raise RuntimeError(f"Unsafe data path: {path}")
        if path == data and not path.exists():
            path.mkdir(mode=0o700)
            os.chown(path, uid, gid)
        if not path.is_dir() or path.stat().st_uid != uid or path.stat().st_gid != gid:
            raise RuntimeError(f"Unexpected data directory ownership: {path}")
    token = api_data / "mvartwork-token"
    if token.is_symlink():
        raise RuntimeError("Unsafe existing Artwork token")
    if token.exists():
        st = token.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_mode & 0o077:
            raise RuntimeError("Invalid retained Artwork token permissions")
        return
    fd = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        os.fchown(handle.fileno(), uid, gid)
        handle.write(secrets.token_urlsafe(48) + "\n")
        handle.flush()
        os.fsync(handle.fileno())

if __name__ == "__main__":
    main()
