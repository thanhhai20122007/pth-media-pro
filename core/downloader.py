import os
import re
import sys
import time
import json
import subprocess
import urllib.parse
import requests
from typing import Dict, Any, Optional, Callable

import yt_dlp
from yt_dlp.networking.impersonate import ImpersonateTarget
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

from curl_cffi import requests as creq
from core.config import (
    BIN_DIR,
    VIDEOS_DIR,
    AUDIOS_DIR,
    PROCESSED_DIR,
    RAW_DIR,
    FFMPEG_EXE,
    FFPROBE_EXE,
    BROWSER_DATA_DIR,
    COOKIE_FILE,
)
from core.database import detect_platform
from core.bypass_engines import (
    download_youtube_cookie_free_waterfall,
    extract_youtube_playlist_cookie_free,
    download_facebook_cookie_free_waterfall,
    download_telegram_public_post,
    is_telegram_story_url,
    download_tiktok_smart,
    download_stream_curl,
    try_cnv_fetch_universal,
    extract_facebook_media_urls_from_html,
    verify_media_file,
    CHROME_UA,
)


def sanitize_filename(filename: str, max_length: int = 100) -> str:
    """Loại bỏ ký tự không hợp lệ trong tên tệp Windows"""
    if not filename:
        return "video"
    clean = re.sub(r'[\\/*?:"<>|]', "", filename)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:max_length] if clean else "video"


def has_real_cookies(cookie_path: str = COOKIE_FILE, domain_filter: Optional[str] = None) -> bool:
    """Kiểm tra file cookies có dòng cookie thực sự (bỏ qua dòng chú thích #, hỗ trợ lọc theo domain)"""
    if not cookie_path or not os.path.exists(cookie_path) or os.path.getsize(cookie_path) < 15:
        return False
    try:
        with open(cookie_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if s and not s.startswith("#") and "\t" in s:
                    if domain_filter:
                        domain = s.split("\t", 1)[0].lower()
                        if domain_filter.lower() in domain:
                            return True
                    else:
                        return True
    except Exception:
        pass
    return False


def resolve_redirect_url(url: str) -> str:
    """Mở rộng link rút gọn (fb.watch, facebook.com/share, threads.com/share, pin.it) về link gốc"""
    u = url.strip()

    # KHÔNG can thiệp vào link TikTok / Douyin và Facebook Story
    # Tránh bị bot-detector chặn redirect về https://www.tiktok.com/?_r=1 hoặc login.php
    if any(k in u.lower() for k in ("tiktok.com", "douyin.com", "facebook.com/stories", "fb.com/stories")):
        return u

    # Tự động phân giải link Facebook share (/share/r/, /share/v/, /share/p/, fb.watch) bằng Chrome TLS
    if any(k in u for k in ("fb.watch", "facebook.com/share", "fb.com/share")):
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9,vi;q=0.8",
            }
            try:
                resp = creq.get(u, headers=headers, impersonate="chrome124", allow_redirects=True, timeout=8)
            except Exception:
                resp = requests.get(u, headers=headers, allow_redirects=True, timeout=8)
            final_url = resp.url
            if final_url and "login" not in final_url and "checkpoint" not in final_url and any(k in final_url for k in ("reel", "watch", "videos", "posts", "stories")):
                return final_url

            html = resp.text
            canonical = re.findall(r'rel="canonical"\s+href="([^"]+)"', html, re.I)
            if canonical and "login" not in canonical[0] and "checkpoint" not in canonical[0]:
                return canonical[0]
            og = re.findall(r'property="og:url"\s+content="([^"]+)"', html, re.I)
            if og and "login" not in og[0] and "checkpoint" not in og[0]:
                return og[0]

            reel_match = re.search(r'facebook\.com/(?:reel/|watch/\?v=|videos/)(\d+)', html)
            if reel_match:
                return f"https://www.facebook.com/watch/?v={reel_match.group(1)}"
        except Exception:
            pass
        return u

    # Bỏ qua bước HTTP HEAD thừa cho các link gốc đã chuẩn hóa (YouTube, Instagram, Threads, Telegram, Twitter/X) -> vào tải ngay lập tức
    low_u = u.lower()
    if any(k in low_u for k in ("youtube.com/", "youtu.be/", "instagram.com/", "threads.net/", "threads.com/", "t.me/", "telegram.me/", "twitter.com/", "x.com/")):
        return u
    if not any(s in low_u for s in ("pin.it", "xhslink.com", "t.co/", "bit.ly", "tinyurl", "short", "/s/", "/share")):
        return u

    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
        }
        resp = requests.head(u, headers=headers, allow_redirects=True, timeout=5)
        if resp.url and resp.url.startswith("http") and "login" not in resp.url and "checkpoint" not in resp.url:
            from urllib.parse import urlparse
            p = urlparse(resp.url)
            if p.path and p.path not in ("/", "") and "_r=1" not in resp.url:
                return resp.url
    except Exception:
        pass
    return u


# detect_platform được tái xuất từ core.database để đồng bộ giữa DB & Downloader


# Session dùng chung với Connection Pooling để tái sử dụng TCP handshake và tăng tối đa tốc độ tải
_SESSION = None

def get_session():
    global _SESSION
    if _SESSION is None:
        _SESSION = requests.Session()
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=30,
            pool_maxsize=50,
            max_retries=3,
        )
        _SESSION.mount("https://", adapter)
        _SESSION.mount("http://", adapter)
    return _SESSION


def download_file_stream(
    url: str,
    output_path: str,
    progress_callback: Optional[Callable[[float, str], None]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> bool:
    """Tải tệp đa luồng phân mảnh Range-HTTP tốc độ cao (kèm fallback stream 512KB)"""
    try:
        if download_stream_curl(url, output_path, headers=headers, progress_callback=progress_callback, min_bytes=4096):
            if progress_callback:
                progress_callback(100.0, "Hoàn tất")
            return True
    except Exception:
        pass

    req_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
        "Referer": "https://www.google.com/",
    }
    if headers:
        req_headers.update(headers)

    session = get_session()
    resp = session.get(url, headers=req_headers, stream=True, timeout=(15, 300))
    resp.raise_for_status()

    total_size = int(resp.headers.get("content-length", 0))
    downloaded = 0
    start_time = time.time()
    last_update = 0

    with open(output_path, "wb") as f:
        for chunk in resp.iter_content(chunk_size=512 * 1024):
            if not chunk:
                break
            f.write(chunk)
            downloaded += len(chunk)

            now = time.time()
            if now - last_update > 0.3:
                last_update = now
                elapsed = max(now - start_time, 0.001)
                speed_bytes = downloaded / elapsed
                speed_str = f"{speed_bytes / (1024 * 1024):.1f} MB/s"
                pct = (downloaded / total_size * 100) if total_size > 0 else 50.0
                if progress_callback:
                    progress_callback(min(pct, 99.0), speed_str)

    if progress_callback:
        progress_callback(100.0, "Hoàn tất")
    return True


def extract_with_playwright_browser(
    url: str,
    task_id: int,
    format_type: str = "video",
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """
    ENGINE DỰ PHÒNG: Dùng Playwright với Cookie phiên đăng nhập thật của người dùng
    để bóc tách video từ các trang bị Meta hoặc Cloudflare chặn (Threads, Instagram, Facebook Private)
    """
    if sync_playwright is None:
        raise Exception("Playwright chưa được cài đặt trên môi trường này.")

    print(f"[PlaywrightEngine] Đang khởi chạy trình duyệt bóc tách: {url}")
    if progress_callback:
        progress_callback(10.0, "Mở trình duyệt...")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=BROWSER_DATA_DIR,
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            viewport={"width": 1280, "height": 800},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
        )
        page = context.pages[0] if context.pages else context.new_page()

        captured_media = []

        def handle_response(res):
            try:
                ct = res.headers.get("content-type", "")
                r_url = res.url
                if ("video/mp4" in ct or ".mp4" in r_url or "bytevc1" in r_url) and "blob:" not in r_url:
                    captured_media.append(r_url)
            except Exception:
                pass

        page.on("response", handle_response)

        try:
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(4000)

            title = page.title() or "Video Mạng Xã Hội"
            title = re.sub(r"\s+", " ", title).strip()

            # 1. Tìm trong thẻ meta
            meta_video = None
            for sel in ('meta[property="og:video"]', 'meta[property="og:video:secure_url"]', 'meta[name="twitter:player:stream"]'):
                if page.locator(sel).count() > 0:
                    meta_video = page.locator(sel).first.get_attribute("content")
                    if meta_video and meta_video.startswith("http"):
                        break

            # 2. Tìm trong thẻ video DOM
            dom_video = None
            if page.locator("video").count() > 0:
                dom_video = page.locator("video").first.get_attribute("src")

            best_url = meta_video or dom_video or (captured_media[0] if captured_media else None)

            if not best_url:
                # Kiểm tra nếu bị kẹt ở trang đăng nhập
                if "login" in page.url.lower():
                    raise Exception("Trang này yêu cầu đăng nhập! Hãy chọn 'Đăng nhập tài khoản' trên Menu để lưu phiên.")
                raise Exception("Không tìm thấy luồng phát video trên trang này.")

            clean_name = sanitize_filename(title)
            out_file = os.path.join(VIDEOS_DIR, f"{clean_name}_{task_id}.mp4")

            if progress_callback:
                progress_callback(30.0, "Đang tải stream...")

            download_file_stream(best_url, out_file, progress_callback)
            file_size = os.path.getsize(out_file) if os.path.exists(out_file) else 0

            return {
                "title": title,
                "author": "Social Media",
                "thumbnail": "",
                "duration": 0,
                "file_path": out_file,
                "file_size": file_size,
                "platform": detect_platform(url),
            }

        finally:
            context.close()


def download_with_ytdlp_engine(
    url: str,
    task_id: int,
    platform: str,
    format_type: str = "video",
    quality: str = "1080p",
    progress_callback: Optional[Callable[[float, str], None]] = None,
    use_cookies: bool = False,
) -> Dict[str, Any]:
    """
    ENGINE CHÍNH: yt-dlp tối tân với Chrome Impersonation (curl_cffi)
    Hỗ trợ TikTok 100% không logo, YouTube 4K, Facebook Reels HD
    """
    out_dir = AUDIOS_DIR if format_type == "audio" else VIDEOS_DIR
    out_template = os.path.join(out_dir, f"video_{task_id}_%(title).70s.%(ext)s")

    last_pct = 0.0

    def ytdl_hook(d):
        nonlocal last_pct
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes", 0)
            speed = d.get("speed", 0) or 0
            speed_str = f"{speed / (1024 * 1024):.1f} MB/s" if speed else "Đang tải..."
            pct = (downloaded / total * 100) if total > 0 else last_pct
            last_pct = min(pct, 99.0)
            if progress_callback:
                progress_callback(last_pct, speed_str)
        elif d["status"] == "finished":
            if progress_callback:
                progress_callback(99.5, "Hoàn tất xuất file...")

    is_cloud_env = bool(os.environ.get("PORT") and sys.platform != "win32")

    # Cấu hình đa luồng tải mảnh video (HLS/DASH) siêu tốc
    ffmpeg_bin = FFMPEG_EXE if sys.platform != "win32" else (BIN_DIR if os.path.exists(os.path.join(BIN_DIR, "ffmpeg.exe")) else "ffmpeg")
    ydl_opts = {
        "outtmpl": out_template,
        "ffmpeg_location": ffmpeg_bin,
        "progress_hooks": [ytdl_hook],
        "no_playlist": True,
        "quiet": True,
        "no_warnings": True,
        "force_ipv4": True,
        "retries": 2 if is_cloud_env else 8,
        "fragment_retries": 3 if is_cloud_env else 8,
        "continuedl": True,
        "nocheckcertificate": True,          # Bỏ qua xác thực SSL lặp lại trên từng mảnh phân đoạn
        "socket_timeout": 10 if is_cloud_env else 18,
        "postprocessor_args": {
            "Merger": ["-c", "copy"]         # Ghép luồng video + audio bằng stream copy chỉ 1-2 giây
        }
    }

    # Tối ưu hóa đa luồng tải mảnh: Cloud 8 luồng song song (nhẹ RAM) / PC 16 luồng toàn công suất
    if is_cloud_env:
        ydl_opts["concurrent_fragment_downloads"] = 8
        ydl_opts["buffersize"] = 4 * 1024 * 1024
        ydl_opts["http_chunk_size"] = 10485760
    else:
        ydl_opts["concurrent_fragment_downloads"] = 16
        ydl_opts["buffersize"] = 16 * 1024 * 1024
        ydl_opts["http_chunk_size"] = 10485760

    # Tự động kích hoạt Deno & Node.js JS runtime để giải mã n-sig / bot challenge của YouTube
    import shutil
    deno_bin = shutil.which("deno")
    node_bin = shutil.which("node") or shutil.which("nodejs")
    runtimes = {}
    if deno_bin:
        runtimes["deno"] = {"path": deno_bin}
    if node_bin:
        runtimes["node"] = {"path": node_bin}
    if runtimes:
        ydl_opts["js_runtimes"] = runtimes
        ydl_opts["remote_components"] = ["ejs:github"]

    # Chỉ sử dụng aria2c trên PC nội bộ cho các trang không kén header TLS
    aria2_exe = os.path.join(BIN_DIR, "aria2c.exe") if sys.platform == "win32" else "aria2c"
    has_aria2 = (sys.platform == "win32" and os.path.exists(aria2_exe)) or (sys.platform != "win32" and shutil.which("aria2c") is not None)
    if has_aria2 and not is_cloud_env and platform not in ("tiktok", "douyin", "youtube", "facebook"):
        ydl_opts["external_downloader"] = {"default": aria2_exe}
        ydl_opts["external_downloader_args"] = {
            "default": [
                "-s", "16",
                "-x", "16",
                "-k", "1M",
                "--min-split-size=1M",
                "--max-connection-per-server=16",
                "--file-allocation=none",
                "--summary-interval=0"
            ]
        }

    # Bật Chrome Impersonation qua curl_cffi để vượt qua Cloudflare/Bot-detection
    try:
        ydl_opts["impersonate"] = ImpersonateTarget.from_str("chrome")
    except Exception:
        pass

    if format_type == "audio" or quality == "audio":
        ydl_opts.update({
            "format": "bestaudio/best",
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "320",
                },
                {"key": "FFmpegMetadata"},
            ],
        })
    else:
        # Cấu hình chất lượng linh hoạt: 720p (siêu tốc cho 4G), 1080p (Full HD), 4k (gốc cao nhất)
        if quality == "720p":
            if platform == "tiktok":
                ydl_opts["format"] = "bestvideo[height<=720][format_note!=watermarked]+bestaudio/best[height<=720][format_note!=watermarked]/best[height<=720]/best"
            elif platform == "youtube":
                ydl_opts["format"] = "bestvideo[height<=720]+bestaudio/bestvideo[height<=720]/best"
            elif platform == "facebook":
                ydl_opts["format"] = "best[height<=720]/bestvideo[height<=720]+bestaudio/best"
            else:
                ydl_opts["format"] = "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720]/best"
        elif quality in ("4k", "2k", "best"):
            if platform == "tiktok":
                ydl_opts["format"] = "bestvideo[format_note!=watermarked]+bestaudio/best[format_note!=watermarked]/best"
            elif platform == "youtube":
                ydl_opts["format"] = "bestvideo+bestaudio/best"
            else:
                ydl_opts["format"] = "bestvideo+bestaudio/best"
        else:
            # Mặc định 1080p Full HD
            if platform == "tiktok":
                ydl_opts["format"] = "bestvideo[format_note!=watermarked]+bestaudio/best[format_note!=watermarked]/best"
            elif platform == "youtube":
                ydl_opts["format"] = "bestvideo[height<=1080]+bestaudio/bestvideo+bestaudio/best"
            elif platform == "facebook":
                ydl_opts["format"] = "best[height<=1080]/bestvideo[height<=1080]+bestaudio/best"
            else:
                ydl_opts["format"] = "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080]/best"
        ydl_opts["merge_output_format"] = "mp4"

    # Mặc định chạy 100% KHÔNG COOKIE trên mọi nền tảng công khai (tránh cookie hết hạn/Checkpoint làm hỏng link công khai).
    # Chỉ gắn cookiefile khi được gọi tường minh với use_cookies=True ở tầng dự phòng nội dung riêng tư.
    if use_cookies and has_real_cookies(COOKIE_FILE):
        ydl_opts["cookiefile"] = COOKIE_FILE

    info = None
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as first_err:
        err_l = str(first_err).lower()
        print(f"[SmartDownloader] yt-dlp lần 1 ({str(first_err)[:100]}).")
        # Trên Cloud, nếu YouTube trả về 429/403/bot ngay lập tức thì thoát nhanh để chuyển sang Engine Bypass
        if is_cloud_env and platform == "youtube" and any(k in err_l for k in ("429", "403", "bot", "player response")):
            raise first_err

        # Hạ cấp sang định dạng tương thích cao nhất và bỏ external_downloader
        ydl_opts.pop("external_downloader", None)
        ydl_opts.pop("external_downloader_args", None)

        if platform in ("youtube", "facebook"):
            ydl_opts.pop("extractor_args", None)
            if quality == "720p":
                ydl_opts["format"] = "bestvideo[height<=720]+bestaudio/best[height<=720]/best"
            elif quality in ("4k", "2k", "best"):
                ydl_opts["format"] = "bestvideo+bestaudio/best"
            else:
                ydl_opts["format"] = "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best"
        else:
            if quality == "720p":
                ydl_opts["format"] = "best[height<=720]/best"
            elif quality in ("4k", "2k", "best"):
                ydl_opts["format"] = "best"
            else:
                ydl_opts["format"] = "best[height<=1080]/best[height<=720]/best"

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)

    if not info:
        raise Exception("Không thể trích xuất thông tin video.")

    raw_title = info.get("title", "")
    author = info.get("uploader") or info.get("channel") or info.get("creator") or "User"
    thumbnail = info.get("thumbnail", "")
    duration = info.get("duration", 0)

    target_file = None
    if "requested_downloads" in info and info["requested_downloads"]:
        target_file = info["requested_downloads"][0].get("filepath")
    if not target_file or not os.path.exists(target_file):
        target_file = ydl.prepare_filename(info)
        if format_type == "audio":
            target_file = os.path.splitext(target_file)[0] + ".mp3"

    # Tìm lại file nếu tên tệp chuẩn hóa khác đuôi
    if not target_file or not os.path.exists(target_file):
        for fname in os.listdir(out_dir):
            if f"video_{task_id}_" in fname or f"audio_{task_id}_" in fname:
                target_file = os.path.join(out_dir, fname)
                break

    file_size = os.path.getsize(target_file) if target_file and os.path.exists(target_file) else 0

    if progress_callback:
        progress_callback(100.0, "Hoàn tất")

    return {
        "title": raw_title,
        "author": author,
        "thumbnail": thumbnail,
        "duration": duration,
        "file_path": target_file,
        "file_size": file_size,
        "platform": platform,
    }


def download_threads_engine(
    url: str,
    task_id: int,
    format_type: str = "video",
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """
    ENGINE CHUYÊN BIỆT CHO THREADS (threads.net & threads.com / share):
    Giải quyết triệt để lỗi 'HTTP Error 429: Too Many Requests' do máy chủ Meta chặn IP mạng,
    bóc tách trực tiếp luồng stream CDN Instagram MP4 gốc sạch không logo.
    """
    print(f"[ThreadsEngine] Bắt đầu giải mã bài viết Threads: {url}")
    if progress_callback:
        progress_callback(10.0, "Đang kết nối luồng CDN Threads...")

    jina_url = f"https://r.jina.ai/{url}"
    headers = {
        "x-respond-with": "html",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    }

    html = ""
    try:
        # Thử kết nối trực tiếp Chrome TLS trong 6s trước (nhanh hơn nhiều nếu Threads không chặn IP)
        r_dir = creq.get(url, impersonate="chrome124", allow_redirects=True, timeout=6)
        if r_dir.status_code == 200 and ".mp4" in r_dir.text:
            html = r_dir.text.replace(r'\/', '/')
    except Exception:
        pass

    if not html:
        try:
            resp = requests.get(jina_url, headers=headers, timeout=18)
        except Exception as net_err:
            raise Exception(f"Không thể kết nối đến máy chủ giải mã Threads: {net_err}")

        if resp.status_code != 200:
            raise Exception(f"Không thể đọc nội dung bài viết Threads (HTTP {resp.status_code})")

        html = resp.text.replace(r'\/', '/')

    # 1. Bóc tách tiêu đề bài viết
    m_title = re.search(r'<title>(.*?)</title>', html, re.DOTALL)
    raw_title = m_title.group(1).replace("on Threads", "").strip() if m_title else "Threads Video"
    raw_title = re.sub(r'\s+', ' ', raw_title).strip()
    if not raw_title or len(raw_title) < 2:
        raw_title = f"Threads_Video_{task_id}"

    # 2. Bóc tách ảnh thumbnail
    m_thumb = re.search(r'property="og:image"\s+content="([^"]+)"', html)
    thumbnail = m_thumb.group(1).replace('&amp;', '&') if m_thumb else ""

    # 3. Bóc tách luồng video MP4 từ Instagram/Meta CDN
    matches = re.findall(r'https://[a-zA-Z0-9.-]+\.cdninstagram\.com/[^"\'\s<>]+\.mp4[^"\'\s<>]*', html)
    valid_videos = []
    for m in matches:
        if "static.cdninstagram.com" not in m and "rsrc.php" not in m:
            clean_m = m.replace('&amp;', '&').replace('\\u0026', '&')
            if clean_m not in valid_videos:
                valid_videos.append(clean_m)

    if not valid_videos:
        # Dự phòng: quét toàn bộ liên kết có đuôi mp4
        gen_matches = re.findall(r'https://[^"\'\s<>]+\.mp4[^"\'\s<>]*', html)
        for m in gen_matches:
            if "static." not in m and "rsrc.php" not in m:
                clean_m = m.replace('&amp;', '&').replace('\\u0026', '&')
                if clean_m not in valid_videos:
                    valid_videos.append(clean_m)

    if not valid_videos:
        raise Exception("Không tìm thấy video trong bài viết Threads này (bài viết chỉ chứa văn bản hoặc hình ảnh).")

    best_video_url = valid_videos[0]
    clean_name = sanitize_filename(raw_title, max_length=60)

    if progress_callback:
        progress_callback(25.0, "Đang tải video gốc từ CDN...")

    if format_type == "audio":
        temp_video = os.path.join(VIDEOS_DIR, f"temp_th_{task_id}.mp4")
        out_file = os.path.join(AUDIOS_DIR, f"audio_{task_id}_{clean_name}.mp3")
        try:
            download_file_stream(best_video_url, temp_video, progress_callback)
            if progress_callback:
                progress_callback(90.0, "Đang trích xuất MP3 320k...")
            cmd = [
                FFMPEG_EXE, "-y",
                "-i", temp_video,
                "-vn", "-ab", "320k",
                "-ar", "44100",
                out_file
            ]
            subprocess.run(cmd, capture_output=True, check=True)
            file_size = os.path.getsize(out_file) if os.path.exists(out_file) else 0
        finally:
            if os.path.exists(temp_video):
                try:
                    os.remove(temp_video)
                except Exception:
                    pass
    else:
        out_file = os.path.join(VIDEOS_DIR, f"video_{task_id}_{clean_name}.mp4")
        download_file_stream(best_video_url, out_file, progress_callback)
        file_size = os.path.getsize(out_file) if os.path.exists(out_file) else 0

    return {
        "title": raw_title,
        "author": "Threads Creator",
        "thumbnail": thumbnail,
        "duration": 0,
        "file_path": out_file,
        "file_size": file_size,
        "platform": "threads",
    }


def parse_fb_story_id(url: str):
    """Bóc tách User/Page ID và Story Media ID từ URL Story Facebook"""
    import base64
    match = re.search(r'facebook\.com/stories/(\d+)/([^/?]+)', url)
    if not match:
        return None, None
    user_id = match.group(1)
    b64_part = match.group(2)
    media_id = None
    try:
        padded = b64_part + '=' * (-len(b64_part) % 4)
        decoded = base64.b64decode(padded).decode('utf-8', errors='ignore')
        nums = re.findall(r'\d{10,25}', decoded)
        if nums:
            media_id = nums[-1]
    except Exception:
        pass
    return user_id, media_id


def download_facebook_story_engine(
    url: str,
    task_id: int,
    format_type: str = "video",
    quality: str = "1080p",
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """
    ENGINE CHUYÊN BIỆT CHO FACEBOOK STORIES (CÓ COOKIE NGƯỜI DÙNG):
    Bóc tách Story Video HD/SD, DASH & Photo Story bằng Chrome TLS (curl_cffi), kiểm tra tệp hợp lệ bằng ffprobe.
    """
    print(f"[FacebookStoryEngine] Khởi động giải mã Story: {url}")
    if progress_callback:
        progress_callback(10.0, "Đang phân tích Story Facebook...")

    if not has_real_cookies(COOKIE_FILE, domain_filter="facebook.com"):
        raise Exception("Story Facebook (tin 24h) riêng tư yêu cầu Cookie Facebook. Vui lòng mở Cài đặt (⚙️) -> Cookie để dán Cookie Facebook!")

    user_id, media_id = parse_fb_story_id(url)

    # 1. Thử cào trực tiếp qua Chrome TLS Session (curl_cffi) có gắn Cookies Facebook
    try:
        import http.cookiejar
        jar = http.cookiejar.MozillaCookieJar(COOKIE_FILE)
        jar.load(ignore_discard=True, ignore_expires=True)
        session = creq.Session(impersonate="chrome124")
        for c in jar:
            if "facebook.com" in (c.domain or "").lower() or "fb.com" in (c.domain or "").lower():
                session.cookies.set(c.name, c.value, domain=c.domain, path=c.path or "/")

        headers = {
            "User-Agent": CHROME_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1",
        }
        if progress_callback:
            progress_callback(25.0, "Đang kết nối Facebook Story...")

        mobile_url = re.sub(r"https?://(?:www\.|web\.)?facebook\.com", "https://m.facebook.com", url)
        html = ""
        parsed = {"videos": [], "audios": [], "images": []}

        for page_url in (url, mobile_url):
            resp = session.get(page_url, headers=headers, allow_redirects=True, timeout=20)
            final_url = (resp.url or "").lower()
            if "login" in final_url:
                raise Exception("Cookie Facebook hiện tại không hợp lệ hoặc đã hết hạn đăng nhập. Vui lòng cập nhật Cookie mới trong Cài đặt (⚙️)!")
            if "checkpoint" in final_url:
                raise Exception("Tài khoản Facebook đang bị Checkpoint. Hãy mở Facebook trên điện thoại xác nhận 'Đây là tôi', hoặc chạy run_web.bat trên máy tính!")

            cand_parsed = extract_facebook_media_urls_from_html(resp.text, prefer_720=(quality == "720p"))
            if cand_parsed["videos"] or cand_parsed["images"]:
                html = resp.text
                parsed = cand_parsed
                break
            html = html or resp.text

        candidate_videos = parsed["videos"]
        candidate_audios = parsed["audios"]
        candidate_images = parsed["images"]

        title_match = re.search(r"<title>(.*?)</title>", html, re.DOTALL)
        raw_title = title_match.group(1).replace(" | Facebook", "").strip() if title_match else f"Story_{user_id or task_id}"
        raw_title = re.sub(r"\s+", " ", raw_title).strip() or f"Story_{user_id or task_id}"
        clean_title = sanitize_filename(raw_title)

        out_dir = AUDIOS_DIR if format_type == "audio" else VIDEOS_DIR
        out_file = os.path.join(VIDEOS_DIR, f"video_{task_id}_{clean_title[:30]}.mp4")
        temp_v = os.path.join(VIDEOS_DIR, f"temp_v_{task_id}.mp4")
        temp_a = os.path.join(VIDEOS_DIR, f"temp_a_{task_id}.m4a")
        temp_img = os.path.join(VIDEOS_DIR, f"temp_img_{task_id}.jpg")

        success_video = False
        for target_stream in candidate_videos[:6]:
            try:
                v_resp = session.get(target_stream, stream=True, timeout=(15, 300))
                if v_resp.status_code not in (200, 206):
                    continue
                ct = (v_resp.headers.get("content-type") or "").lower()
                if "text/html" in ct:
                    continue
                cl = int(v_resp.headers.get("content-length", 0) or 0)
                downloaded = 0
                with open(temp_v, "wb") as vf:
                    for chunk in v_resp.iter_content(chunk_size=256 * 1024):
                        if chunk:
                            vf.write(chunk)
                            downloaded += len(chunk)
                            if cl > 0 and progress_callback:
                                pct = 40.0 + (downloaded / cl * 45.0)
                                progress_callback(min(pct, 85.0), f"{downloaded / (1024*1024):.1f} MB")

                if verify_media_file(temp_v, require_video=True, min_bytes=12000):
                    success_video = True
                    break
                if os.path.exists(temp_v):
                    os.remove(temp_v)
            except Exception:
                if os.path.exists(temp_v):
                    try:
                        os.remove(temp_v)
                    except Exception:
                        pass

        # Nếu là Story ảnh (Photo Story) -> dựng MP4 sạch từ ảnh + nhạc nền nếu có
        if not success_video and candidate_images and format_type != "audio":
            for img_url in candidate_images[:3]:
                try:
                    ir = session.get(img_url, timeout=15)
                    if ir.status_code == 200 and len(ir.content) > 5000 and "image" in (ir.headers.get("content-type") or "").lower():
                        with open(temp_img, "wb") as imf:
                            imf.write(ir.content)
                        has_bg_a = False
                        if candidate_audios:
                            try:
                                ar = session.get(candidate_audios[0], timeout=20)
                                if ar.status_code == 200 and len(ar.content) > 5000:
                                    with open(temp_a, "wb") as af:
                                        af.write(ar.content)
                                    has_bg_a = verify_media_file(temp_a, require_video=False, min_bytes=5000)
                            except Exception:
                                pass
                        cmd_img = [FFMPEG_EXE, "-y", "-loop", "1", "-i", temp_img]
                        if has_bg_a:
                            cmd_img += ["-i", temp_a, "-c:a", "aac", "-shortest"]
                        cmd_img += [
                            "-t", "6", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", temp_v
                        ]
                        subprocess.run(cmd_img, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)
                        if verify_media_file(temp_v, require_video=True, min_bytes=12000):
                            success_video = True
                            break
                except Exception:
                    pass

        if success_video:
            if progress_callback:
                progress_callback(90.0, "Kiểm tra âm thanh Story...")

            has_audio = False
            try:
                chk_cmd = [FFPROBE_EXE, "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_type", "-of", "csv=p=0", temp_v]
                a_chk = subprocess.check_output(chk_cmd, stderr=subprocess.DEVNULL, timeout=10).decode().strip()
                if "audio" in a_chk:
                    has_audio = True
            except Exception:
                pass

            if not has_audio and candidate_audios:
                for a_stream in candidate_audios[:3]:
                    try:
                        a_resp = session.get(a_stream, stream=True, timeout=20)
                        if a_resp.status_code in (200, 206):
                            with open(temp_a, "wb") as af:
                                for chunk in a_resp.iter_content(chunk_size=128 * 1024):
                                    if chunk:
                                        af.write(chunk)
                            if verify_media_file(temp_a, require_video=False, min_bytes=5000):
                                cmd_merge = [FFMPEG_EXE, "-y", "-i", temp_v, "-i", temp_a, "-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart", out_file]
                                subprocess.run(cmd_merge, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
                                if verify_media_file(out_file, require_video=True, min_bytes=12000):
                                    break
                    except Exception:
                        pass

            if not verify_media_file(out_file, require_video=True, min_bytes=12000):
                if os.path.exists(out_file):
                    os.remove(out_file)
                os.rename(temp_v, out_file)

            for t_f in (temp_v, temp_a, temp_img):
                if os.path.exists(t_f):
                    try:
                        os.remove(t_f)
                    except Exception:
                        pass

            if format_type == "audio":
                audio_file = os.path.join(AUDIOS_DIR, f"audio_{task_id}_{clean_title[:30]}.mp3")
                cmd = [FFMPEG_EXE, "-y", "-i", out_file, "-vn", "-ab", "320k", audio_file]
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
                if os.path.exists(out_file):
                    try:
                        os.remove(out_file)
                    except Exception:
                        pass
                if not verify_media_file(audio_file, require_video=False, min_bytes=5000):
                    raise Exception("Story không có luồng âm thanh hợp lệ để tách MP3")
                out_file = audio_file

            if progress_callback:
                progress_callback(100.0, "Hoàn tất")

            return {
                "title": raw_title,
                "author": f"User {user_id}" if user_id else "Facebook User",
                "thumbnail": "",
                "duration": 0,
                "file_path": out_file,
                "file_size": os.path.getsize(out_file) if os.path.exists(out_file) else 0,
                "platform": "facebook",
            }
    except Exception as scrape_err:
        print(f"[FacebookStoryEngine] Cào trực tiếp báo: {scrape_err}. Chuyển sang yt-dlp cookie engine...")
        if "checkpoint" in str(scrape_err).lower() or "hết hạn" in str(scrape_err).lower():
            raise scrape_err

    # 2. TẦNG 2: Sử dụng yt-dlp CÓ GẮN COOKIE FILE (use_cookies=True)
    candidates = []
    if media_id:
        candidates.append(f"https://www.facebook.com/watch/?v={media_id}")
        if user_id:
            candidates.append(f"https://www.facebook.com/{user_id}/videos/{media_id}/")
            candidates.append(f"https://www.facebook.com/story.php?story_fbid={media_id}&id={user_id}")
    candidates.append(url)

    last_ytdl_err = None
    for cand in candidates:
        try:
            print(f"[FacebookStoryEngine] Thử yt-dlp với candidate: {cand}")
            return download_with_ytdlp_engine(
                url=cand,
                task_id=task_id,
                platform="facebook",
                format_type=format_type,
                quality=quality,
                progress_callback=progress_callback,
                use_cookies=True,
            )
        except Exception as ey:
            last_ytdl_err = ey

    if last_ytdl_err and "checkpoint" in str(last_ytdl_err).lower():
        raise Exception("Tài khoản Facebook của bạn đang bị Facebook yêu cầu xác minh bảo mật (Checkpoint). Bạn hãy mở ứng dụng Facebook trên điện thoại xác nhận 'Đây là tôi', hoặc mở file run_web.bat trên máy tính để web tự tải bằng mạng nhà không bị Checkpoint!")

    raise Exception("Không thể tải Story Facebook này. Tin 24h có thể đã hết hạn, bị chủ sở hữu xóa hoặc Cookie Facebook hiện tại đã hết hạn.")


def download_via_desktop_node(
    remote_url: str,
    video_url: str,
    task_id: int,
    platform: str = "general",
    format_type: str = "video",
    quality: str = "1080p",
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """
    CẦU NỐI HYBRID CLOUD-TO-DESKTOP:
    Khi Render (Cloud) nhận link YouTube/MXH, tự động ủy thác cho Máy tính gia đình (Residential IP)
    tải siêu tốc 10 MB/s không cần tài khoản, sau đó kéo file hoàn tất về Render.
    """
    print(f"[HybridNode] 🌐 Ủy thác tải video qua Node Máy Tính: {remote_url}")
    session = get_session()
    # Kiểm tra nhanh trạng thái Node máy tính trước khi giao việc (timeout 5s tránh trễ luồng)
    try:
        chk = session.get(f"{remote_url}/api/version", timeout=5)
        if chk.status_code != 200:
            raise Exception("Node phản hồi mã HTTP không hợp lệ")
    except Exception as e_chk:
        from core.tunnel import set_remote_tunnel_url
        set_remote_tunnel_url("")
        raise Exception(f"Node máy tính không trực tuyến ({e_chk})")

    if progress_callback:
        progress_callback(10.0, "⚡ Node Máy Tính đang xử lý...")

    resp = session.post(
        f"{remote_url}/api/tasks",
        json={"url": video_url, "format_type": format_type, "quality": quality},
        timeout=15
    )
    resp.raise_for_status()
    node_task_id = resp.json().get("id")
    if not node_task_id:
        raise Exception("Không thể tạo tác vụ trên Node Máy Tính")

    t0 = time.time()
    completed_task = None
    while time.time() - t0 < 600:
        time.sleep(2.0)
        try:
            r = session.get(f"{remote_url}/api/tasks", timeout=10)
            if r.status_code == 200:
                tasks = r.json().get("tasks", [])
                t_info = next((t for t in tasks if t.get("id") == node_task_id), None)
                if t_info:
                    st = t_info.get("status")
                    pct = float(t_info.get("progress") or 0.0)
                    spd = t_info.get("speed") or "Đang xử lý..."
                    if progress_callback:
                        progress_callback(min(pct * 0.7 + 10.0, 80.0), f"⚡ Node: {spd}")
                    if st == "DONE":
                        completed_task = t_info
                        break
                    elif st == "FAILED":
                        raise Exception(t_info.get("error_log") or "Node tải thất bại")
        except Exception as poll_err:
            if "Node tải thất bại" in str(poll_err):
                raise poll_err

    if not completed_task:
        raise Exception("Node máy tính phản hồi quá thời gian chờ (Timeout)")

    if progress_callback:
        progress_callback(85.0, "Đang truyền tệp về Cloud...")

    out_dir = AUDIOS_DIR if format_type == "audio" else VIDEOS_DIR
    clean_title = sanitize_filename(completed_task.get("title") or f"video_{task_id}")
    ext = "mp3" if format_type == "audio" else "mp4"
    target_path = os.path.join(out_dir, f"{clean_title}_{task_id}.{ext}")

    dl_file_url = f"{remote_url}/api/download/{node_task_id}"
    def stream_hook(pct, spd):
        if progress_callback:
            progress_callback(min(85.0 + (pct * 0.14), 99.0), f"⚡ Đồng bộ {spd}")

    download_file_stream(dl_file_url, target_path, progress_callback=stream_hook, headers={"Accept": "*/*"})

    if progress_callback:
        progress_callback(100.0, "Hoàn tất")

    return {
        "title": completed_task.get("title") or "Video",
        "author": completed_task.get("author") or "Creator",
        "thumbnail": completed_task.get("thumbnail") or "",
        "duration": completed_task.get("duration") or 0,
        "file_path": target_path,
        "file_size": os.path.getsize(target_path) if os.path.exists(target_path) else 0,
        "platform": completed_task.get("platform") or platform,
    }


def _try_optional_private_fallback(
    cleaned_url: str,
    task_id: int,
    platform: str,
    format_type: str,
    quality: str,
    progress_callback: Optional[Callable[[float, str], None]],
) -> Optional[Dict[str, Any]]:
    """Chỉ dùng cookie / Playwright làm phao cuối nếu người dùng chủ động cài đặt cookie cho link riêng tư"""
    domain_hint = "facebook.com" if platform == "facebook" else ("youtube.com" if platform == "youtube" else None)
    has_cookies = has_real_cookies(COOKIE_FILE, domain_filter=domain_hint) or (domain_hint is None and has_real_cookies(COOKIE_FILE))
    if has_cookies:
        if platform == "facebook" and ("/stories/" in cleaned_url.lower() or "story.php" in cleaned_url.lower()):
            try:
                return download_facebook_story_engine(
                    cleaned_url, task_id=task_id, format_type=format_type,
                    quality=quality, progress_callback=progress_callback,
                )
            except Exception as st_err:
                if "checkpoint" in str(st_err).lower() or "hết hạn" in str(st_err).lower():
                    raise st_err
        try:
            return download_with_ytdlp_engine(
                cleaned_url, task_id=task_id, platform=platform,
                format_type=format_type, quality=quality,
                progress_callback=progress_callback, use_cookies=True,
            )
        except Exception:
            pass

    if sync_playwright is not None:
        try:
            return extract_with_playwright_browser(
                cleaned_url, task_id=task_id, format_type=format_type,
                progress_callback=progress_callback,
            )
        except Exception:
            pass
    return None


def download_video_smart(
    url: str,
    task_id: int,
    format_type: str = "video",
    quality: str = "1080p",
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """
    HÀM ĐIỀU PHỐI THÔNG MINH ĐA TẦNG — 100% KHÔNG CẦN COOKIE:
    - Nếu có Node Máy Tính trực tuyến (tùy chọn): ưu tiên tải qua mạng nhà siêu tốc
    - YouTube (Cloud): Clipto HD/4K -> Invidious Proxy Pool (miễn nhiễm 429) -> CnvMP3 -> yt-dlp sạch
    - YouTube (PC): yt-dlp sạch -> Clipto -> Invidious Proxy -> CnvMP3
    - Facebook (Reels/Watch/Share/Stories): FDownloader CDN -> Plugin Embed/Jina/Mobile -> CnvFetch -> yt-dlp sạch
    - Threads: ThreadsEngine (Jina CDN) -> CnvFetch -> yt-dlp sạch
    - TikTok / Instagram / X / Douyin / Chung: yt-dlp sạch -> CnvFetch đa nền tảng
    """
    cleaned_url = url.strip()
    cleaned_url = resolve_redirect_url(cleaned_url)
    platform = detect_platform(cleaned_url)

    print(f"[SmartDownloader] Bắt đầu tải Task #{task_id} | Platform: {platform} | Quality: {quality} | URL: {cleaned_url}")

    # 1. CẦU NỐI HYBRID CLOUD-TO-DESKTOP (Tùy chọn hoàn toàn tự động nếu PC đang bật)
    is_cloud_env = bool(os.environ.get("PORT") and sys.platform != "win32")
    if is_cloud_env:
        from core.tunnel import get_remote_tunnel_url
        remote_tunnel = get_remote_tunnel_url()
        if remote_tunnel:
            try:
                return download_via_desktop_node(
                    remote_tunnel,
                    cleaned_url,
                    task_id=task_id,
                    platform=platform,
                    format_type=format_type,
                    quality=quality,
                    progress_callback=progress_callback,
                )
            except Exception as h_err:
                print(f"[SmartDownloader] Node máy tính không trực tuyến ({h_err}). Chuyển sang Cloud Engine đa tầng...")

    # 2. YOUTUBE ĐA TẦNG KHÔNG CẦN COOKIE
    if platform == "youtube":
        if is_cloud_env:
            # Trên Cloud (Render AWS): Vượt chặn IP trước bằng Clipto -> Invidious Proxy -> CnvMP3
            try:
                return download_youtube_cookie_free_waterfall(
                    cleaned_url, task_id=task_id, format_type=format_type,
                    quality=quality, progress_callback=progress_callback,
                )
            except Exception as bypass_err:
                print(f"[SmartDownloader] Bypass YouTube Cloud báo: {bypass_err}. Thử yt-dlp sạch...")
                try:
                    return download_with_ytdlp_engine(
                        cleaned_url, task_id=task_id, platform="youtube",
                        format_type=format_type, quality=quality,
                        progress_callback=progress_callback, use_cookies=False,
                    )
                except Exception as ytdl_err:
                    priv = _try_optional_private_fallback(cleaned_url, task_id, "youtube", format_type, quality, progress_callback)
                    if priv:
                        return priv
                    raise Exception(f"Không thể tải video YouTube này ({str(bypass_err)[:100]}). Hãy kiểm tra lại link hoặc thử lại sau ít phút!")
        else:
            # Trên PC / mạng dân dụng: Chạy yt-dlp sạch siêu tốc, dự phòng bằng Bypass Engine đa tầng
            try:
                return download_with_ytdlp_engine(
                    cleaned_url, task_id=task_id, platform="youtube",
                    format_type=format_type, quality=quality,
                    progress_callback=progress_callback, use_cookies=False,
                )
            except Exception as ytdl_err:
                print(f"[SmartDownloader] yt-dlp PC gặp lỗi ({str(ytdl_err)[:100]}). Kích hoạt Bypass YouTube đa tầng...")
                try:
                    return download_youtube_cookie_free_waterfall(
                        cleaned_url, task_id=task_id, format_type=format_type,
                        quality=quality, progress_callback=progress_callback,
                    )
                except Exception:
                    priv = _try_optional_private_fallback(cleaned_url, task_id, "youtube", format_type, quality, progress_callback)
                    if priv:
                        return priv
                    raise Exception(f"Không thể tải video YouTube này: {str(ytdl_err)[:120]}")

    # 3. FACEBOOK ĐA TẦNG KHÔNG CẦN COOKIE (Reels, Watch, Share, Fanpage, Public Story)
    if platform == "facebook":
        is_story = "/stories/" in cleaned_url.lower() or "story.php" in cleaned_url.lower()
        # Nếu là Story và người dùng đã chủ động lưu Cookie Facebook -> chạy thẳng Engine Story có xác thực
        if is_story and has_real_cookies(COOKIE_FILE, domain_filter="facebook.com"):
            try:
                return download_facebook_story_engine(
                    cleaned_url, task_id=task_id, format_type=format_type,
                    quality=quality, progress_callback=progress_callback,
                )
            except Exception as st_err:
                if "checkpoint" in str(st_err).lower() or "hết hạn" in str(st_err).lower():
                    raise st_err

        fb_candidates = [cleaned_url]
        fb_err_msg = ""
        try:
            return download_facebook_cookie_free_waterfall(
                fb_candidates, task_id=task_id, format_type=format_type,
                quality=quality, progress_callback=progress_callback,
            )
        except Exception as fb_bypass_err:
            fb_err_msg = str(fb_bypass_err)
            print(f"[SmartDownloader] Facebook Bypass đa tầng báo: {fb_err_msg[:140]}. Thử yt-dlp sạch...")

        for cand in fb_candidates:
            try:
                return download_with_ytdlp_engine(
                    cand, task_id=task_id, platform="facebook",
                    format_type=format_type, quality=quality,
                    progress_callback=progress_callback, use_cookies=False,
                )
            except Exception:
                continue

        # Phao cuối cùng nếu bài/story thực sự ở chế độ riêng tư và người dùng đã tự gắn cookie / Playwright PC
        priv = _try_optional_private_fallback(cleaned_url, task_id, "facebook", format_type, quality, progress_callback)
        if priv:
            return priv

        if is_story:
            raise Exception(
                "Story Facebook (tin 24h) này đang ở chế độ Riêng tư/Bạn bè nên Meta không cho tải ẩn danh. "
                "Vui lòng dán Cookie Facebook vào Cài đặt (⚙️) hoặc chạy bản máy tính (run_web.bat) nếu cần tải Story riêng tư!"
            )
        if "private" in fb_err_msg.lower():
            raise Exception("Video Facebook này đang ở chế độ Riêng Tư (Bạn bè), không cho phép xem công khai.")
        raise Exception("Không thể tải video Facebook này. Hãy kiểm tra lại link hoặc đảm bảo video đang ở chế độ công khai!")

    # 3b. TELEGRAM: Hỗ trợ video kênh công khai; giải thích rõ giới hạn với Story / Premium / noforwards
    if platform == "telegram":
        if is_telegram_story_url(cleaned_url):
            raise Exception(
                "Telegram không phát video/ảnh Story lên web công khai (link t.me/.../s/... chỉ mở thẻ hồ sơ). "
                "Ngoài ra hệ thống không hỗ trợ vượt khóa Telegram Premium hoặc quyền chống tải (noforwards). "
                "Hiện hỗ trợ tải video bài đăng kênh công khai (ví dụ: https://t.me/ten_kenh/123)."
            )
        try:
            return download_telegram_public_post(
                cleaned_url, task_id=task_id, format_type=format_type,
                quality=quality, progress_callback=progress_callback,
            )
        except Exception as tg_err:
            try:
                return download_with_ytdlp_engine(
                    cleaned_url, task_id=task_id, platform="telegram",
                    format_type=format_type, quality=quality,
                    progress_callback=progress_callback, use_cookies=False,
                )
            except Exception:
                raise Exception(f"Không thể tải nội dung Telegram này: {str(tg_err)[:160]}")

    # 3c. TIKTOK ĐA TẦNG (Hỗ trợ Video sạch HD/4K + Video Ảnh Slideshow + Nhạc đầy đủ + Ảnh gốc)
    if platform == "tiktok":
        try:
            return download_tiktok_smart(
                cleaned_url,
                task_id=task_id,
                format_type=format_type,
                quality=quality,
                progress_callback=progress_callback,
            )
        except Exception as tk_err:
            print(f"[SmartDownloader] TikTokSmart Engine báo: {str(tk_err)[:140]}. Chuyển sang yt-dlp...")

    # 4. THREADS: Ưu tiên Engine chuyên dụng CDN + CnvFetch + yt-dlp
    if platform == "threads":
        try:
            return download_threads_engine(
                cleaned_url, task_id=task_id, format_type=format_type, progress_callback=progress_callback,
            )
        except Exception as th_err:
            try:
                return try_cnv_fetch_universal(
                    cleaned_url, task_id=task_id, platform="threads",
                    format_type=format_type, quality=quality, progress_callback=progress_callback,
                )
            except Exception:
                priv = _try_optional_private_fallback(cleaned_url, task_id, "threads", format_type, quality, progress_callback)
                if priv:
                    return priv
                raise th_err

    # 5. CÁC NỀN TẢNG KHÁC (TikTok, Douyin, Instagram, Twitter/X, Reddit, Twitch): yt-dlp sạch -> CnvFetch đa nền tảng
    try:
        return download_with_ytdlp_engine(
            cleaned_url,
            task_id=task_id,
            platform=platform,
            format_type=format_type,
            quality=quality,
            progress_callback=progress_callback,
            use_cookies=False,
        )
    except Exception as ytdl_err:
        err_str = str(ytdl_err)
        print(f"[SmartDownloader] yt-dlp gặp vấn đề: {err_str[:160]}")

        if platform in ("tiktok", "instagram", "twitter", "reddit", "twitch", "general"):
            try:
                return try_cnv_fetch_universal(
                    cleaned_url, task_id=task_id, platform=platform,
                    format_type=format_type, quality=quality, progress_callback=progress_callback,
                )
            except Exception as cnv_err:
                print(f"[SmartDownloader] CnvFetch fallback báo: {str(cnv_err)[:100]}")

        priv = _try_optional_private_fallback(cleaned_url, task_id, platform, format_type, quality, progress_callback)
        if priv:
            return priv

        if "unavailable" in err_str.lower() or "not found" in err_str.lower() or "404" in err_str:
            raise Exception("Video không tồn tại hoặc đã bị chủ sở hữu xóa.")
        if "login" in err_str.lower() or "private" in err_str.lower():
            raise Exception("Video này đang bật chế độ Riêng Tư hoặc giới hạn người xem.")
        if "unsupported" in err_str.lower():
            raise Exception("Đường dẫn video không được hỗ trợ hoặc không đúng định dạng.")
        clean_err = re.sub(r'ERROR:\s*\[[^\]]+\]\s*', '', err_str).strip().split("\n")[0]
        raise Exception(f"Lỗi tải: {clean_err[:120]}")


def extract_playlist_or_channel(url: str, max_items: int = 30) -> Dict[str, Any]:
    """
    BÓC TÁCH TOÀN BỘ KÊNH HOẶC PLAYLIST HÀNG LOẠT (100% KHÔNG CẦN COOKIE):
    - Tự động dùng Invidious API + HTML/Jina fallback nếu yt-dlp trên Cloud bị giới hạn
    """
    cleaned_url = url.strip()
    cleaned_url = resolve_redirect_url(cleaned_url)
    platform = detect_platform(cleaned_url)
    is_cloud_env = bool(os.environ.get("PORT") and sys.platform != "win32")

    if platform == "youtube" and is_cloud_env:
        try:
            return extract_youtube_playlist_cookie_free(cleaned_url, max_items=max_items)
        except Exception:
            pass

    ydl_opts = {
        "extract_flat": True,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "playlistend": max_items,
        "socket_timeout": 20,
        "force_ipv4": True,
    }

    try:
        ydl_opts["impersonate"] = ImpersonateTarget.from_str("chrome")
    except Exception:
        pass

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(cleaned_url, download=False)
            if not info:
                raise Exception("Không thể lấy danh sách video từ liên kết này")

            entries = info.get("entries")
            playlist_title = info.get("title") or "Danh sách video"
            uploader = info.get("uploader") or info.get("channel") or ""

            videos = []
            if entries is not None:
                for item in list(entries)[:max_items]:
                    if not item:
                        continue
                    v_url = item.get("url") or item.get("webpage_url")
                    if not v_url and item.get("id"):
                        v_url = f"https://www.youtube.com/watch?v={item['id']}"
                    elif v_url and not v_url.startswith("http"):
                        v_url = f"https://www.youtube.com/watch?v={v_url}"

                    if v_url:
                        videos.append({
                            "url": v_url,
                            "title": item.get("title") or "Video",
                            "thumbnail": item.get("thumbnail") or "",
                            "duration": item.get("duration") or 0
                        })
            else:
                videos.append({
                    "url": cleaned_url,
                    "title": playlist_title,
                    "thumbnail": info.get("thumbnail") or "",
                    "duration": info.get("duration") or 0
                })

            return {
                "title": playlist_title,
                "uploader": uploader,
                "count": len(videos),
                "videos": videos
            }
    except Exception as e:
        if platform == "youtube":
            return extract_youtube_playlist_cookie_free(cleaned_url, max_items=max_items)
        raise e

