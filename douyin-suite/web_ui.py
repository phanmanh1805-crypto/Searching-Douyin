"""Giao diện Web chạy local cho douyin-suite (dùng thư viện chuẩn Python, không cài thêm gói ngoài).

Chạy trực tiếp:
    python web_ui.py
Hoặc click đúp file:
    start_ui.bat
"""
import collections
import csv
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import db
import douyin_api
import features

UI_HOST = "127.0.0.1"
UI_PORT = int(os.getenv("UI_PORT", "8765"))
DOUYIN_COOKIE_YAML = os.path.abspath(os.path.join(config.BASE_DIR, "..", "douyin-web.yaml"))


# ---------------------------------------------------------------------------
# Thu thập log thời gian thực từ print()
# ---------------------------------------------------------------------------
class _LogHub:
    def __init__(self, max_lines: int = 2000) -> None:
        self._lock = threading.Lock()
        self._lines = collections.deque(maxlen=max_lines)
        self._seq = 0

    def append_chunk(self, text: str) -> None:
        if not text:
            return
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        parts = normalized.split("\n")
        with self._lock:
            for idx, line in enumerate(parts):
                if idx == len(parts) - 1 and line == "":
                    continue
                self._seq += 1
                stamp = time.strftime("%H:%M:%S")
                self._lines.append({"seq": self._seq, "time": stamp, "text": line})

    def get_since(self, since_seq: int) -> tuple[list[dict], int]:
        with self._lock:
            items = [item for item in self._lines if item["seq"] > since_seq]
            return items, self._seq

    def clear(self) -> int:
        with self._lock:
            self._lines.clear()
            return self._seq


class _StreamTee(io.TextIOBase):
    def __init__(self, original, hub: _LogHub) -> None:
        self._original = original
        self._hub = hub
        self._local = threading.local()
        self._write_lock = threading.Lock()

    def write(self, s: str) -> int:
        if not isinstance(s, str):
            s = str(s)
        with self._write_lock:
            if self._original is not None:
                try:
                    self._original.write(s)
                    self._original.flush()
                except Exception:
                    pass
        buf = getattr(self._local, "buf", "") + s
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            self._hub.append_chunk(line + "\n")
        self._local.buf = buf
        return len(s)

    def flush(self) -> None:
        if self._original is not None:
            try:
                self._original.flush()
            except Exception:
                pass


LOG_HUB = _LogHub()


# ---------------------------------------------------------------------------
# Trạng thái tác vụ nền
# ---------------------------------------------------------------------------
class _AppState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running = False
        self.stopping = False
        self.stop_event = threading.Event()
        self.task_type = ""
        self.task_label = ""
        self.started_at = 0.0
        self.last_error = ""
        self.last_csv_path = ""
        self.last_channel_dir = ""
        self.last_trends: list[dict] = []
        self.last_scripts: list[dict] = []

    def snapshot(self) -> dict:
        with self.lock:
            elapsed = round(time.time() - self.started_at, 1) if self.running and self.started_at else 0.0
            return {
                "running": self.running,
                "stopping": self.stopping,
                "task_type": self.task_type,
                "task_label": self.task_label,
                "elapsed_sec": elapsed,
                "last_error": self.last_error,
                "last_csv_path": self.last_csv_path,
                "last_csv_name": os.path.basename(self.last_csv_path) if self.last_csv_path else "",
                "last_channel_dir": self.last_channel_dir,
            }


STATE = _AppState()


def _read_csv_rows(csv_path: str) -> list[dict]:
    if not csv_path or not os.path.exists(csv_path):
        return []
    try:
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))
    except Exception as exc:
        print(f"[UI] Không đọc được file CSV {csv_path}: {exc}")
        return []


def _list_output_csvs(limit: int = 20) -> list[dict]:
    config.ensure_dirs()
    items = []
    try:
        for entry in os.scandir(config.OUTPUT_DIR):
            if entry.is_file() and entry.name.lower().endswith(".csv"):
                stat = entry.stat()
                items.append({
                    "name": entry.name,
                    "size_kb": round(stat.st_size / 1024, 1),
                    "mtime": stat.st_mtime,
                    "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
                })
    except OSError:
        return []
    items.sort(key=lambda x: x["mtime"], reverse=True)
    for item in items:
        item.pop("mtime", None)
    return items[:limit]


def _list_downloaded_channels() -> list[dict]:
    config.ensure_dirs()
    channels = []
    try:
        for entry in os.scandir(config.DOWNLOAD_DIR):
            if entry.is_dir():
                mp4_count = sum(
                    1 for sub in os.scandir(entry.path)
                    if sub.is_file() and sub.name.lower().endswith(".mp4")
                )
                stat = entry.stat()
                channels.append({
                    "name": entry.name,
                    "video_count": mp4_count,
                    "mtime": stat.st_mtime,
                    "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
                })
    except OSError:
        return []
    channels.sort(key=lambda x: x["mtime"], reverse=True)
    for ch in channels:
        ch.pop("mtime", None)
    return channels


def _list_channel_videos(channel_name: str) -> list[dict]:
    safe_channel = os.path.basename(channel_name or "")
    folder = os.path.join(config.DOWNLOAD_DIR, safe_channel)
    if not safe_channel or not os.path.isdir(folder):
        return []
    items = []
    try:
        for entry in os.scandir(folder):
            if entry.is_file() and entry.name.lower().endswith(".mp4"):
                stat = entry.stat()
                items.append({
                    "name": entry.name,
                    "size_mb": round(stat.st_size / (1024 * 1024), 2),
                    "mtime": stat.st_mtime,
                    "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
                })
    except OSError:
        return []
    items.sort(key=lambda x: x["mtime"], reverse=True)
    for it in items:
        it.pop("mtime", None)
    return items


def _newest_trend_csv() -> str:
    for item in _list_output_csvs(limit=10):
        if item["name"].startswith("trends_"):
            return os.path.join(config.OUTPUT_DIR, item["name"])
    return ""


def _preload_latest_files() -> None:
    """Nạp sẵn CSV gần nhất trong output/ (nếu có) khi vừa mở giao diện."""
    csvs = _list_output_csvs(limit=20)
    for item in csvs:
        if item["name"].startswith("scripts_"):
            full = os.path.join(config.OUTPUT_DIR, item["name"])
            STATE.last_csv_path = full
            STATE.last_scripts = _read_csv_rows(full)
            break
    for item in csvs:
        if item["name"].startswith("trends_"):
            full = os.path.join(config.OUTPUT_DIR, item["name"])
            rows = _read_csv_rows(full)
            if rows:
                STATE.last_trends = rows
            break


def _open_in_windows(path: str, select_file: bool = False) -> str:
    norm = os.path.abspath(path)
    if sys.platform.startswith("win"):
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 1  # SW_SHOWNORMAL
        if select_file and os.path.exists(norm):
            subprocess.Popen(["explorer.exe", f"/select,{norm}"], startupinfo=si)
        elif os.path.isdir(norm):
            subprocess.Popen(["explorer.exe", norm], startupinfo=si)
        else:
            os.startfile(norm)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", norm])
    else:
        subprocess.Popen(["xdg-open", norm])
    return norm


def _save_douyin_cookie(raw_cookie: str) -> tuple[bool, str]:
    """Chuẩn hóa và lưu Cookie Douyin vào douyin-web.yaml không bao giờ lỗi cú pháp YAML."""
    cleaned = (raw_cookie or "").strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned[len("cookie:"):].strip()
    cleaned = cleaned.strip("'\"")
    # Chỉ giữ ký tự in được chuẩn ASCII cho HTTP Header
    cleaned = "".join(ch for ch in cleaned if 32 <= ord(ch) < 127).strip()
    if len(cleaned) < 20 or "=" not in cleaned:
        return False, "Chuỗi Cookie không hợp lệ (quá ngắn hoặc thiếu định dạng key=value)."
    if not os.path.isfile(DOUYIN_COOKIE_YAML):
        return False, f"Không tìm thấy file cấu hình tại: {DOUYIN_COOKIE_YAML}"

    with open(DOUYIN_COOKIE_YAML, "r", encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()

    escaped = cleaned.replace("'", "''")
    replaced = False
    for i, line in enumerate(lines):
        if line.lstrip().startswith("Cookie:"):
            indent = line[: len(line) - len(line.lstrip())]
            lines[i] = f"{indent}Cookie: '{escaped}'"
            replaced = True
            break
    if not replaced:
        return False, "Không tìm thấy dòng 'Cookie:' trong douyin-web.yaml."

    with open(DOUYIN_COOKIE_YAML, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")

    print(f"[COOKIE] Đã lưu Cookie mới ({len(cleaned)} ký tự) vào douyin-web.yaml.")
    if not config.MOCK_MODE:
        try:
            trends = douyin_api.get_hot_trends()
            return True, f"Đã lưu Cookie thành công! Kết nối Douyin OK ({len(trends)} xu hướng)."
        except Exception as exc:
            return False, f"Đã lưu file nhưng kiểm tra kết nối báo lỗi: {exc}"
    return True, "Đã lưu Cookie thành công (đang bật MOCK_MODE)."


# ---------------------------------------------------------------------------
# Chạy các tính năng trong thread nền
# ---------------------------------------------------------------------------
def _start_background_task(task_type: str, task_label: str, worker_fn) -> tuple[bool, str]:
    with STATE.lock:
        if STATE.running:
            return False, f"Hệ thống đang bận chạy: {STATE.task_label}"
        STATE.running = True
        STATE.stopping = False
        STATE.stop_event = threading.Event()
        stop_ev = STATE.stop_event
        STATE.task_type = task_type
        STATE.task_label = task_label
        STATE.started_at = time.time()
        STATE.last_error = ""

    def _runner() -> None:
        print("=" * 56)
        print(f"[UI] Bắt đầu: {task_label}")
        try:
            worker_fn(stop_ev)
        except Exception as exc:
            with STATE.lock:
                STATE.last_error = str(exc)
            print(f"[UI] LỖI: {exc}")
        finally:
            with STATE.lock:
                elapsed = time.time() - STATE.started_at
                STATE.running = False
                STATE.stopping = False
                STATE.task_type = ""
            print(f"[UI] Kết thúc ({elapsed:.1f}s).")

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    return True, "Đã bắt đầu tác vụ."


def _request_stop() -> tuple[bool, str]:
    with STATE.lock:
        if not STATE.running:
            return False, "Hiện không có tác vụ nào đang chạy."
        STATE.stopping = True
        STATE.stop_event.set()
    print("[UI] Đã gửi tín hiệu DỪNG — đang ngắt các luồng an toàn...")
    return True, "Đang dừng tác vụ..."


def _job_trend_scan(_stop_ev: threading.Event) -> None:
    results = features.run_trend_scan()
    csv_path = _newest_trend_csv()
    with STATE.lock:
        STATE.last_trends = results
        if results and csv_path:
            STATE.last_csv_path = csv_path


def _job_channel_download(
    sec_uid: str,
    max_videos: int,
    workers: int,
    prefer_low_size: bool,
    stop_ev: threading.Event,
) -> None:
    parsed = features._parse_sec_uid(sec_uid)
    channel_dir = os.path.join(config.DOWNLOAD_DIR, features._safe_filename(parsed, 60))
    features.run_channel_download(
        sec_uid,
        max_videos=max_videos,
        workers=workers,
        prefer_low_size=prefer_low_size,
        stop_event=stop_ev,
    )
    with STATE.lock:
        if os.path.isdir(channel_dir):
            STATE.last_channel_dir = channel_dir


def _job_keyword_scripts(
    keyword: str,
    limit: int,
    workers: int,
    max_duration_sec: int,
    sort_type: int,
    publish_time: int,
    min_likes: int,
    stop_ev: threading.Event,
) -> None:
    csv_path = features.run_keyword_script_pipeline(
        keyword,
        limit,
        workers=workers,
        max_duration_sec=max_duration_sec,
        sort_type=sort_type,
        publish_time=publish_time,
        min_likes=min_likes,
        stop_event=stop_ev,
    )
    rows = _read_csv_rows(csv_path) if csv_path else []
    with STATE.lock:
        if csv_path:
            STATE.last_csv_path = csv_path
            STATE.last_scripts = rows


def _job_video_urls(
    raw_urls: str,
    mode: str,
    workers: int,
    stop_ev: threading.Event,
) -> None:
    res = features.run_video_urls_pipeline(raw_urls, mode=mode, workers=workers, stop_event=stop_ev)
    csv_path = res.get("csv_path") or ""
    if csv_path:
        rows = _read_csv_rows(csv_path)
        with STATE.lock:
            STATE.last_csv_path = csv_path
            STATE.last_scripts = rows


# ---------------------------------------------------------------------------
# Giao diện HTML/CSS/JS nhúng trực tiếp
# ---------------------------------------------------------------------------
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Douyin Suite — Bảng điều khiển</title>
<style>
  :root {
    --bg: #0f172a;
    --panel: #1e293b;
    --panel-2: #263349;
    --border: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --primary: #3b82f6;
    --primary-hover: #2563eb;
    --emerald: #10b981;
    --amber: #f59e0b;
    --rose: #f43f5e;
    --cyan: #06b6d4;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: "Segoe UI", system-ui, -apple-system, "Microsoft YaHei", "PingFang SC", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
    min-height: 100vh;
  }
  .topbar {
    background: #0b1120;
    border-bottom: 1px solid var(--border);
    padding: 14px 24px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 12px;
    position: sticky;
    top: 0;
    z-index: 20;
  }
  .brand { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
  .brand h1 { font-size: 18px; font-weight: 700; letter-spacing: 0.2px; }
  .badges { display: flex; gap: 8px; flex-wrap: wrap; }
  .badge {
    font-size: 12px;
    padding: 3px 10px;
    border-radius: 999px;
    font-weight: 600;
    background: var(--panel);
    border: 1px solid var(--border);
    color: var(--muted);
  }
  .badge.ok { color: #34d399; border-color: rgba(16,185,129,0.4); background: rgba(16,185,129,0.1); }
  .badge.warn { color: #fbbf24; border-color: rgba(245,158,11,0.4); background: rgba(245,158,11,0.1); }
  .badge.err { color: #fb7185; border-color: rgba(244,63,94,0.4); background: rgba(244,63,94,0.1); }

  .quick-actions { display: flex; gap: 8px; flex-wrap: wrap; }
  button {
    font-family: inherit;
    font-size: 13.5px;
    font-weight: 600;
    padding: 8px 14px;
    border-radius: 8px;
    border: 1px solid transparent;
    cursor: pointer;
    transition: 0.15s ease;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    color: #fff;
    background: var(--primary);
  }
  button:hover:not(:disabled) { background: var(--primary-hover); }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  button.secondary { background: var(--panel); border-color: var(--border); color: var(--text); }
  button.secondary:hover:not(:disabled) { background: var(--panel-2); }
  button.success { background: var(--emerald); }
  button.success:hover:not(:disabled) { background: #059669; }
  button.danger { background: var(--rose); }
  button.danger:hover:not(:disabled) { background: #e11d48; }
  button.sm { padding: 5px 10px; font-size: 12.5px; border-radius: 6px; }

  .layout {
    display: grid;
    grid-template-columns: minmax(0, 1fr) 400px;
    gap: 18px;
    padding: 18px 24px;
    max-width: 1720px;
    margin: 0 auto;
  }
  @media (max-width: 1180px) { .layout { grid-template-columns: 1fr; } }

  .tabs {
    display: grid;
    grid-template-columns: repeat(5, 1fr);
    gap: 8px;
    margin-bottom: 16px;
  }
  @media (max-width: 900px) { .tabs { grid-template-columns: repeat(2, 1fr); } }
  .tab-btn {
    background: var(--panel);
    border: 1px solid var(--border);
    color: var(--muted);
    padding: 10px 12px;
    border-radius: 10px;
    text-align: left;
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 2px;
  }
  .tab-btn .t-num { font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px; color: var(--cyan); }
  .tab-btn .t-title { font-size: 13.5px; font-weight: 700; color: var(--text); }
  .tab-btn.active {
    background: rgba(59,130,246,0.16);
    border-color: var(--primary);
    box-shadow: 0 0 0 1px rgba(59,130,246,0.3);
  }

  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 18px;
    margin-bottom: 16px;
  }
  .card-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    margin-bottom: 12px;
  }
  .card-title { font-size: 15.5px; font-weight: 700; }
  .card-desc { font-size: 13px; color: var(--muted); margin-bottom: 14px; }

  .form-row {
    display: flex;
    gap: 10px;
    flex-wrap: wrap;
    align-items: flex-end;
    margin-bottom: 10px;
  }
  .form-row:last-child { margin-bottom: 0; }
  .field { display: flex; flex-direction: column; gap: 5px; flex: 1; min-width: 170px; }
  .field.narrow { flex: 0 0 135px; min-width: 125px; }
  .field.medium { flex: 0 0 195px; min-width: 170px; }
  .field label { font-size: 12.5px; color: var(--muted); font-weight: 600; }
  input[type="text"], input[type="number"], select, textarea {
    background: #0b1120;
    border: 1px solid var(--border);
    color: var(--text);
    padding: 9px 12px;
    border-radius: 8px;
    font-size: 13.5px;
    font-family: inherit;
    outline: none;
  }
  textarea { resize: vertical; min-height: 76px; line-height: 1.45; }
  input:focus, select:focus, textarea:focus { border-color: var(--primary); }

  .status-banner {
    background: rgba(59,130,246,0.14);
    border: 1px solid rgba(59,130,246,0.4);
    color: #93c5fd;
    padding: 10px 14px;
    border-radius: 10px;
    margin-bottom: 14px;
    display: none;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    font-size: 13.5px;
    font-weight: 600;
  }
  .status-banner.show { display: flex; }
  .spinner {
    width: 14px; height: 14px;
    border: 2px solid #93c5fd;
    border-top-color: transparent;
    border-radius: 50%;
    display: inline-block;
    animation: spin 0.8s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  .table-wrap {
    overflow-x: auto;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: #0f172a;
  }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td {
    padding: 9px 12px;
    border-bottom: 1px solid rgba(51,65,85,0.65);
    text-align: left;
    vertical-align: top;
  }
  th { background: #131d33; color: var(--muted); font-weight: 600; font-size: 12px; white-space: nowrap; }
  tr:last-child td { border-bottom: none; }
  tr:hover td { background: rgba(255,255,255,0.02); }
  .zh {
    font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans SC", sans-serif;
    font-size: 14px;
    color: #e2e8f0;
  }
  a.ext-link { color: #60a5fa; text-decoration: none; font-size: 11.5px; }
  a.ext-link:hover { text-decoration: underline; }
  .pill {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
  }
  .pill.new { background: rgba(59,130,246,0.2); color: #60a5fa; }
  .pill.spike { background: rgba(16,185,129,0.2); color: #34d399; }
  .pill.cache { background: rgba(6,182,212,0.2); color: #22d3ee; }
  .pill.gemini { background: rgba(245,158,11,0.2); color: #fbbf24; }

  .log-card {
    background: #0b1120;
    border: 1px solid var(--border);
    border-radius: 12px;
    display: flex;
    flex-direction: column;
    height: calc(100vh - 96px);
    position: sticky;
    top: 76px;
  }
  @media (max-width: 1180px) { .log-card { height: 420px; position: static; } }
  .log-head {
    padding: 12px 14px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .log-head h2 { font-size: 13.5px; font-weight: 700; color: var(--text); }
  .log-body {
    flex: 1;
    overflow-y: auto;
    padding: 10px 12px;
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 12.2px;
    line-height: 1.55;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .log-line { margin-bottom: 2px; color: #cbd5e1; }
  .log-line .ts { color: #64748b; margin-right: 6px; user-select: none; }
  .log-line.err { color: #fda4af; }
  .log-line.ok { color: #6ee7b7; }
  .log-line.cache { color: #67e8f9; }
  .log-line.ai { color: #fcd34d; }

  .tab-pane { display: none; }
  .tab-pane.active { display: block; }
  .empty { padding: 22px; text-align: center; color: var(--muted); font-size: 13px; }
  .file-list { display: flex; flex-direction: column; gap: 6px; margin-top: 8px; }
  .file-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 8px 12px;
    background: #0f172a;
    border: 1px solid var(--border);
    border-radius: 8px;
    font-size: 13px;
  }
  .file-meta { color: var(--muted); font-size: 12px; }

  .modal-backdrop {
    position: fixed; inset: 0;
    background: rgba(2,6,23,0.75);
    display: none; align-items: center; justify-content: center;
    z-index: 60; padding: 16px;
  }
  .modal-backdrop.show { display: flex; }
  .modal {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    width: 100%; max-width: 620px;
    padding: 20px;
  }
  .toast {
    position: fixed;
    bottom: 20px;
    left: 24px;
    background: #1e293b;
    border: 1px solid var(--primary);
    color: var(--text);
    padding: 10px 16px;
    border-radius: 8px;
    font-size: 13px;
    box-shadow: 0 10px 25px rgba(0,0,0,0.45);
    display: none;
    z-index: 70;
  }
</style>
</head>
<body>

<header class="topbar">
  <div class="brand">
    <h1>Douyin Suite</h1>
    <div class="badges">
      <span id="b-mode" class="badge">...</span>
      <span id="b-api" class="badge">API: ...</span>
      <span id="b-gemini" class="badge">Gemini: ...</span>
      <span id="b-db" class="badge">Kho kịch bản: 0</span>
    </div>
  </div>
  <div class="quick-actions">
    <button class="secondary" onclick="openCookieModal()">Cập nhật Cookie Douyin</button>
    <button class="secondary" onclick="openFolder('output')">Mở thư mục CSV</button>
    <button class="secondary" onclick="openFolder('downloads')">Mở thư mục Video</button>
  </div>
</header>

<main class="layout">
  <section>
    <div id="running-banner" class="status-banner">
      <div><span class="spinner"></span> &nbsp;<span id="running-label">Đang xử lý...</span></div>
      <div style="display:flex;align-items:center;gap:12px">
        <span id="running-time">0.0s</span>
        <button id="btn-stop-task" class="danger sm" onclick="stopCurrentTask()">Dừng ngay</button>
      </div>
    </div>

    <nav class="tabs">
      <button class="tab-btn active" data-tab="t1" onclick="switchTab('t1')">
        <span class="t-num">Tính năng 1</span>
        <span class="t-title">Quét xu hướng Hot</span>
      </button>
      <button class="tab-btn" data-tab="t2" onclick="switchTab('t2')">
        <span class="t-num">Tính năng 2</span>
        <span class="t-title">Tải video kênh</span>
      </button>
      <button class="tab-btn" data-tab="t3" onclick="switchTab('t3')">
        <span class="t-num">Tính năng 3</span>
        <span class="t-title">Tách lời &amp; Link lẻ</span>
      </button>
      <button class="tab-btn" data-tab="t4" onclick="switchTab('t4')">
        <span class="t-num">Chế độ 4</span>
        <span class="t-title">Luồng nối chuỗi</span>
      </button>
      <button class="tab-btn" data-tab="t5" onclick="switchTab('t5'); loadLibrary();">
        <span class="t-num">Kho dữ liệu</span>
        <span class="t-title">Kho kịch bản SQLite</span>
      </button>
    </nav>

    <!-- TAB 1 -->
    <div id="t1" class="tab-pane active">
      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">1. Quét bảng xếp hạng Douyin</div>
            <div class="card-desc" style="margin-bottom:0">So sánh với lần quét gần nhất trong SQLite để lọc từ khóa mới (NEW) hoặc tăng nhiệt đột biến (SPIKE &ge; 10%).</div>
          </div>
          <button id="btn-scan-1" onclick="runTrendScan()">Quét bảng xếp hạng ngay</button>
        </div>
        <div class="table-wrap" id="trends-wrap-1">
          <div class="empty">Chưa có dữ liệu quét trong phiên này. Bấm "Quét bảng xếp hạng ngay" để bắt đầu.</div>
        </div>
      </div>
    </div>

    <!-- TAB 2 -->
    <div id="t2" class="tab-pane">
      <div class="card">
        <div class="card-title">2. Tải video không logo của kênh (Hỗ trợ cả link rút gọn App)</div>
        <div class="card-desc">Nhận trực tiếp sec_uid, link web douyin.com/user/... hoặc đoạn văn bản chia sẻ v.douyin.com từ điện thoại.</div>
        <div class="form-row">
          <div class="field">
            <label>Nhập sec_uid, link kênh hoặc dán văn bản chia sẻ kênh từ App Douyin</label>
            <input type="text" id="inp-sec-uid" placeholder="Ví dụ: https://www.douyin.com/user/... hoặc https://v.douyin.com/...">
          </div>
        </div>
        <div class="form-row">
          <div class="field narrow">
            <label>Giới hạn video mới (0 = hết kênh)</label>
            <input type="number" id="inp-ch-max" value="0" min="0" max="2000">
          </div>
          <div class="field medium">
            <label>Chất lượng video tải về</label>
            <select id="sel-ch-quality">
              <option value="hd" selected>HD gốc nét nhất</option>
              <option value="fast">Nhẹ &amp; nhanh (540p/720p)</option>
            </select>
          </div>
          <div class="field medium">
            <label>Số luồng tải song song</label>
            <select id="sel-ch-workers">
              <option value="4" selected>4 luồng (Khuyên dùng)</option>
              <option value="6">6 luồng (Mạng khỏe)</option>
              <option value="2">2 luồng</option>
              <option value="1">1 luồng (Tuần tự)</option>
            </select>
          </div>
          <button id="btn-dl-channel" onclick="runChannelDownload()">Bắt đầu tải kênh</button>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">Các thư mục kênh đã tải (downloads/)</div>
            <div class="file-meta" id="lbl-download-dir" style="margin-top:2px"></div>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <button class="secondary sm" onclick="copyPath('downloads')">Copy đường dẫn</button>
            <button class="secondary sm" onclick="openFolder('downloads')">Mở Explorer</button>
          </div>
        </div>
        <div id="channel-list" class="file-list">
          <div class="empty">Chưa có kênh nào được tải.</div>
        </div>
        <div id="channel-videos-box" style="display:none;margin-top:14px;padding-top:14px;border-top:1px solid var(--border)">
          <div class="card-head">
            <div class="card-title" style="font-size:14px">Danh sách video trong kênh: <span id="lbl-active-channel" style="color:var(--cyan)"></span></div>
            <button class="secondary sm" onclick="document.getElementById('channel-videos-box').style.display='none'">Đóng danh sách</button>
          </div>
          <div id="channel-videos-list" class="file-list"></div>
        </div>
      </div>
    </div>

    <!-- TAB 3 -->
    <div id="t3" class="tab-pane">
      <div class="card">
        <div class="card-title">3A. Tìm video theo từ khóa &rarr; Lọc bài Viral &rarr; Chép lời + Kịch bản Việt</div>
        <div class="card-desc">Kết hợp bộ lọc Nhiều tim nhất &amp; Lượt thích tối thiểu để chỉ phân tích kịch bản từ các video thực sự thành công, tránh tốn thời gian cho video ít tương tác.</div>
        <div class="form-row">
          <div class="field">
            <label>Từ khóa tìm kiếm (tiếng Trung)</label>
            <input type="text" id="inp-keyword" placeholder="Ví dụ: 猫咪日常, 冬季穿搭, 家常菜教程...">
          </div>
          <div class="field narrow">
            <label>Số lượng video</label>
            <input type="number" id="inp-limit" value="20" min="1" max="100">
          </div>
          <div class="field narrow">
            <label>Likes tối thiểu</label>
            <input type="number" id="inp-min-likes" value="0" min="0" step="100" title="Bỏ qua các video có ít lượt thích hơn mức này">
          </div>
        </div>
        <div class="form-row">
          <div class="field medium">
            <label>Sắp xếp kết quả</label>
            <select id="sel-sort">
              <option value="0" selected>Tổng hợp mặc định</option>
              <option value="1">Nhiều tim nhất (Viral nhất)</option>
              <option value="2">Mới đăng nhất</option>
            </select>
          </div>
          <div class="field medium">
            <label>Thời gian đăng</label>
            <select id="sel-pubtime">
              <option value="0" selected>Mọi thời điểm</option>
              <option value="1">24 giờ qua</option>
              <option value="7">7 ngày qua</option>
              <option value="180">6 tháng qua</option>
            </select>
          </div>
          <div class="field medium">
            <label>Lọc thời lượng</label>
            <select id="sel-duration">
              <option value="300" selected>Dưới 5 phút (Khuyên dùng)</option>
              <option value="60">Video ngắn &le; 1 phút</option>
              <option value="0">Không giới hạn</option>
            </select>
          </div>
          <div class="field narrow">
            <label>Số luồng</label>
            <select id="sel-workers">
              <option value="3" selected>3 luồng</option>
              <option value="2">2 luồng</option>
              <option value="4">4 luồng</option>
              <option value="1">1 luồng</option>
            </select>
          </div>
          <button id="btn-run-scripts" onclick="runKeywordScripts()">Chạy phân tích từ khóa</button>
        </div>
      </div>

      <div class="card">
        <div class="card-title">3B. Xử lý nhanh theo Link Video cụ thể (1 hoặc nhiều link)</div>
        <div class="card-desc">Dán link video Douyin (douyin.com/video/..., modal_id=... hoặc văn bản chia sẻ v.douyin.com, mỗi dòng 1 bài) để bóc kịch bản hoặc tải MP4 không logo.</div>
        <div class="form-row">
          <div class="field">
            <textarea id="inp-video-urls" placeholder="Dán 1 hoặc nhiều link video Douyin (mỗi dòng 1 link)..."></textarea>
          </div>
        </div>
        <div class="form-row">
          <div class="field medium">
            <label>Chế độ xử lý link</label>
            <select id="sel-url-mode">
              <option value="script" selected>Tách lời + Tóm tắt kịch bản (Xuất CSV)</option>
              <option value="download">Chỉ tải MP4 HD không logo (vào single_videos/)</option>
              <option value="both">Làm cả hai (Tải MP4 HD + Xuất CSV kịch bản)</option>
            </select>
          </div>
          <button id="btn-run-urls" class="success" onclick="runVideoUrls()">Xử lý danh sách Link</button>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div class="card-title">Kết quả kịch bản gần nhất <span id="script-csv-label" style="color:var(--muted);font-weight:400;font-size:13px"></span></div>
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            <button id="btn-open-last-csv" class="success sm" onclick="downloadCsvFile('')" disabled>Tải file CSV (Excel)</button>
            <button id="btn-exec-last-csv" class="secondary sm" onclick="openCsvFile('')" disabled>Mở trực tiếp</button>
          </div>
        </div>
        <div class="table-wrap" id="scripts-wrap">
          <div class="empty">Chưa có dữ liệu kịch bản.</div>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">Danh sách file CSV đã xuất (output/)</div>
            <div class="file-meta" id="lbl-output-dir" style="margin-top:2px"></div>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <button class="secondary sm" onclick="copyPath('output')">Copy đường dẫn</button>
            <button class="secondary sm" onclick="openFolder('output')">Mở Explorer</button>
          </div>
        </div>
        <div id="csv-list" class="file-list">
          <div class="empty">Chưa có file CSV nào.</div>
        </div>
      </div>
    </div>

    <!-- TAB 4 -->
    <div id="t4" class="tab-pane">
      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">Bước 1: Quét từ khóa đột biến</div>
            <div class="card-desc" style="margin-bottom:0">Quét bảng xếp hạng Douyin, sau đó bấm "Chọn từ khóa này" ở dòng bất kỳ để chuyển sang Bước 2.</div>
          </div>
          <button id="btn-scan-4" onclick="runTrendScan()">1. Quét từ khóa ngay</button>
        </div>
        <div class="table-wrap" id="trends-wrap-4">
          <div class="empty">Bấm "1. Quét từ khóa ngay" để lấy danh sách từ khóa nổi bật.</div>
        </div>
      </div>

      <div class="card">
        <div class="card-title">Bước 2: Chạy tự động phân tích kịch bản tốc độ cao</div>
        <div class="card-desc">Chọn từ khóa ở bảng trên, kết hợp bộ lọc tương tác rồi bấm chạy tự động.</div>
        <div class="form-row">
          <div class="field">
            <label>Từ khóa được chọn</label>
            <input type="text" id="inp-chain-keyword" placeholder="Bấm 'Chọn từ khóa này' ở bảng trên hoặc nhập từ khóa...">
          </div>
          <div class="field narrow">
            <label>Số lượng video</label>
            <input type="number" id="inp-chain-limit" value="20" min="1" max="100">
          </div>
          <div class="field narrow">
            <label>Likes tối thiểu</label>
            <input type="number" id="inp-chain-min-likes" value="0" min="0" step="100">
          </div>
        </div>
        <div class="form-row">
          <div class="field medium">
            <label>Sắp xếp</label>
            <select id="sel-chain-sort">
              <option value="0" selected>Tổng hợp mặc định</option>
              <option value="1">Nhiều tim nhất (Viral nhất)</option>
              <option value="2">Mới đăng nhất</option>
            </select>
          </div>
          <div class="field medium">
            <label>Lọc thời lượng</label>
            <select id="sel-chain-duration">
              <option value="300" selected>Dưới 5 phút (Khuyên dùng)</option>
              <option value="60">Video ngắn &le; 1 phút</option>
              <option value="0">Không giới hạn</option>
            </select>
          </div>
          <div class="field narrow">
            <label>Số luồng</label>
            <select id="sel-chain-workers">
              <option value="3" selected>3 luồng</option>
              <option value="2">2 luồng</option>
              <option value="4">4 luồng</option>
            </select>
          </div>
          <button id="btn-run-chain" class="success" onclick="runChainPipeline()">2. Chạy phân tích kịch bản</button>
        </div>
      </div>
    </div>

    <!-- TAB 5: KHO KỊCH BẢN SQLITE -->
    <div id="t5" class="tab-pane">
      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">Kho kịch bản đã tích lũy trong SQLite (<span id="lib-count">0</span> video)</div>
            <div class="card-desc" style="margin-bottom:0">Tìm kiếm tức thời trong toàn bộ lịch sử đã phân tích, mở xem video gốc trên Douyin hoặc gộp xuất ra file Excel mới.</div>
          </div>
          <button class="success sm" onclick="exportLibraryCsv()">Xuất danh sách đang lọc ra CSV</button>
        </div>
        <div class="form-row" style="margin-bottom:14px">
          <div class="field">
            <label>Tìm trong lời thoại Trung / kịch bản Việt / tác giả</label>
            <input type="text" id="inp-lib-q" placeholder="Gõ từ khóa cần tra cứu..." oninput="debounceLibrary()">
          </div>
          <div class="field medium">
            <label>Lọc theo chủ đề từ khóa</label>
            <select id="sel-lib-kw" onchange="loadLibrary()">
              <option value="">-- Tất cả từ khóa --</option>
            </select>
          </div>
          <div class="field medium">
            <label>Sắp xếp theo</label>
            <select id="sel-lib-sort" onchange="loadLibrary()">
              <option value="created_desc" selected>Mới phân tích nhất</option>
              <option value="likes_desc">Lượt thích cao nhất</option>
            </select>
          </div>
          <button class="secondary" onclick="loadLibrary()">Làm mới</button>
        </div>
        <div class="table-wrap" id="lib-table-wrap">
          <div class="empty">Đang tải kho kịch bản...</div>
        </div>
      </div>
    </div>
  </section>

  <!-- LOG PANEL -->
  <aside class="log-card">
    <div class="log-head">
      <h2>Nhật ký chạy trực tiếp (Live Log)</h2>
      <div style="display:flex;gap:6px;align-items:center">
        <label style="font-size:12px;color:var(--muted);display:flex;align-items:center;gap:4px;cursor:pointer">
          <input type="checkbox" id="chk-autoscroll" checked> Tự cuộn
        </label>
        <button class="secondary sm" onclick="clearLogs()">Xóa log</button>
      </div>
    </div>
    <div id="log-box" class="log-body"></div>
  </aside>
</main>

<!-- COOKIE MODAL -->
<div id="cookie-modal" class="modal-backdrop">
  <div class="modal">
    <div class="card-head">
      <div class="card-title">Cập nhật Cookie Douyin an toàn</div>
      <button class="secondary sm" onclick="closeCookieModal()">Đóng</button>
    </div>
    <div class="card-desc">
      Mở douyin.com (đã đăng nhập) &rarr; F12 &rarr; tab Network &rarr; copy giá trị dòng <strong>Cookie</strong> trong Request Headers rồi dán thẳng vào ô dưới. Hệ thống tự lọc ký tự lạ và ghi chuẩn xác vào <code>douyin-web.yaml</code>.
    </div>
    <div class="field" style="margin-bottom:14px">
      <textarea id="inp-cookie-raw" style="min-height:120px" placeholder="Dán chuỗi Cookie Douyin vào đây..."></textarea>
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px">
      <button class="secondary" onclick="closeCookieModal()">Hủy</button>
      <button id="btn-save-cookie" class="success" onclick="saveCookie()">Lưu &amp; Kiểm tra kết nối</button>
    </div>
  </div>
</div>

<div id="toast" class="toast"></div>

<script>
let lastSeq = 0;
let currentLastCsv = "";
let initializedLimit = false;
let appPaths = { output_dir: "", download_dir: "" };

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => { el.style.display = "none"; }, 3600);
}

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function switchTab(id) {
  document.querySelectorAll(".tab-btn").forEach(b => b.classList.toggle("active", b.dataset.tab === id));
  document.querySelectorAll(".tab-pane").forEach(p => p.classList.toggle("active", p.id === id));
}

async function apiPost(url, body = {}) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json();
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || ("HTTP " + res.status));
  }
  return data;
}

function renderTrendsTable(trends, forChain) {
  if (!trends || !trends.length) {
    return '<div class="empty">Chưa có dữ liệu từ khóa nổi bật.</div>';
  }
  let html = '<table><thead><tr>' +
    '<th>#</th><th>Trạng thái</th><th>Hạng</th><th>Từ khóa</th><th>Hot value</th><th>Tăng</th><th>Thao tác</th>' +
    '</tr></thead><tbody>';
  trends.forEach((r, idx) => {
    const st = String(r.status || "NEW").toUpperCase();
    const pillCls = st === "SPIKE" ? "spike" : "new";
    const pct = (r.growth_pct !== "" && r.growth_pct !== null && r.growth_pct !== undefined && st === "SPIKE")
      ? `+${r.growth_pct}%` : "-";
    const hotNum = Number(r.hot_value || 0).toLocaleString("en-US");
    const kwJs = JSON.stringify(String(r.keyword || ""));
    const btnLabel = forChain ? "Chọn từ khóa này" : "Phân tích kịch bản &rarr;";
    const fnCall = forChain ? `pickChainKeyword(${kwJs})` : `jumpToScript(${kwJs})`;
    html += `<tr>
      <td>${idx + 1}</td>
      <td><span class="pill ${pillCls}">${esc(st)}</span></td>
      <td>#${esc(r.rank)}</td>
      <td class="zh"><strong>${esc(r.keyword)}</strong></td>
      <td>${hotNum}</td>
      <td>${esc(pct)}</td>
      <td><button class="secondary sm" onclick='${fnCall}'>${btnLabel}</button></td>
    </tr>`;
  });
  html += '</tbody></table>';
  return html;
}

function renderScriptsTable(rows, showKeywordCol = false) {
  if (!rows || !rows.length) {
    return '<div class="empty">Chưa có dữ liệu kịch bản.</div>';
  }
  let html = '<table><thead><tr>' +
    '<th>Video / Tác giả</th>' +
    (showKeywordCol ? '<th>Từ khóa</th>' : '') +
    '<th>Lời thoại tiếng Trung (transcript_zh)</th>' +
    '<th>Hook mở đầu (VI)</th><th>Nội dung chính (VI)</th><th>CTA (VI)</th>' +
    '</tr></thead><tbody>';
  rows.forEach(r => {
    const src = String(r.source || "db").toLowerCase();
    const srcPill = src === "cache" || src === "db"
      ? '<span class="pill cache">SQLITE</span>'
      : '<span class="pill gemini">GEMINI</span>';
    const likes = Number(r.likes || 0).toLocaleString("en-US");
    const vid = String(r.video_id || "");
    const dyLink = vid && !vid.startsWith("mock")
      ? `<a class="ext-link" href="https://www.douyin.com/video/${encodeURIComponent(vid)}" target="_blank">Mở bài gốc &nearr;</a>`
      : "";
    html += `<tr>
      <td style="min-width:165px">
        <div><strong>${esc(r.author || "(Không rõ)")}</strong></div>
        <div style="font-size:11.5px;color:var(--muted)">ID: ${esc(vid)}</div>
        <div style="font-size:11.5px;color:var(--emerald);font-weight:600">&hearts; ${likes}</div>
        <div style="margin-top:4px;display:flex;gap:8px;align-items:center">${srcPill} ${dyLink}</div>
      </td>
      ${showKeywordCol ? `<td class="zh" style="min-width:120px">${esc(r.keyword)}</td>` : ""}
      <td class="zh" style="min-width:250px;max-width:360px">${esc(r.transcript_zh)}</td>
      <td style="min-width:180px">${esc(r.hook_vi)}</td>
      <td style="min-width:240px">${esc(r.main_content_vi)}</td>
      <td style="min-width:140px">${esc(r.cta_vi)}</td>
    </tr>`;
  });
  html += '</tbody></table>';
  return html;
}

function renderCsvFiles(files) {
  const box = document.getElementById("csv-list");
  if (!files || !files.length) {
    box.innerHTML = '<div class="empty">Chưa có file CSV nào trong output/.</div>';
    return;
  }
  box.innerHTML = files.map(f => {
    const nJs = JSON.stringify(f.name);
    return `<div class="file-item">
      <div>
        <div><strong>${esc(f.name)}</strong></div>
        <div class="file-meta">${f.size_kb} KB &bull; ${esc(f.modified)}</div>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap">
        <button class="sm" onclick='previewCsvOnWeb(${nJs})'>Xem trên Web</button>
        <button class="success sm" onclick='downloadCsvFile(${nJs})'>Tải về mở Excel</button>
        <button class="secondary sm" onclick='openCsvFile(${nJs})'>Mở trực tiếp</button>
      </div>
    </div>`;
  }).join("");
}

function renderChannels(channels) {
  const box = document.getElementById("channel-list");
  if (!channels || !channels.length) {
    box.innerHTML = '<div class="empty">Chưa có kênh nào được tải trong downloads/.</div>';
    return;
  }
  box.innerHTML = channels.map(c => {
    const nJs = JSON.stringify(c.name);
    return `<div class="file-item">
      <div style="word-break:break-all">
        <div><strong>${esc(c.name)}</strong></div>
        <div class="file-meta">${c.video_count} video MP4 &bull; Cập nhật: ${esc(c.modified)}</div>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;flex-shrink:0">
        <button class="sm" onclick='viewChannelVideos(${nJs})'>Xem &amp; tải video</button>
        <button class="secondary sm" onclick='copyPath("downloads", ${nJs})'>Copy đường dẫn</button>
        <button class="secondary sm" onclick='openFolder("downloads", ${nJs})'>Mở Explorer</button>
      </div>
    </div>`;
  }).join("");
}

function appendLogs(lines) {
  if (!lines || !lines.length) return;
  const box = document.getElementById("log-box");
  const frag = document.createDocumentFragment();
  lines.forEach(item => {
    const div = document.createElement("div");
    const t = item.text || "";
    let cls = "log-line";
    if (t.includes("[LỖI]") || t.includes("THẤT BẠI") || t.includes("Lỗi")) cls += " err";
    else if (t.includes("[OK]") || t.includes("Hoàn tất") || t.includes("Đã xuất CSV")) cls += " ok";
    else if (t.includes("[CACHE]")) cls += " cache";
    else if (t.includes("[GEMINI]")) cls += " ai";
    div.className = cls;
    div.innerHTML = `<span class="ts">${esc(item.time)}</span>${esc(t)}`;
    frag.appendChild(div);
  });
  box.appendChild(frag);
  if (document.getElementById("chk-autoscroll").checked) {
    box.scrollTop = box.scrollHeight;
  }
}

function pickChainKeyword(kw) {
  document.getElementById("inp-chain-keyword").value = kw;
  document.getElementById("inp-chain-keyword").focus();
  showToast("Đã chọn từ khóa: " + kw);
}

function jumpToScript(kw) {
  document.getElementById("inp-keyword").value = kw;
  switchTab("t3");
  showToast("Đã điền từ khóa '" + kw + "' sang Tính năng 3.");
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    showToast("Đã copy đường dẫn: " + text);
  } catch (e) {
    prompt("Copy đường dẫn bên dưới:", text);
  }
}

function copyPath(target, sub = "") {
  let base = target === "output" ? appPaths.output_dir : appPaths.download_dir;
  if (sub) base = base + "\\" + sub;
  copyText(base);
}

async function viewChannelVideos(channelName) {
  try {
    const res = await fetch("/api/channel-videos?channel=" + encodeURIComponent(channelName));
    const data = await res.json();
    const wrap = document.getElementById("channel-videos-box");
    const list = document.getElementById("channel-videos-list");
    document.getElementById("lbl-active-channel").textContent = channelName + ` (${(data.videos || []).length} video)`;
    wrap.style.display = "block";
    if (!data.videos || !data.videos.length) {
      list.innerHTML = '<div class="empty">Thư mục kênh chưa có file MP4 nào.</div>';
      return;
    }
    list.innerHTML = data.videos.map(v => {
      const playUrl = `/api/video?channel=${encodeURIComponent(channelName)}&name=${encodeURIComponent(v.name)}`;
      const dlUrl = playUrl + "&download=1";
      return `<div class="file-item">
        <div>
          <div><strong>${esc(v.name)}</strong></div>
          <div class="file-meta">${v.size_mb} MB &bull; ${esc(v.modified)}</div>
        </div>
        <div style="display:flex;gap:6px">
          <a href="${playUrl}" target="_blank" style="text-decoration:none"><button type="button" class="secondary sm">Xem thử</button></a>
          <a href="${dlUrl}" style="text-decoration:none"><button type="button" class="success sm">Tải MP4</button></a>
        </div>
      </div>`;
    }).join("");
  } catch (e) { showToast("Lỗi tải danh sách video: " + e.message); }
}

async function previewCsvOnWeb(name) {
  try {
    await apiPost("/api/load-csv", { name });
    showToast("Đã nạp bảng dữ liệu từ " + name);
    pollState();
  } catch (e) { showToast("Lỗi nạp CSV: " + e.message); }
}

function openCookieModal() {
  document.getElementById("cookie-modal").classList.add("show");
  document.getElementById("inp-cookie-raw").focus();
}

function closeCookieModal() {
  document.getElementById("cookie-modal").classList.remove("show");
}

async function saveCookie() {
  const raw = document.getElementById("inp-cookie-raw").value.trim();
  if (!raw) { showToast("Vui lòng dán chuỗi Cookie vào ô trước."); return; }
  const btn = document.getElementById("btn-save-cookie");
  btn.disabled = true;
  try {
    const res = await apiPost("/api/cookie", { cookie: raw });
    showToast(res.message || "Đã cập nhật Cookie thành công!");
    document.getElementById("inp-cookie-raw").value = "";
    closeCookieModal();
  } catch (e) {
    showToast("Lỗi Cookie: " + e.message);
  } finally {
    btn.disabled = false;
  }
}

function debounceLibrary() {
  clearTimeout(window._libTimer);
  window._libTimer = setTimeout(loadLibrary, 300);
}

async function loadLibrary() {
  const q = document.getElementById("inp-lib-q").value.trim();
  const kw = document.getElementById("sel-lib-kw").value;
  const sort = document.getElementById("sel-lib-sort").value;
  const url = `/api/library?q=${encodeURIComponent(q)}&keyword=${encodeURIComponent(kw)}&sort=${encodeURIComponent(sort)}`;
  try {
    const res = await fetch(url);
    const data = await res.json();
    document.getElementById("lib-count").textContent = (data.rows || []).length;
    document.getElementById("lib-table-wrap").innerHTML = renderScriptsTable(data.rows || [], true);

    const sel = document.getElementById("sel-lib-kw");
    const curVal = sel.value;
    let opts = '<option value="">-- Tất cả từ khóa --</option>';
    (data.keywords || []).forEach(item => {
      const selected = item.keyword === curVal ? "selected" : "";
      opts += `<option value="${esc(item.keyword)}" ${selected}>${esc(item.keyword)} (${item.count})</option>`;
    });
    sel.innerHTML = opts;
  } catch (e) {
    showToast("Không tải được kho kịch bản: " + e.message);
  }
}

async function exportLibraryCsv() {
  const q = document.getElementById("inp-lib-q").value.trim();
  const kw = document.getElementById("sel-lib-kw").value;
  const sort = document.getElementById("sel-lib-sort").value;
  try {
    const res = await apiPost("/api/library/export", { q, keyword: kw, sort });
    showToast("Đã xuất file: " + res.filename);
    downloadCsvFile(res.filename);
    pollState();
  } catch (e) { showToast("Lỗi xuất CSV: " + e.message); }
}

async function stopCurrentTask() {
  try {
    await apiPost("/api/stop");
    showToast("Đã gửi lệnh dừng — đang kết thúc luồng hiện tại...");
    pollState();
  } catch (e) { showToast("Lỗi: " + e.message); }
}

async function runTrendScan() {
  try {
    await apiPost("/api/run/trends");
    showToast("Đang quét bảng xếp hạng Douyin...");
    pollState();
  } catch (e) { showToast("Lỗi: " + e.message); }
}

async function runChannelDownload() {
  const secUid = document.getElementById("inp-sec-uid").value.trim();
  if (!secUid) { showToast("Vui lòng nhập sec_uid hoặc link kênh Douyin."); return; }
  const maxVideos = parseInt(document.getElementById("inp-ch-max").value, 10) || 0;
  const workers = parseInt(document.getElementById("sel-ch-workers").value, 10) || 4;
  const quality = document.getElementById("sel-ch-quality").value;
  try {
    await apiPost("/api/run/channel", {
      sec_uid: secUid,
      max_videos: maxVideos,
      workers,
      prefer_low_size: quality === "fast",
    });
    showToast(`Đang tải video kênh (${workers} luồng song song)...`);
    pollState();
  } catch (e) { showToast("Lỗi: " + e.message); }
}

async function runKeywordScripts() {
  const kw = document.getElementById("inp-keyword").value.trim();
  const limit = parseInt(document.getElementById("inp-limit").value, 10) || 20;
  const workers = parseInt(document.getElementById("sel-workers").value, 10) || 3;
  const maxDur = parseInt(document.getElementById("sel-duration").value, 10) || 0;
  const sortType = parseInt(document.getElementById("sel-sort").value, 10) || 0;
  const pubTime = parseInt(document.getElementById("sel-pubtime").value, 10) || 0;
  const minLikes = parseInt(document.getElementById("inp-min-likes").value, 10) || 0;
  if (!kw) { showToast("Vui lòng nhập từ khóa cần tìm."); return; }
  try {
    await apiPost("/api/run/scripts", {
      keyword: kw,
      limit,
      workers,
      max_duration_sec: maxDur,
      sort_type: sortType,
      publish_time: pubTime,
      min_likes: minLikes,
    });
    showToast(`Đang phân tích kịch bản (${workers} luồng)...`);
    pollState();
  } catch (e) { showToast("Lỗi: " + e.message); }
}

async function runVideoUrls() {
  const rawUrls = document.getElementById("inp-video-urls").value.trim();
  const mode = document.getElementById("sel-url-mode").value;
  const workers = parseInt(document.getElementById("sel-workers").value, 10) || 3;
  if (!rawUrls) { showToast("Hãy dán ít nhất 1 link hoặc ID video Douyin."); return; }
  try {
    await apiPost("/api/run/urls", { urls: rawUrls, mode, workers });
    showToast("Đang xử lý danh sách link video...");
    pollState();
  } catch (e) { showToast("Lỗi: " + e.message); }
}

async function runChainPipeline() {
  const kw = document.getElementById("inp-chain-keyword").value.trim();
  const limit = parseInt(document.getElementById("inp-chain-limit").value, 10) || 20;
  const workers = parseInt(document.getElementById("sel-chain-workers").value, 10) || 3;
  const maxDur = parseInt(document.getElementById("sel-chain-duration").value, 10) || 0;
  const sortType = parseInt(document.getElementById("sel-chain-sort").value, 10) || 0;
  const minLikes = parseInt(document.getElementById("inp-chain-min-likes").value, 10) || 0;
  if (!kw) { showToast("Hãy chọn hoặc nhập 1 từ khóa ở Bước 2 trước."); return; }
  try {
    document.getElementById("inp-keyword").value = kw;
    document.getElementById("inp-limit").value = limit;
    document.getElementById("sel-workers").value = String(workers);
    document.getElementById("sel-duration").value = String(maxDur);
    document.getElementById("sel-sort").value = String(sortType);
    document.getElementById("inp-min-likes").value = String(minLikes);
    await apiPost("/api/run/scripts", {
      keyword: kw,
      limit,
      workers,
      max_duration_sec: maxDur,
      sort_type: sortType,
      publish_time: 0,
      min_likes: minLikes,
    });
    switchTab("t3");
    showToast(`Đang chạy Tính năng 3 (${workers} luồng) cho: ` + kw);
    pollState();
  } catch (e) { showToast("Lỗi: " + e.message); }
}

async function openFolder(target, name = "") {
  try {
    const res = await apiPost("/api/open", { target, name });
    if (res.path) showToast("Đã gọi mở Explorer: " + res.path);
  } catch (e) { showToast("Không mở được thư mục: " + e.message); }
}

async function openCsvFile(name) {
  const targetName = name || currentLastCsv;
  if (!targetName) return;
  try {
    const res = await apiPost("/api/open", { target: "csv", name: targetName });
    if (res.path) showToast("Đã gọi mở file: " + targetName);
  } catch (e) { showToast("Không mở được file CSV: " + e.message); }
}

function downloadCsvFile(name) {
  const targetName = name || currentLastCsv;
  if (!targetName) return;
  window.location.href = "/api/download-csv?name=" + encodeURIComponent(targetName);
}

async function clearLogs() {
  const data = await apiPost("/api/logs/clear");
  lastSeq = data.latest_seq || 0;
  document.getElementById("log-box").innerHTML = "";
}

let lastTrendsSig = "";
let lastScriptsSig = "";
let lastFilesSig = "";

async function pollState() {
  try {
    const res = await fetch("/api/state?since=" + lastSeq);
    const data = await res.json();

    const cfg = data.config;
    appPaths.output_dir = cfg.output_dir || "";
    appPaths.download_dir = cfg.download_dir || "";
    document.getElementById("lbl-output-dir").textContent = appPaths.output_dir;
    document.getElementById("lbl-download-dir").textContent = appPaths.download_dir;

    const bMode = document.getElementById("b-mode");
    bMode.textContent = cfg.mock_mode ? "MOCK MODE (Dữ liệu giả)" : "LIVE MODE (Douyin thật)";
    bMode.className = "badge " + (cfg.mock_mode ? "warn" : "ok");

    document.getElementById("b-api").textContent = "API: " + cfg.api_url;

    const bGem = document.getElementById("b-gemini");
    bGem.textContent = "Gemini: " + cfg.gemini_model + (cfg.has_gemini_key ? " (OK)" : " (Chưa có key)");
    bGem.className = "badge " + (cfg.has_gemini_key ? "ok" : "err");

    document.getElementById("b-db").textContent = "Kho kịch bản: " + (cfg.total_scripts || 0);

    if (!initializedLimit && cfg.max_videos) {
      document.getElementById("inp-limit").value = cfg.max_videos;
      document.getElementById("inp-chain-limit").value = cfg.max_videos;
      initializedLimit = true;
    }

    const t = data.task;
    const banner = document.getElementById("running-banner");
    banner.classList.toggle("show", t.running);
    if (t.running) {
      document.getElementById("running-label").textContent = t.stopping
        ? ("Đang dừng: " + t.task_label)
        : t.task_label;
      document.getElementById("running-time").textContent = t.elapsed_sec.toFixed(1) + "s";
      document.getElementById("btn-stop-task").disabled = t.stopping;
    }
    ["btn-scan-1", "btn-scan-4", "btn-dl-channel", "btn-run-scripts", "btn-run-urls", "btn-run-chain"].forEach(id => {
      document.getElementById(id).disabled = t.running;
    });

    if (data.logs && data.logs.length) {
      appendLogs(data.logs);
      lastSeq = data.latest_seq;
    }

    const tSig = JSON.stringify(data.trends || []);
    if (tSig !== lastTrendsSig) {
      lastTrendsSig = tSig;
      document.getElementById("trends-wrap-1").innerHTML = renderTrendsTable(data.trends, false);
      document.getElementById("trends-wrap-4").innerHTML = renderTrendsTable(data.trends, true);
    }

    currentLastCsv = t.last_csv_name || "";
    const hasScriptCsv = currentLastCsv.startsWith("scripts_");
    document.getElementById("btn-open-last-csv").disabled = !currentLastCsv;
    document.getElementById("btn-exec-last-csv").disabled = !currentLastCsv;
    document.getElementById("script-csv-label").textContent = hasScriptCsv ? `(${currentLastCsv})` : "";

    const sSig = JSON.stringify(data.scripts || []);
    if (sSig !== lastScriptsSig) {
      lastScriptsSig = sSig;
      document.getElementById("scripts-wrap").innerHTML = renderScriptsTable(data.scripts, false);
    }

    const fSig = JSON.stringify([data.csv_files, data.channels]);
    if (fSig !== lastFilesSig) {
      lastFilesSig = fSig;
      renderCsvFiles(data.csv_files);
      renderChannels(data.channels);
    }
  } catch (err) {
    // Tạm mất kết nối khi khởi động lại server
  }
}

pollState();
setInterval(pollState, 1000);
</script>
</body>
</html>
"""


_RANGE_RE = re.compile(r"bytes=(\d+)-(\d*)")


# ---------------------------------------------------------------------------
# HTTP Request Handler
# ---------------------------------------------------------------------------
class _UIHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def _safe_write(self, data: bytes) -> bool:
        try:
            self.wfile.write(data)
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return False

    def _send_json(self, payload: dict, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self._safe_write(raw)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def _serve_mp4(self, full_path: str, fname: str, as_download: bool) -> None:
        size = os.path.getsize(full_path)
        quoted = urllib.parse.quote(fname)
        disp = f"attachment; filename*=UTF-8''{quoted}" if as_download else f"inline; filename*=UTF-8''{quoted}"
        range_hdr = self.headers.get("Range", "")
        m = _RANGE_RE.match(range_hdr) if (range_hdr and not as_download) else None

        try:
            if m:
                start = min(int(m.group(1)), max(0, size - 1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else (size - 1)
                if start > end:
                    start = 0
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(length))
                self.send_header("Content-Disposition", disp)
                self.end_headers()
                with open(full_path, "rb") as f:
                    f.seek(start)
                    rem = length
                    while rem > 0:
                        chunk = f.read(min(1024 * 512, rem))
                        if not chunk or not self._safe_write(chunk):
                            break
                        rem -= len(chunk)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", disp)
                self.end_headers()
                with open(full_path, "rb") as f:
                    while True:
                        chunk = f.read(1024 * 512)
                        if not chunk or not self._safe_write(chunk):
                            break
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if route == "/api/ping":
            self._send_json({"ok": True, "app": "douyin-suite"})
            return

        if route == "/":
            body = INDEX_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._safe_write(body)
            return

        if route == "/api/state":
            try:
                since = int((qs.get("since") or ["0"])[0])
            except ValueError:
                since = 0
            logs, latest_seq = LOG_HUB.get_since(since)
            with STATE.lock:
                trends = list(STATE.last_trends)
                scripts = list(STATE.last_scripts)
            total_scripts = sum(item["count"] for item in db.get_script_keywords())
            self._send_json({
                "ok": True,
                "config": {
                    "mock_mode": config.MOCK_MODE,
                    "api_url": config.DOUYIN_API_BASE_URL,
                    "gemini_model": config.GEMINI_MODEL,
                    "has_gemini_key": config.has_gemini_key(),
                    "max_videos": config.MAX_VIDEOS,
                    "output_dir": config.OUTPUT_DIR,
                    "download_dir": config.DOWNLOAD_DIR,
                    "total_scripts": total_scripts,
                },
                "task": STATE.snapshot(),
                "logs": logs,
                "latest_seq": latest_seq,
                "trends": trends,
                "scripts": scripts,
                "csv_files": _list_output_csvs(),
                "channels": _list_downloaded_channels(),
            })
            return

        if route == "/api/library":
            q = (qs.get("q") or [""])[0]
            kw = (qs.get("keyword") or [""])[0]
            sort_by = (qs.get("sort") or ["created_desc"])[0]
            rows = db.query_video_scripts(search_text=q, keyword_filter=kw, sort_by=sort_by, limit=500)
            self._send_json({
                "ok": True,
                "rows": rows,
                "keywords": db.get_script_keywords(),
            })
            return

        if route == "/api/channel-videos":
            ch = (qs.get("channel") or [""])[0]
            self._send_json({"ok": True, "videos": _list_channel_videos(ch)})
            return

        if route == "/api/video":
            ch = os.path.basename((qs.get("channel") or [""])[0])
            fname = os.path.basename((qs.get("name") or [""])[0])
            as_dl = (qs.get("download") or ["0"])[0] == "1"
            full_path = os.path.join(config.DOWNLOAD_DIR, ch, fname)
            if not ch or not fname or not os.path.isfile(full_path):
                self._send_json({"ok": False, "error": "Không tìm thấy video."}, status=404)
                return
            self._serve_mp4(full_path, fname, as_dl)
            return

        if route == "/api/download-csv":
            raw_name = (qs.get("name") or [""])[0]
            safe_name = os.path.basename(raw_name)
            full_path = os.path.join(config.OUTPUT_DIR, safe_name)
            if not safe_name or not os.path.isfile(full_path):
                self._send_json({"ok": False, "error": "Không tìm thấy file CSV."}, status=404)
                return
            with open(full_path, "rb") as f:
                data = f.read()
            quoted = urllib.parse.quote(safe_name)
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quoted}")
            self.end_headers()
            self._safe_write(data)
            return

        self._send_json({"ok": False, "error": "Not found"}, status=404)

    def do_POST(self) -> None:
        route = urllib.parse.urlparse(self.path).path
        body = self._read_json_body()

        if route == "/api/logs/clear":
            seq = LOG_HUB.clear()
            self._send_json({"ok": True, "latest_seq": seq})
            return

        if route == "/api/stop":
            ok, msg = _request_stop()
            self._send_json({"ok": ok, "message": msg, "error": "" if ok else msg}, status=200 if ok else 400)
            return

        if route == "/api/cookie":
            raw_cookie = str(body.get("cookie") or "")
            ok, msg = _save_douyin_cookie(raw_cookie)
            self._send_json({"ok": ok, "message": msg, "error": "" if ok else msg}, status=200 if ok else 400)
            return

        if route == "/api/library/export":
            q = str(body.get("q") or "")
            kw = str(body.get("keyword") or "")
            sort_by = str(body.get("sort") or "created_desc")
            rows = db.query_video_scripts(search_text=q, keyword_filter=kw, sort_by=sort_by, limit=2000)
            if not rows:
                self._send_json({"ok": False, "error": "Không có kịch bản nào khớp bộ lọc để xuất."}, status=400)
                return
            for r in rows:
                vid = r.get("video_id", "")
                r["video_url"] = f"https://www.douyin.com/video/{vid}" if vid else ""
                r["source"] = "sqlite"
            tag = features._safe_filename(kw or q or "all", 30)
            fname = f"scripts_library_{tag}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
            features.export_csv(rows, fname)
            self._send_json({"ok": True, "filename": fname, "count": len(rows)})
            return

        if route == "/api/run/trends":
            ok, msg = _start_background_task(
                "trends",
                "Tính năng 1: Quét bảng xếp hạng Douyin",
                _job_trend_scan,
            )
            self._send_json({"ok": ok, "message": msg, "error": "" if ok else msg}, status=200 if ok else 409)
            return

        if route == "/api/run/channel":
            sec_uid = str(body.get("sec_uid") or "").strip()
            if not sec_uid:
                self._send_json({"ok": False, "error": "Chưa nhập sec_uid hoặc link kênh."}, status=400)
                return
            max_videos = max(0, int(body.get("max_videos") or 0))
            workers = max(1, min(8, int(body.get("workers") or 4)))
            prefer_low = bool(body.get("prefer_low_size"))
            ok, msg = _start_background_task(
                "channel",
                f"Tính năng 2: Tải video kênh ({workers} luồng)",
                lambda stop_ev: _job_channel_download(sec_uid, max_videos, workers, prefer_low, stop_ev),
            )
            self._send_json({"ok": ok, "message": msg, "error": "" if ok else msg}, status=200 if ok else 409)
            return

        if route == "/api/run/scripts":
            if not config.has_gemini_key():
                self._send_json(
                    {"ok": False, "error": "Chưa cấu hình GEMINI_API_KEY trong file .env."},
                    status=400,
                )
                return
            keyword = str(body.get("keyword") or "").strip()
            if not keyword:
                self._send_json({"ok": False, "error": "Chưa nhập từ khóa."}, status=400)
                return
            limit = max(1, min(100, int(body.get("limit") or config.MAX_VIDEOS)))
            workers = max(1, min(6, int(body.get("workers") or 3)))
            max_dur = max(0, int(body.get("max_duration_sec") or 0))
            sort_type = int(body.get("sort_type") or 0)
            pub_time = int(body.get("publish_time") or 0)
            min_likes = max(0, int(body.get("min_likes") or 0))
            ok, msg = _start_background_task(
                "scripts",
                f"Tính năng 3: Phân tích {limit} video cho '{keyword}' ({workers} luồng)",
                lambda stop_ev: _job_keyword_scripts(
                    keyword, limit, workers, max_dur, sort_type, pub_time, min_likes, stop_ev
                ),
            )
            self._send_json({"ok": ok, "message": msg, "error": "" if ok else msg}, status=200 if ok else 409)
            return

        if route == "/api/run/urls":
            raw_urls = str(body.get("urls") or "").strip()
            mode = str(body.get("mode") or "script")
            workers = max(1, min(6, int(body.get("workers") or 3)))
            if not raw_urls:
                self._send_json({"ok": False, "error": "Chưa nhập link video."}, status=400)
                return
            if mode in ("script", "both") and not config.has_gemini_key():
                self._send_json({"ok": False, "error": "Chưa có GEMINI_API_KEY trong .env."}, status=400)
                return
            ok, msg = _start_background_task(
                "urls",
                f"Xử lý danh sách Link video ({mode})",
                lambda stop_ev: _job_video_urls(raw_urls, mode, workers, stop_ev),
            )
            self._send_json({"ok": ok, "message": msg, "error": "" if ok else msg}, status=200 if ok else 409)
            return

        if route == "/api/load-csv":
            safe_name = os.path.basename(str(body.get("name") or ""))
            full_path = os.path.join(config.OUTPUT_DIR, safe_name)
            if not safe_name or not os.path.isfile(full_path):
                self._send_json({"ok": False, "error": "Không tìm thấy file CSV."}, status=404)
                return
            rows = _read_csv_rows(full_path)
            with STATE.lock:
                STATE.last_csv_path = full_path
                if safe_name.startswith("scripts_"):
                    STATE.last_scripts = rows
                elif safe_name.startswith("trends_"):
                    STATE.last_trends = rows
            self._send_json({"ok": True, "rows": len(rows)})
            return

        if route == "/api/shutdown":
            with STATE.lock:
                if STATE.running:
                    self._send_json({"ok": False, "error": "Server đang bận chạy tác vụ."}, status=409)
                    return
            self._send_json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        if route == "/api/open":
            target = str(body.get("target") or "")
            name = os.path.basename(str(body.get("name") or ""))
            config.ensure_dirs()
            try:
                if target == "output":
                    opened = _open_in_windows(config.OUTPUT_DIR)
                elif target == "downloads":
                    sub = os.path.join(config.DOWNLOAD_DIR, name) if name else config.DOWNLOAD_DIR
                    opened = _open_in_windows(sub if os.path.isdir(sub) else config.DOWNLOAD_DIR)
                elif target == "csv":
                    csv_path = os.path.join(config.OUTPUT_DIR, name) if name else STATE.last_csv_path
                    if not csv_path or not os.path.isfile(csv_path):
                        self._send_json({"ok": False, "error": "Không tìm thấy file CSV."}, status=404)
                        return
                    opened = _open_in_windows(csv_path)
                else:
                    self._send_json({"ok": False, "error": "Mục tiêu mở không hợp lệ."}, status=400)
                    return
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)
                return
            self._send_json({"ok": True, "path": opened})
            return

        self._send_json({"ok": False, "error": "Not found"}, status=404)


def _is_existing_ui_alive(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/api/ping", timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("app") == "douyin-suite")
    except Exception:
        return False


def main() -> None:
    no_browser = "--no-browser" in sys.argv
    takeover = "--takeover" in sys.argv
    config.ensure_dirs()
    db.init_db()
    _preload_latest_files()

    url = f"http://{UI_HOST}:{UI_PORT}"
    if _is_existing_ui_alive(url):
        if takeover:
            try:
                req = urllib.request.Request(f"{url}/api/shutdown", data=b"{}", headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=2.0).read()
                time.sleep(0.8)
            except Exception:
                print(f"[UI] Server hiện tại đang bận xử lý tác vụ -> Mở trình duyệt tới {url}")
                if not no_browser:
                    webbrowser.open(url)
                return
        else:
            print(f"[UI] Douyin Suite đã đang chạy tại {url} -> Mở trình duyệt.")
            if not no_browser:
                webbrowser.open(url)
            return

    sys.stdout = _StreamTee(sys.__stdout__, LOG_HUB)
    sys.stderr = _StreamTee(sys.__stderr__, LOG_HUB)

    server = ThreadingHTTPServer((UI_HOST, UI_PORT), _UIHandler)
    print(f"[UI] Douyin Suite Web UI sẵn sàng tại: {url}")
    print(f"[UI] MOCK_MODE={config.MOCK_MODE} | API={config.DOUYIN_API_BASE_URL} | Model={config.GEMINI_MODEL}")
    print("[UI] Giữ cửa sổ nền này chạy trong lúc dùng. Bấm Ctrl+C để tắt server.")

    if not no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[UI] Đang tắt Web UI...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
