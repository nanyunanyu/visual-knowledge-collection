import errno

import pytest

from app.infrastructure import images


class _Transaction:
    def __init__(self):
        self.cleanup = []

    def on_rollback(self, callback):
        self.cleanup.append(callback)

    def rollback(self):
        for callback in reversed(self.cleanup):
            callback()
        self.cleanup.clear()


def test_store_publishes_file_and_removes_it_on_rollback(tmp_path):
    path = tmp_path / "kept.png"
    transaction = _Transaction()

    images.store(transaction, path, b"png-bytes")

    assert path.read_bytes() == b"png-bytes"
    assert list(tmp_path.glob(".image-*")) == []
    transaction.rollback()
    assert not path.exists()


def test_store_renames_when_hard_link_is_unsupported(tmp_path, monkeypatch):
    path = tmp_path / "kept.png"

    def deny_link(source, destination):
        raise OSError(errno.ENOTSUP, "Operation not supported", destination)

    monkeypatch.setattr(images.os, "link", deny_link)
    transaction = _Transaction()

    images.store(transaction, path, b"png-bytes")

    assert path.read_bytes() == b"png-bytes"
    assert list(tmp_path.glob(".image-*")) == []
    transaction.rollback()
    assert not path.exists()


def test_store_does_not_replace_an_existing_file(tmp_path, monkeypatch):
    path = tmp_path / "kept.png"
    path.write_bytes(b"original")

    def deny_link(source, destination):
        raise FileExistsError(errno.EEXIST, "File exists", destination)

    monkeypatch.setattr(images.os, "link", deny_link)
    transaction = _Transaction()

    with pytest.raises(FileExistsError):
        images.store(transaction, path, b"replacement")

    assert path.read_bytes() == b"original"
    assert list(tmp_path.glob(".image-*")) == []
