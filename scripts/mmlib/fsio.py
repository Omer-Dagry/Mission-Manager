"""UTF-8 file I/O: atomic writes, no-overwrite moves, lock files."""
import json
import os
import tempfile
import time
from pathlib import Path

from .out import MMError


def read_text(path):
    return Path(path).read_text(encoding="utf-8", errors="replace")


def _replace(src, dst):
    # Windows: os.replace fails while another process has the target open; retry briefly.
    for attempt in range(5):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.2)


def write_atomic(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        _replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_json(path):
    return json.loads(read_text(path))


def dump_json(path, data):
    write_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def free_name(dst):
    """dst, or dst with .1/.2/... before the suffix if taken."""
    dst = Path(dst)
    final, i = dst, 1
    while final.exists():
        final = dst.with_name(f"{dst.stem}.{i}{dst.suffix}")
        i += 1
    return final


def move(src, dst):
    """Move a file without ever overwriting. Returns the final path."""
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    final = free_name(dst)
    _replace(src, final)
    return final


def move_tree(src_dir, dst_dir):
    """Move every file under src_dir into dst_dir (merging), then drop empty dirs. Returns file count."""
    src_dir, dst_dir = Path(src_dir), Path(dst_dir)
    if not src_dir.is_dir():
        return 0
    count = 0
    for f in sorted(p for p in src_dir.rglob("*") if p.is_file()):
        move(f, dst_dir / f.relative_to(src_dir))
        count += 1
    for d in sorted((p for p in src_dir.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        try:
            d.rmdir()
        except OSError:
            pass
    try:
        src_dir.rmdir()
    except OSError:
        pass
    return count


class FileLock:
    """Exclusive lock via O_EXCL create. Locks older than `stale` seconds are taken over."""

    def __init__(self, path, timeout=15, stale=300):
        self.path, self.timeout, self.stale = Path(path), timeout, stale

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.getpid()} {time.time():.0f}".encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.path) > self.stale:
                        os.unlink(self.path)
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() > deadline:
                    raise MMError(f"lock busy: {self.path.name} (another mm command running?)")
                time.sleep(0.1)

    def __exit__(self, *exc):
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
