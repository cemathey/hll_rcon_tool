from rcon import blacklist


def test_delete_blacklist_queries_with_an_int_id(monkeypatch):
    """psycopg 3 refuses to compare a string id to an integer column."""
    seen = []
    monkeypatch.setattr(blacklist, "get_blacklist", lambda sess, id_: seen.append(id_))

    assert blacklist.delete_blacklist("5") is False
    assert seen == [5]
