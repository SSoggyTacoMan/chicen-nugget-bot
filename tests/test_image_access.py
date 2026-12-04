from types import SimpleNamespace

from bot import image_access
from bot.db import Database


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "images.db"))
    db.init()
    return db


def _settings(ids=(), allowed=None) -> SimpleNamespace:
    allowed_set = set(ids if allowed is None else allowed)
    return SimpleNamespace(
        image_user_ids=frozenset(ids),
        image_allowed=lambda user_id: user_id in allowed_set,
    )


def test_extra_users_come_from_the_kv_list(tmp_path):
    db = _db(tmp_path)
    assert image_access.extra(None) == set()
    assert image_access.extra(db) == set()

    db.kv_set(image_access.KEY, " U1, U2 ,,U1 ")
    assert image_access.extra(db) == {"U1", "U2"}


def test_all_users_unions_env_and_runtime_lists(tmp_path):
    db = _db(tmp_path)
    db.kv_set(image_access.KEY, "U2,U3")
    assert image_access.all_users(_settings(ids={"U1"}), db) == {"U1", "U2", "U3"}


def test_can_generate_checks_env_then_runtime_list(tmp_path):
    db = _db(tmp_path)
    settings = _settings(ids={"U1"})
    assert image_access.can_generate(settings, db, "U1") is True
    assert image_access.can_generate(settings, db, "U2") is False

    image_access.add(db, "U2")
    assert image_access.can_generate(settings, db, "U2") is True
    assert image_access.can_generate(settings, db, None) is False


def test_add_and_remove_roundtrip_through_kv(tmp_path):
    db = _db(tmp_path)
    assert image_access.add(db, "U2") == {"U2"}
    assert image_access.add(db, "U1") == {"U1", "U2"}
    assert image_access.extra(db) == {"U1", "U2"}
    assert image_access.remove(db, "U1") == {"U2"}
    assert image_access.remove(db, "missing") == {"U2"}
    assert image_access.extra(db) == {"U2"}
