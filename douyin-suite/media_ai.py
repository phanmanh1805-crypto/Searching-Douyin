"""Xử lý media: tải file (kết nối gộp Session), tách MP3 bằng FFmpeg, phân tích audio bằng Gemini."""
import json
import os
import subprocess
import threading
import time

import requests
from google import genai
from google.genai import types
from requests.adapters import HTTPAdapter
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

import config

GEMINI_KEYS = ("transcript_zh", "hook_vi", "main_content_vi", "cta_vi")

# Các file MP3 dưới 15 MB gửi thẳng dạng inline bytes trong 1 request (không cần upload/delete riêng)
INLINE_AUDIO_MAX_BYTES = 15 * 1024 * 1024

_gemini_client = None
_client_lock = threading.Lock()


class DownloadCancelled(Exception):
    """Người dùng chủ động bấm Dừng khi đang tải file - không retry."""


def _build_download_session() -> requests.Session:
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers.update(config.HTTP_HEADERS)
    return session


_dl_session = _build_download_session()


# ---------------------------------------------------------------------------
# 1. TẢI FILE
# ---------------------------------------------------------------------------
@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=2, min=2, max=15),
    retry=retry_if_exception_type((requests.RequestException, IOError)),
    reraise=True,
)
def _download_stream(url: str, dest_path: str, stop_event: threading.Event | None = None) -> None:
    if stop_event is not None and stop_event.is_set():
        raise DownloadCancelled("Đã dừng theo yêu cầu.")
    tmp_path = dest_path + ".part"
    with _dl_session.get(
        url,
        stream=True,
        timeout=config.DOWNLOAD_TIMEOUT,
        allow_redirects=True,
    ) as resp:
        resp.raise_for_status()
        with open(tmp_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 512):
                if stop_event is not None and stop_event.is_set():
                    f.close()
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                    raise DownloadCancelled("Đã dừng theo yêu cầu.")
                if chunk:
                    f.write(chunk)
    if os.path.getsize(tmp_path) == 0:
        os.remove(tmp_path)
        raise IOError("File tải về rỗng (0 byte).")
    os.replace(tmp_path, dest_path)


def _copy_local(url: str, dest_path: str) -> None:
    """Hỗ trợ url dạng file:///C:/... (dùng cho MOCK_MODE với video mẫu local)."""
    src = url[len("file://"):]
    if len(src) > 2 and src[0] == "/" and src[2] == ":":
        src = src[1:]
    if not os.path.exists(src):
        raise IOError(f"Không tìm thấy file local: {src}")
    with open(src, "rb") as fin, open(dest_path, "wb") as fout:
        while True:
            chunk = fin.read(1024 * 1024)
            if not chunk:
                break
            fout.write(chunk)


def download_file(url: str, dest_path: str, stop_event: threading.Event | None = None) -> bool:
    """Tải file từ url về dest_path. Trả về True nếu thành công."""
    if not url:
        print("[DOWNLOAD] URL rỗng, bỏ qua.")
        return False
    folder = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(folder, exist_ok=True)
    try:
        if url.startswith("file://"):
            _copy_local(url, dest_path)
        else:
            _download_stream(url, dest_path, stop_event=stop_event)
        size_mb = os.path.getsize(dest_path) / (1024 * 1024)
        print(f"[DOWNLOAD] OK: {os.path.basename(dest_path)} ({size_mb:.2f} MB)")
        return True
    except DownloadCancelled:
        print(f"[DOWNLOAD] Đã ngắt tải {os.path.basename(dest_path)} theo lệnh Dừng.")
        return False
    except Exception as exc:
        print(f"[DOWNLOAD] Lỗi khi tải {url[:80]}... -> {exc}")
        part = dest_path + ".part"
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass
        return False


# ---------------------------------------------------------------------------
# 2. TÁCH MP3 BẰNG FFMPEG
# ---------------------------------------------------------------------------
def extract_mp3(mp4_path: str, mp3_path: str) -> bool:
    """Chuyển .mp4 sang .mp3 mono, 16kHz, 64kbps. Trả về True nếu thành công."""
    if not os.path.exists(mp4_path):
        print(f"[FFMPEG] Không tìm thấy file nguồn: {mp4_path}")
        return False
    os.makedirs(os.path.dirname(os.path.abspath(mp3_path)), exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel", "error",
        "-threads", "2",
        "-i", mp4_path,
        "-vn",
        "-ac", "1",
        "-ar", "16000",
        "-b:a", "64k",
        "-acodec", "libmp3lame",
        mp3_path,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        print("[FFMPEG] Không tìm thấy lệnh 'ffmpeg'. Hãy cài FFmpeg và thêm vào PATH.")
        return False
    if result.returncode != 0:
        print(f"[FFMPEG] Lỗi (mã {result.returncode}): {result.stderr.strip()[:500]}")
        return False
    if not os.path.exists(mp3_path) or os.path.getsize(mp3_path) == 0:
        print("[FFMPEG] File MP3 không được tạo hoặc rỗng (video có thể không có âm thanh).")
        return False
    size_kb = os.path.getsize(mp3_path) / 1024
    print(f"[FFMPEG] OK: {os.path.basename(mp3_path)} ({size_kb:.1f} KB)")
    return True


# ---------------------------------------------------------------------------
# 3. PHÂN TÍCH AUDIO BẰNG GEMINI
# ---------------------------------------------------------------------------
def _get_client() -> genai.Client:
    global _gemini_client
    if not config.has_gemini_key():
        raise RuntimeError("Chưa cấu hình GEMINI_API_KEY trong file .env")
    with _client_lock:
        if _gemini_client is None:
            _gemini_client = genai.Client(api_key=config.GEMINI_API_KEY)
        return _gemini_client


def _build_prompt(desc: str) -> str:
    return (
        "Bạn là chuyên gia phân tích kịch bản video ngắn Douyin cho đội ngũ sáng tạo nội dung Việt Nam.\n"
        "Nghe file âm thanh đính kèm (tiếng Trung) và thực hiện chính xác 4 mục sau:\n"
        "1. transcript_zh: Chép lại NGUYÊN VĂN đầy đủ lời thoại tiếng Trung nghe được "
        "(chữ Hán giản thể, ngắt câu rõ ràng). Nếu chỉ có nhạc không lời, ghi \"(không có lời thoại)\".\n"
        "2. hook_vi: Phân tích bằng TIẾNG VIỆT cách mở đầu thu hút (3–5 giây đầu: câu nói gây tò mò, "
        "tình huống kịch tính hoặc âm thanh mở màn).\n"
        "3. main_content_vi: Tóm tắt chi tiết bằng TIẾNG VIỆT diễn biến nội dung chính / cấu trúc kịch bản.\n"
        "4. cta_vi: Tóm tắt bằng TIẾNG VIỆT lời kêu gọi hành động cuối video "
        "(thả tim, follow, bình luận, chốt đơn...). Nếu không có, ghi \"Không có CTA\".\n\n"
        "QUY TẮC NGÔN NGỮ BẮT BUỘC:\n"
        "- Ba trường hook_vi, main_content_vi, cta_vi PHẢI viết 100% bằng tiếng Việt tự nhiên; "
        "tên người/địa danh phiên âm sang Hán-Việt hoặc Latin, TUYỆT ĐỐI không để nguyên câu chữ Hán.\n\n"
        f"Mô tả gốc của video (tham khảo ngữ cảnh): {desc or '(không có)'}\n\n"
        "Chỉ trả về một JSON object thuần với đúng 4 key: "
        "transcript_zh, hook_vi, main_content_vi, cta_vi. Giá trị đều là chuỗi."
    )


_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {key: {"type": "STRING"} for key in GEMINI_KEYS},
    "required": list(GEMINI_KEYS),
    "property_ordering": list(GEMINI_KEYS),
}


def _state_name(file_obj) -> str:
    state = getattr(file_obj, "state", None)
    if state is None:
        return "ACTIVE"
    return str(getattr(state, "name", state)).upper()


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=2, min=2, max=20), reraise=True)
def _upload_audio(client: genai.Client, mp3_path: str):
    uploaded = client.files.upload(
        file=mp3_path,
        config=types.UploadFileConfig(mime_type="audio/mpeg", display_name="douyin_audio.mp3"),
    )
    for _ in range(30):
        state = _state_name(uploaded)
        if "ACTIVE" in state:
            return uploaded
        if "FAILED" in state:
            raise RuntimeError("Gemini xử lý file upload thất bại (state=FAILED).")
        time.sleep(1.5)
        uploaded = client.files.get(name=uploaded.name)
    raise TimeoutError("Hết thời gian chờ file upload chuyển sang ACTIVE.")


@retry(stop=stop_after_attempt(4), wait=wait_exponential(multiplier=3, min=3, max=25), reraise=True)
def _generate(client: genai.Client, audio_part, desc: str) -> dict:
    response = client.models.generate_content(
        model=config.GEMINI_MODEL,
        contents=[audio_part, _build_prompt(desc)],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=_RESPONSE_SCHEMA,
            temperature=0.2,
        ),
    )
    text = (response.text or "").strip()
    if not text:
        raise ValueError("Gemini trả về nội dung rỗng.")
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    data = json.loads(text)
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        raise ValueError(f"Gemini trả về JSON không phải object: {type(data).__name__}")
    missing = [k for k in GEMINI_KEYS if k not in data]
    if missing:
        raise ValueError(f"JSON thiếu key: {missing}")
    return data


def analyze_audio_gemini(mp3_path: str, desc: str) -> dict:
    """Gửi MP3 lên Gemini (inline trực tiếp nếu <= 15 MB, upload nếu lớn hơn), trả về dict đúng 4 key."""
    if not os.path.exists(mp3_path):
        raise FileNotFoundError(f"Không tìm thấy file MP3: {mp3_path}")
    client = _get_client()
    file_size = os.path.getsize(mp3_path)
    base_name = os.path.basename(mp3_path)

    if file_size <= INLINE_AUDIO_MAX_BYTES:
        with open(mp3_path, "rb") as f:
            audio_bytes = f.read()
        part = types.Part.from_bytes(data=audio_bytes, mime_type="audio/mpeg")
        print(f"[GEMINI] Phân tích trực tiếp (inline {file_size / 1024:.0f} KB) cho {base_name} ...")
        raw = _generate(client, part, desc)
    else:
        print(f"[GEMINI] File lớn ({file_size / 1048576:.1f} MB), đang upload {base_name} ...")
        uploaded = _upload_audio(client, mp3_path)
        try:
            raw = _generate(client, uploaded, desc)
        finally:
            try:
                client.files.delete(name=uploaded.name)
            except Exception as exc:
                print(f"[GEMINI] Cảnh báo: không xóa được file trên server ({exc})")

    result = {key: str(raw.get(key, "") or "").strip() for key in GEMINI_KEYS}
    print(f"[GEMINI] OK ({base_name}): đã nhận JSON 4 trường.")
    return result
