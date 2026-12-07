"""SQLite: опубликованные посты и дедупликация."""

import sqlite3
from contextlib import closing
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_key TEXT NOT NULL,
    source_url TEXT,
    title TEXT NOT NULL,
    vk_post_id INTEGER,
    publish_date INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    status TEXT NOT NULL DEFAULT 'scheduled'
);
CREATE INDEX IF NOT EXISTS idx_posts_group ON posts(group_key);
CREATE UNIQUE INDEX IF NOT EXISTS idx_posts_group_url
    ON posts(group_key, source_url) WHERE source_url IS NOT NULL;
CREATE TABLE IF NOT EXISTS used_topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_key TEXT NOT NULL,
    topic_id TEXT NOT NULL,
    used_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_topics_group ON used_topics(group_key, topic_id);
CREATE TABLE IF NOT EXISTS browser_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_key TEXT NOT NULL,
    text TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    image_path TEXT,
    publish_date INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending_browser',  -- pending_browser | scheduled | failed | expired
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    vk_post_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bq_status ON browser_queue(status);
CREATE INDEX IF NOT EXISTS idx_bq_hash ON browser_queue(text_hash);
"""


def _connect(db_path: Path | str) -> sqlite3.Connection:
    return sqlite3.connect(str(db_path))


def init_db(db_path: Path | str) -> None:
    if str(db_path) != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with closing(_connect(db_path)) as conn:
        conn.executescript(SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
        if "status" not in cols:  # база создана до этапа 8
            conn.execute("ALTER TABLE posts ADD COLUMN status TEXT NOT NULL DEFAULT 'scheduled'")
        conn.commit()


def is_duplicate(
    db_path: Path | str,
    group_key: str,
    source_url: str | None = None,
    title: str | None = None,
    threshold: int = 85,
) -> bool:
    """Дубликат, если тот же URL уже был в группе или заголовок очень похож на прежний."""
    with closing(_connect(db_path)) as conn:
        if source_url:
            row = conn.execute(
                "SELECT 1 FROM posts WHERE group_key=? AND source_url=?", (group_key, source_url)
            ).fetchone()
            if row:
                return True
        if title:
            from rapidfuzz import fuzz

            rows = conn.execute("SELECT title FROM posts WHERE group_key=?", (group_key,)).fetchall()
            return any(fuzz.token_set_ratio(title, r[0]) >= threshold for r in rows)
    return False


def save_post(
    db_path: Path | str,
    group_key: str,
    title: str,
    source_url: str | None = None,
    vk_post_id: int | None = None,
    publish_date: int | None = None,
    status: str = "scheduled",
) -> int:
    with closing(_connect(db_path)) as conn:
        if vk_post_id is not None:
            existing = conn.execute("SELECT id FROM posts WHERE group_key=? AND vk_post_id=?",
                                    (group_key, vk_post_id)).fetchone()
            if existing:
                return existing[0]
        cur = conn.execute(
            "INSERT INTO posts (group_key, source_url, title, vk_post_id, publish_date, status)"
            " VALUES (?,?,?,?,?,?)",
            (group_key, source_url, title, vk_post_id, publish_date, status),
        )
        conn.commit()
        return cur.lastrowid


def planned_dates(db_path: Path | str, group_key: str, *, scheduled_only: bool = False) -> list[int]:
    """Слоты уже подготовленных/отправленных записей; expired/failed не занимают слот."""
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT publish_date FROM posts WHERE group_key=? AND publish_date IS NOT NULL"
            + (" AND status='scheduled'" if scheduled_only else
             " AND status IN ('ready','scheduled','pending_browser')"), (group_key,)
        ).fetchall()
    return [r[0] for r in rows]


def recent_posts(
    db_path: Path | str, group_key: str, days: int | None = 14
) -> list[tuple[str | None, str]]:
    """(source_url, title) постов группы за последние `days` дней."""
    with closing(_connect(db_path)) as conn:
        sql = "SELECT source_url, title FROM posts WHERE group_key=?"
        args = (group_key,) if days is None else (group_key, f"-{int(days)} days")
        if days is not None:
            sql += " AND created_at >= datetime('now', ?)"
        rows = conn.execute(sql, args).fetchall()
    return [(r[0], r[1]) for r in rows]


def used_topic_ids(db_path: Path | str, group_key: str, days: int = 30) -> dict[str, str]:
    """topic_id -> время последнего использования за `days` дней."""
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT topic_id, MAX(used_at) FROM used_topics"
            " WHERE group_key=? AND used_at >= datetime('now', ?) GROUP BY topic_id",
            (group_key, f"-{int(days)} days"),
        ).fetchall()
    return {r[0]: r[1] for r in rows}


def all_topic_last_used(db_path: Path | str, group_key: str) -> dict[str, str]:
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT topic_id, MAX(used_at) FROM used_topics WHERE group_key=? GROUP BY topic_id",
            (group_key,),
        ).fetchall()
    return {r[0]: r[1] for r in rows}


def mark_topic_used(db_path: Path | str, group_key: str, topic_id: str) -> None:
    with closing(_connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO used_topics (group_key, topic_id) VALUES (?,?)", (group_key, topic_id)
        )
        conn.commit()


def get_post_by_vk(db_path: Path | str, group_key: str, vk_post_id: int) -> dict | None:
    """Запись о посте в отложке ВК: {id, title, source_url, publish_date, status} или None."""
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT id, title, source_url, publish_date, status FROM posts"
            " WHERE group_key=? AND vk_post_id=? ORDER BY id DESC LIMIT 1",
            (group_key, vk_post_id),
        ).fetchone()
    if not row:
        return None
    return dict(zip(("id", "title", "source_url", "publish_date", "status"), row, strict=True))


def set_post_status(db_path: Path | str, group_key: str, vk_post_id: int, status: str) -> int:
    """Меняет статус (scheduled | deleted | replaced). Возвращает число обновлённых строк."""
    with closing(_connect(db_path)) as conn:
        cur = conn.execute(
            "UPDATE posts SET status=? WHERE group_key=? AND vk_post_id=?",
            (status, group_key, vk_post_id),
        )
        conn.commit()
        return cur.rowcount


# ---- очередь браузерного публикатора ----
def text_hash(group_key: str, text: str) -> str:
    import hashlib

    return hashlib.sha1(f"{group_key}\n{text.strip()}".encode()).hexdigest()


def queue_add(db_path: Path | str, group_key: str, text: str, image_path: str | None,
              publish_date: int) -> dict:
    """Ставит пост в очередь. Тот же текст в той же группе (не failed/expired) — возвращает прежнюю
    строку, а не новую: так повтор прогона не создаёт дублей."""
    h = text_hash(group_key, text)
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT id FROM browser_queue WHERE text_hash=? AND status IN ('pending_browser','scheduled')"
            " ORDER BY id DESC LIMIT 1", (h,)).fetchone()
        if row:
            return queue_get(db_path, row[0])
        cur = conn.execute(
            "INSERT INTO browser_queue (group_key, text, text_hash, image_path, publish_date)"
            " VALUES (?,?,?,?,?)", (group_key, text, h, image_path, publish_date))
        conn.commit()
        qid = cur.lastrowid
    return queue_get(db_path, qid)


_QCOLS = ("id", "group_key", "text", "text_hash", "image_path", "publish_date", "status",
          "attempts", "last_error", "vk_post_id")


def queue_get(db_path: Path | str, qid: int) -> dict:
    with closing(_connect(db_path)) as conn:
        row = conn.execute(f"SELECT {', '.join(_QCOLS)} FROM browser_queue WHERE id=?", (qid,)).fetchone()
    return dict(zip(_QCOLS, row, strict=True))


def queue_pending(db_path: Path | str) -> list[dict]:
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(f"SELECT {', '.join(_QCOLS)} FROM browser_queue"
                            " WHERE status='pending_browser' ORDER BY publish_date, id").fetchall()
    return [dict(zip(_QCOLS, r, strict=True)) for r in rows]


def queue_update(db_path: Path | str, qid: int, *, status: str | None = None,
                 error: str | None = None, vk_post_id: int | None = None,
                 attempt: bool = False) -> None:
    sets, args = [], []
    if status is not None:
        sets.append("status=?"); args.append(status)
    if error is not None:
        sets.append("last_error=?"); args.append(error[:500])
    if vk_post_id is not None:
        sets.append("vk_post_id=?"); args.append(vk_post_id)
    if attempt:
        sets.append("attempts=attempts+1")
    if not sets:
        return
    with closing(_connect(db_path)) as conn:
        conn.execute(f"UPDATE browser_queue SET {', '.join(sets)} WHERE id=?", (*args, qid))
        conn.commit()


def set_vk_id_by_slot(db_path: Path | str, group_key: str, publish_date: int, vk_post_id: int) -> None:
    """После успешной отправки из очереди дописывает id записи в posts (там он был NULL)."""
    with closing(_connect(db_path)) as conn:
        conn.execute("UPDATE posts SET vk_post_id=? WHERE group_key=? AND publish_date=?"
                     " AND vk_post_id IS NULL", (vk_post_id, group_key, publish_date))
        conn.commit()
