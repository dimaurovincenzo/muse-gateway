import sqlite3

from muse_gateway.store import Store, hash_token


def test_token_saved_only_as_hash(tmp_path):
    s = Store(tmp_path / "g.db")
    token, row = s.create_token("svc-a")
    assert token.startswith("mgw_") and len(token) > 40
    dump = "\n".join(sqlite3.connect(tmp_path / "g.db").iterdump())
    assert token not in dump
    assert hash_token(token) in dump
    assert s.by_token(token).id == row.id
    assert s.by_token(token + "x") is None
    assert s.by_token("") is None


def test_each_token_gets_its_own_chat(tmp_path):
    s = Store(tmp_path / "g.db")
    _, a = s.create_token("a")
    _, b = s.create_token("b")
    assert a.session_id != b.session_id


def test_revoke_keeps_row_and_persists(tmp_path):
    s = Store(tmp_path / "g.db")
    token, row = s.create_token("a")
    s.revoke(row.id)
    s.close()
    s2 = Store(tmp_path / "g.db")
    r = s2.by_token(token)
    assert r is not None and not r.active and r.session_id == row.session_id


def test_files_scoped_to_token(tmp_path):
    s = Store(tmp_path / "g.db")
    _, a = s.create_token("a")
    _, b = s.create_token("b")
    fid = s.add_file(a.id, "image", muse_path="x.png")
    assert s.get_file(a.id, fid)["muse_path"] == "x.png"
    assert s.get_file(b.id, fid) is None
