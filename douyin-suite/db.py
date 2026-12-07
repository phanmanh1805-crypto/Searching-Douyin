"""Khởi tạo douyin_data.db và các hàm đọc/ghi SQLite."""
import sqlite3
import threading
import time

import config

_write_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS trends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    keyword TEXT,
    hot_value INTEGER,
    rank INTEGER,
    scanned_at TEXT
);

CREATE TABLE IF NOT EXISTS downloaded_videos (
    video_id TEXT PRIMARY KEY,
    channel_id TEXT,
    author TEXT,
    file_path TEXT,
    downloaded_at TEXT
);

CREATE TABLE IF NOT EXISTS video_scripts (
    video_id TEXT PRIMARY KEY,
    keyword TEXT,
    author TEXT,
    likes INTEGER,
    "desc" TEXT,
    transcript_zh TEXT,
    hook_vi TEXT,
    main_content_vi TEXT,
    cta_vi TEXT,
    created_at TEXT
);
"""


def now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """Tạo file DB, bật chế độ WAL hỗ trợ đa luồng và tạo 3 bảng nếu chưa tồn tại."""
    with _write_lock:
        with get_connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.executescript(SCHEMA)
        conn.close()


# ---------------------------------------------------------------------------
# Bảng trends
# ---------------------------------------------------------------------------
def get_latest_scan_time() -> str | None:
    with get_connection() as conn:
        row = conn.execute("SELECT MAX(scanned_at) AS t FROM trends").fetchone()
    conn.close()
    return row["t"] if row and row["t"] else None


def get_latest_trends() -> dict:
    """Trả về {keyword: {"hot_value": int, "rank": int}} của lần quét gần nhất."""
    latest = get_latest_scan_time()
    if latest is None:
        return {}
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT keyword, hot_value, rank FROM trends WHERE scanned_at = ?", (latest,)
        ).fetchall()
    conn.close()
    return {r["keyword"]: {"hot_value": int(r["hot_value"] or 0), "rank": int(r["rank"] or 0)} for r in rows}


def save_trends(trends: list[dict], scanned_at: str) -> int:
    """Lưu 1 lần quét. Mỗi phần tử: {"keyword", "hot_value", "rank"}."""
    rows = [
        (str(t.get("keyword", "")), int(t.get("hot_value", 0) or 0), int(t.get("rank", 0) or 0), scanned_at)
        for t in trends
        if t.get("keyword")
    ]
    with _write_lock:
        with get_connection() as conn:
            conn.executemany(
                "INSERT INTO trends (keyword, hot_value, rank, scanned_at) VALUES (?, ?, ?, ?)", rows
            )
        conn.close()
    return len(rows)


# ---------------------------------------------------------------------------
# Bảng downloaded_videos
# ---------------------------------------------------------------------------
def is_video_downloaded(video_id: str) -> bool:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM downloaded_videos WHERE video_id = ?", (video_id,)
        ).fetchone()
    conn.close()
    return row is not None


def get_downloaded_ids(channel_id: str) -> set:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT video_id FROM downloaded_videos WHERE channel_id = ?", (channel_id,)
        ).fetchall()
    conn.close()
    return {r["video_id"] for r in rows}


def save_downloaded_video(video_id: str, channel_id: str, author: str, file_path: str) -> None:
    with _write_lock:
        with get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO downloaded_videos (video_id, channel_id, author, file_path, downloaded_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (video_id, channel_id, author, file_path, now_str()),
            )
        conn.close()


# ---------------------------------------------------------------------------
# Bảng video_scripts
# ---------------------------------------------------------------------------
def get_video_script(video_id: str) -> dict | None:
    """Lấy kết quả phân tích cũ (nếu có) để tiết kiệm quota Gemini."""
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM video_scripts WHERE video_id = ?", (video_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def save_video_script(video: dict, keyword: str, analysis: dict) -> dict:
    """Lưu kết quả Gemini. Trả về bản ghi vừa lưu dạng dict."""
    record = {
        "video_id": str(video.get("video_id", "")),
        "keyword": keyword,
        "author": str(video.get("author", "")),
        "likes": int(video.get("likes", 0) or 0),
        "desc": str(video.get("desc", "")),
        "transcript_zh": analysis.get("transcript_zh", ""),
        "hook_vi": analysis.get("hook_vi", ""),
        "main_content_vi": analysis.get("main_content_vi", ""),
        "cta_vi": analysis.get("cta_vi", ""),
        "created_at": now_str(),
    }
    with _write_lock:
        with get_connection() as conn:
            conn.execute(
                'INSERT OR REPLACE INTO video_scripts (video_id, keyword, author, likes, "desc", '
                "transcript_zh, hook_vi, main_content_vi, cta_vi, created_at) "
                "VALUES (:video_id, :keyword, :author, :likes, :desc, :transcript_zh, :hook_vi, "
                ":main_content_vi, :cta_vi, :created_at)",
                record,
            )
        conn.close()
    return record


def get_script_keywords() -> list[dict]:
    """Danh sách các từ khóa đã lưu trong kho kịch bản kèm số lượng video."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT keyword, COUNT(*) AS cnt, MAX(created_at) AS latest "
            "FROM video_scripts GROUP BY keyword ORDER BY latest DESC"
        ).fetchall()
    conn.close()
    return [{"keyword": r["keyword"] or "(lẻ)", "count": int(r["cnt"])} for r in rows]


def query_video_scripts(
    search_text: str = "",
    keyword_filter: str = "",
    sort_by: str = "created_desc",
    limit: int = 300,
) -> list[dict]:
    """Tìm kiếm và lọc kho kịch bản đã lưu trong SQLite."""
    clauses = []
    params: list = []
    kw = (keyword_filter or "").strip()
    if kw:
        clauses.append("keyword = ?")
        params.append(kw)
    q = (search_text or "").strip()
    if q:
        like = f"%{q}%"
        clauses.append(
            '(video_id LIKE ? OR keyword LIKE ? OR author LIKE ? OR "desc" LIKE ? '
            "OR transcript_zh LIKE ? OR hook_vi LIKE ? OR main_content_vi LIKE ? OR cta_vi LIKE ?)"
        )
        params.extend([like] * 8)

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    order_map = {
        "likes_desc": "likes DESC, created_at DESC",
        "created_asc": "created_at ASC",
        "created_desc": "created_at DESC",
    }
    order_sql = order_map.get(sort_by, "created_at DESC")
    safe_limit = max(1, min(2000, int(limit or 300)))
    sql = f"SELECT * FROM video_scripts {where_sql} ORDER BY {order_sql} LIMIT ?"
    params.append(safe_limit)

    with get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]

