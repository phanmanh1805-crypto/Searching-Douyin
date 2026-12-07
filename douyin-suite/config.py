"""Đọc cấu hình từ file .env cho toàn bộ ứng dụng douyin-suite."""
import os

from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Ưu tiên file .env nằm cạnh mã nguồn, không phụ thuộc thư mục đang đứng khi chạy lệnh
load_dotenv(os.path.join(BASE_DIR, ".env"))


def _read_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "y", "on")


def _read_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        print(f"[CONFIG] Giá trị {name}='{raw}' không hợp lệ, dùng mặc định {default}.")
        return default
    return value if value > 0 else default


# ---- Biến môi trường ----
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
DOUYIN_API_BASE_URL = os.getenv("DOUYIN_API_BASE_URL", "http://127.0.0.1:80").strip().rstrip("/")
MOCK_MODE = _read_bool("MOCK_MODE", True)
MAX_VIDEOS = _read_int("MAX_VIDEOS", 20)

# ---- Hằng số cố định ----
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "").strip() or "gemini-2.5-flash"
DB_PATH = os.path.join(BASE_DIR, "douyin_data.db")
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
TEMP_DIR = os.path.join(BASE_DIR, "temp")
OUTPUT_DIR = os.path.join(BASE_DIR, "output")
REQUEST_TIMEOUT = 30
DOWNLOAD_TIMEOUT = 120

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.douyin.com/",
}


def ensure_dirs() -> None:
    """Tạo các thư mục làm việc nếu chưa có."""
    for folder in (DOWNLOAD_DIR, TEMP_DIR, OUTPUT_DIR):
        os.makedirs(folder, exist_ok=True)


def has_gemini_key() -> bool:
    return bool(GEMINI_API_KEY) and GEMINI_API_KEY != "your_gemini_api_key_here"
