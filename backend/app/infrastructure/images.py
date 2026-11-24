"""Atomic writes to the workbench's shared image directory."""
import os
import tempfile


def store(transaction, path, blob):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".image-")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(blob)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
        transaction.on_rollback(lambda: path.unlink(missing_ok=True))
    finally:
        os.unlink(temporary)
