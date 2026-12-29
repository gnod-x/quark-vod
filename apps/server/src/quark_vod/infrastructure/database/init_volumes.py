"""Prepare only the two named volume roots used by the bundled Compose file."""

from contextlib import ExitStack
import os
import stat
import sys


VOLUMES = (("/init/openlist", 1001), ("/init/cinema", 10001))


def prepare(volumes):
    """Validate both directories before changing any ownership, never recurse."""
    with ExitStack() as stack:
        pending = []
        for path, uid in volumes:
            info = os.stat(path, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"{path} must be a directory")
            if stat.S_IMODE(info.st_mode) & 0o700 != 0o700:
                raise ValueError(f"{path} requires owner read, write and search permissions")
            if info.st_uid == uid:
                continue
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            if info.st_uid != 0 or not os.path.samestat(info, os.fstat(fd)) or os.listdir(fd):
                raise ValueError(f"{path} needs review: expected UID {uid}. Existing files were preserved.")
            pending.append((fd, uid))
        for fd, uid in pending:
            if os.listdir(fd):
                raise ValueError("Volume changed during initialization")
            os.fchown(fd, uid, uid)


def main():
    try:
        prepare(VOLUMES)
    except (OSError, ValueError) as error:
        sys.exit(f"Volume initialization stopped: {error}. See docs/quickstart.md")


if __name__ == "__main__":
    main()
