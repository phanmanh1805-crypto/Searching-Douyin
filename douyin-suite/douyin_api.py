"""Gọi local API tương thích Evil0ctal/Douyin_TikTok_Download_API + dữ liệu giả (MOCK_MODE).

Mọi hàm public đều trả về object video chuẩn:
    {"video_id": str, "author": str, "likes": int, "desc": str, "video_url": str}
"""
import os
import random
import re
import time

import requests
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

import config

HOT_SEARCH_PATH = "/api/douyin/web/fetch_hot_search_result"
USER_POST_PATH = "/api/douyin/web/fetch_user_post_videos"
ONE_VIDEO_PATH = "/api/douyin/web/fetch_one_video"
GET_SEC_UID_PATH = "/api/douyin/web/get_sec_user_id"
GET_AWEME_ID_PATH = "/api/douyin/web/get_aweme_id"
# Các phiên bản API khác nhau đặt tên endpoint tìm kiếm khác nhau -> thử lần lượt
SEARCH_PATHS = [
    "/api/douyin/web/fetch_video_search_result",
    "/api/douyin/web/fetch_general_search_result",
]

CHANNEL_PAGE_SIZE = 20
SEARCH_PAGE_SIZE = 20
MAX_CHANNEL_PAGES = 200

_working_search_path = None
_api_session = requests.Session()


class EndpointNotFound(Exception):
    """Endpoint không tồn tại (HTTP 404) - không retry, thử endpoint khác."""


class ApiServerError(Exception):
    """Lỗi tạm thời phía server (5xx / 429) - sẽ được retry."""


# ---------------------------------------------------------------------------
# HTTP helper
# ---------------------------------------------------------------------------
@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=2, min=2, max=15),
    retry=retry_if_exception_type((requests.ConnectionError, requests.Timeout, ApiServerError)),
    reraise=True,
)
def _api_get(path: str, params: dict | None = None) -> dict:
    url = f"{config.DOUYIN_API_BASE_URL}{path}"
    resp = _api_session.get(url, params=params or {}, timeout=config.REQUEST_TIMEOUT)
    if resp.status_code == 404:
        raise EndpointNotFound(f"404: {path}")
    if resp.status_code == 429 or resp.status_code >= 500:
        raise ApiServerError(f"HTTP {resp.status_code} từ {path}: {resp.text[:200]}")
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} từ {path}: {resp.text[:200]}")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise ApiServerError(f"Phản hồi không phải JSON từ {path}") from exc
    if isinstance(payload, dict) and payload.get("code") not in (None, 200):
        raise ApiServerError(f"API trả code={payload.get('code')}: {str(payload)[:200]}")
    if isinstance(payload, dict) and "data" in payload:
        inner = payload["data"] if isinstance(payload["data"], dict) else {"_list": payload["data"]}
    else:
        inner = payload if isinstance(payload, dict) else {"_list": payload}
    sc = inner.get("status_code") if isinstance(inner, dict) else None
    if sc not in (None, 0):
        msg = inner.get("status_msg") or "Cần cập nhật Cookie Douyin mới trong douyin-web.yaml"
        raise RuntimeError(f"Douyin trả status_code={sc} ({msg})")
    nil_info = inner.get("search_nil_info") if isinstance(inner, dict) else None
    if isinstance(nil_info, dict) and nil_info.get("search_nil_type") == "verify_check":
        raise RuntimeError(
            "Douyin đang yêu cầu xác minh người dùng (verify_check) trên trang tìm kiếm. "
            "Hãy mở douyin.com/search tìm thử 1 từ khóa trên trình duyệt, hoàn tất xác minh (nếu có) rồi copy lại Cookie."
        )
    return inner


def _find_key(obj, key: str):
    """Tìm đệ quy giá trị đầu tiên có tên key trong dict/list lồng nhau."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for value in obj.values():
            found = _find_key(value, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_key(item, key)
            if found is not None:
                return found
    return None


def _to_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# Chuẩn hóa dữ liệu aweme -> object video chuẩn
# ---------------------------------------------------------------------------
def _clean_video_url(url: str) -> str:
    return url.replace("/playwm/", "/play/").replace("playwm", "play")


def _extract_play_url(aweme: dict, prefer_low_size: bool = False) -> str:
    """Lấy URL tải video không logo.

    - prefer_low_size=True (dùng cho Tính năng 3 tách âm thanh): ưu tiên luồng có dung lượng
      nhỏ nhất trong bit_rate (nhẹ hơn 5-8 lần, âm thanh giữ nguyên).
    - prefer_low_size=False (dùng cho Tính năng 2 tải kênh): ưu tiên luồng chất lượng cao nhất.
    """
    video = aweme.get("video") or {}
    ranked_streams: list[tuple[int, int, str]] = []
    for br in video.get("bit_rate") or []:
        if not isinstance(br, dict):
            continue
        pa = br.get("play_addr") or {}
        size = _to_int(pa.get("data_size"))
        bps = _to_int(br.get("bit_rate"))
        for u in pa.get("url_list") or []:
            if isinstance(u, str) and u.startswith("http") and not u.lower().endswith(".mp3"):
                ranked_streams.append((size if size > 0 else 10**12, bps if bps > 0 else 10**12, u))
                break

    if ranked_streams:
        if prefer_low_size:
            ranked_streams.sort(key=lambda item: (item[0], item[1]))
        else:
            ranked_streams.sort(key=lambda item: (0 if item[0] == 10**12 else item[0], 0 if item[1] == 10**12 else item[1]), reverse=True)
        return _clean_video_url(ranked_streams[0][2])

    candidates = []
    play_addr = video.get("play_addr") or {}
    candidates.extend(play_addr.get("url_list") or [])
    download_addr = video.get("download_addr") or {}
    candidates.extend(download_addr.get("url_list") or [])
    for url in candidates:
        if isinstance(url, str) and url.startswith("http") and not url.lower().endswith(".mp3"):
            return _clean_video_url(url)
    return ""


def _normalize_aweme(
    aweme: dict,
    prefer_low_size: bool = False,
    max_duration_sec: int = 0,
    min_likes: int = 0,
) -> dict | None:
    video_id = str(aweme.get("aweme_id") or "").strip()
    if not video_id:
        return None
    if aweme.get("images"):  # bài đăng dạng ảnh, không có video
        return None
    likes = _to_int((aweme.get("statistics") or {}).get("digg_count"))
    if min_likes > 0 and likes < min_likes:
        return None
    if max_duration_sec > 0:
        dur_ms = _to_int((aweme.get("video") or {}).get("duration"))
        if dur_ms > max_duration_sec * 1000:
            return None
    video_url = _extract_play_url(aweme, prefer_low_size=prefer_low_size)
    if not video_url:
        return None
    return {
        "video_id": video_id,
        "author": str((aweme.get("author") or {}).get("nickname") or ""),
        "likes": likes,
        "desc": str(aweme.get("desc") or "").strip(),
        "video_url": video_url,
    }


def _collect_awemes(data) -> list[dict]:
    """Lấy danh sách aweme thô từ nhiều dạng phản hồi khác nhau."""
    aweme_list = _find_key(data, "aweme_list")
    if isinstance(aweme_list, list) and aweme_list:
        return [a for a in aweme_list if isinstance(a, dict)]
    result = []
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        items = data.get("_list") if isinstance(data, dict) else None
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("aweme_info"), dict):
            result.append(item["aweme_info"])
        elif "aweme_id" in item:
            result.append(item)
        else:
            for sub in item.get("aweme_list") or item.get("sub_card_list") or []:
                if isinstance(sub, dict) and isinstance(sub.get("aweme_info"), dict):
                    result.append(sub["aweme_info"])
    return result


def _normalize_list(
    raw_list: list[dict],
    prefer_low_size: bool = False,
    max_duration_sec: int = 0,
    min_likes: int = 0,
) -> list[dict]:
    videos, seen = [], set()
    for aweme in raw_list:
        try:
            video = _normalize_aweme(
                aweme,
                prefer_low_size=prefer_low_size,
                max_duration_sec=max_duration_sec,
                min_likes=min_likes,
            )
        except Exception as exc:
            print(f"[API] Bỏ qua 1 video lỗi định dạng: {exc}")
            continue
        if video and video["video_id"] not in seen:
            seen.add(video["video_id"])
            videos.append(video)
    return videos


# ---------------------------------------------------------------------------
# MOCK DATA
# ---------------------------------------------------------------------------
_MOCK_KEYWORDS = [
    "冬季穿搭", "家常菜教程", "猫咪日常", "旅行vlog", "健身打卡", "护肤分享",
    "考研经验", "数码测评", "搞笑配音", "情侣日常", "露营装备", "宝宝辅食",
    "国潮新品", "街头美食", "手机摄影", "读书推荐", "职场干货", "汉服变装",
]
_MOCK_AUTHORS = ["小美的厨房", "阿杰旅行记", "猫奴日记", "健身达人Leo", "数码老王", "穿搭博主Yuki"]
_MOCK_PUBLIC_VIDEO = "https://www.w3schools.com/html/mov_bbb.mp4"


def _stable_number(text: str) -> int:
    """Số cố định theo chuỗi (hash() của Python thay đổi mỗi lần chạy)."""
    value = 7
    for ch in text:
        value = (value * 31 + ord(ch)) % 10_000_000_007
    return value


def _mock_video_url() -> str:
    for name in ("sample.mp4", "Sample.mp4"):
        path = os.path.join(config.BASE_DIR, name)
        if os.path.exists(path):
            return "file:///" + path.replace("\\", "/")
    return _MOCK_PUBLIC_VIDEO


def _mock_video(seed_text: str, index: int, author: str | None = None) -> dict:
    base = _stable_number(f"{seed_text}#{index}")
    rnd = random.Random(base)
    return {
        "video_id": f"mock{base}",
        "author": author or rnd.choice(_MOCK_AUTHORS),
        "likes": rnd.randint(1_000, 2_000_000),
        "desc": f"#{seed_text} 第{index + 1}条视频 超实用分享，记得点赞关注！",
        "video_url": _mock_video_url(),
    }


def _mock_hot_trends() -> list[dict]:
    picked = random.sample(_MOCK_KEYWORDS, 12)
    values = sorted((random.randint(500_000, 12_000_000) for _ in picked), reverse=True)
    return [{"keyword": kw, "hot_value": hv, "rank": i + 1} for i, (kw, hv) in enumerate(zip(picked, values))]


def _mock_channel_page(sec_uid: str, max_cursor: int) -> tuple[list[dict], int, bool]:
    total = 25
    start = max_cursor
    end = min(start + 10, total)
    author = _MOCK_AUTHORS[_stable_number(sec_uid) % len(_MOCK_AUTHORS)]
    videos = [_mock_video(f"channel:{sec_uid}", i, author) for i in range(start, end)]
    return videos, end, end < total


# ---------------------------------------------------------------------------
# PUBLIC API
# ---------------------------------------------------------------------------
def get_hot_trends() -> list[dict]:
    """Bảng xếp hạng hot search: [{"keyword": str, "hot_value": int, "rank": int}, ...]."""
    if config.MOCK_MODE:
        print("[API] MOCK_MODE: trả về bảng xếp hạng giả.")
        return _mock_hot_trends()
    data = _api_get(HOT_SEARCH_PATH)
    word_list = _find_key(data, "word_list") or []
    trends = []
    for i, item in enumerate(word_list):
        if not isinstance(item, dict):
            continue
        keyword = str(item.get("word") or "").strip()
        hot_val = _to_int(item.get("hot_value"))
        if not keyword or hot_val <= 0:
            continue
        trends.append({
            "keyword": keyword,
            "hot_value": hot_val,
            "rank": _to_int(item.get("position")) or (len(trends) + 1),
        })
    print(f"[API] Lấy được {len(trends)} từ khóa hot.")
    return trends


def get_channel_videos_page(
    sec_uid: str,
    max_cursor: int = 0,
    prefer_low_size: bool = False,
) -> tuple[list[dict], int, bool]:
    """1 trang video của kênh. Trả về (videos, next_max_cursor, has_more)."""
    if config.MOCK_MODE:
        return _mock_channel_page(sec_uid, max_cursor)
    data = _api_get(USER_POST_PATH, {"sec_user_id": sec_uid, "max_cursor": max_cursor, "count": CHANNEL_PAGE_SIZE})
    videos = _normalize_list(_collect_awemes(data), prefer_low_size=prefer_low_size)
    next_cursor = _to_int(_find_key(data, "max_cursor"))
    has_more = bool(_to_int(_find_key(data, "has_more")))
    return videos, next_cursor, has_more


def get_channel_videos(sec_uid: str) -> list[dict]:
    """Toàn bộ video của kênh (tự phân trang theo max_cursor)."""
    if config.MOCK_MODE:
        print("[API] MOCK_MODE: trả về video kênh giả.")
    all_videos, seen = [], set()
    max_cursor, page = 0, 0
    while page < MAX_CHANNEL_PAGES:
        page += 1
        try:
            videos, next_cursor, has_more = get_channel_videos_page(sec_uid, max_cursor)
        except Exception as exc:
            print(f"[API] Lỗi khi lấy trang {page} (max_cursor={max_cursor}): {exc}. Dừng phân trang.")
            break
        new_count = 0
        for v in videos:
            if v["video_id"] not in seen:
                seen.add(v["video_id"])
                all_videos.append(v)
                new_count += 1
        print(f"[API] Trang {page}: +{new_count} video (tổng {len(all_videos)}).")
        if not has_more or next_cursor == max_cursor or new_count == 0:
            break
        max_cursor = next_cursor
        time.sleep(random.uniform(1.5, 3.0))
    return all_videos


def _search_page(
    keyword: str,
    offset: int,
    count: int,
    max_duration_sec: int = 0,
    sort_type: int = 0,
    publish_time: int = 0,
    min_likes: int = 0,
) -> tuple[list[dict], int, bool]:
    global _working_search_path
    params = {
        "keyword": keyword,
        "offset": offset,
        "count": count,
        "sort_type": int(sort_type or 0),
        "publish_time": int(publish_time or 0),
        "filter_duration": 0,
    }
    paths = [_working_search_path] if _working_search_path else SEARCH_PATHS
    last_error = None
    for path in paths:
        try:
            data = _api_get(path, params)
        except EndpointNotFound as exc:
            last_error = exc
            continue
        _working_search_path = path
        videos = _normalize_list(
            _collect_awemes(data),
            prefer_low_size=True,
            max_duration_sec=max_duration_sec,
            min_likes=min_likes,
        )
        cursor = _to_int(_find_key(data, "cursor")) or (offset + count)
        has_more = bool(_to_int(_find_key(data, "has_more")))
        return videos, cursor, has_more
    raise RuntimeError(f"Không tìm thấy endpoint tìm kiếm khả dụng ({last_error}).")


def search_videos(
    keyword: str,
    count: int,
    max_duration_sec: int = 0,
    sort_type: int = 0,
    publish_time: int = 0,
    min_likes: int = 0,
) -> list[dict]:
    """Tìm tối đa `count` video theo từ khóa (hỗ trợ sắp xếp lượt thích, lọc ngày đăng, min_likes)."""
    count = max(1, int(count))
    if config.MOCK_MODE:
        print(f"[API] MOCK_MODE: trả về {count} video giả cho '{keyword}'.")
        return [_mock_video(keyword, i) for i in range(count)]
    results, seen = [], set()
    offset, rounds = 0, 0
    while len(results) < count and rounds < 10:
        rounds += 1
        videos, next_offset, has_more = _search_page(
            keyword,
            offset,
            SEARCH_PAGE_SIZE,
            max_duration_sec=max_duration_sec,
            sort_type=sort_type,
            publish_time=publish_time,
            min_likes=min_likes,
        )
        for v in videos:
            if v["video_id"] not in seen and len(results) < count:
                seen.add(v["video_id"])
                results.append(v)
        print(f"[API] Tìm kiếm '{keyword}' lượt {rounds}: tổng {len(results)}/{count} video đạt bộ lọc.")
        if not has_more or next_offset <= offset:
            break
        offset = next_offset
        if len(results) < count:
            time.sleep(random.uniform(0.8, 1.5))
    return results


# ---------------------------------------------------------------------------
# Giải mã link rút gọn v.douyin.com + Lấy thông tin video lẻ theo URL/ID
# ---------------------------------------------------------------------------
_URL_RE = re.compile(r"https?://[^\s<>\"'，。！？；：）】]+")
_VIDEO_ID_PATTERNS = [
    re.compile(r"/video/(\d{15,22})"),
    re.compile(r"/note/(\d{15,22})"),
    re.compile(r"modal_id=(\d{15,22})"),
    re.compile(r"aweme_id=(\d{15,22})"),
]


def _resolve_redirect_url(short_url: str) -> str:
    """Theo dõi redirect của v.douyin.com để lấy URL đầy đủ."""
    try:
        resp = requests.head(
            short_url,
            headers=config.HTTP_HEADERS,
            allow_redirects=True,
            timeout=15,
        )
        if resp.url and resp.url != short_url:
            return resp.url
    except requests.RequestException:
        pass
    try:
        with requests.get(
            short_url,
            headers=config.HTTP_HEADERS,
            allow_redirects=True,
            stream=True,
            timeout=15,
        ) as resp:
            return resp.url or short_url
    except requests.RequestException:
        return short_url


def resolve_sec_uid(raw_input: str) -> str:
    """Trích xuất sec_uid từ chuỗi bất kỳ (sec_uid, link douyin.com/user/..., hoặc văn bản chia sẻ v.douyin.com)."""
    text = (raw_input or "").strip()
    if not text:
        return ""
    urls = _URL_RE.findall(text)
    target = urls[0] if urls else text

    if "v.douyin.com" in target or "iesdouyin.com" in target:
        if not config.MOCK_MODE:
            try:
                resp = _api_session.get(
                    f"{config.DOUYIN_API_BASE_URL}{GET_SEC_UID_PATH}",
                    params={"url": target},
                    timeout=15,
                )
                if resp.status_code == 200:
                    uid = (resp.json() or {}).get("data")
                    if isinstance(uid, str) and uid.strip():
                        return uid.strip()
            except Exception:
                pass
        target = _resolve_redirect_url(target)

    if "/user/" in target:
        target = target.split("/user/", 1)[1]
    elif "sec_uid=" in target:
        target = target.split("sec_uid=", 1)[1]
    for sep in ("?", "/", "#", "&", " "):
        target = target.split(sep, 1)[0]
    return target.strip()


def extract_video_ids(raw_text: str) -> list[str]:
    """Tách danh sách video_id từ 1 hoặc nhiều link Douyin (kể cả link rút gọn v.douyin.com) hoặc ID thuần."""
    ids: list[str] = []
    seen = set()

    def _add(vid: str) -> None:
        if vid and vid.isdigit() and vid not in seen:
            seen.add(vid)
            ids.append(vid)

    for line in (raw_text or "").replace(",", "\n").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.isdigit() and 15 <= len(line) <= 22:
            _add(line)
            continue
        found_in_line = False
        for pat in _VIDEO_ID_PATTERNS:
            m = pat.search(line)
            if m:
                _add(m.group(1))
                found_in_line = True
                break
        if found_in_line:
            continue
        for url in _URL_RE.findall(line):
            for pat in _VIDEO_ID_PATTERNS:
                m = pat.search(url)
                if m:
                    _add(m.group(1))
                    found_in_line = True
                    break
            if found_in_line:
                continue
            if not config.MOCK_MODE:
                try:
                    r = _api_session.get(
                        f"{config.DOUYIN_API_BASE_URL}{GET_AWEME_ID_PATH}",
                        params={"url": url},
                        timeout=15,
                    )
                    if r.status_code == 200:
                        aid = str((r.json() or {}).get("data") or "").strip()
                        if aid.isdigit():
                            _add(aid)
                            continue
                except Exception:
                    pass
            full_url = _resolve_redirect_url(url)
            for pat in _VIDEO_ID_PATTERNS:
                m = pat.search(full_url)
                if m:
                    _add(m.group(1))
                    break
    return ids


def fetch_one_video(video_id: str, prefer_low_size: bool = False) -> dict | None:
    """Lấy thông tin chuẩn của 1 video lẻ theo video_id."""
    video_id = str(video_id or "").strip()
    if not video_id:
        return None
    if config.MOCK_MODE:
        return _mock_video(f"single:{video_id}", 0)
    data = _api_get(ONE_VIDEO_PATH, {"aweme_id": video_id})
    detail = data.get("aweme_detail") if isinstance(data, dict) else None
    if not isinstance(detail, dict):
        detail = _find_key(data, "aweme_detail")
    if not isinstance(detail, dict):
        return None
    return _normalize_aweme(detail, prefer_low_size=prefer_low_size)
