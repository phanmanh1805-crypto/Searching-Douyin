"""Menu terminal điều phối 4 chế độ chạy của douyin-suite.

Chạy:  python main.py
"""
import config
import db
import features


def _ask_int(prompt: str, default: int) -> int:
    raw = input(f"{prompt} (Enter = {default}): ").strip()
    if not raw:
        return default
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    print(f"  Giá trị không hợp lệ, dùng mặc định {default}.")
    return default


def _print_header() -> None:
    print("\n" + "=" * 60)
    print("  DOUYIN SUITE")
    print(f"  MOCK_MODE={config.MOCK_MODE} | API={config.DOUYIN_API_BASE_URL}")
    print(f"  Gemini model={config.GEMINI_MODEL} | "
          f"API key={'OK' if config.has_gemini_key() else 'CHƯA CÓ'} | MAX_VIDEOS={config.MAX_VIDEOS}")
    print("=" * 60)
    print("  1. Quét bảng xếp hạng (lọc từ khóa NEW / tăng đột biến)")
    print("  2. Tải toàn bộ video không logo của 1 kênh")
    print("  3. Tìm video theo từ khóa -> chép lời + tóm tắt -> CSV")
    print("  4. Luồng nối chuỗi: Quét xu hướng -> chọn từ khóa -> Tính năng 3")
    print("  0. Thoát")


def _need_gemini() -> bool:
    if config.has_gemini_key():
        return True
    print("  [!] Chưa có GEMINI_API_KEY trong .env, không thể chạy tính năng này.")
    return False


def mode_trend_scan() -> None:
    features.run_trend_scan()


def mode_channel_download() -> None:
    sec_uid = input("Nhập sec_uid hoặc link kênh Douyin: ").strip()
    if not sec_uid:
        print("  Chưa nhập sec_uid.")
        return
    features.run_channel_download(sec_uid)


def mode_keyword_pipeline() -> None:
    if not _need_gemini():
        return
    keyword = input("Nhập từ khóa: ").strip()
    if not keyword:
        print("  Chưa nhập từ khóa.")
        return
    limit = _ask_int("Số video cần xử lý", config.MAX_VIDEOS)
    path = features.run_keyword_script_pipeline(keyword, limit)
    print(f"\n  Kết quả: {path or '(không có file CSV)'}")


def mode_chain() -> None:
    if not _need_gemini():
        return
    trends = features.run_trend_scan()
    keyword = ""
    if trends:
        while True:
            raw = input(f"\nChọn số thứ tự từ khóa (1-{len(trends)}), hoặc gõ từ khóa khác, Enter = hủy: ").strip()
            if not raw:
                print("  Đã hủy.")
                return
            if raw.isdigit():
                idx = int(raw)
                if 1 <= idx <= len(trends):
                    keyword = trends[idx - 1]["keyword"]
                    break
                print("  Số thứ tự không hợp lệ.")
                continue
            keyword = raw
            break
    else:
        keyword = input("\nKhông có từ khóa nổi bật. Gõ từ khóa muốn chạy (Enter = hủy): ").strip()
        if not keyword:
            print("  Đã hủy.")
            return
    print(f"\n  -> Từ khóa được chọn: {keyword}")
    limit = _ask_int("Số video cần xử lý", config.MAX_VIDEOS)
    path = features.run_keyword_script_pipeline(keyword, limit)
    print(f"\n  Kết quả: {path or '(không có file CSV)'}")


MODES = {
    "1": mode_trend_scan,
    "2": mode_channel_download,
    "3": mode_keyword_pipeline,
    "4": mode_chain,
}


def main() -> None:
    config.ensure_dirs()
    db.init_db()
    while True:
        _print_header()
        try:
            choice = input("Chọn chế độ: ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nTạm biệt!")
            return
        if choice == "0":
            print("Tạm biệt!")
            return
        action = MODES.get(choice)
        if action is None:
            print("  Lựa chọn không hợp lệ.")
            continue
        try:
            action()
        except KeyboardInterrupt:
            print("\n  [!] Đã dừng tác vụ (Ctrl+C), quay lại menu.")
        except EOFError:
            print("\nTạm biệt!")
            return
        except Exception as exc:
            print(f"\n  [LỖI] Tác vụ gặp lỗi không mong muốn: {exc}")


if __name__ == "__main__":
    main()
