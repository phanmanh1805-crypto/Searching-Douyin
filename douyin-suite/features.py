"""Logic các tính năng của douyin-suite (xử lý đa luồng tăng tốc) + xuất CSV (utf-8-sig)."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import os
import random
import threading
import time

import config
import db
import douyin_api
import media_ai

CSV_COLUMNS = [
    "video_id", "keyword", "author", "likes", "desc", "video_url",
    "transcript_zh", "hook_vi", "main_content_vi", "cta_vi", "source", "created_at",
]

TREND_CSV_COLUMNS = ["rank", "keyword", "status", "hot_value", "prev_hot_value", "growth", "growth_pct", "scanned_at"]

# Từ khóa đã có ở lần quét trước được coi là "đột biến" nếu hot_value tăng từ mức này trở lên
SPIKE_MIN_GROWTH_PCT = 10.0

_INVALID_FILENAME_CHARS = '<>:"/\\|?*\n\r\t'


def _safe_filename(text: str, max_len: int = 40) -> str:
    cleaned = "".join("_" if ch in _INVALID_FILENAME_CHARS else ch for ch in str(text)).strip(" ._")
    return (cleaned or "keyword")[:max_len]


def _remove_file(path: str) -> None:
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        print(f"  [CẢNH BÁO] Không xóa được {path}: {exc}")


def _is_stopped(stop_event: threading.Event | None) -> bool:
    return stop_event is not None and stop_event.is_set()


def export_csv(rows: list[dict], filename: str, columns: list[str] | None = None) -> str:
    """Ghi CSV vào output/ với utf-8-sig để Excel hiển thị đúng tiếng Việt/Trung."""
    config.ensure_dirs()
    columns = columns or CSV_COLUMNS
    path = os.path.join(config.OUTPUT_DIR, filename)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({col: row.get(col, "") for col in columns})
    return path


# ---------------------------------------------------------------------------
# TÍNH NĂNG 1: Quét bảng xếp hạng -> lọc NEW / tăng nhiệt đột biến
# ---------------------------------------------------------------------------
def run_trend_scan() -> list[dict]:
    """Quét hot search, so với lần quét gần nhất trong DB.

    Trả về danh sách từ khóa NEW (mới xuất hiện) hoặc SPIKE (hot_value tăng >= SPIKE_MIN_GROWTH_PCT%),
    mỗi phần tử: {keyword, hot_value, rank, prev_hot_value, growth, growth_pct, status, scanned_at}.
    """
    config.ensure_dirs()
    db.init_db()
    print(f"\n[F1] Quét bảng xếp hạng Douyin | MOCK_MODE={config.MOCK_MODE}")
    try:
        current = douyin_api.get_hot_trends()
    except Exception as exc:
        print(f"[F1] Lỗi khi lấy bảng xếp hạng: {exc}")
        return []
    if not current:
        print("[F1] Bảng xếp hạng rỗng.")
        return []

    previous = db.get_latest_trends()
    prev_time = db.get_latest_scan_time()
    scanned_at = db.now_str()
    if prev_time == scanned_at:  # tránh trùng mốc thời gian nếu quét 2 lần trong cùng 1 giây
        time.sleep(1.1)
        scanned_at = db.now_str()
    saved = db.save_trends(current, scanned_at)
    print(f"[F1] Đã lưu {saved} từ khóa (lần quét {scanned_at}).")
    if not previous:
        print("[F1] Đây là lần quét đầu tiên -> mọi từ khóa đều là NEW. Quét lại sau để thấy biến động.")
    else:
        print(f"[F1] So sánh với lần quét trước: {prev_time} ({len(previous)} từ khóa).")

    results = []
    for item in current:
        try:
            keyword = item["keyword"]
            hot = int(item.get("hot_value", 0) or 0)
            row = {
                "keyword": keyword,
                "hot_value": hot,
                "rank": int(item.get("rank", 0) or 0),
                "prev_hot_value": "",
                "growth": "",
                "growth_pct": "",
                "status": "",
                "scanned_at": scanned_at,
            }
            if keyword not in previous:
                row["status"] = "NEW"
            else:
                prev_hot = previous[keyword]["hot_value"]
                growth = hot - prev_hot
                pct = (growth / prev_hot * 100) if prev_hot > 0 else (100.0 if growth > 0 else 0.0)
                row.update(prev_hot_value=prev_hot, growth=growth, growth_pct=round(pct, 1))
                if growth > 0 and pct >= SPIKE_MIN_GROWTH_PCT:
                    row["status"] = "SPIKE"
            if row["status"]:
                results.append(row)
        except Exception as exc:
            print(f"[F1] Bỏ qua 1 từ khóa lỗi: {item} -> {exc}")

    # NEW trước (theo hot_value), SPIKE sau (theo % tăng)
    results.sort(key=lambda r: (r["status"] != "NEW", -(r["growth_pct"] or 0), -r["hot_value"]))

    if not results:
        print("[F1] Không có từ khóa mới hoặc tăng nhiệt đột biến.")
        return []
    print(f"\n[F1] {len(results)} từ khóa nổi bật:")
    print(f"  {'#':>3}  {'Trạng thái':<10} {'Hạng':>4}  {'Hot value':>12}  {'Tăng':>8}  Từ khóa")
    for i, r in enumerate(results, start=1):
        pct = f"+{r['growth_pct']}%" if r["status"] == "SPIKE" else "-"
        print(f"  {i:>3}  {r['status']:<10} {r['rank']:>4}  {r['hot_value']:>12,}  {pct:>8}  {r['keyword']}")
    csv_path = export_csv(results, f"trends_{time.strftime('%Y%m%d_%H%M%S')}.csv", TREND_CSV_COLUMNS)
    print(f"[F1] Đã xuất CSV: {csv_path}")
    return results


# ---------------------------------------------------------------------------
# TÍNH NĂNG 2: Tải toàn bộ video không logo của 1 kênh (đa luồng song song)
# ---------------------------------------------------------------------------
def _parse_sec_uid(text: str) -> str:
    """Nhận sec_uid, link douyin.com/user/... hoặc văn bản chia sẻ rút gọn v.douyin.com."""
    return douyin_api.resolve_sec_uid(text)


def _download_channel_one(
    video: dict,
    sec_uid: str,
    channel_dir: str,
    stop_event: threading.Event | None,
) -> str:
    """Tải 1 video của kênh. Trả về 'new', 'cancelled' hoặc ném lỗi."""
    if _is_stopped(stop_event):
        return "cancelled"
    vid = video["video_id"]
    dest = os.path.join(channel_dir, f"{vid}.mp4")
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        print(f"  [CÓ SẴN] {vid}.mp4 đã có trên đĩa, ghi nhận vào DB.")
    else:
        print(f"  [TẢI] {vid} | {video.get('desc', '')[:45]}")
        if not media_ai.download_file(video["video_url"], dest, stop_event=stop_event):
            if _is_stopped(stop_event):
                return "cancelled"
            raise RuntimeError("Tải video thất bại.")
    db.save_downloaded_video(vid, sec_uid, video.get("author", ""), dest)
    return "new"


def run_channel_download(
    sec_uid: str,
    max_videos: int = 0,
    workers: int = 4,
    prefer_low_size: bool = False,
    stop_event: threading.Event | None = None,
) -> None:
    """Tải video của kênh (phân trang max_cursor, tải song song `workers` luồng), bỏ qua video đã có trong DB."""
    sec_uid = _parse_sec_uid(sec_uid)
    if not sec_uid:
        print("[F2] sec_uid rỗng.")
        return
    workers = max(1, min(8, int(workers or 4)))
    max_videos = max(0, int(max_videos or 0))
    config.ensure_dirs()
    db.init_db()

    quality_label = "Nhẹ (tiết kiệm dung lượng)" if prefer_low_size else "HD gốc nét nhất"
    limit_label = f"tối đa {max_videos} video mới" if max_videos > 0 else "toàn bộ kênh"
    print(
        f"\n[F2] Tải kênh {sec_uid[:36]} | {workers} luồng | {quality_label} | "
        f"Giới hạn: {limit_label} | MOCK_MODE={config.MOCK_MODE}"
    )

    downloaded_ids = db.get_downloaded_ids(sec_uid)
    print(f"[F2] DB đã có {len(downloaded_ids)} video của kênh này.")
    channel_dir = os.path.join(config.DOWNLOAD_DIR, _safe_filename(sec_uid, 60))
    os.makedirs(channel_dir, exist_ok=True)

    stats = {"new": 0, "skipped": 0, "failed": 0}
    seen = set()
    max_cursor, page, empty_pages = 0, 0, 0

    with ThreadPoolExecutor(max_workers=workers) as pool:
        while page < douyin_api.MAX_CHANNEL_PAGES:
            if _is_stopped(stop_event):
                print("\n[F2] Đã dừng theo yêu cầu người dùng.")
                break
            page += 1
            try:
                videos, next_cursor, has_more = douyin_api.get_channel_videos_page(
                    sec_uid, max_cursor, prefer_low_size=prefer_low_size
                )
            except Exception as exc:
                print(f"[F2] Lỗi khi lấy trang {page} (max_cursor={max_cursor}): {exc}. Dừng.")
                break
            print(f"\n[F2] Trang {page}: {len(videos)} video (max_cursor={max_cursor}).")
            empty_pages = 0 if videos else (empty_pages + 1)

            batch: list[dict] = []
            for video in videos:
                vid = video.get("video_id", "?")
                if vid in seen:
                    continue
                seen.add(vid)
                if vid in downloaded_ids or db.is_video_downloaded(vid):
                    stats["skipped"] += 1
                    print(f"  [BỎ QUA] {vid} đã tải trước đó.")
                    continue
                if max_videos > 0 and (stats["new"] + len(batch)) >= max_videos:
                    break
                batch.append(video)

            if batch:
                future_map = {
                    pool.submit(_download_channel_one, v, sec_uid, channel_dir, stop_event): v
                    for v in batch
                }
                for fut in as_completed(future_map):
                    vid = future_map[fut].get("video_id", "?")
                    try:
                        outcome = fut.result()
                        if outcome == "new":
                            stats["new"] += 1
                            downloaded_ids.add(vid)
                    except Exception as exc:
                        stats["failed"] += 1
                        print(f"  [LỖI] Video {vid}: {exc} -> bỏ qua.")

            if _is_stopped(stop_event):
                print("\n[F2] Đã dừng theo yêu cầu người dùng.")
                break
            if max_videos > 0 and stats["new"] >= max_videos:
                print(f"\n[F2] Đã tải đủ giới hạn {max_videos} video mới.")
                break
            if not has_more or next_cursor == max_cursor or empty_pages >= 5:
                break
            max_cursor = next_cursor
            time.sleep(random.uniform(0.6, 1.2))

    print(
        f"\n[F2] Hoàn tất: {stats['new']} video mới, {stats['skipped']} bỏ qua, "
        f"{stats['failed']} lỗi. Thư mục: {channel_dir}"
    )


# ---------------------------------------------------------------------------
# TÍNH NĂNG 3: Từ khóa -> video (luồng nhẹ) -> MP3 -> Gemini inline -> CSV
# ---------------------------------------------------------------------------
def _process_one_video(
    video: dict,
    keyword: str,
    stop_event: threading.Event | None = None,
) -> dict | None:
    """Xử lý 1 video: tải bản nhẹ -> tách MP3 -> xóa MP4 -> Gemini inline -> lưu DB."""
    if _is_stopped(stop_event):
        return None
    video_id = video["video_id"]
    mp4_path = os.path.join(config.TEMP_DIR, f"{video_id}.mp4")
    mp3_path = os.path.join(config.TEMP_DIR, f"{video_id}.mp3")
    try:
        if not (os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 0):
            if not media_ai.download_file(video["video_url"], mp4_path, stop_event=stop_event):
                if _is_stopped(stop_event):
                    return None
                raise RuntimeError("Tải video thất bại.")
            if _is_stopped(stop_event):
                return None
            if not media_ai.extract_mp3(mp4_path, mp3_path):
                raise RuntimeError("Tách MP3 thất bại.")
            _remove_file(mp4_path)  # Xóa MP4 ngay sau khi tách MP3 thành công
        else:
            print(f"  [MP3] Dùng lại file MP3 có sẵn cho {video_id}.")

        if _is_stopped(stop_event):
            return None
        analysis = media_ai.analyze_audio_gemini(mp3_path, video.get("desc", ""))
        record = db.save_video_script(video, keyword, analysis)
        _remove_file(mp3_path)
        return {**record, "video_url": video.get("video_url", ""), "source": "gemini"}
    finally:
        _remove_file(mp4_path)


def run_keyword_script_pipeline(
    keyword: str,
    limit: int,
    workers: int = 3,
    max_duration_sec: int = 0,
    sort_type: int = 0,
    publish_time: int = 0,
    min_likes: int = 0,
    stop_event: threading.Event | None = None,
) -> str:
    """Tìm `limit` video theo từ khóa, chép lời + tóm tắt song song, xuất CSV."""
    keyword = (keyword or "").strip()
    if not keyword:
        print("[F3] Từ khóa rỗng.")
        return ""
    limit = max(1, int(limit or config.MAX_VIDEOS))
    workers = max(1, min(6, int(workers or 3)))
    max_duration_sec = max(0, int(max_duration_sec or 0))
    sort_type = int(sort_type or 0)
    publish_time = int(publish_time or 0)
    min_likes = max(0, int(min_likes or 0))
    config.ensure_dirs()
    db.init_db()

    dur_label = f"<= {max_duration_sec}s" if max_duration_sec > 0 else "mọi thời lượng"
    sort_names = {0: "tổng hợp", 1: "nhiều tim nhất", 2: "mới nhất"}
    print(
        f"\n[F3] Từ khóa: '{keyword}' | Số video: {limit} | {workers} luồng | "
        f"Sắp xếp: {sort_names.get(sort_type, 'tổng hợp')} | Likes >= {min_likes} | "
        f"Thời lượng: {dur_label} | MOCK_MODE={config.MOCK_MODE}"
    )
    try:
        videos = douyin_api.search_videos(
            keyword,
            limit,
            max_duration_sec=max_duration_sec,
            sort_type=sort_type,
            publish_time=publish_time,
            min_likes=min_likes,
        )
    except Exception as exc:
        print(f"[F3] Lỗi khi tìm kiếm video: {exc}")
        return ""
    if not videos:
        print("[F3] Không tìm thấy video nào phù hợp.")
        return ""

    total = len(videos)
    ordered_rows: list[dict | None] = [None] * total
    pending: list[tuple[int, dict]] = []
    failed: list[str] = []

    # Kiểm tra cache DB trước cho toàn bộ danh sách (tức thời, không tốn luồng)
    for idx, video in enumerate(videos):
        vid = video.get("video_id", "?")
        cached = db.get_video_script(vid)
        if cached:
            ordered_rows[idx] = {**cached, "video_url": video.get("video_url", ""), "source": "cache"}
            print(f"[F3] ({idx + 1}/{total}) Video {vid} -> [CACHE] Lấy ngay từ SQLite.")
        else:
            pending.append((idx, video))

    if pending and not _is_stopped(stop_event):
        print(f"\n[F3] Bắt đầu xử lý song song {len(pending)} video mới bằng {workers} luồng...")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {}
            for idx, video in pending:
                vid = video.get("video_id", "?")
                print(f"[F3] ({idx + 1}/{total}) Đưa vào hàng đợi: {vid} | {video.get('author', '')}")
                fut = pool.submit(_process_one_video, video, keyword, stop_event)
                future_map[fut] = (idx, video)

            for fut in as_completed(future_map):
                idx, video = future_map[fut]
                vid = video.get("video_id", "?")
                try:
                    row = fut.result()
                    if row is not None:
                        ordered_rows[idx] = row
                        print(f"  [OK] ({idx + 1}/{total}) {vid} | Hook: {row.get('hook_vi', '')[:75]}")
                except Exception as exc:
                    failed.append(vid)
                    print(f"  [LỖI] ({idx + 1}/{total}) Video {vid} thất bại: {exc} -> chạy tiếp.")

    if _is_stopped(stop_event):
        print("\n[F3] Đã dừng sớm theo yêu cầu — vẫn xuất CSV cho các video đã hoàn thành.")

    rows = [r for r in ordered_rows if r is not None]
    print(f"\n[F3] Hoàn tất: {len(rows)} thành công, {len(failed)} lỗi.")
    if failed:
        print(f"[F3] Video lỗi: {', '.join(failed)}")
    if not rows:
        print("[F3] Không có dữ liệu để xuất CSV.")
        return ""

    filename = f"scripts_{_safe_filename(keyword)}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    csv_path = export_csv(rows, filename)
    print(f"[F3] Đã xuất CSV: {csv_path}")
    return csv_path


# ---------------------------------------------------------------------------
# TÍNH NĂNG MỞ RỘNG: Tải MP4 không logo & phân tích kịch bản từ danh sách Link Video
# ---------------------------------------------------------------------------
def run_video_urls_pipeline(
    raw_urls: str,
    mode: str = "script",
    workers: int = 3,
    stop_event: threading.Event | None = None,
) -> dict:
    """Xử lý danh sách link video Douyin lẻ (mode: 'script' | 'download' | 'both')."""
    config.ensure_dirs()
    db.init_db()
    ids = douyin_api.extract_video_ids(raw_urls)
    if not ids:
        print("[LINK] Không tìm thấy link hoặc ID video Douyin hợp lệ.")
        return {"csv_path": "", "downloaded": 0}

    want_download = mode in ("download", "both")
    want_script = mode in ("script", "both")
    workers = max(1, min(6, int(workers or 3)))
    single_dir = os.path.join(config.DOWNLOAD_DIR, "single_videos")
    if want_download:
        os.makedirs(single_dir, exist_ok=True)

    print(f"\n[LINK] Tìm thấy {len(ids)} video cần xử lý | Chế độ: {mode} | {workers} luồng")
    videos: list[dict] = []
    for vid in ids:
        if _is_stopped(stop_event):
            break
        try:
            # Nếu cần lưu MP4 cho người dùng xem thì lấy bản HD, nếu chỉ bóc kịch bản thì lấy bản nhẹ
            v = douyin_api.fetch_one_video(vid, prefer_low_size=(not want_download))
            if v:
                videos.append(v)
            else:
                print(f"  [BỎ QUA] Không lấy được dữ liệu video {vid} (có thể là bài ảnh hoặc đã xóa).")
        except Exception as exc:
            print(f"  [LỖI] Không lấy được thông tin video {vid}: {exc}")

    if not videos:
        return {"csv_path": "", "downloaded": 0}

    dl_count = 0
    ordered_rows: list[dict | None] = [None] * len(videos)

    def _handle_single(idx: int, video: dict) -> None:
        nonlocal dl_count
        if _is_stopped(stop_event):
            return
        vid = video["video_id"]
        saved_mp4 = ""
        if want_download:
            dest = os.path.join(single_dir, f"{vid}.mp4")
            if not (os.path.exists(dest) and os.path.getsize(dest) > 0):
                if media_ai.download_file(video["video_url"], dest, stop_event=stop_event):
                    db.save_downloaded_video(vid, "single_videos", video.get("author", ""), dest)
                    saved_mp4 = dest
                    dl_count += 1
            else:
                print(f"  [CÓ SẴN] {vid}.mp4 đã tồn tại trong single_videos/.")
                saved_mp4 = dest
                dl_count += 1

        if want_script and not _is_stopped(stop_event):
            cached = db.get_video_script(vid)
            if cached:
                ordered_rows[idx] = {**cached, "video_url": video.get("video_url", ""), "source": "cache"}
                print(f"  [CACHE] {vid} đã có kịch bản trong SQLite.")
                return
            if saved_mp4 and os.path.exists(saved_mp4):
                mp3_path = os.path.join(config.TEMP_DIR, f"{vid}.mp3")
                if not media_ai.extract_mp3(saved_mp4, mp3_path):
                    raise RuntimeError("Tách MP3 thất bại.")
                analysis = media_ai.analyze_audio_gemini(mp3_path, video.get("desc", ""))
                record = db.save_video_script(video, "(link lẻ)", analysis)
                _remove_file(mp3_path)
                ordered_rows[idx] = {**record, "video_url": video.get("video_url", ""), "source": "gemini"}
            else:
                row = _process_one_video(video, "(link lẻ)", stop_event=stop_event)
                if row is not None:
                    ordered_rows[idx] = row

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_handle_single, i, v): v["video_id"] for i, v in enumerate(videos)}
        for fut in as_completed(futs):
            vid = futs[fut]
            try:
                fut.result()
            except Exception as exc:
                print(f"  [LỖI] Video {vid}: {exc}")

    csv_path = ""
    if want_script:
        rows = [r for r in ordered_rows if r is not None]
        if rows:
            csv_path = export_csv(rows, f"scripts_links_{time.strftime('%Y%m%d_%H%M%S')}.csv")
            print(f"[LINK] Đã xuất CSV kịch bản: {csv_path}")
    if want_download:
        print(f"[LINK] Đã lưu {dl_count} video MP4 tại: {single_dir}")
    return {"csv_path": csv_path, "downloaded": dl_count}


if __name__ == "__main__":
    kw = input("Nhập từ khóa (Enter = 猫咪日常): ").strip() or "猫咪日常"
    raw_limit = input("Số video (Enter = 3): ").strip()
    n = int(raw_limit) if raw_limit.isdigit() else 3
    result = run_keyword_script_pipeline(kw, n)
    print(f"\nKết quả: {result or '(không có file)'}")
