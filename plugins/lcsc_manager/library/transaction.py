"""Publish a converted part only after all of its files are ready."""
from contextlib import contextmanager, ExitStack
import hashlib
import os
from pathlib import Path
import shutil
import tempfile


@contextmanager
def library_lock(base):
    """Serialize cooperating local KiCad processes, including shared projects."""
    key = hashlib.sha256(os.fsencode(os.path.normcase(base.resolve()))).hexdigest()
    path = Path(tempfile.gettempdir()) / f"lcsc-manager-{key}.lock"
    # Keep the lock file so waiters always lock the same inode.
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield  # closing releases the lock, also after a crash


def publish(files):
    """Prepare replacements on each destination volume and undo a failed write."""
    prepared = []
    keep = set()

    def cleanup(folder):
        if folder not in keep:
            shutil.rmtree(folder, ignore_errors=True)

    with ExitStack() as stack:
        for source, target in files:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                raise OSError(f"Refusing to replace a symbolic link: {target}")
            folder = Path(tempfile.mkdtemp(dir=target.parent, prefix=".lcsc-"))
            stack.callback(cleanup, folder)
            new = folder / "new"
            shutil.copyfile(source, new)
            old = None
            if target.exists():
                old = folder / "original"
                shutil.copy2(target, old)
                shutil.copymode(target, new)
            prepared.append((target, new, old))

        written = []
        try:
            for target, new, old in prepared:
                os.replace(new, target)
                written.append((target, old))
        except BaseException as error:
            failures = []
            for target, old in reversed(written):
                try:
                    if old is None:
                        target.unlink()
                    else:
                        os.replace(old, target)
                except OSError as exc:
                    if old:
                        keep.add(old.parent)
                    failures.append(f"{target}: {exc} (backup: {old})")
            if failures:
                raise OSError(f"{error}. Rollback incomplete: {failures}") from error
            raise
