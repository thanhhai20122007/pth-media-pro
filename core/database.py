import sqlite3
import json
import os
import re
import glob
import time
import shutil
from typing import Dict, List, Optional, Any
from core.config import DB_PATH, DEFAULT_SETTINGS, PROCESSED_DIR, WATERMARKED_DIR, AUDIOS_DIR, PHOTOS_DIR


def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.row_factory = sqlite3.Row
    return conn


def detect_platform(url: str) -> str:
    """Nhận diện nền tảng chính xác từ URL ngay khi thêm tác vụ"""
    u = (url or "").lower()
    if any(k in u for k in ("tiktok.com", "vt.tiktok.com", "vm.tiktok.com")):
        return "tiktok"
    if any(k in u for k in ("douyin.com", "iesdouyin.com")):
        return "douyin"
    if any(k in u for k in ("youtube.com", "youtu.be")):
        return "youtube"
    if any(k in u for k in ("facebook.com", "fb.watch", "fb.com")):
        return "facebook"
    if "instagram.com" in u:
        return "instagram"
    if any(k in u for k in ("threads.net", "threads.com")):
        return "threads"
    if any(k in u for k in ("twitter.com", "x.com")):
        return "twitter"
    if any(k in u for k in ("kuaishou.com", "kwai.com")):
        return "kuaishou"
    if any(k in u for k in ("pinterest.com", "pin.it")):
        return "pinterest"
    if any(k in u for k in ("xiaohongshu.com", "xhslink.com")):
        return "xiaohongshu"
    if "bilibili.com" in u:
        return "bilibili"
    if "capcut.com" in u:
        return "capcut"
    if re.search(r"(?:^|//|\.)(?:t\.me|telegram\.me|telegram\.dog)(?:/|$)", u):
        return "telegram"
    return "general"


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT UNIQUE,
                platform TEXT DEFAULT 'general',
                title TEXT,
                author TEXT,
                thumbnail TEXT,
                raw_path TEXT,
                final_path TEXT,
                file_size INTEGER DEFAULT 0,
                duration INTEGER DEFAULT 0,
                status TEXT DEFAULT 'PENDING',
                progress REAL DEFAULT 0.0,
                speed TEXT DEFAULT '',
                format_type TEXT DEFAULT 'video',
                quality TEXT DEFAULT '1080p',
                session_id TEXT DEFAULT 'default',
                retry_count INTEGER DEFAULT 0,
                error_log TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Tự động nâng cấp cột session_id & quality nếu đang dùng database cũ
        try:
            conn.execute("ALTER TABLE tasks ADD COLUMN session_id TEXT DEFAULT 'default'")
        except Exception:
            pass

        try:
            conn.execute("ALTER TABLE tasks ADD COLUMN quality TEXT DEFAULT '1080p'")
        except Exception:
            pass

        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        # Khởi tạo cài đặt mặc định nếu chưa có
        for k, v in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (k, json.dumps(v))
            )

        # Đồng bộ nhãn platform cho các tác vụ cũ đang bị gắn nhầm 'general'
        try:
            gen_rows = conn.execute("SELECT id, url FROM tasks WHERE platform = 'general' OR platform IS NULL").fetchall()
            for r in gen_rows:
                real_p = detect_platform(r["url"])
                if real_p != "general":
                    conn.execute("UPDATE tasks SET platform = ? WHERE id = ?", (real_p, r["id"]))
        except Exception:
            pass

        # Khôi phục các tác vụ bị treo giữa chừng do server khởi động lại đột ngột
        try:
            conn.execute(
                "UPDATE tasks SET status = 'FAILED', speed = '', error_log = 'Tác vụ bị gián đoạn do máy chủ khởi động lại, nhấn Thử lại để chạy tiếp' WHERE status IN ('DOWNLOADING', 'PROCESSING') AND retry_count >= 3"
            )
            conn.execute(
                "UPDATE tasks SET status = 'PENDING', progress = 0.0, speed = 'Chờ chạy lại', retry_count = retry_count + 1 WHERE status IN ('DOWNLOADING', 'PROCESSING') AND retry_count < 3"
            )
        except Exception:
            pass


def add_task(url: str, format_type: str = "video", title: str = None, session_id: str = "default", quality: str = "1080p") -> Optional[int]:
    """Thêm một link vào danh sách chờ tải với phiên người dùng độc lập và chất lượng video (tương thích 100% mọi SQLite)"""
    clean_url = url.strip()
    platform = detect_platform(clean_url)
    with get_db() as conn:
        try:
            # 1. Kiểm tra xem link này đã có trong cơ sở dữ liệu chưa
            existing = conn.execute("SELECT id FROM tasks WHERE url = ?", (clean_url,)).fetchone()
            if existing:
                task_id = existing[0]
                conn.execute(
                    """
                    UPDATE tasks SET
                        platform = ?,
                        status = 'PENDING',
                        progress = 0.0,
                        speed = 'Khởi động',
                        retry_count = 0,
                        error_log = NULL,
                        format_type = ?,
                        session_id = ?,
                        quality = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (platform, format_type, session_id or "default", quality or "1080p", task_id)
                )
                return task_id
            else:
                cur = conn.execute(
                    """
                    INSERT INTO tasks (url, platform, format_type, title, status, progress, retry_count, session_id, quality)
                    VALUES (?, ?, ?, ?, 'PENDING', 0.0, 0, ?, ?)
                    """,
                    (clean_url, platform, format_type, title, session_id or "default", quality or "1080p")
                )
                return cur.lastrowid
        except Exception as e:
            print(f"Lỗi thêm task: {e}")
            try:
                cur = conn.execute(
                    "INSERT INTO tasks (url, platform, format_type, session_id, quality) VALUES (?, ?, ?, ?, ?)",
                    (clean_url, platform, format_type, session_id or "default", quality or "1080p")
                )
                return cur.lastrowid
            except Exception as e2:
                print(f"Lỗi fallback thêm task: {e2}")
                return None


def get_task(task_id: int) -> Optional[Dict[str, Any]]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None


def get_tasks(limit: int = 50, status: Optional[str] = None, session_id: Optional[str] = None) -> List[Dict[str, Any]]:
    with get_db() as conn:
        if session_id:
            if status:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE session_id = ? AND status = ? ORDER BY id DESC LIMIT ?",
                    (session_id, status, limit)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                    (session_id, limit)
                ).fetchall()
        else:
            if status:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status, limit)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks ORDER BY id DESC LIMIT ?",
                    (limit,)
                ).fetchall()
        return [dict(r) for r in rows]


def get_next_pending_task() -> Optional[Dict[str, Any]]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM tasks WHERE status = 'PENDING' AND retry_count < 3 ORDER BY id ASC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None


def claim_next_pending_task() -> Optional[Dict[str, Any]]:
    """
    Lấy và khóa nguyên tử (atomic claim) 1 task PENDING tiếp theo cho worker,
    ngăn chặn triệt để xung đột (race condition) khi nhiều worker chạy song song.
    """
    with get_db() as conn:
        cur = conn.execute("""
            UPDATE tasks 
            SET status = 'DOWNLOADING', 
                speed = 'Khởi động',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = (
                SELECT id FROM tasks 
                WHERE status = 'PENDING' AND retry_count < 3 
                ORDER BY id ASC LIMIT 1
            )
            RETURNING *;
        """)
        row = cur.fetchone()
        return dict(row) if row else None


def update_task(task_id: int, **kwargs):
    fields = []
    values = []
    for k, v in kwargs.items():
        fields.append(f"{k} = ?")
        values.append(v)
    fields.append("updated_at = CURRENT_TIMESTAMP")
    values.append(task_id)

    query = f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?"
    with get_db() as conn:
        conn.execute(query, tuple(values))


def update_task_progress(task_id: int, progress: float, speed: str = "", status: str = None):
    with get_db() as conn:
        if status:
            conn.execute(
                "UPDATE tasks SET progress = ?, speed = ?, status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (progress, speed, status, task_id)
            )
        else:
            conn.execute(
                "UPDATE tasks SET progress = ?, speed = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (progress, speed, task_id)
            )


def delete_task(task_id: int, delete_file: bool = False) -> bool:
    task = get_task(task_id)
    if not task:
        return False

    if delete_file:
        candidates = [
            task.get("raw_path"),
            task.get("final_path"),
            os.path.join(PROCESSED_DIR, f"clean_{task_id}.mp4"),
            os.path.join(PROCESSED_DIR, f"watermarked_{task_id}.mp4"),
            os.path.join(WATERMARKED_DIR, f"wm_{task_id}.mp4"),
            os.path.join(PROCESSED_DIR, f"compressed_{task_id}.mp4"),
            os.path.join(PROCESSED_DIR, f"captioned_{task_id}.mp4"),
            os.path.join(PROCESSED_DIR, f"dubbed_{task_id}.mp4"),
            os.path.join(PROCESSED_DIR, f"anticopy_{task_id}.mp4"),
            os.path.join(PROCESSED_DIR, f"trimmed_{task_id}.mp4"),
            os.path.join(PROCESSED_DIR, f"subs_{task_id}.srt"),
            os.path.join(PROCESSED_DIR, f"frame_{task_id}.jpg"),
            os.path.join(AUDIOS_DIR, f"clean_{task_id}.mp3"),
            os.path.join(PHOTOS_DIR, f"photos_{task_id}.zip"),
        ]
        candidates.extend(glob.glob(os.path.join(AUDIOS_DIR, f"*_{task_id}.mp3")))
        candidates.extend(glob.glob(os.path.join(AUDIOS_DIR, f"audio_{task_id}_*.mp3")))
        photo_dir = os.path.join(PHOTOS_DIR, f"task_{task_id}")
        if os.path.isdir(photo_dir):
            shutil.rmtree(photo_dir, ignore_errors=True)
        for p in set(candidates):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass

    with get_db() as conn:
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    return True


def clear_completed_tasks():
    with get_db() as conn:
        conn.execute("DELETE FROM tasks WHERE status IN ('DONE', 'READY')")


def get_stats(session_id: Optional[str] = None) -> Dict[str, Any]:
    with get_db() as conn:
        if session_id:
            total = conn.execute("SELECT COUNT(*) FROM tasks WHERE session_id = ?", (session_id,)).fetchone()[0]
            completed = conn.execute("SELECT COUNT(*) FROM tasks WHERE session_id = ? AND status IN ('DONE', 'READY')", (session_id,)).fetchone()[0]
            pending = conn.execute("SELECT COUNT(*) FROM tasks WHERE session_id = ? AND status IN ('PENDING', 'DOWNLOADING', 'PROCESSING')", (session_id,)).fetchone()[0]
            failed = conn.execute("SELECT COUNT(*) FROM tasks WHERE session_id = ? AND status = 'FAILED'", (session_id,)).fetchone()[0]
            total_size = conn.execute("SELECT SUM(file_size) FROM tasks WHERE session_id = ? AND status IN ('DONE', 'READY')", (session_id,)).fetchone()[0] or 0
            platforms = conn.execute("SELECT platform, COUNT(*) as cnt FROM tasks WHERE session_id = ? GROUP BY platform", (session_id,)).fetchall()
        else:
            total = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
            completed = conn.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('DONE', 'READY')").fetchone()[0]
            pending = conn.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('PENDING', 'DOWNLOADING', 'PROCESSING')").fetchone()[0]
            failed = conn.execute("SELECT COUNT(*) FROM tasks WHERE status = 'FAILED'").fetchone()[0]
            total_size = conn.execute("SELECT SUM(file_size) FROM tasks WHERE status IN ('DONE', 'READY')").fetchone()[0] or 0
            platforms = conn.execute("SELECT platform, COUNT(*) as cnt FROM tasks GROUP BY platform").fetchall()

        platform_stats = {r["platform"]: r["cnt"] for r in platforms}

        return {
            "total": total,
            "completed": completed,
            "pending": pending,
            "failed": failed,
            "total_size": total_size,
            "platforms": platform_stats
        }


def get_setting(key: str, default: Any = None) -> Any:
    with get_db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row:
            try:
                return json.loads(row["value"])
            except Exception:
                return row["value"]
        return default


def set_setting(key: str, value: Any):
    val_str = json.dumps(value) if not isinstance(value, str) else value
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, val_str)
        )


def get_all_settings() -> Dict[str, Any]:
    with get_db() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        result = {}
        for r in rows:
            try:
                result[r["key"]] = json.loads(r["value"])
            except Exception:
                result[r["key"]] = r["value"]
        return result
