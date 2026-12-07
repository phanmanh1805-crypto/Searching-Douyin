"""PoC: kiểm chứng FFmpeg + Gemini với 1 file sample.mp4 đặt cạnh script.

Cách chạy:
    python poc_test.py
"""
import json
import os
import time

import config
from media_ai import GEMINI_KEYS, analyze_audio_gemini, extract_mp3

SAMPLE_MP4 = os.path.join(config.BASE_DIR, "sample.mp4")
SAMPLE_MP3 = os.path.join(config.TEMP_DIR, "sample_poc.mp3")
RESULT_JSON = os.path.join(config.OUTPUT_DIR, "poc_result.json")


def main() -> int:
    config.ensure_dirs()
    print("=" * 60)
    print(" PoC douyin-suite: FFmpeg + Gemini")
    print("=" * 60)

    # Bước 0: kiểm tra đầu vào
    if not os.path.exists(SAMPLE_MP4):
        print(f"[PoC] Không tìm thấy {SAMPLE_MP4}")
        print("[PoC] Hãy đặt 1 video Douyin bất kỳ tên 'sample.mp4' cạnh poc_test.py rồi chạy lại.")
        return 1
    if not config.has_gemini_key():
        print("[PoC] Chưa có GEMINI_API_KEY trong .env (copy .env.example -> .env rồi điền key).")
        return 1

    # Bước 1: FFmpeg
    print("\n[PoC] Bước 1/2: Tách MP3 bằng FFmpeg (mono, 16kHz, 64k)")
    t0 = time.time()
    if not extract_mp3(SAMPLE_MP4, SAMPLE_MP3):
        print("[PoC] THẤT BẠI ở bước FFmpeg.")
        return 1
    print(f"[PoC] FFmpeg xong sau {time.time() - t0:.1f}s")

    # Bước 2: Gemini
    print("\n[PoC] Bước 2/2: Gửi MP3 lên Gemini")
    t0 = time.time()
    try:
        result = analyze_audio_gemini(SAMPLE_MP3, "Video mẫu dùng để kiểm thử PoC")
    except Exception as exc:
        print(f"[PoC] THẤT BẠI ở bước Gemini: {exc}")
        return 1
    print(f"[PoC] Gemini xong sau {time.time() - t0:.1f}s")

    # Kiểm tra hợp đồng dữ liệu: đúng 4 key, đều là chuỗi
    keys_ok = sorted(result.keys()) == sorted(GEMINI_KEYS)
    types_ok = all(isinstance(v, str) for v in result.values())
    print("\n" + "-" * 60)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("-" * 60)
    print(f"[PoC] Đúng 4 key: {'OK' if keys_ok else 'SAI'} | Giá trị là chuỗi: {'OK' if types_ok else 'SAI'}")

    with open(RESULT_JSON, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[PoC] Đã lưu kết quả: {RESULT_JSON}")

    if os.path.exists(SAMPLE_MP3):
        os.remove(SAMPLE_MP3)

    if keys_ok and types_ok:
        print("\n[PoC] THÀNH CÔNG - sẵn sàng sang Giai đoạn 2.")
        return 0
    print("\n[PoC] Kết quả chưa đúng hợp đồng dữ liệu.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
