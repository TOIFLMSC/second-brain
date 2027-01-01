"""Reuse one successful development check in this worktree. Never used for release."""

import argparse
import hashlib
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from tools import check_public


@contextmanager
def locked_stamp(path):
    # OS locks are released on exit, including after an interrupted scan.
    if path.is_symlink():
        raise ValueError("unexpected stamp link")
    with path.open("a+b") as stamp:
        if os.fstat(stamp.fileno()).st_nlink != 1:
            raise ValueError("unexpected shared stamp")
        stamp.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stamp.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(stamp, fcntl.LOCK_EX)
        yield stamp


def snapshot(base):
    git = check_public.git
    tip = git("rev-parse", "--verify", "HEAD").strip()
    ancestor = git("rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip()
    git("merge-base", "--is-ancestor", ancestor.decode(), tip.decode())
    digest = hashlib.sha256()
    for data in (
        Path(__file__).read_bytes(), Path(check_public.__file__).read_bytes(),
        sys.version.encode(), tip, ancestor,
        git("rev-list", tip.decode(), "^" + ancestor.decode()),
        git("ls-files", "--stage", "-z"),
        git("for-each-ref", "--format=%(refname) %(objectname)", "refs/replace/"),
        repr(os.getenv("GIT_NO_REPLACE_OBJECTS")).encode(),
    ):
        digest.update(len(data).to_bytes(8))
        digest.update(data)
    return ancestor.decode(), digest.digest()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", help="confirmed published ancestor")
    args = parser.parse_args(argv)
    try:
        if not args.base or "GIT_REPLACE_REF_BASE" in os.environ:
            raise ValueError("unsupported daily cache inputs")
        directory = Path(os.fsdecode(check_public.git("rev-parse", "--absolute-git-dir").rstrip(b"\n")))
        with locked_stamp(directory / "public-daily-v1") as stamp:
            ancestor, key = snapshot(args.base)
            if stamp.read(33) == key:
                print("Reused successful daily check for unchanged index and history.")
                return 0
            stamp.seek(0)
            stamp.truncate()
            status = check_public.main(["--daily", ancestor])
            if status:
                return status
            if snapshot(args.base)[1] != key:
                print("Inputs changed during check. Run again.")
                return 2
            stamp.write(key)
            return 0
    except (OSError, subprocess.CalledProcessError, ValueError):
        print("Cannot verify daily inputs or acquire lock. Run check_public.py --daily directly.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
