"""The database sync setting (D-39): full by default, normal when asked for, anything else refused."""
import pytest

from idlemesh_coord.config import Settings
from idlemesh_coord.store import Store


def _mode(store: Store) -> int:
    return store._db.execute("PRAGMA synchronous").fetchone()[0]


def test_full_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("IDLEMESH_DB_SYNC", raising=False)
    s = Settings(db_path=str(tmp_path / "a.sqlite3"))
    assert s.db_sync == "full"
    assert _mode(Store(s.db_path, s.db_sync)) == 2  # FULL


def test_normal_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("IDLEMESH_DB_SYNC", "normal")
    s = Settings(db_path=str(tmp_path / "b.sqlite3"))
    assert _mode(Store(s.db_path, s.db_sync)) == 1  # NORMAL


def test_unknown_mode_refused(tmp_path):
    with pytest.raises(ValueError, match="full, normal"):
        Store(str(tmp_path / "c.sqlite3"), "off")
