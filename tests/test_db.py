from app.db import init_db, is_duplicate, save_post


def test_dedup_by_url_and_title(tmp_path):
    db = tmp_path / "t.db"
    init_db(db)
    assert not is_duplicate(db, "it-news", "http://a/1", "Вышел новый iPhone")
    save_post(db, "it-news", "Вышел новый iPhone", "http://a/1", vk_post_id=5, publish_date=1)
    assert is_duplicate(db, "it-news", source_url="http://a/1")
    assert is_duplicate(db, "it-news", title="Вышел новый iPhone!")
    assert not is_duplicate(db, "cars", "http://a/1", "Вышел новый iPhone")
    assert not is_duplicate(db, "it-news", "http://a/2", "Совсем другая тема про ядерный синтез")


def test_init_idempotent(tmp_path):
    db = tmp_path / "sub" / "t.db"
    init_db(db)
    init_db(db)
