"""Run the isolated test SSH daemon as the invoking non-root OS account."""

import ctypes
import os
from pathlib import Path
import sys


def main():
    uid, gid, *command = sys.argv[1:]
    ready_r, ready_w = os.pipe()
    mapped_r, mapped_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(ready_r)
        os.close(mapped_w)
        # The enclosing test namespace maps the real user to root. A nested
        # user namespace lets sshd see its real non-root local login account.
        if ctypes.CDLL(None).unshare(0x10000000) != 0:  # CLONE_NEWUSER
            os._exit(99)
        os.write(ready_w, b"1")
        os.close(ready_w)
        if not os.read(mapped_r, 1):
            os._exit(98)
        os.close(mapped_r)
        os.execvp(command[0], command)
    os.close(ready_w)
    os.close(mapped_r)
    try:
        if os.read(ready_r, 1):
            for name, value in (("uid_map", uid), ("gid_map", gid)):
                (Path("/proc") / str(pid) / name).write_text(value + " 0 1\n")
            os.write(mapped_w, b"1")
    finally:
        os.close(mapped_w)
        os.close(ready_r)
    _, status = os.waitpid(pid, 0)
    return os.WEXITSTATUS(status) if os.WIFEXITED(status) else 1


if __name__ == "__main__":
    sys.exit(main())
