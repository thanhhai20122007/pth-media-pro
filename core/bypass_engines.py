import os
import re
import sys
import time
import json
import html as html_lib
import subprocess
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, Any, Optional, List, Callable, Tuple

import requests
from curl_cffi import requests as creq

from core.config import (
    VIDEOS_DIR,
    AUDIOS_DIR,
    PHOTOS_DIR,
    FFMPEG_EXE,
    FFPROBE_EXE,
)

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Danh sách Invidious hỗ trợ Proxy phát trực tuyến (?local=true) miễn nhiễm chặn IP Cloud
DEFAULT_INVIDIOUS_INSTANCES = [
    "https://yt.chocolatemoo53.com",
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://invidious.tiekoetter.com",
]

_INVIDIOUS_CACHE: Dict[str, Any] = {"instances": list(DEFAULT_INVIDIOUS_INSTANCES), "fetched_at": 0.0}


def _safe_filename(name: str, max_length: int = 80) -> str:
    if not name:
        return "video"
    clean = re.sub(r'[\\/*?:"<>|]', "", name)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:max_length] if clean else "video"


def extract_youtube_id(url: str) -> Optional[str]:
    """Trích xuất Video ID chuẩn 11 ký tự từ mọi dạng link YouTube (Shorts, Watch, Live, youtu.be)"""
    m = re.search(
        r"(?:youtube\.com/(?:[^/]+/.+/|(?:v|embed|watch|shorts|live)/|.*[?&]v=)|youtu\.be/)([a-zA-Z0-9_-]{11})(?:[&?/#]|$)",
        url.strip(),
    )
    return m.group(1) if m else None


def verify_media_file(path: str, require_video: bool = True, min_bytes: int = 12000) -> bool:
    """Kiểm tra tệp tải về thực sự chứa luồng audio/video hợp lệ bằng ffprobe (loại bỏ trang HTML lỗi/file rỗng)"""
    if not path or not os.path.exists(path):
        return False
    size = os.path.getsize(path)
    if size < min_bytes:
        return False

    try:
        cmd = [
            FFPROBE_EXE, "-v", "error",
            "-show_entries", "stream=codec_type",
            "-of", "csv=p=0",
            path,
        ]
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=12).decode(errors="ignore")
        types = {line.strip().lower() for line in out.splitlines() if line.strip()}
        if require_video:
            return "video" in types
        return "audio" in types or "video" in types
    except Exception:
        # Nếu ffprobe lỗi, kiểm tra magic bytes tối thiểu (tránh file HTML <!DOCTYPE / <html)
        try:
            with open(path, "rb") as f:
                head = f.read(256).lstrip().lower()
            if head.startswith(b"<html") or head.startswith(b"<!doctype") or head.startswith(b"{"):
                return False
            return size >= min_bytes
        except Exception:
            return False


def _download_single_stream_curl(
    url: str,
    output_path: str,
    req_headers: Dict[str, str],
    progress_callback: Optional[Callable[[float, str], None]] = None,
    min_bytes: int = 12000,
    timeout: int = 900,
) -> bool:
    """Tải luồng đơn tốc độ cao (512KB buffer + Chrome TLS Impersonation)"""
    req_timeout = (12, max(int(timeout or 900), 900))
    resp = creq.get(
        url,
        headers=req_headers,
        impersonate="chrome124",
        stream=True,
        allow_redirects=True,
        timeout=req_timeout,
    )
    if resp.status_code not in (200, 206):
        raise Exception(f"HTTP {resp.status_code}")

    ct = (resp.headers.get("content-type") or "").lower()
    if "text/html" in ct or "application/json" in ct:
        raise Exception(f"Phản hồi không phải tệp đa phương tiện ({ct})")

    total_size = int(resp.headers.get("content-length", 0) or 0)
    downloaded = 0
    start_t = time.time()
    last_emit = 0.0
    checked_head = False

    with open(output_path, "wb") as f:
        for chunk in resp.iter_content(chunk_size=512 * 1024):
            if not chunk:
                continue
            if not checked_head:
                checked_head = True
                head = chunk[:256].lstrip().lower()
                if head.startswith(b"<html") or head.startswith(b"<!doctype") or head.startswith(b'{"error'):
                    raise Exception("Luồng trả về trang HTML/JSON lỗi thay vì media")
            f.write(chunk)
            downloaded += len(chunk)
            now = time.time()
            if progress_callback and (now - last_emit > 0.25):
                last_emit = now
                elapsed = max(now - start_t, 0.001)
                spd_str = f"{downloaded / elapsed / (1024 * 1024):.1f} MB/s"
                pct = (downloaded / total_size * 100.0) if total_size > 0 else 55.0
                progress_callback(min(pct, 96.0), spd_str)

    if not os.path.exists(output_path) or os.path.getsize(output_path) < min_bytes:
        if os.path.exists(output_path):
            try:
                os.remove(output_path)
            except Exception:
                pass
        raise Exception("Tệp tải về bị rỗng hoặc quá nhỏ")

    return True


def download_stream_curl(
    url: str,
    output_path: str,
    headers: Optional[Dict[str, str]] = None,
    progress_callback: Optional[Callable[[float, str], None]] = None,
    min_bytes: int = 12000,
    timeout: int = 900,
) -> bool:
    """
    Tải đa luồng phân mảnh Range-HTTP tốc độ cao (6-10 luồng song song/file) với Chrome TLS Impersonation.
    Tự động kiểm tra byte đầu & dung lượng: nếu server hỗ trợ 206 Partial Content >= 512KB sẽ chia nhiều
    luồng tải đồng thời nhanh gấp nhiều lần; nếu không hỗ trợ Range sẽ tự chuyển sang luồng đơn Keep-Alive.
    """
    req_headers = {"User-Agent": CHROME_UA}
    if headers:
        req_headers.update(headers)

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    is_cloud = bool(os.environ.get("PORT") and sys.platform != "win32")

    # Bước 1: Thăm dò nhanh 2KB đầu để vừa kiểm tra lỗi HTML/JSON, vừa đo kích thước & hỗ trợ đa luồng (206)
    total_size = 0
    supports_range = False
    probe_url = url
    try:
        probe_headers = dict(req_headers)
        probe_headers["Range"] = "bytes=0-2047"
        pr = creq.get(
            url,
            headers=probe_headers,
            impersonate="chrome124",
            stream=True,
            allow_redirects=True,
            timeout=10,
        )
        ct = (pr.headers.get("content-type") or "").lower()
        if "text/html" in ct or "application/json" in ct:
            pr.close()
            raise Exception(f"Phản hồi không phải tệp đa phương tiện ({ct})")
        if getattr(pr, "url", None) and pr.url.startswith("http"):
            probe_url = pr.url

        head_bytes = b""
        for ch in pr.iter_content(chunk_size=2048):
            if ch:
                head_bytes += ch
                if len(head_bytes) >= 256:
                    break
        if head_bytes:
            low = head_bytes[:256].lstrip().lower()
            if low.startswith(b"<html") or low.startswith(b"<!doctype") or low.startswith(b'{"error'):
                pr.close()
                raise Exception("Luồng trả về trang HTML/JSON lỗi thay vì media")

        if pr.status_code == 206:
            cr = pr.headers.get("content-range") or ""
            m_cr = re.search(r"/(\d+)$", cr.strip())
            if m_cr:
                total_size = int(m_cr.group(1))
                supports_range = total_size >= 512 * 1024
        pr.close()
    except Exception as probe_err:
        if "HTML/JSON" in str(probe_err) or "đa phương tiện" in str(probe_err):
            raise
        supports_range = False

    # Bước 2: Nếu CDN hỗ trợ Range (>= 512KB) -> Tải đa luồng song song (6 luồng Cloud / 8-10 luồng PC)
    if supports_range and total_size >= max(min_bytes, 512 * 1024):
        num_segs = (10 if total_size >= 25 * 1024 * 1024 else 8) if not is_cloud else 6
        seg_size = (total_size + num_segs - 1) // num_segs
        ranges: List[Tuple[int, int]] = []
        pos = 0
        while pos < total_size:
            end = min(pos + seg_size - 1, total_size - 1)
            ranges.append((pos, end))
            pos = end + 1

        try:
            with open(output_path, "wb") as f:
                f.truncate(total_size)

            write_lock = threading.Lock()
            state = {"downloaded": 0, "start": time.time(), "last_emit": 0.0}
            per_seg_timeout = (12, max(int(timeout or 900), 300))

            with open(output_path, "r+b") as out_f:
                def _fetch_segment(seg_range: Tuple[int, int]):
                    s_start, s_end = seg_range
                    expected = (s_end - s_start) + 1
                    cur = s_start
                    sess = creq.Session(impersonate="chrome124")
                    try:
                        for attempt in range(3):
                            if cur > s_end:
                                return
                            h = dict(req_headers)
                            h["Range"] = f"bytes={cur}-{s_end}"
                            try:
                                resp = sess.get(probe_url, headers=h, stream=True, timeout=per_seg_timeout)
                                if resp.status_code not in (200, 206):
                                    resp.close()
                                    if attempt == 2:
                                        raise Exception(f"HTTP {resp.status_code} on range {cur}-{s_end}")
                                    time.sleep(0.25)
                                    continue
                                # Nếu server bất ngờ trả full 200 ở offset 0 -> hủy segmented, dùng single-stream
                                if resp.status_code == 200 and cur > 0:
                                    resp.close()
                                    raise Exception("Server ignored Range mid-transfer")

                                buf = bytearray()
                                buf_start = cur
                                for chunk in resp.iter_content(chunk_size=128 * 1024):
                                    if not chunk:
                                        continue
                                    remain = (s_end - cur) + 1
                                    if remain <= 0:
                                        break
                                    piece = chunk[:remain] if len(chunk) > remain else chunk
                                    buf.extend(piece)
                                    cur += len(piece)
                                    if len(buf) >= 256 * 1024 or cur > s_end:
                                        data_bytes = bytes(buf)
                                        with write_lock:
                                            out_f.seek(buf_start)
                                            out_f.write(data_bytes)
                                            state["downloaded"] += len(data_bytes)
                                            now = time.time()
                                            if progress_callback and (now - state["last_emit"] > 0.25):
                                                state["last_emit"] = now
                                                el = max(now - state["start"], 0.001)
                                                spd = f"⚡{len(ranges)}T {state['downloaded'] / el / (1024 * 1024):.1f} MB/s"
                                                pct = (state["downloaded"] / total_size) * 100.0
                                                progress_callback(min(pct, 96.0), spd)
                                        buf.clear()
                                        buf_start = cur
                                if buf:
                                    data_bytes = bytes(buf)
                                    with write_lock:
                                        out_f.seek(buf_start)
                                        out_f.write(data_bytes)
                                        state["downloaded"] += len(data_bytes)
                                    buf.clear()
                                resp.close()
                                if cur > s_end:
                                    return
                            except Exception:
                                if attempt == 2:
                                    raise
                                time.sleep(0.3)

                        if (cur - s_start) < expected:
                            raise Exception(f"Segment incomplete: {cur - s_start}/{expected}")
                    finally:
                        try:
                            sess.close()
                        except Exception:
                            pass

                with ThreadPoolExecutor(max_workers=len(ranges)) as ex:
                    futs = [ex.submit(_fetch_segment, rg) for rg in ranges]
                    for fut in as_completed(futs):
                        fut.result()

            if os.path.exists(output_path) and os.path.getsize(output_path) == total_size and total_size >= min_bytes:
                return True
        except Exception as seg_err:
            print(f"[TurboDL] Đa luồng Range chuyển sang luồng đơn ({str(seg_err)[:80]})")
            _cleanup_paths(output_path)

    # Bước 3: Fallback luồng đơn Keep-Alive sạch
    return _download_single_stream_curl(
        url,
        output_path,
        req_headers,
        progress_callback=progress_callback,
        min_bytes=min_bytes,
        timeout=timeout,
    )


def _check_stream_reachable(url: str, headers: Optional[Dict[str, str]] = None) -> bool:
    """Kiểm tra nhanh xem URL CDN có cho phép tải về (200/206) và thực sự trả media (không tải cả file)"""
    req_headers = {"User-Agent": CHROME_UA, "Range": "bytes=0-1024"}
    if headers:
        req_headers.update(headers)
    try:
        r = creq.get(url, headers=req_headers, impersonate="chrome124", stream=True, timeout=6)
        ct = (r.headers.get("content-type") or "").lower()
        ok = False
        if r.status_code in (200, 206) and "text/html" not in ct and "application/json" not in ct:
            for chunk in r.iter_content(chunk_size=1024):
                if chunk:
                    head = chunk[:256].lstrip().lower()
                    ok = not (head.startswith(b"<html") or head.startswith(b"<!doctype") or head.startswith(b'{"error'))
                    break
        r.close()
        return ok
    except Exception:
        return False


def _pick_first_reachable_url(
    candidates: List[str],
    headers: Optional[Dict[str, str]] = None,
    max_workers: int = 6,
) -> Optional[str]:
    """Kiểm tra ĐỒNG THỜI tất cả ứng viên CDN và trả về ứng viên hợp lệ ưu tiên cao nhất trong ~0.4s"""
    cleaned = [u for u in candidates if isinstance(u, str) and u.startswith("http")]
    if not cleaned:
        return None
    if len(cleaned) == 1:
        return cleaned[0] if _check_stream_reachable(cleaned[0], headers=headers) else None

    with ThreadPoolExecutor(max_workers=min(max_workers, len(cleaned))) as ex:
        futs = [ex.submit(_check_stream_reachable, u, headers) for u in cleaned]
        for u, fut in zip(cleaned, futs):
            try:
                if fut.result(timeout=7):
                    return u
            except Exception:
                continue
    return None


def _merge_av_ffmpeg(video_path: str, audio_path: str, output_path: str) -> str:
    """Ghép video và audio siêu tốc bằng stream copy (fallback aac nếu khác container)"""
    cmd_copy = [
        FFMPEG_EXE, "-y",
        "-i", video_path,
        "-i", audio_path,
        "-c", "copy",
        "-movflags", "+faststart",
        output_path,
    ]
    p = subprocess.run(cmd_copy, capture_output=True, text=True)
    if p.returncode != 0 or not verify_media_file(output_path, require_video=True):
        cmd_aac = [
            FFMPEG_EXE, "-y",
            "-i", video_path,
            "-i", audio_path,
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            output_path,
        ]
        p2 = subprocess.run(cmd_aac, capture_output=True, text=True)
        if p2.returncode != 0 or not verify_media_file(output_path, require_video=True):
            raise Exception(f"FFmpeg không thể ghép luồng AV: {p2.stderr[-180:]}")
    return output_path


def _extract_mp3_ffmpeg(src_path: str, mp3_path: str) -> str:
    cmd = [
        FFMPEG_EXE, "-y",
        "-i", src_path,
        "-vn", "-c:a", "libmp3lame", "-ab", "320k", "-ar", "44100",
        mp3_path,
    ]
    subprocess.run(cmd, capture_output=True, check=True)
    return mp3_path


def _cleanup_paths(*paths: str):
    for p in paths:
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except Exception:
                pass


def _target_max_height(quality: str) -> int:
    q = (quality or "1080p").lower()
    if q == "720p":
        return 720
    if q in ("4k", "2k", "best"):
        return 2160
    return 1080


def _effective_quality_tier(fmt: dict) -> int:
    """Chuẩn hóa bậc chất lượng (1080, 720, 480, 360) cho cả video ngang lẫn Shorts dọc (1080x1920)"""
    for key in ("qualityLabel", "quality", "resolution"):
        lbl = str(fmt.get(key) or "")
        m = re.search(r"(\d{3,4})p", lbl, re.I)
        if m:
            return int(m.group(1))
    w = int(fmt.get("width") or 0)
    h = int(fmt.get("height") or 0)
    if w > 0 and h > 0:
        return min(w, h)
    if w > 0 or h > 0:
        return max(w, h)
    for key in ("qualityLabel", "quality", "resolution"):
        lbl = str(fmt.get(key) or "")
        m2 = re.search(r"(\d{3,4})", lbl)
        if m2:
            return int(m2.group(1))
    return 0


# ==================== YOUTUBE COOKIE-FREE ENGINES ====================

def _yt_try_clipto(
    url: str,
    task_id: int,
    format_type: str,
    quality: str,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """Tầng YouTube Clipto API: Trích xuất trực tiếp 1080p/4K/720p/Audio không cần Cookie"""
    if progress_callback:
        progress_callback(12.0, "Kết nối Engine Clipto...")

    r = creq.post(
        "https://www.clipto.com/api/youtube",
        json={"url": url},
        headers={
            "Origin": "https://www.clipto.com",
            "Referer": "https://www.clipto.com/media-downloader/youtube-downloader",
        },
        impersonate="chrome124",
        timeout=14,
    )
    if r.status_code != 200:
        raise Exception(f"Clipto HTTP {r.status_code}")
    data = r.json()
    if not data.get("success") or not data.get("medias"):
        raise Exception("Clipto không trả về danh sách stream")

    title = data.get("title") or f"YouTube_{task_id}"
    author = data.get("author") or "YouTube"
    thumbnail = data.get("thumbnail") or ""
    duration = int(data.get("duration") or 0)
    medias = data.get("medias", [])
    clean_name = _safe_filename(title, 60)

    if format_type == "audio" or quality == "audio":
        auds = [m for m in medias if m.get("type") == "audio" and m.get("url")]
        if not auds:
            auds = [m for m in medias if m.get("is_audio") and m.get("url")]
        auds.sort(key=lambda m: int(m.get("bitrate") or 0), reverse=True)
        for cand in auds[:3]:
            if not _check_stream_reachable(cand["url"]):
                continue
            tmp_a = os.path.join(AUDIOS_DIR, f"tmp_clp_{task_id}.m4a")
            out_mp3 = os.path.join(AUDIOS_DIR, f"audio_{task_id}_{clean_name}.mp3")
            try:
                download_stream_curl(cand["url"], tmp_a, progress_callback=progress_callback, min_bytes=5000)
                _extract_mp3_ffmpeg(tmp_a, out_mp3)
                if progress_callback:
                    progress_callback(100.0, "Hoàn tất")
                return {
                    "title": title, "author": author, "thumbnail": thumbnail,
                    "duration": duration, "file_path": out_mp3,
                    "file_size": os.path.getsize(out_mp3), "platform": "youtube",
                }
            finally:
                _cleanup_paths(tmp_a)
        raise Exception("Clipto audio stream bị chặn hoặc không khả dụng")

    max_h = _target_max_height(quality)
    # Chuẩn hóa độ phân giải theo bậc (hỗ trợ cả video ngang 1920x1080 và Shorts dọc 1080x1920)
    videos = [m for m in medias if m.get("type") == "video" and m.get("url")]
    mp4_videos = [m for m in videos if m.get("extension") == "mp4"] or videos
    within_limit = [m for m in mp4_videos if 0 < _effective_quality_tier(m) <= max_h]
    pool = within_limit or mp4_videos
    pool.sort(
        key=lambda m: (
            _effective_quality_tier(m),
            1 if m.get("extension") == "mp4" else 0,
            1 if m.get("is_audio") else 0,
            int(m.get("bitrate") or 0),
        ),
        reverse=True,
    )

    # Kèm luồng muxed sẵn (thường từ client ANDROID) ở cuối danh sách để lỡ luồng VISIONOS 1080p bị 403 trên IP Cloud vẫn tải được
    muxed_fallback = [m for m in mp4_videos if m.get("is_audio") and m not in pool[:4]]
    video_candidates = pool[:4] + muxed_fallback[:2]

    auds = [m for m in medias if m.get("type") == "audio" and m.get("url")]
    auds.sort(key=lambda m: (1 if "mp4" in (m.get("mimeType") or "") else 0, int(m.get("bitrate") or 0)), reverse=True)

    out_mp4 = os.path.join(VIDEOS_DIR, f"video_{task_id}_{clean_name}.mp4")

    # Thăm dò SONG SONG tất cả ứng viên video & audio để chọn luồng hoạt động nhanh nhất trong ~0.4s
    v_urls = [v["url"] for v in video_candidates]
    a_urls = [a["url"] for a in auds[:3]]
    with ThreadPoolExecutor(max_workers=2) as probe_ex:
        fut_v = probe_ex.submit(_pick_first_reachable_url, v_urls)
        fut_a = probe_ex.submit(_pick_first_reachable_url, a_urls) if a_urls else None
        chosen_v_url = fut_v.result()
        chosen_a_url = fut_a.result() if fut_a else None

    if chosen_v_url:
        chosen_v = next((v for v in video_candidates if v["url"] == chosen_v_url), {})
        if chosen_v.get("is_audio"):
            download_stream_curl(chosen_v_url, out_mp4, progress_callback=progress_callback, timeout=900)
            if verify_media_file(out_mp4, require_video=True):
                if progress_callback:
                    progress_callback(100.0, "Hoàn tất")
                return {
                    "title": title, "author": author, "thumbnail": thumbnail,
                    "duration": duration, "file_path": out_mp4,
                    "file_size": os.path.getsize(out_mp4), "platform": "youtube",
                }
            _cleanup_paths(out_mp4)
        elif chosen_a_url:
            tmp_v = os.path.join(VIDEOS_DIR, f"tmp_clpv_{task_id}.mp4")
            tmp_a = os.path.join(VIDEOS_DIR, f"tmp_clpa_{task_id}.m4a")
            try:
                # Tải ĐỒNG THỜI luồng Video + Audio trên 2 pool đa luồng song song!
                with ThreadPoolExecutor(max_workers=2) as dl_ex:
                    fv = dl_ex.submit(download_stream_curl, chosen_v_url, tmp_v, None, progress_callback, 12000, 900)
                    fa = dl_ex.submit(download_stream_curl, chosen_a_url, tmp_a, None, None, 5000, 300)
                    fv.result()
                    fa.result()
                if progress_callback:
                    progress_callback(94.0, "Đang ghép video Full HD...")
                _merge_av_ffmpeg(tmp_v, tmp_a, out_mp4)
                if progress_callback:
                    progress_callback(100.0, "Hoàn tất")
                return {
                    "title": title, "author": author, "thumbnail": thumbnail,
                    "duration": duration, "file_path": out_mp4,
                    "file_size": os.path.getsize(out_mp4), "platform": "youtube",
                }
            finally:
                _cleanup_paths(tmp_v, tmp_a)

    raise Exception("Clipto video stream không thể truy cập trực tiếp từ IP máy chủ")


def _get_invidious_instances() -> List[str]:
    """Lấy và cache song song danh sách các node Invidious đang hoạt động"""
    now = time.time()
    if now - _INVIDIOUS_CACHE["fetched_at"] < 1800 and _INVIDIOUS_CACHE["instances"]:
        return _INVIDIOUS_CACHE["instances"]

    discovered = list(DEFAULT_INVIDIOUS_INSTANCES)

    def _from_api():
        out = []
        ri = requests.get("https://api.invidious.io/instances.json?sort_by=health", timeout=4)
        if ri.status_code == 200:
            for row in ri.json():
                dom, info = row[0], row[1]
                if info.get("type") == "https":
                    out.append((info.get("uri") or f"https://{dom}").rstrip("/"))
        return out

    def _from_md():
        out = []
        r = requests.get("https://raw.githubusercontent.com/iv-org/documentation/master/docs/instances.md", timeout=4)
        if r.status_code == 200:
            for h in re.findall(r"https://[a-zA-Z0-9.-]+", r.text):
                h = h.rstrip("/")
                if not any(bad in h for bad in ("github", "wikipedia", "invidious.io", "uptime.", "api.invidious", "git.", "docs.", "matrix.", ".ygg")):
                    out.append(h)
        return out

    with ThreadPoolExecutor(max_workers=2) as ex:
        for fut in (ex.submit(_from_api), ex.submit(_from_md)):
            try:
                for u in fut.result(timeout=5):
                    if u not in discovered:
                        discovered.append(u)
            except Exception:
                pass

    _INVIDIOUS_CACHE["instances"] = discovered
    _INVIDIOUS_CACHE["fetched_at"] = now
    return discovered


def _parse_resolution_height(fmt: dict) -> int:
    return _effective_quality_tier(fmt)


def _yt_try_invidious(
    vid: str,
    task_id: int,
    format_type: str,
    quality: str,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """
    Tầng YouTube Invidious Proxy (?local=true):
    Thăm dò ĐỒNG THỜI cụm node Proxy + tải song song Video & Audio đa luồng.
    """
    if progress_callback:
        progress_callback(16.0, "Kết nối cụm máy chủ Proxy YouTube...")

    instances = _get_invidious_instances()[:6]
    last_err = None

    def _probe_node(inst: str):
        r = creq.get(f"{inst}/api/v1/videos/{vid}", impersonate="chrome124", timeout=4.5)
        if r.status_code != 200 or "application/json" not in (r.headers.get("content-type") or "").lower():
            return None
        d = r.json()
        if not d.get("adaptiveFormats") and not d.get("formatStreams"):
            return None
        return (inst, d)

    healthy_nodes: List[Tuple[str, dict]] = []
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(instances)))) as probe_ex:
        futs = [probe_ex.submit(_probe_node, inst) for inst in instances]
        for fut in as_completed(futs):
            try:
                res = fut.result()
                if res:
                    healthy_nodes.append(res)
            except Exception:
                continue

    for inst, data in healthy_nodes:
        try:
            afs = data.get("adaptiveFormats", [])
            fs = data.get("formatStreams", [])
            title = data.get("title") or f"YouTube_{vid}"
            author = data.get("author") or "YouTube"
            thumbs = data.get("videoThumbnails") or []
            thumbnail = thumbs[0].get("url", "") if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
            duration = int(data.get("lengthSeconds") or 0)
            clean_name = _safe_filename(title, 60)

            if format_type == "audio" or quality == "audio":
                auds = [f for f in afs if "audio/" in (f.get("type") or "") and f.get("itag")]
                auds.sort(key=lambda f: (1 if "audio/mp4" in (f.get("type") or "") else 0, int(f.get("bitrate") or 0)), reverse=True)
                for a in auds[:2]:
                    a_url = f"{inst}/latest_version?id={vid}&itag={a['itag']}&local=true"
                    tmp_a = os.path.join(AUDIOS_DIR, f"tmp_inva_{task_id}.m4a")
                    out_mp3 = os.path.join(AUDIOS_DIR, f"audio_{task_id}_{clean_name}.mp3")
                    try:
                        download_stream_curl(a_url, tmp_a, progress_callback=progress_callback, min_bytes=5000)
                        _extract_mp3_ffmpeg(tmp_a, out_mp3)
                        if progress_callback:
                            progress_callback(100.0, "Hoàn tất")
                        return {
                            "title": title, "author": author, "thumbnail": thumbnail,
                            "duration": duration, "file_path": out_mp3,
                            "file_size": os.path.getsize(out_mp3), "platform": "youtube",
                        }
                    except Exception as e_dl:
                        last_err = e_dl
                    finally:
                        _cleanup_paths(tmp_a)
                continue

            max_h = _target_max_height(quality)
            mp4_vids = [f for f in afs if "video/mp4" in (f.get("type") or "") and f.get("itag")]
            all_vids = mp4_vids or [f for f in afs if "video/" in (f.get("type") or "") and f.get("itag")]
            within = [f for f in all_vids if 0 < _parse_resolution_height(f) <= max_h]
            v_pool = within or all_vids
            v_pool.sort(
                key=lambda f: (
                    _parse_resolution_height(f),
                    1 if "avc1" in (f.get("type") or "").lower() else 0,
                    int(f.get("bitrate") or 0),
                ),
                reverse=True,
            )

            auds = [f for f in afs if "audio/" in (f.get("type") or "") and f.get("itag")]
            auds.sort(key=lambda f: (1 if "audio/mp4" in (f.get("type") or "") else 0, int(f.get("bitrate") or 0)), reverse=True)

            out_mp4 = os.path.join(VIDEOS_DIR, f"video_{task_id}_{clean_name}.mp4")

            if v_pool and auds:
                v_cands = [f"{inst}/latest_version?id={vid}&itag={vb['itag']}&local=true" for vb in v_pool[:2]]
                v_url = _pick_first_reachable_url(v_cands)
                a_url = f"{inst}/latest_version?id={vid}&itag={auds[0]['itag']}&local=true"
                if v_url:
                    tmp_v = os.path.join(VIDEOS_DIR, f"tmp_invv_{task_id}.mp4")
                    tmp_a = os.path.join(VIDEOS_DIR, f"tmp_inva_{task_id}.m4a")
                    try:
                        with ThreadPoolExecutor(max_workers=2) as dl_ex:
                            fv = dl_ex.submit(download_stream_curl, v_url, tmp_v, None, progress_callback, 12000, 900)
                            fa = dl_ex.submit(download_stream_curl, a_url, tmp_a, None, None, 5000, 300)
                            fv.result()
                            fa.result()
                        if progress_callback:
                            progress_callback(95.0, "Đang ghép video HD...")
                        _merge_av_ffmpeg(tmp_v, tmp_a, out_mp4)
                        if progress_callback:
                            progress_callback(100.0, "Hoàn tất")
                        return {
                            "title": title, "author": author, "thumbnail": thumbnail,
                            "duration": duration, "file_path": out_mp4,
                            "file_size": os.path.getsize(out_mp4), "platform": "youtube",
                        }
                    finally:
                        _cleanup_paths(tmp_v, tmp_a)

            # Fallback formatStreams muxed sẵn
            if fs:
                fs.sort(key=_parse_resolution_height, reverse=True)
                f_url = f"{inst}/latest_version?id={vid}&itag={fs[0]['itag']}&local=true"
                download_stream_curl(f_url, out_mp4, progress_callback=progress_callback, timeout=900)
                if verify_media_file(out_mp4, require_video=True):
                    if progress_callback:
                        progress_callback(100.0, "Hoàn tất")
                    return {
                        "title": title, "author": author, "thumbnail": thumbnail,
                        "duration": duration, "file_path": out_mp4,
                        "file_size": os.path.getsize(out_mp4), "platform": "youtube",
                    }
                _cleanup_paths(out_mp4)
        except Exception as e_inst:
            last_err = e_inst
            continue

    raise Exception(f"Cụm Invidious tạm bận ({last_err})")


def _yt_try_cnvmp3(
    vid: str,
    task_id: int,
    format_type: str,
    quality: str,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """Tầng YouTube CnvMP3 Converter Cloud: Chuyển đổi MP4/MP3 qua cụm minecnv, tự hạ bậc 1080->720->360 cho video dài"""
    if progress_callback:
        progress_callback(20.0, "Đang giải mã luồng YouTube Cloud...")

    s = creq.Session(impersonate="chrome124")
    home = s.get("https://cnvmp3.com/", timeout=12)
    ref_url = home.url or "https://cnvmp3.com/"
    watch_url = f"https://www.youtube.com/watch?v={vid}"

    title = f"YouTube_{vid}"
    try:
        meta = s.post(
            "https://cnvmp3.com/get_video_data.php",
            json={"url": watch_url, "token": "1234"},
            headers={"Referer": ref_url, "Origin": "https://cnvmp3.com"},
            timeout=12,
        )
        if meta.status_code == 200 and meta.json().get("title"):
            title = meta.json()["title"]
    except Exception:
        pass

    clean_name = _safe_filename(title, 60)
    is_audio = (format_type == "audio" or quality == "audio")
    if is_audio:
        q_candidates = [0]
    elif quality == "720p":
        q_candidates = [720, 360]
    else:
        # Với video dài 15-60 phút: 1080p có thể mất >45s hoặc timeout; tự động dự phòng ngay sang 720p (~12s) -> 360p (~7s)
        q_candidates = [1080, 720, 360]

    out_dir = AUDIOS_DIR if is_audio else VIDEOS_DIR
    ext = "mp3" if is_audio else "mp4"
    out_file = os.path.join(out_dir, f"{'audio' if is_audio else 'video'}_{task_id}_{clean_name}.{ext}")

    last_err = None
    for q_param in q_candidates:
        try:
            if progress_callback:
                lbl = "MP3 320k" if is_audio else f"{q_param}p"
                progress_callback(40.0, f"Đang xử lý tệp tải về ({lbl})...")

            res = s.post(
                "https://cnvmp3.com/download_video_ucep.php",
                json={
                    "url": watch_url,
                    "quality": q_param,
                    "title": f"yt_{vid}",
                    "formatValue": 1 if is_audio else 0,
                },
                headers={"Referer": ref_url, "Origin": "https://cnvmp3.com"},
                timeout=(15, 110),
            )
            if res.status_code != 200:
                last_err = f"CnvMP3 HTTP {res.status_code}"
                continue

            js = res.json()
            dl_link = js.get("download_link")
            if not dl_link:
                last_err = js.get("error") or "CnvMP3 không tạo được liên kết tải"
                # Nếu lỗi phía server converter (ví dụ cookies file hỏng cho Shorts), thoát vòng lặp chất lượng
                if "cookies" in str(last_err).lower():
                    break
                continue

            download_stream_curl(
                dl_link,
                out_file,
                headers={"Referer": ref_url},
                progress_callback=progress_callback,
                min_bytes=5000 if is_audio else 15000,
                timeout=900,
            )
            if not verify_media_file(out_file, require_video=not is_audio, min_bytes=5000 if is_audio else 15000):
                _cleanup_paths(out_file)
                last_err = f"Tệp từ CnvMP3 ({q_param}) không hợp lệ"
                continue

            if progress_callback:
                progress_callback(100.0, "Hoàn tất")

            return {
                "title": title,
                "author": "YouTube",
                "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                "duration": 0,
                "file_path": out_file,
                "file_size": os.path.getsize(out_file),
                "platform": "youtube",
            }
        except Exception as e_q:
            _cleanup_paths(out_file)
            last_err = str(e_q)[:120]
            continue

    raise Exception(last_err or "CnvMP3 không thể chuyển đổi video này")


def _yt_try_notube_direct(
    vid: str,
    task_id: int,
    format_type: str,
    quality: str,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """Tầng dự phòng YouTube sạch qua Notube recover_weight (không CAPTCHA/Turnstile)"""
    if progress_callback:
        progress_callback(28.0, "Đang trích xuất luồng YouTube dự phòng...")

    is_audio = (format_type == "audio" or quality == "audio")
    watch_url = f"https://www.youtube.com/watch?v={vid}"
    r = creq.post(
        "https://s64.notube.net/recover_weight.php",
        data={"url": watch_url, "format": "mp3" if is_audio else "mp4", "lang": "en"},
        impersonate="chrome124",
        timeout=(10, 15),
    )
    if r.status_code != 200:
        raise Exception(f"Notube HTTP {r.status_code}")

    data = r.json()
    src_url = data.get("url_mp4_youtube")
    if not src_url or not src_url.startswith("http"):
        raise Exception("Notube không trả về luồng media")
    if not _check_stream_reachable(src_url):
        raise Exception("Luồng Notube direct không thể truy cập từ IP máy chủ")

    raw_title = urllib.parse.unquote_plus(data.get("titre_mp4") or "") or f"YouTube_{vid}"
    clean_name = _safe_filename(raw_title, 60)

    if is_audio:
        tmp_a = os.path.join(AUDIOS_DIR, f"tmp_ntb_{task_id}.m4a")
        out_mp3 = os.path.join(AUDIOS_DIR, f"audio_{task_id}_{clean_name}.mp3")
        try:
            download_stream_curl(src_url, tmp_a, progress_callback=progress_callback, min_bytes=5000, timeout=600)
            _extract_mp3_ffmpeg(tmp_a, out_mp3)
            if not verify_media_file(out_mp3, require_video=False, min_bytes=5000):
                _cleanup_paths(out_mp3)
                raise Exception("Tệp MP3 từ Notube không hợp lệ")
            if progress_callback:
                progress_callback(100.0, "Hoàn tất")
            return {
                "title": raw_title,
                "author": "YouTube",
                "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                "duration": 0,
                "file_path": out_mp3,
                "file_size": os.path.getsize(out_mp3),
                "platform": "youtube",
            }
        finally:
            _cleanup_paths(tmp_a)

    out_mp4 = os.path.join(VIDEOS_DIR, f"video_{task_id}_{clean_name}.mp4")
    download_stream_curl(src_url, out_mp4, progress_callback=progress_callback, timeout=900)
    if not verify_media_file(out_mp4, require_video=True):
        _cleanup_paths(out_mp4)
        raise Exception("Tệp MP4 từ Notube không hợp lệ")
    if progress_callback:
        progress_callback(100.0, "Hoàn tất")
    return {
        "title": raw_title,
        "author": "YouTube",
        "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        "duration": 0,
        "file_path": out_mp4,
        "file_size": os.path.getsize(out_mp4),
        "platform": "youtube",
    }


def download_youtube_cookie_free_waterfall(
    url: str,
    task_id: int,
    format_type: str = "video",
    quality: str = "1080p",
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """
    Hệ thống giải mã YouTube đa tầng KHÔNG CẦN COOKIE:
    Clipto HD/4K -> CnvMP3 Cloud Converter (tự hạ 1080->720->360) -> Invidious Proxy -> Notube Direct.
    """
    vid = extract_youtube_id(url)
    if not vid:
        raise Exception("Không nhận diện được ID video YouTube")

    errors = []
    for name, fn in (
        ("Clipto", lambda: _yt_try_clipto(url, task_id, format_type, quality, progress_callback)),
        ("CnvMP3", lambda: _yt_try_cnvmp3(vid, task_id, format_type, quality, progress_callback)),
        ("InvidiousProxy", lambda: _yt_try_invidious(vid, task_id, format_type, quality, progress_callback)),
        ("NotubeDirect", lambda: _yt_try_notube_direct(vid, task_id, format_type, quality, progress_callback)),
    ):
        try:
            print(f"[YouTubeBypass] Đang thử tầng {name} cho {vid}...")
            return fn()
        except Exception as e:
            print(f"[YouTubeBypass] Tầng {name} bỏ qua ({str(e)[:120]})")
            errors.append(f"{name}: {str(e)[:80]}")

    raise Exception("Không thể trích xuất YouTube qua các máy chủ dự phòng: " + " | ".join(errors[:2]))


def extract_youtube_playlist_cookie_free(url: str, max_items: int = 30) -> Dict[str, Any]:
    """Bóc tách danh sách Playlist/Channel YouTube không cần Cookie qua Invidious API + RSS + HTML"""
    list_m = re.search(r"[?&]list=([a-zA-Z0-9_-]+)", url)
    if list_m:
        list_id = list_m.group(1)
        for inst in _get_invidious_instances()[:4]:
            try:
                r = creq.get(f"{inst}/api/v1/playlists/{list_id}", impersonate="chrome124", timeout=10)
                if r.status_code == 200:
                    d = r.json()
                    vids = d.get("videos") or []
                    if vids:
                        return {
                            "title": d.get("title") or "YouTube Playlist",
                            "uploader": d.get("author") or "YouTube",
                            "count": len(vids[:max_items]),
                            "videos": [
                                {
                                    "url": f"https://www.youtube.com/watch?v={v['videoId']}",
                                    "title": v.get("title") or "Video",
                                    "thumbnail": f"https://i.ytimg.com/vi/{v['videoId']}/hqdefault.jpg",
                                    "duration": int(v.get("lengthSeconds") or 0),
                                }
                                for v in vids[:max_items]
                                if v.get("videoId")
                            ],
                        }
            except Exception:
                continue

    # Thử quét nhanh HTML / Jina cho kênh hoặc playlist
    try:
        r = creq.get(url, impersonate="chrome124", timeout=10)
        html = r.text
        if "Sign in to confirm" in html or len(html) < 5000:
            html = requests.get(f"https://r.jina.ai/{url}", headers={"x-respond-with": "html"}, timeout=15).text
        ids = list(dict.fromkeys(re.findall(r'"videoId"\s*:\s*"([a-zA-Z0-9_-]{11})"', html)))
        if ids:
            t_m = re.search(r"<title>(.*?)</title>", html)
            title = html_lib.unescape(t_m.group(1)).replace(" - YouTube", "").strip() if t_m else "YouTube Videos"
            return {
                "title": title,
                "uploader": "YouTube",
                "count": len(ids[:max_items]),
                "videos": [
                    {
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "title": f"Video {vid}",
                        "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                        "duration": 0,
                    }
                    for vid in ids[:max_items]
                ],
            }
    except Exception:
        pass

    raise Exception("Không thể bóc tách danh sách video YouTube")


# ==================== FACEBOOK & SOCIAL COOKIE-FREE ENGINES ====================

def _clean_meta_url(raw_u: str) -> str:
    u = raw_u.replace(r"\/", "/").replace(r"\u0026", "&").replace("&amp;", "&")
    u = re.split(r'\\u003[cC]|<|"|\'|&quot;|&lt;', u)[0]
    try:
        if "\\u" in u:
            u = u.encode("utf-8").decode("unicode_escape")
    except Exception:
        pass
    return u.strip()


def extract_facebook_media_urls_from_html(raw_html: str, prefer_720: bool = False) -> Dict[str, List[str]]:
    """Trích xuất luồng Video (HD/SD/DASH), Audio & Ảnh Story từ HTML/JSON Meta Facebook"""
    norm = (
        raw_html.replace('\\"', '"')
        .replace(r"\/", "/")
        .replace(r"\u0026", "&")
        .replace(r"\u003C", "<")
        .replace(r"\u003c", "<")
        .replace(r"\u003E", ">")
        .replace(r"\u003e", ">")
        .replace("&amp;", "&")
    )

    hd_list = re.findall(
        r'(?:browser_native_hd_url|playable_url_quality_hd|hd_src_no_ratelimit|hd_src)["\s:=]+["\'](https?://[^"\']+)["\']',
        norm,
    )
    # progressive_urls Relay JSON mới nhất của Facebook Reels/Stories/Video
    prog_pairs = re.findall(
        r'"progressive_url"\s*:\s*"(https?://[^"]+)"[^}]{0,220}?"quality"\s*:\s*"([^"]+)"',
        norm,
    )
    prog_hd = [u for u, q in prog_pairs if "hd" in q.lower()]
    prog_sd = [u for u, q in prog_pairs if "hd" not in q.lower()]
    prog_plain = re.findall(r'"progressive_url"\s*:\s*"(https?://[^"]+)"', norm)

    sd_list = re.findall(
        r'(?:browser_native_sd_url|playable_url|sd_src_no_ratelimit|sd_src)["\s:=]+["\'](https?://[^"\']+)["\']',
        norm,
    )
    dash_urls = re.findall(r"<BaseURL>\s*(https?://[^<\s]+)\s*</BaseURL>", norm)
    fbcdn_list = re.findall(
        r'https?://[a-zA-Z0-9.-]+\.fbcdn\.net/[^"\'\s<>]+\.mp4[^"\'\s<>]*',
        norm,
    )

    ordered = (
        (sd_list + prog_sd + hd_list + prog_hd)
        if prefer_720 and (sd_list or prog_sd) and not (hd_list or prog_hd)
        else (hd_list + prog_hd + sd_list + prog_sd + prog_plain)
    )

    videos: List[str] = []
    audios: List[str] = []

    for u in ordered + dash_urls + fbcdn_list:
        cu = _clean_meta_url(u)
        if not cu.startswith("http"):
            continue
        low = cu.lower()
        if any(ak in low for ak in ("audio", "bytestart=", "mp4a", "_a.")):
            if cu not in audios and "video" not in low:
                audios.append(cu)
            elif "audio" in low and cu not in audios:
                audios.append(cu)
        else:
            if cu not in videos:
                videos.append(cu)

    # Sắp xếp ưu tiên luồng HD / h264 không chứa tag audio
    videos.sort(key=lambda x: (
        0 if any(k in x.lower() for k in ("1080p", "dash_h264", "_hd", "hd=1")) else (
            1 if "720p" in x.lower() else 2
        )
    ))

    # Ảnh Story (khi Story là ảnh tĩnh thay vì video)
    img_matches = re.findall(
        r'"(?:image|previewImage|full_image|uri)"\s*:\s*(?:\{\s*"uri"\s*:\s*)?"(https?://scontent[^"\'\s<>]+fbcdn\.net[^"\'\s<>]+)"',
        norm,
    )
    images: List[str] = []
    for iu in img_matches:
        cu = _clean_meta_url(iu)
        if cu.startswith("http") and ".mp4" not in cu.lower() and cu not in images:
            images.append(cu)

    return {"videos": videos, "audios": audios, "images": images}


def _finalize_video_or_audio(
    src_video_url: str,
    task_id: int,
    title: str,
    author: str,
    thumbnail: str,
    platform: str,
    format_type: str,
    quality: str,
    headers: Optional[Dict[str, str]] = None,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    clean_name = _safe_filename(title, 50)
    is_audio = (format_type == "audio" or quality == "audio")

    if is_audio:
        tmp_v = os.path.join(VIDEOS_DIR, f"tmp_{platform}_{task_id}.mp4")
        out_mp3 = os.path.join(AUDIOS_DIR, f"audio_{task_id}_{clean_name}.mp3")
        try:
            download_stream_curl(src_video_url, tmp_v, headers=headers, progress_callback=progress_callback)
            if progress_callback:
                progress_callback(92.0, "Đang tách nhạc MP3 320k...")
            _extract_mp3_ffmpeg(tmp_v, out_mp3)
            if not verify_media_file(out_mp3, require_video=False, min_bytes=5000):
                _cleanup_paths(out_mp3)
                raise Exception("Tệp MP3 tách ra không hợp lệ")
            if progress_callback:
                progress_callback(100.0, "Hoàn tất")
            return {
                "title": title, "author": author, "thumbnail": thumbnail, "duration": 0,
                "file_path": out_mp3, "file_size": os.path.getsize(out_mp3), "platform": platform,
            }
        finally:
            _cleanup_paths(tmp_v)

    out_mp4 = os.path.join(VIDEOS_DIR, f"video_{task_id}_{clean_name}.mp4")
    download_stream_curl(src_video_url, out_mp4, headers=headers, progress_callback=progress_callback)
    if not verify_media_file(out_mp4, require_video=True):
        _cleanup_paths(out_mp4)
        raise Exception("Luồng MP4 tải về không hợp lệ")

    if progress_callback:
        progress_callback(100.0, "Hoàn tất")

    return {
        "title": title, "author": author, "thumbnail": thumbnail, "duration": 0,
        "file_path": out_mp4, "file_size": os.path.getsize(out_mp4), "platform": platform,
    }


def _fb_try_plugin_embed(
    url: str,
    task_id: int,
    format_type: str,
    quality: str,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """
    Tầng Facebook Plugin Embed & Mobile Scraper (KHÔNG CẦN COOKIE):
    Dùng facebook.com/plugins/video.php (widget nhúng công khai không cần đăng nhập) + r.jina.ai fallback.
    """
    if progress_callback:
        progress_callback(15.0, "Bóc tách trực tiếp luồng Facebook HD...")

    embed_url = f"https://www.facebook.com/plugins/video.php?href={urllib.parse.quote(url)}&show_text=false"
    mobile_url = re.sub(r"https?://(?:www\.|web\.)?facebook\.com", "https://m.facebook.com", url)

    def _fetch_embed():
        r = creq.get(embed_url, headers={"Accept-Language": "en-US,en;q=0.9"}, impersonate="chrome124", timeout=8)
        return r.text if (r.status_code == 200 and len(r.text) > 5000) else ""

    def _fetch_mobile():
        rm = creq.get(
            mobile_url,
            headers={
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1",
                "Accept-Language": "en-US,en;q=0.9",
            },
            impersonate="chrome124",
            allow_redirects=True,
            timeout=8,
        )
        return "" if "login" in (rm.url or "").lower() else (rm.text if rm.status_code == 200 else "")

    def _fetch_direct():
        rd = creq.get(url, headers={"Accept-Language": "en-US,en;q=0.9"}, impersonate="chrome124", allow_redirects=True, timeout=8)
        return "" if "login" in (rd.url or "").lower() else (rd.text if rd.status_code == 200 else "")

    def _fetch_jina():
        rj = requests.get(f"https://r.jina.ai/{embed_url}", headers={"x-respond-with": "html"}, timeout=12)
        return rj.text if (rj.status_code == 200 and len(rj.text) > 5000) else ""

    def _try_parse_html(raw_html: str):
        if not raw_html:
            return None
        parsed = extract_facebook_media_urls_from_html(raw_html, prefer_720=(quality == "720p"))
        candidates = parsed["videos"]
        if not candidates:
            return None
        t_m = re.search(r"<title>(.*?)</title>", raw_html, re.DOTALL)
        title = html_lib.unescape(t_m.group(1)).replace("| Facebook", "").strip() if t_m else f"Facebook_{task_id}"
        title = re.sub(r"\s+", " ", title).strip() or f"Facebook_{task_id}"
        if any(bad in title.lower() for bad in ("discover popular videos", "log in", "log into facebook")):
            return None
        chosen = _pick_first_reachable_url(candidates[:5])
        if chosen:
            return (chosen, title)
        return None

    with ThreadPoolExecutor(max_workers=3) as fb_ex:
        futs = [fb_ex.submit(fn) for fn in (_fetch_embed, _fetch_mobile, _fetch_direct)]
        for fut in as_completed(futs):
            try:
                res_pair = _try_parse_html(fut.result())
                if res_pair:
                    return _finalize_video_or_audio(
                        res_pair[0], task_id, res_pair[1], "Facebook", "", "facebook", format_type, quality,
                        progress_callback=progress_callback,
                    )
            except Exception:
                continue

    try:
        res_pair = _try_parse_html(_fetch_jina())
        if res_pair:
            return _finalize_video_or_audio(
                res_pair[0], task_id, res_pair[1], "Facebook", "", "facebook", format_type, quality,
                progress_callback=progress_callback,
            )
    except Exception:
        pass

    raise Exception("Plugin Embed không tìm thấy stream công khai")


def _fb_try_fdownloader(
    url: str,
    task_id: int,
    format_type: str,
    quality: str,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """Tầng Facebook FDownloader API (v3.fdownloader.net -> dl.snapcdn.app): Tải HD/SD không cần Cookie"""
    if progress_callback:
        progress_callback(22.0, "Kết nối máy chủ FDownloader HD...")

    r = creq.post(
        "https://v3.fdownloader.net/api/ajaxSearch",
        data={
            "k_exp": "", "k_token": "",
            "q": url, "lang": "en", "web": "fdownloader.net", "v": "v2", "w": "",
        },
        headers={"Origin": "https://fdownloader.net", "Referer": "https://fdownloader.net/"},
        impersonate="chrome124",
        timeout=15,
    )
    if r.status_code != 200:
        raise Exception(f"FDownloader HTTP {r.status_code}")

    js = r.json()
    html_d = js.get("data", "")
    if not html_d:
        mess = re.sub(r"<[^>]+>", "", js.get("mess") or "")
        raise Exception(mess or "FDownloader không tìm thấy liên kết video")

    rows = re.findall(
        r'<td class="video-quality">([^<]+)</td>[\s\S]*?href="(https://[^"]+)"',
        html_d,
    )
    links = [u for _, u in rows] or re.findall(r'href="(https://dl\.snapcdn\.app/[^"]+)"', html_d)
    if not links:
        raise Exception("FDownloader không có liên kết tải trực tiếp")

    # Sắp xếp ưu tiên 1080p / HD nếu muốn nét tối đa, hoặc 720p nếu chọn 720p
    if quality == "720p" and len(rows) > 1:
        preferred = [u for lbl, u in rows if "720" in lbl] + [u for _, u in rows]
    else:
        preferred = [u for lbl, u in rows if any(k in lbl.lower() for k in ("1080", "hd", "720"))] + links

    t_m = re.search(r"<h3[^>]*>(.*?)</h3>", html_d, re.DOTALL)
    title = html_lib.unescape(re.sub(r"<[^>]+>", "", t_m.group(1))).strip() if t_m else f"Facebook_{task_id}"
    title = title or f"Facebook_{task_id}"

    thumb_m = re.search(r'<div class="thumbnail"[\s\S]*?<img[^>]+src="([^"]+)"', html_d)
    thumbnail = html_lib.unescape(thumb_m.group(1)) if thumb_m else ""

    clean_links = [html_lib.unescape(u) for u in preferred]
    chosen_fb = _pick_first_reachable_url(clean_links[:5])
    if chosen_fb:
        return _finalize_video_or_audio(
            chosen_fb, task_id, title, "Facebook", thumbnail, "facebook", format_type, quality,
            progress_callback=progress_callback,
        )

    raise Exception("Liên kết FDownloader không thể tải về")


def try_cnv_fetch_universal(
    url: str,
    task_id: int,
    platform: str,
    format_type: str,
    quality: str,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """
    Engine dự phòng đa nền tảng (Facebook, TikTok, Instagram, Twitter/X, Reddit, Twitch)
    qua cnvmp3.com/fetch.php — 100% không cần Cookie.
    """
    if progress_callback:
        progress_callback(28.0, f"Đang tải {platform.title()} qua luồng CDN sạch...")

    s = creq.Session(impersonate="chrome124")
    h = s.get("https://cnvmp3.com/", timeout=12)
    ref_url = h.url or "https://cnvmp3.com/"

    res = s.post(
        "https://cnvmp3.com/fetch.php",
        json={
            "url": url,
            "downloadMode": "audio" if (format_type == "audio" or quality == "audio") else "auto",
            "filenameStyle": "basic",
            "audioBitrate": "128",
        },
        headers={"Referer": ref_url, "Origin": "https://cnvmp3.com", "Accept": "application/json"},
        timeout=18,
    )
    if res.status_code != 200:
        raise Exception(f"CnvFetch HTTP {res.status_code}")

    js = res.json()
    status = js.get("status")
    target_url = None
    if status in ("redirect", "tunnel", "stream") and js.get("url"):
        target_url = js["url"]
    elif status == "picker" and js.get("picker"):
        vids = [p.get("url") for p in js["picker"] if p.get("type") == "video" and p.get("url")]
        target_url = vids[0] if vids else js["picker"][0].get("url")

    if not target_url:
        err_code = (js.get("error") or {}).get("code") or js.get("error") or "Không có link"
        raise Exception(f"CnvFetch từ chối: {err_code}")

    title = js.get("filename") or f"{platform.title()}_{task_id}"
    title = os.path.splitext(title)[0]
    return _finalize_video_or_audio(
        target_url, task_id, title, platform.title(), "", platform, format_type, quality,
        headers={"Referer": ref_url},
        progress_callback=progress_callback,
    )


def download_facebook_cookie_free_waterfall(
    urls_to_try: List[str],
    task_id: int,
    format_type: str = "video",
    quality: str = "1080p",
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """
    Hệ thống giải mã Facebook đa tầng 100% KHÔNG CẦN COOKIE:
    FDownloader CDN -> Plugin Embed / Jina Proxy -> CnvMP3 Multi-Fetch.
    """
    errors = []
    for cand_url in urls_to_try:
        for name, fn in (
            ("FDownloader", lambda u=cand_url: _fb_try_fdownloader(u, task_id, format_type, quality, progress_callback)),
            ("PluginEmbed", lambda u=cand_url: _fb_try_plugin_embed(u, task_id, format_type, quality, progress_callback)),
            ("CnvFetch", lambda u=cand_url: try_cnv_fetch_universal(u, task_id, "facebook", format_type, quality, progress_callback)),
        ):
            try:
                print(f"[FacebookBypass] Đang thử {name} với: {cand_url[:80]}")
                return fn()
            except Exception as e:
                print(f"[FacebookBypass] {name} bỏ qua ({str(e)[:120]})")
                errors.append(f"{name}: {str(e)[:80]}")

    raise Exception(" | ".join(errors[:3]) or "Không thể trích xuất video Facebook công khai")


def is_telegram_story_url(url: str) -> bool:
    """Nhận diện link Telegram Story dạng t.me/<username>/s/<story_id> hoặc t.me/c/<id>/s/<story_id>"""
    return bool(re.search(r"(?:t\.me|telegram\.me|telegram\.dog)/(?:c/\d+/|[a-zA-Z0-9_]{3,}/)s/\d+", (url or "").strip(), re.I))


def download_telegram_public_post(
    url: str,
    task_id: int,
    format_type: str = "video",
    quality: str = "1080p",
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """
    Trích xuất video từ bài đăng kênh Telegram CÔNG KHAI (https://t.me/<channel>/<post_id>)
    thông qua widget nhúng chính thức (?embed=1&mode=tme). Không vượt khóa bảo vệ hay Premium.
    """
    if progress_callback:
        progress_callback(15.0, "Đang đọc bài đăng Telegram công khai...")

    m = re.search(r"(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?([a-zA-Z0-9_]{3,})/(\d+)", url.strip(), re.I)
    if not m:
        raise Exception("Đường dẫn bài đăng Telegram không hợp lệ")

    channel, post_id = m.group(1), m.group(2)
    embed_url = f"https://t.me/{channel}/{post_id}?embed=1&mode=tme"
    r = creq.get(embed_url, impersonate="chrome124", timeout=15)
    if r.status_code != 200:
        raise Exception(f"Telegram embed trả về HTTP {r.status_code}")

    vids = re.findall(r'<video[^>]+src=["\']([^"\']+)["\']', r.text)
    if not vids:
        vids = re.findall(r'https?://[^\s"\'<>]+\.mp4[^\s"\'<>]*', r.text)
    if not vids:
        raise Exception("Bài đăng Telegram này không chứa video công khai hoặc là kênh riêng tư.")

    video_url = html_lib.unescape(vids[0])
    author_m = re.search(r'class="tgme_widget_message_author_name"[^>]*>(.*?)</a>', r.text, re.S)
    author = re.sub(r"<[^>]+>", "", author_m.group(1)).strip() if author_m else f"@{channel}"
    text_m = re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', r.text, re.S)
    desc = re.sub(r"<[^>]+>", " ", text_m.group(1)).strip() if text_m else ""
    title = (desc[:70] if desc else f"Telegram_{channel}_{post_id}")

    return _finalize_video_or_audio(
        video_url, task_id, title, author, "", "telegram", format_type, quality,
        headers={"Referer": "https://t.me/"},
        progress_callback=progress_callback,
    )


# ==================== TIKTOK SMART (VIDEO SẠCH + VIDEO ẢNH SLIDESHOW + NHẠC ĐẦY ĐỦ) ====================

_TIKWM_LOCK = threading.Lock()
_TIKWM_LAST_CALL = 0.0


def _tikwm_query(url: str) -> Dict[str, Any]:
    """Gọi TikWM API an toàn đa luồng (chỉ giữ Lock khi cấp lượt giờ, không khóa luồng mạng HTTP)"""
    global _TIKWM_LAST_CALL
    last_err = "Không thể kết nối TikWM"
    for attempt in range(3):
        with _TIKWM_LOCK:
            now = time.time()
            scheduled = max(now, _TIKWM_LAST_CALL + 1.1)
            _TIKWM_LAST_CALL = scheduled
        wait = scheduled - now
        if wait > 0:
            time.sleep(wait)
        try:
            resp = creq.post(
                "https://www.tikwm.com/api/",
                data={"url": url, "hd": 1},
                headers={"Referer": "https://www.tikwm.com/", "Origin": "https://www.tikwm.com"},
                impersonate="chrome124",
                timeout=15,
            )
        except Exception as e:
            last_err = str(e)
            continue

        if resp.status_code != 200:
            last_err = f"HTTP {resp.status_code}"
            continue

        js = resp.json()
        if js.get("code") == 0 and isinstance(js.get("data"), dict):
            return js["data"]
        msg = str(js.get("msg") or "")
        last_err = msg or "TikWM không trả về dữ liệu"
        if "limit" in msg.lower() or "1 request" in msg.lower():
            time.sleep(1.6)
            continue
        break
    raise Exception(last_err)


def _tiktok_html_backup_query(url: str) -> Dict[str, Any]:
    """Dự phòng bóc tách JSON trực tiếp từ trang TikTok nếu TikWM gián đoạn"""
    r = creq.get(url, impersonate="chrome124", allow_redirects=True, timeout=12)
    if r.status_code != 200:
        raise Exception(f"TikTok HTML HTTP {r.status_code}")
    m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', r.text, re.S)
    if not m:
        raise Exception("Không tìm thấy dữ liệu nhúng TikTok")
    obj = json.loads(m.group(1))
    detail = obj.get("__DEFAULT_SCOPE__", {}).get("webapp.video-detail", {})
    item = (detail.get("itemInfo") or {}).get("itemStruct") or {}
    if not item:
        raise Exception("Bài đăng TikTok không khả dụng công khai")

    imgs = []
    for img_obj in ((item.get("imagePost") or {}).get("images") or []):
        urls = (img_obj.get("imageURL") or {}).get("urlList") or []
        if urls:
            imgs.append(urls[0])
    mus = item.get("music") or {}
    vid = item.get("video") or {}
    auth = item.get("author") or {}
    return {
        "title": item.get("desc") or f"TikTok_{item.get('id', '')}",
        "author": {"nickname": auth.get("nickname") or auth.get("uniqueId") or "TikToker", "unique_id": auth.get("uniqueId") or ""},
        "cover": vid.get("cover") or (imgs[0] if imgs else ""),
        "origin_cover": vid.get("originCover") or "",
        "duration": int(vid.get("duration") or 0),
        "play": vid.get("playAddr") or "",
        "hdplay": vid.get("downloadAddr") or vid.get("playAddr") or "",
        "music": mus.get("playUrl") or "",
        "music_info": {
            "title": mus.get("title") or "",
            "author": mus.get("authorName") or "",
            "play": mus.get("playUrl") or "",
            "duration": int(mus.get("duration") or 0),
        },
        "images": imgs,
        "live_images": [],
    }


def download_tiktok_live_clips(live_urls: List[str], task_dir: str) -> List[str]:
    """Tải SONG SONG các đoạn Live Photo .mp4 của bài TikTok Photo"""
    os.makedirs(task_dir, exist_ok=True)
    jobs: List[Tuple[int, str, str]] = []
    for idx, lu in enumerate(live_urls[:35], 1):
        if lu:
            jobs.append((idx, lu, os.path.join(task_dir, f"live_{idx:02d}.mp4")))

    def _dl_one(item: Tuple[int, str, str]) -> Tuple[int, Optional[str]]:
        idx, lu, out_lp = item
        if os.path.exists(out_lp) and verify_media_file(out_lp, require_video=True, min_bytes=5000):
            return idx, out_lp
        try:
            download_stream_curl(lu, out_lp, headers={"Referer": "https://www.tiktok.com/"}, min_bytes=4000, timeout=60)
            if verify_media_file(out_lp, require_video=True, min_bytes=4000):
                return idx, out_lp
            _cleanup_paths(out_lp)
        except Exception:
            _cleanup_paths(out_lp)
        return idx, None

    results: List[Tuple[int, Optional[str]]] = []
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(jobs)))) as ex:
        results = list(ex.map(_dl_one, jobs))
    results.sort(key=lambda x: x[0])
    return [p for _, p in results if p]


def download_tiktok_smart(
    url: str,
    task_id: int,
    format_type: str = "video",
    quality: str = "1080p",
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """
    ENGINE TIKTOK ĐA NĂNG KHÔNG LOGO (100% KHÔNG CẦN COOKIE):
    - Hỗ trợ đầy đủ cả Video thường HD/4K KHÔNG LOGO và bài TIKTOK VIDEO ẢNH (Photo Mode / Slideshow).
    - Với bài Video Ảnh: tự động tải trọn bộ ảnh gốc siêu nét + file ZIP toàn bộ ảnh + trọn bài nhạc MP3 gốc,
      đồng thời dựng sẵn Video Slideshow MP4 đầy đủ nhạc theo tùy chỉnh của người dùng!
    """
    from PIL import Image, ImageOps
    import io as _io
    from core.database import get_setting
    from core.processor import render_slideshow_video, package_photos_zip, _probe_media_duration

    if progress_callback:
        progress_callback(10.0, "Đang phân tích bài TikTok...")

    try:
        data = _tikwm_query(url)
    except Exception as tw_err:
        try:
            data = _tiktok_html_backup_query(url)
        except Exception:
            raise tw_err

    title = (data.get("title") or "").strip() or f"TikTok_{task_id}"
    auth_obj = data.get("author") if isinstance(data.get("author"), dict) else {}
    author = auth_obj.get("nickname") or auth_obj.get("unique_id") or (data.get("author") if isinstance(data.get("author"), str) else "") or "TikTok"
    thumbnail = data.get("cover") or data.get("origin_cover") or ""
    images = [u for u in (data.get("images") or []) if isinstance(u, str) and u.startswith("http")]
    live_urls = [u for u in (data.get("live_images") or []) if isinstance(u, str) and u.startswith("http")]
    music_info = data.get("music_info") if isinstance(data.get("music_info"), dict) else {}
    music_url = data.get("music") or music_info.get("play") or ""
    clean_name = _safe_filename(title, 50)

    # ===== NHÁNH 1: BÀI TIKTOK VIDEO ẢNH / SLIDESHOW (PHOTO MODE) =====
    if images:
        task_dir = os.path.join(PHOTOS_DIR, f"task_{task_id}")
        os.makedirs(task_dir, exist_ok=True)
        total_imgs = len(images)
        mp3_path = os.path.join(AUDIOS_DIR, f"clean_{task_id}.mp3")
        zip_path = os.path.join(PHOTOS_DIR, f"photos_{task_id}.zip")

        if progress_callback:
            progress_callback(22.0, f"Đang tải song song {total_imgs} ảnh + nhạc...")

        def _dl_photo_item(pair: Tuple[int, str]) -> Tuple[int, Optional[str]]:
            idx, img_url = pair
            sess = creq.Session(impersonate="chrome124")
            try:
                ir = sess.get(img_url, headers={"Referer": "https://www.tiktok.com/"}, timeout=20)
                if ir.status_code != 200 or len(ir.content) < 1500:
                    return idx, None
                img_out = os.path.join(task_dir, f"anh_{idx:02d}.jpg")
                if ir.content[:2] == b"\xff\xd8":
                    with open(img_out, "wb") as f:
                        f.write(ir.content)
                else:
                    im = Image.open(_io.BytesIO(ir.content))
                    im = ImageOps.exif_transpose(im).convert("RGB")
                    im.save(img_out, format="JPEG", quality=95)
                    im.close()
                if os.path.exists(img_out) and os.path.getsize(img_out) > 1500:
                    return idx, img_out
            except Exception as img_e:
                print(f"[TikTokPhoto] Bỏ qua ảnh {idx}: {img_e}")
            finally:
                try:
                    sess.close()
                except Exception:
                    pass
            return idx, None

        def _dl_music_track():
            if not music_url:
                return
            tmp_aud = os.path.join(AUDIOS_DIR, f"tmp_tk_{task_id}.bin")
            try:
                download_stream_curl(music_url, tmp_aud, headers={"Referer": "https://www.tiktok.com/"}, min_bytes=3000, timeout=120)
                if os.path.exists(tmp_aud):
                    with open(tmp_aud, "rb") as af:
                        ct_head = af.read(16)
                    if ct_head.startswith(b"ID3") or (len(ct_head) >= 2 and ct_head[0] == 0xFF and (ct_head[1] & 0xE0) == 0xE0):
                        if os.path.exists(mp3_path):
                            os.remove(mp3_path)
                        os.rename(tmp_aud, mp3_path)
                    else:
                        _extract_mp3_ffmpeg(tmp_aud, mp3_path)
            except Exception as aud_e:
                print(f"[TikTokPhoto] Cảnh báo tải nhạc nền: {aud_e}")
            finally:
                _cleanup_paths(tmp_aud)

        # Tải ĐỒNG THỜI toàn bộ ảnh + bài nhạc MP3 trong 1 pool đa luồng!
        with ThreadPoolExecutor(max_workers=min(8, total_imgs + 1)) as pool_ex:
            fut_music = pool_ex.submit(_dl_music_track) if music_url else None
            fut_imgs = [pool_ex.submit(_dl_photo_item, (i, u)) for i, u in enumerate(images, 1)]
            img_results = [f.result() for f in fut_imgs]
            if fut_music:
                fut_music.result()

        img_results.sort(key=lambda x: x[0])
        photo_files = [p for _, p in img_results if p]

        if not photo_files:
            raise Exception("Không thể tải ảnh từ bài đăng TikTok Slideshow này")

        package_photos_zip(photo_files, zip_path)

        has_music = os.path.exists(mp3_path) and verify_media_file(mp3_path, require_video=False, min_bytes=3000)
        if not has_music:
            _cleanup_paths(mp3_path)
            mp3_path = ""

        audio_dur = _probe_media_duration(mp3_path) if has_music else float(music_info.get("duration") or 0)
        if not thumbnail:
            thumbnail = images[0]

        timing_mode = str(get_setting("slideshow_timing", "fit_music") or "fit_music")
        sec_per_slide = float(get_setting("slideshow_sec_per_slide", 3.0) or 3.0)
        sl_res = str(get_setting("slideshow_resolution", "1080x1920") or "1080x1920")
        sl_trans = str(get_setting("slideshow_transition", "fade") or "fade")
        sl_inc_music = bool(get_setting("slideshow_include_music", True))
        sl_use_live = bool(get_setting("slideshow_use_live", False))

        live_files: List[str] = []
        if sl_use_live and live_urls:
            live_files = download_tiktok_live_clips(live_urls, task_dir)

        manifest = {
            "is_slideshow": True,
            "task_id": task_id,
            "title": title,
            "author": author,
            "photo_files": [os.path.basename(p) for p in photo_files],
            "photo_count": len(photo_files),
            "live_urls": live_urls,
            "live_files": [os.path.basename(lp) for lp in live_files],
            "zip_path": zip_path,
            "music_path": mp3_path,
            "music_title": music_info.get("title") or "",
            "music_author": music_info.get("author") or "",
            "music_duration": round(audio_dur, 2),
            "timing_mode": timing_mode,
            "sec_per_slide": sec_per_slide,
            "resolution": sl_res,
            "transition": sl_trans,
            "include_music": sl_inc_music,
            "use_live": sl_use_live,
            "cover_url": thumbnail,
        }
        manifest_path = os.path.join(task_dir, "manifest.json")
        with open(manifest_path, "w", encoding="utf-8") as mf:
            json.dump(manifest, mf, ensure_ascii=False, indent=2)

        if format_type == "audio" or quality == "audio":
            if not has_music:
                raise Exception("Bài TikTok Photo này không có nhạc nền riêng để tách MP3")
            if progress_callback:
                progress_callback(100.0, "Hoàn tất MP3 + Ảnh")
            return {
                "title": title, "author": author, "thumbnail": thumbnail,
                "duration": int(round(audio_dur)), "file_path": mp3_path,
                "file_size": os.path.getsize(mp3_path), "platform": "tiktok",
            }

        # Render video MP4 slideshow có trọn vẹn nhạc nền (cập nhật tiến độ liên tục 72% -> 98%)
        out_mp4 = os.path.join(VIDEOS_DIR, f"slideshow_{task_id}.mp4")

        def _slide_pcb(sub_pct: float, sub_msg: str):
            if progress_callback:
                mapped = 72.0 + (max(0.0, min(100.0, float(sub_pct or 0.0))) / 100.0) * 26.0
                progress_callback(round(mapped, 1), sub_msg)

        if progress_callback:
            progress_callback(72.0, f"Đang ghép {len(photo_files)} ảnh + nhạc thành Video...")
        render_slideshow_video(
            photo_paths=photo_files,
            output_path=out_mp4,
            audio_path=mp3_path if has_music else None,
            timing_mode=timing_mode,
            sec_per_slide=sec_per_slide,
            resolution=sl_res,
            transition=sl_trans,
            include_music=(sl_inc_music and has_music),
            live_video_paths=live_files,
            use_live=(sl_use_live and bool(live_files)),
            progress_callback=_slide_pcb,
        )
        if not verify_media_file(out_mp4, require_video=True):
            _cleanup_paths(out_mp4)
            raise Exception("Không thể dựng tệp video slideshow từ ảnh TikTok")

        vid_dur = _probe_media_duration(out_mp4) or audio_dur
        if progress_callback:
            progress_callback(100.0, "Hoàn tất Video Ảnh + Nhạc")
        return {
            "title": title, "author": author, "thumbnail": thumbnail,
            "duration": int(round(vid_dur)), "file_path": out_mp4,
            "file_size": os.path.getsize(out_mp4), "platform": "tiktok",
        }

    # ===== NHÁNH 2: VIDEO TIKTOK THÔNG THƯỜNG (KHÔNG LOGO HD/SD) =====
    duration = int(data.get("duration") or 0)
    is_audio = (format_type == "audio" or quality == "audio")
    if is_audio:
        target_a = music_url or data.get("play") or data.get("hdplay")
        if not target_a:
            raise Exception("Không tìm thấy luồng âm thanh TikTok")
        res = _finalize_video_or_audio(
            target_a, task_id, title, author, thumbnail, "tiktok", format_type, quality,
            headers={"Referer": "https://www.tiktok.com/"},
            progress_callback=progress_callback,
        )
        res["duration"] = duration
        return res

    if quality == "720p":
        candidates = [data.get("play"), data.get("hdplay")]
    else:
        candidates = [data.get("hdplay"), data.get("play")]

    last_dl_err = None
    for cand in [c for c in candidates if isinstance(c, str) and c.startswith("http")]:
        try:
            res = _finalize_video_or_audio(
                cand, task_id, title, author, thumbnail, "tiktok", format_type, quality,
                headers={"Referer": "https://www.tiktok.com/"},
                progress_callback=progress_callback,
            )
            res["duration"] = duration
            return res
        except Exception as ce:
            last_dl_err = ce
            continue

    raise Exception(str(last_dl_err) if last_dl_err else "Không có liên kết video TikTok sạch không logo")
