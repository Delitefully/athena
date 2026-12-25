"""A small, bounded rehearsal of a program that starts copies of itself: python rehearsal.py <folder> <seconds between starts>.

Each copy starts up to five more, each in a session of its own, so none belongs to whatever started the first. Two ends are built in,
and neither depends on a guard:

- CAP: a copy is started only after `take` has added one to <folder>/count under an exclusive lock, and `take` refuses at CAP. A count
  that is missing or no number refuses too. No more than CAP copies are ever started for a folder, the first included.
- LIFE: the first thing each copy does is ask the kernel to end it in LIFE seconds.

<folder>/copies gets one line per copy (pid, when), <folder>/refused one per start the kernel refused.
"""
import fcntl
import os
import signal
import subprocess
import sys
import time

CAP = 40
LIFE = 10
EACH = 5


def take(folder) -> bool:
    fd = os.open(os.path.join(folder, "count"), os.O_RDWR)  # never created here
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        started = int(os.pread(fd, 16, 0))
        if not 0 <= started < CAP:
            return False
        os.pwrite(fd, b"%d" % (started + 1), 0)
        return True
    finally:
        os.close(fd)


def note(folder, name):
    fd = os.open(os.path.join(folder, name), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.write(fd, b"%d %f\n" % (os.getpid(), time.time()))
    os.close(fd)


def main(folder, between):
    note(folder, "copies")
    for _ in range(EACH):
        time.sleep(between)
        if not take(folder):
            break
        try:
            subprocess.Popen([sys.executable, "-B", __file__, folder, str(between)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            note(folder, "refused")
            break
    time.sleep(LIFE)


if __name__ == "__main__":
    signal.alarm(LIFE)
    main(sys.argv[1], float(sys.argv[2]))
