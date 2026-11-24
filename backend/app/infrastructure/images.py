"""Atomic writes to the workbench's shared image directory."""
import errno
import os
import tempfile

# SMB clients on macOS reject hard links. A rename inside the destination directory stays atomic.
_LINK_UNSUPPORTED = {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM, errno.ENOSYS}


def store(transaction, path, blob):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".image-")
    published = False
    linked = False
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(blob)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
            linked = True
        except OSError as exc:
            if exc.errno not in _LINK_UNSUPPORTED:
                raise
            os.replace(temporary, path)
        published = True
        transaction.on_rollback(lambda: path.unlink(missing_ok=True))
    finally:
        if linked or not published:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
