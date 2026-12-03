import os

import pytest

import app.g2_object_store_config as g2_config
from app.g2_object_store_config import (
    G2_OBJECT_STORE_ROOT_ENV,
    create_existing_g2_object_store,
    diagnose_g2_object_store_root,
)


def test_unconfigured_root_is_blocked_without_path(monkeypatch):
    monkeypatch.delenv(G2_OBJECT_STORE_ROOT_ENV, raising=False)

    result = diagnose_g2_object_store_root()

    assert result.configured is False
    assert result.ready is False
    assert result.path is None
    assert result.reason == "setting is not configured"


def test_relative_root_is_blocked(tmp_path):
    result = diagnose_g2_object_store_root("relative/store")

    assert result.configured is True
    assert result.absolute is False
    assert result.ready is False
    assert result.reason == "configured path is not absolute"


def test_missing_root_is_blocked_and_not_created(tmp_path):
    missing = tmp_path / "must-not-be-created"

    result = diagnose_g2_object_store_root(str(missing))

    assert result.exists is False
    assert result.ready is False
    assert not missing.exists()


def test_symlink_root_is_blocked_without_following_it(tmp_path):
    target = tmp_path / "existing"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)

    result = diagnose_g2_object_store_root(str(link))

    assert result.exists is True
    assert result.symlink is True
    assert result.directory is False
    assert result.ready is False
    assert list(target.iterdir()) == []


def test_regular_directory_root_is_ready_and_unchanged(tmp_path):
    root = tmp_path / "existing"
    root.mkdir()
    before = set(root.iterdir())

    result = diagnose_g2_object_store_root(str(root))

    assert result.configured is True
    assert result.absolute is True
    assert result.exists is True
    assert result.directory is True
    assert result.symlink is False
    assert result.readable is True
    assert result.writable is True
    assert result.ready is True
    assert set(root.iterdir()) == before


def test_permission_mismatch_is_blocked_without_probe_file(tmp_path, monkeypatch):
    root = tmp_path / "existing"
    root.mkdir()
    real_access = os.access

    def deny_write(path, mode, **kwargs):
        if os.fspath(path) == os.fspath(root) and mode & os.W_OK:
            return False
        return real_access(path, mode, **kwargs)

    monkeypatch.setattr(g2_config.os, "access", deny_write)

    result = diagnose_g2_object_store_root(str(root))

    assert result.readable is True
    assert result.writable is False
    assert result.ready is False
    assert result.reason == "configured directory is not writable/searchable"
    assert list(root.iterdir()) == []


def test_environment_setting_is_used_and_not_defaulted(tmp_path, monkeypatch):
    root = tmp_path / "provided"
    root.mkdir()
    monkeypatch.setenv(G2_OBJECT_STORE_ROOT_ENV, str(root))

    result = diagnose_g2_object_store_root()

    assert result.ready is True
    assert result.path == root


def test_store_factory_is_fail_closed_and_constructs_only_valid_existing_root(tmp_path):
    missing = tmp_path / "not-created"
    blocked = diagnose_g2_object_store_root(str(missing))

    with pytest.raises(RuntimeError, match="does not exist"):
        create_existing_g2_object_store(blocked)
    assert not missing.exists()

    root = tmp_path / "existing"
    root.mkdir()
    ready = diagnose_g2_object_store_root(str(root))
    store = create_existing_g2_object_store(ready)

    assert store.root == root
    assert list(root.iterdir()) == []
