import os
import sys
import re
import glob
import io
import time
import json
import asyncio
import base64
import subprocess
import mimetypes
import uuid
from typing import List, Dict, Optional
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, BackgroundTasks, Header, Request, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from core.config import (
    BASE_DIR,
    DOWNLOADS_DIR,
    VIDEOS_DIR,
    AUDIOS_DIR,
    PHOTOS_DIR,
    PROCESSED_DIR,
    WATERMARKED_DIR,
    COOKIE_FILE,
    LOGO_PATH,
    CUSTOM_LOGO_PATH,
    open_folder_in_explorer,
)
from core.database import (
    get_tasks,
    get_task,
    add_task,
    delete_task,
    update_task,
    get_stats,
    get_all_settings,
    set_setting,
    get_setting,
)
from core.processor import (
    apply_anti_duplicate_filter,
    extract_audio_mp3,
    compress_video,
    apply_custom_watermark,
    remux_clean_video,
    render_slideshow_video,
    package_photos_zip,
    _probe_media_duration,
    get_active_encoder_name,
)
from core.bypass_engines import download_tiktok_live_clips
from core.downloader import sanitize_filename, extract_playlist_or_channel
from core.ai_engine import (
    apply_ai_autocaptions,
    apply_ai_voiceover_dubbing,
    extract_smart_viral_clips,
    detect_existing_subtitles,
    separate_vocal_and_beat,
    apply_anti_copyright_shield,
    get_video_duration,
    transcribe_to_segments,
    translate_segments_smart,
    segments_to_srt,
    parse_srt_text,
    trim_video_silence,
    generate_seo_metadata,
)
from core.ai_key_manager import (
    add_keys_bulk,
    get_masked_summary,
    verify_all_keys,
    delete_key,
    clear_invalid_keys,
)
from core.worker import task_worker
from core.clipboard_watcher import clipboard_watcher

app = FastAPI(title="PTH Media Pro", description="Hệ thống tải video đa năng không logo & lách bản quyền thông minh")

# Cho phép mọi thiết bị, điện thoại, máy tính từ mọi địa chỉ mạng kết nối an toàn 100%
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def start_render_keepalive():
    """Tự động gửi heartbeat 9 phút/lần chống Render Free Tier ngủ đông"""
    if os.environ.get("PORT") and sys.platform != "win32":
        def _loop():
            import requests
            time.sleep(45)
            while True:
                try:
                    requests.get("https://pth-media-pro.onrender.com/api/version", timeout=15)
                except Exception:
                    pass
                time.sleep(540)  # 9 phút (Render ngủ đông sau 15 phút)

        import threading
        threading.Thread(target=_loop, daemon=True).start()

start_render_keepalive()


def get_build_id() -> str:
    """Tạo hoặc đọc ID bản build để tự động đồng bộ trình duyệt khi có code mới"""
    build_file = os.path.join(BASE_DIR, "build_id.txt")
    if os.path.exists(build_file):
        try:
            with open(build_file, "r", encoding="utf-8") as f:
                c = f.read().strip()
                if c:
                    return c
        except Exception:
            pass
    try:
        git_hash = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True
        ).strip()
        if git_hash:
            return git_hash
    except Exception:
        pass
    return str(int(time.time()))


SERVER_BUILD_ID = get_build_id()
APP_VERSION = "V4.0 AI PRO"


@app.middleware("http")
async def add_no_cache_headers(request: Request, call_next):
    """Không lưu cache HTML và dynamic version API để mọi máy và điện thoại luôn cập nhật mới nhất"""
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.endswith(".html") or path.startswith("/api/version"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

# Thư mục web
WEB_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(WEB_DIR, "static")
TEMPLATES_DIR = os.path.join(WEB_DIR, "templates")

if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# Quản lý WebSocket kết nối từ UI hỗ trợ phân tách phiên người dùng độc lập
class ConnectionManager:
    def __init__(self):
        # session_id -> list of active WebSockets
        self.sessions: Dict[str, List[WebSocket]] = {}

    async def connect(self, websocket: WebSocket, session_id: str = "default"):
        await websocket.accept()
        if session_id not in self.sessions:
            self.sessions[session_id] = []
        self.sessions[session_id].append(websocket)

    def disconnect(self, websocket: WebSocket, session_id: str = "default"):
        if session_id in self.sessions and websocket in self.sessions[session_id]:
            self.sessions[session_id].remove(websocket)
            if not self.sessions[session_id]:
                del self.sessions[session_id]

    async def broadcast(self, message: dict):
        target_session = message.get("session_id") or (
            message.get("data") and message["data"].get("session_id")
        )
        
        # Nếu có session_id cụ thể, chỉ gửi cho các máy/thiết bị thuộc phiên đó
        if target_session and target_session in self.sessions:
            targets = [(ws, target_session) for ws in list(self.sessions[target_session])]
        elif not target_session:
            # Thông báo toàn cục (cài đặt hệ thống, trạng thái chung)
            targets = [(ws, sid) for sid, conns in self.sessions.items() for ws in list(conns)]
        else:
            targets = []

        for ws, sid in targets:
            try:
                await ws.send_json(message)
            except Exception:
                self.disconnect(ws, sid)


ws_manager = ConnectionManager()
loop_ref = None


def broadcast_sync(msg: dict):
    """Gửi thông điệp từ luồng nền (thread) sang WebSocket async"""
    global loop_ref
    if loop_ref and loop_ref.is_running():
        asyncio.run_coroutine_threadsafe(ws_manager.broadcast(msg), loop_ref)


# Đăng ký callback cho worker và clipboard watcher
task_worker.broadcast_callback = broadcast_sync


def on_clipboard_link(url: str, task_id: int):
    broadcast_sync({
        "event": "clipboard_detected",
        "data": {"url": url, "id": task_id, "message": f"Đã bắt link từ Clipboard: {url[:50]}..."}
    })


clipboard_watcher.on_new_link = on_clipboard_link


# ==================== CÁC SCHEMA REQUEST ====================
class SingleTaskRequest(BaseModel):
    url: str
    format_type: Optional[str] = "video"  # video | audio | processed
    quality: Optional[str] = "1080p"      # 720p | 1080p | 4k | audio
    session_id: Optional[str] = "default"


class BatchTaskRequest(BaseModel):
    urls: List[str]
    format_type: Optional[str] = "video"
    quality: Optional[str] = "1080p"
    session_id: Optional[str] = "default"


class CookieRequest(BaseModel):
    cookie_content: str
    domain: Optional[str] = ".facebook.com"


class PlaylistExtractRequest(BaseModel):
    url: str
    max_items: Optional[int] = 30
    format_type: Optional[str] = "video"
    quality: Optional[str] = "1080p"
    session_id: Optional[str] = "default"


class AutoCaptionRequest(BaseModel):
    task_id: int
    style_preset: Optional[str] = "capcut_yellow"
    position: Optional[str] = "bottom"
    skip_if_exists: Optional[bool] = True
    target_lang: Optional[str] = "keep"
    srt_text: Optional[str] = None
    blur_rect: Optional[Dict] = None
    sync: Optional[bool] = False


class VoiceoverDubbingRequest(BaseModel):
    task_id: int
    voice_type: Optional[str] = "vi_female"
    voice_engine: Optional[str] = "auto"
    target_lang: Optional[str] = "vi"
    bg_volume: Optional[float] = 0.18
    srt_text: Optional[str] = None
    blur_rect: Optional[Dict] = None
    sync: Optional[bool] = False


class TranscribeRequest(BaseModel):
    task_id: int
    source_lang: Optional[str] = "auto"
    target_lang: Optional[str] = "keep"
    existing_srt: Optional[str] = None


class SilenceTrimRequest(BaseModel):
    task_id: int
    noise_db: Optional[float] = -32.0
    min_silence: Optional[float] = 0.45
    crop_916: Optional[bool] = False


class SeoRequest(BaseModel):
    task_id: int
    target_lang: Optional[str] = "vi"
    srt_text: Optional[str] = None


class BulkKeysRequest(BaseModel):
    raw_text: str
    provider: Optional[str] = "auto"
    verify: Optional[bool] = True


class HighlightsRequest(BaseModel):
    task_id: int
    num_clips: Optional[int] = 3
    clip_duration: Optional[int] = 45
    crop_mode: Optional[str] = "blur"


class AudioSeparationRequest(BaseModel):
    task_id: int


class AntiCopyrightRequest(BaseModel):
    task_id: int
    mirror: Optional[bool] = True
    speed_boost: Optional[float] = 1.04


class WatermarkRequest(BaseModel):
    task_id: int
    watermark_type: Optional[str] = "text" # "text" | "image"
    watermark_text: Optional[str] = "@PTH_Media"
    position: Optional[str] = "bottom_right" # "top_left" | "top_right" | "bottom_left" | "bottom_right" | "center"
    opacity: Optional[float] = 0.85
    font_size: Optional[int] = 36
    font_color: Optional[str] = "white"
    scale_factor: Optional[float] = 0.20


class SettingsRequest(BaseModel):
    auto_clipboard: Optional[bool] = None
    anti_duplicate: Optional[bool] = None
    auto_compress: Optional[bool] = None
    compress_crf: Optional[int] = None
    compress_height: Optional[int] = None
    strip_metadata: Optional[bool] = None
    auto_watermark: Optional[bool] = None
    watermark_text: Optional[str] = None
    watermark_type: Optional[str] = None
    watermark_position: Optional[str] = None
    watermark_opacity: Optional[float] = None
    watermark_font_size: Optional[int] = None
    watermark_font_color: Optional[str] = None
    watermark_scale: Optional[float] = None
    watermark_image_path: Optional[str] = None
    audio_bitrate: Optional[str] = None
    audio_speed: Optional[float] = None
    download_mode: Optional[str] = None
    target_resolution: Optional[str] = None
    reup_crop_mode: Optional[str] = None
    reup_mirror: Optional[bool] = None
    reup_include_watermark: Optional[bool] = None
    speed_factor: Optional[float] = None
    zoom_factor: Optional[float] = None
    blur_background: Optional[bool] = None
    watermark_enabled: Optional[bool] = None
    slideshow_timing: Optional[str] = None
    slideshow_sec_per_slide: Optional[float] = None
    slideshow_resolution: Optional[str] = None
    slideshow_transition: Optional[str] = None
    slideshow_include_music: Optional[bool] = None
    slideshow_use_live: Optional[bool] = None
    custom_hashtags: Optional[str] = None
    max_concurrent_downloads: Optional[int] = None


class CustomRenderRequest(BaseModel):
    mode: str  # clean | compressed | watermarked | audio | processed | slideshow
    strip_metadata: Optional[bool] = True
    compress_height: Optional[int] = 720
    compress_crf: Optional[int] = 26
    watermark_type: Optional[str] = "text"
    watermark_text: Optional[str] = "@PTH_Media"
    position: Optional[str] = "bottom_right"
    opacity: Optional[float] = 0.85
    font_size: Optional[int] = 36
    font_color: Optional[str] = "white"
    scale_factor: Optional[float] = 0.20
    audio_bitrate: Optional[str] = "320k"
    audio_speed: Optional[float] = 1.0
    target_resolution: Optional[str] = "1080x1920"
    crop_mode: Optional[str] = "blur"
    mirror: Optional[bool] = False
    speed_factor: Optional[float] = 1.02
    zoom_factor: Optional[float] = 1.02
    include_watermark: Optional[bool] = False
    slideshow_timing: Optional[str] = "fit_music"
    slideshow_sec_per_slide: Optional[float] = 3.0
    slideshow_resolution: Optional[str] = "1080x1920"
    slideshow_transition: Optional[str] = "fade"
    slideshow_include_music: Optional[bool] = True
    slideshow_use_live: Optional[bool] = False


class OpenFolderRequest(BaseModel):
    path: Optional[str] = None
    type: Optional[str] = "all"  # all | videos | audios | processed


# ==================== WEBSOCKET ====================
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, session_id: Optional[str] = "default"):
    global loop_ref
    loop_ref = asyncio.get_running_loop()
    sid = session_id or "default"
    await ws_manager.connect(websocket, sid)
    try:
        # Gửi thông tin phiên bản ngay khi kết nối thành công để client tự động kiểm tra bản cập nhật
        await websocket.send_text(json.dumps({
            "event": "server_info",
            "data": {
                "version": APP_VERSION,
                "build_id": SERVER_BUILD_ID,
                "server_time": int(time.time())
            }
        }))
        while True:
            # Nhận ping từ client để giữ kết nối
            data = await websocket.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket, sid)
    except Exception:
        ws_manager.disconnect(websocket, sid)


# ==================== API ENDPOINTS ====================
@app.get("/api/version")
async def api_get_version():
    """API kiểm tra phiên bản bản build để trình duyệt tự động reload khi Render deploy xong"""
    return {
        "version": APP_VERSION,
        "build_id": SERVER_BUILD_ID,
        "encoder": get_active_encoder_name(),
        "server_time": int(time.time())
    }


@app.get("/api/debug/test-yt")
def api_debug_test_yt(url: str = "https://youtu.be/_Mzf9MvmGxM", client: str = "android"):
    """Chẩn đoán chi tiết log yt-dlp trực tiếp trên container Render"""
    import subprocess
    cmd = ["python", "-m", "yt_dlp", "-v", "--simulate"]
    if client != "none":
        cmd.extend(["--extractor-args", f"youtube:player_client={client}"])
    cmd.append(url)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30
        )
        return {
            "cmd": " ".join(cmd),
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "returncode": proc.returncode
        }
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/debug/test-bypass")
def api_debug_test_bypass(
    yt_url: str = "https://youtube.com/shorts/znae4q9rAdU",
    fb_url: str = "https://www.facebook.com/watch/?v=10153231379946729"
):
    """Kiểm tra trực tiếp các engine tải không cần Cookie từ hạ tầng hiện tại (Cloud/Local)"""
    from curl_cffi import requests as creq

    results = {}
    vid_m = re.search(r'(?:v=|shorts/|youtu\.be/|embed/)([A-Za-z0-9_-]{11})', yt_url)
    vid = vid_m.group(1) if vid_m else "znae4q9rAdU"

    # 1. Clipto YouTube API + Stream Probe
    try:
        from core.bypass_engines import _check_stream_reachable
        r = creq.post(
            "https://www.clipto.com/api/youtube",
            json={"url": yt_url},
            headers={"Origin": "https://www.clipto.com", "Referer": "https://www.clipto.com/"},
            impersonate="chrome124",
            timeout=12,
        )
        d = r.json() if r.status_code == 200 else {}
        medias = d.get("medias") or []
        hd_v = next((m.get("url") for m in medias if m.get("type") == "video" and not m.get("is_audio") and m.get("url")), None)
        mux_v = next((m.get("url") for m in medias if m.get("type") == "video" and m.get("is_audio") and m.get("url")), None)
        results["clipto"] = {
            "status": r.status_code,
            "success": d.get("success"),
            "medias": len(medias),
            "title": (d.get("title") or "")[:60],
            "hd_reachable": _check_stream_reachable(hd_v) if hd_v else None,
            "mux_reachable": _check_stream_reachable(mux_v) if mux_v else None,
        }
    except Exception as e:
        results["clipto"] = {"error": str(e)[:120]}

    # 2. Invidious proxy stream check
    try:
        from core.bypass_engines import _get_invidious_instances
        inst = _get_invidious_instances()[0]
        r = creq.get(f"{inst}/api/v1/videos/{vid}", impersonate="chrome124", timeout=8)
        d = r.json() if r.status_code == 200 else {}
        stream_status = None
        if r.status_code == 200:
            fmts = (d.get("formatStreams") or []) + (d.get("adaptiveFormats") or [])
            probe_itag = fmts[0].get("itag") if fmts else "18"
            sr = creq.get(
                f"{inst}/latest_version?id={vid}&itag={probe_itag}&local=true",
                impersonate="chrome124",
                stream=True,
                timeout=8,
            )
            stream_status = sr.status_code
            sr.close()
        results["invidious"] = {
            "inst": inst,
            "status": r.status_code,
            "formats": len(d.get("formatStreams") or []) + len(d.get("adaptiveFormats") or []),
            "stream_status": stream_status,
        }
    except Exception as e:
        results["invidious"] = {"error": str(e)[:120]}

    # 3. CnvMP3 YouTube converter + CnvMP3 fetch Facebook
    try:
        cs = creq.Session(impersonate="chrome124")
        ch = cs.get("https://cnvmp3.com/", timeout=10)
        ref = ch.url or "https://cnvmp3.com/"
        r = cs.post(
            "https://cnvmp3.com/download_video_ucep.php",
            json={"url": f"https://www.youtube.com/watch?v={vid}", "quality": 720, "title": f"yt_{vid}", "formatValue": 0},
            headers={"Origin": "https://cnvmp3.com", "Referer": ref},
            timeout=(12, 45),
        )
        results["cnv_yt_720"] = {"status": r.status_code, "body": r.text[:160]}
    except Exception as e:
        results["cnv_yt_720"] = {"error": str(e)[:120]}

    try:
        cs2 = creq.Session(impersonate="chrome124")
        ch2 = cs2.get("https://cnvmp3.com/", timeout=10)
        r = cs2.post(
            "https://cnvmp3.com/fetch.php",
            json={"url": fb_url, "downloadMode": "auto", "filenameStyle": "basic", "audioBitrate": "128"},
            headers={"Origin": "https://cnvmp3.com", "Referer": ch2.url or "https://cnvmp3.com/", "Accept": "application/json"},
            timeout=14,
        )
        results["cnv_fb"] = {"status": r.status_code, "body": r.text[:160]}
    except Exception as e:
        results["cnv_fb"] = {"error": str(e)[:120]}

    # 3b. Notube direct stream check
    try:
        from core.bypass_engines import _check_stream_reachable
        rn = creq.post("https://s64.notube.net/recover_weight.php", data={"url": f"https://www.youtube.com/watch?v={vid}", "format": "mp4", "lang": "en"}, impersonate="chrome124", timeout=10)
        dn = rn.json() if rn.status_code == 200 else {}
        nu = dn.get("url_mp4_youtube")
        results["notube"] = {"status": rn.status_code, "has_url": bool(nu), "reachable": _check_stream_reachable(nu) if nu else None}
    except Exception as e:
        results["notube"] = {"error": str(e)[:120]}

    # 4. FDownloader Facebook
    try:
        r = creq.post(
            "https://v3.fdownloader.net/api/ajaxSearch",
            data={"q": fb_url, "lang": "en", "web": "fdownloader.net", "v": "v2", "w": ""},
            headers={"Origin": "https://fdownloader.net", "Referer": "https://fdownloader.net/"},
            impersonate="chrome124",
            timeout=12,
        )
        d = r.json() if r.status_code == 200 else {}
        html_part = d.get("data") or ""
        links = len(re.findall(r'https?://[^\s"\'<>]+(?:snapcdn|fbcdn)[^\s"\'<>]+', html_part))
        results["fdownloader"] = {"status": r.status_code, "api_status": d.get("status"), "links": links}
    except Exception as e:
        results["fdownloader"] = {"error": str(e)[:120]}

    # 5. Facebook Embed Plugin
    try:
        from urllib.parse import quote
        r = creq.get(
            f"https://www.facebook.com/plugins/video.php?href={quote(fb_url, safe='')}&show_text=0",
            impersonate="chrome124",
            timeout=12,
        )
        has_media = ("fbcdn.net" in r.text) or ("hd_src" in r.text) or ("sd_src" in r.text)
        results["fb_plugin"] = {"status": r.status_code, "has_media": has_media, "len": len(r.text)}
    except Exception as e:
        results["fb_plugin"] = {"error": str(e)[:120]}

    return {"vid": vid, "results": results}


@app.get("/", response_class=HTMLResponse)
async def get_index():
    index_file = os.path.join(TEMPLATES_DIR, "index.html")
    if os.path.exists(index_file):
        with open(index_file, "r", encoding="utf-8") as f:
            html = f.read()
        html = html.replace("__BUILD_ID__", SERVER_BUILD_ID)
        html = html.replace("__APP_VERSION__", APP_VERSION)
        return HTMLResponse(
            content=html,
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0"
            }
        )
    return HTMLResponse("<h1>PTH Media Pro - Đang tải giao diện...</h1>")


def _get_task_photo_manifest(task_id: int) -> Optional[dict]:
    """Đọc dữ liệu bộ ảnh & nhạc gốc của bài TikTok Video Ảnh (Slideshow) nếu có"""
    task_dir = os.path.join(PHOTOS_DIR, f"task_{task_id}")
    manifest_path = os.path.join(task_dir, "manifest.json")
    manifest: dict = {}
    if os.path.exists(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as mf:
                manifest = json.load(mf)
        except Exception:
            manifest = {}

    if not os.path.isdir(task_dir):
        return None

    rel_names = manifest.get("photo_files") or []
    photo_paths: List[str] = []
    for fn in rel_names:
        fp = os.path.join(task_dir, fn)
        if os.path.exists(fp):
            photo_paths.append(fp)

    if not photo_paths:
        for fn in sorted(os.listdir(task_dir)):
            if fn.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                photo_paths.append(os.path.join(task_dir, fn))

    if not photo_paths:
        return None

    manifest["task_dir"] = task_dir
    manifest["photo_abs_paths"] = photo_paths
    manifest["photo_count"] = len(photo_paths)
    manifest["is_slideshow"] = True
    return manifest


def _get_task_photos_payload(task_id: int) -> dict:
    manifest = _get_task_photo_manifest(task_id)
    if not manifest:
        return {
            "is_slideshow": False,
            "photo_count": 0,
            "photos": [],
            "photos_zip_url": None,
            "has_live_photos": False,
            "slideshow_config": None,
        }

    photos_info = []
    for idx, fp in enumerate(manifest["photo_abs_paths"], 1):
        sz = os.path.getsize(fp) if os.path.exists(fp) else 0
        mt = int(os.path.getmtime(fp)) if os.path.exists(fp) else 0
        photos_info.append({
            "index": idx,
            "filename": os.path.basename(fp),
            "file_size": sz,
            "url": f"/api/tasks/{task_id}/photo/{idx}?v={mt}",
            "download_url": f"/api/tasks/{task_id}/photo/{idx}?download=1",
        })

    return {
        "is_slideshow": True,
        "photo_count": len(photos_info),
        "photos": photos_info,
        "photos_zip_url": f"/api/download/{task_id}?type=photos_zip",
        "has_live_photos": bool(manifest.get("live_urls") or manifest.get("live_files")),
        "slideshow_config": {
            "timing_mode": manifest.get("timing_mode", get_setting("slideshow_timing", "fit_music")),
            "sec_per_slide": float(manifest.get("sec_per_slide", get_setting("slideshow_sec_per_slide", 3.0))),
            "resolution": manifest.get("resolution", get_setting("slideshow_resolution", "1080x1920")),
            "transition": manifest.get("transition", get_setting("slideshow_transition", "fade")),
            "include_music": bool(manifest.get("include_music", get_setting("slideshow_include_music", True))),
            "use_live": bool(manifest.get("use_live", get_setting("slideshow_use_live", False))),
            "music_duration": float(manifest.get("music_duration", 0.0)),
            "music_title": manifest.get("music_title", ""),
        },
    }


def _is_audio_only_task(task: dict) -> bool:
    slideshow_vid = os.path.join(VIDEOS_DIR, f"slideshow_{task['id']}.mp4")
    if os.path.exists(slideshow_vid):
        return False
    raw = (task.get("raw_path") or "").lower()
    if raw:
        return raw.endswith((".mp3", ".m4a", ".wav", ".opus", ".aac"))
    fin = (task.get("final_path") or "").lower()
    return task.get("format_type") == "audio" and fin.endswith((".mp3", ".m4a", ".wav", ".opus", ".aac"))


def _newest_existing(paths: List[Optional[str]]) -> Optional[str]:
    existing = [p for p in paths if p and os.path.exists(p)]
    if not existing:
        return None
    if len(existing) == 1:
        return existing[0]
    return max(existing, key=lambda p: os.path.getmtime(p))


def _find_existing_variant_path(task: dict, variant: Optional[str]) -> Optional[str]:
    """Tìm chính xác đường dẫn tệp theo từng phiên bản đã tạo của tác vụ"""
    task_id = task["id"]
    title = sanitize_filename(task.get("title") or f"video_{task_id}")
    raw_path = task.get("raw_path")
    final_path = task.get("final_path")

    if not variant or variant == "default":
        return _newest_existing([final_path, raw_path]) or final_path or raw_path

    v = variant.lower().strip()
    if v in ("clean", "raw"):
        clean_nometa = os.path.join(PROCESSED_DIR, f"clean_nometa_{task_id}.mp4")
        slideshow_mp4 = os.path.join(VIDEOS_DIR, f"slideshow_{task_id}.mp4")
        if os.path.exists(clean_nometa):
            return clean_nometa
        if os.path.exists(slideshow_mp4):
            return slideshow_mp4
        if raw_path and os.path.exists(raw_path):
            return raw_path
        if final_path and os.path.exists(final_path):
            return final_path
        return None

    if v == "photos_zip":
        zp = os.path.join(PHOTOS_DIR, f"photos_{task_id}.zip")
        return zp if os.path.exists(zp) else None

    if v == "processed":
        cands = [os.path.join(PROCESSED_DIR, f"clean_{task_id}.mp4")]
        if final_path and "clean_" in os.path.basename(final_path) and final_path.endswith(".mp4"):
            cands.append(final_path)
        return _newest_existing(cands)

    if v == "watermarked":
        cands = [
            os.path.join(WATERMARKED_DIR, f"wm_{task_id}.mp4"),
            os.path.join(PROCESSED_DIR, f"watermarked_{task_id}.mp4"),
        ]
        if final_path and any(k in os.path.basename(final_path) for k in ("wm_", "watermarked_")):
            cands.append(final_path)
        return _newest_existing(cands)

    if v == "compressed":
        return _newest_existing([os.path.join(PROCESSED_DIR, f"compressed_{task_id}.mp4")])

    if v == "audio":
        cands = [
            os.path.join(AUDIOS_DIR, f"clean_{task_id}.mp3"),
            os.path.join(AUDIOS_DIR, f"{title}_{task_id}.mp3"),
        ]
        cands.extend(glob.glob(os.path.join(AUDIOS_DIR, f"audio_{task_id}_*.mp3")))
        cands.extend(glob.glob(os.path.join(AUDIOS_DIR, f"*_{task_id}.mp3")))
        if final_path and final_path.lower().endswith(".mp3"):
            cands.append(final_path)
        if raw_path and raw_path.lower().endswith(".mp3"):
            cands.append(raw_path)
        return _newest_existing(cands)

    if v == "anticopy":
        return _newest_existing([os.path.join(PROCESSED_DIR, f"anticopy_{task_id}.mp4")])

    if v == "captioned":
        return _newest_existing([os.path.join(PROCESSED_DIR, f"captioned_{task_id}.mp4")])

    if v == "dubbed":
        return _newest_existing([os.path.join(PROCESSED_DIR, f"dubbed_{task_id}.mp4")])

    if v == "trimmed":
        return _newest_existing([os.path.join(PROCESSED_DIR, f"trimmed_{task_id}.mp4")])

    return _newest_existing([final_path, raw_path])


_VARIANT_CATALOG = (
    ("clean", "Video Sạch Gốc", "video"),
    ("processed", "Lách 9:16 (FFmpeg)", "video"),
    ("watermarked", "Đã Đóng Dấu", "video"),
    ("audio", "Nhạc MP3", "audio"),
    ("compressed", "Nén Gọn", "video"),
    ("anticopy", "Anti-Copyright", "video"),
    ("captioned", "Phụ Đề & Che Chữ", "video"),
    ("dubbed", "Lồng Tiếng AI", "video"),
    ("trimmed", "Cắt Khoảng Lặng", "video"),
)


def _get_task_variants(task: dict, include_missing: bool = True, is_slideshow: Optional[bool] = None) -> List[dict]:
    """Liệt kê các phiên bản (gốc + đã chỉnh sửa) của tác vụ kèm dung lượng & link xem/tải"""
    task_id = task["id"]
    audio_only = _is_audio_only_task(task)
    if is_slideshow is None:
        is_slideshow = bool(_get_task_photo_manifest(task_id))
    items: List[dict] = []

    for key, label, media_type in _VARIANT_CATALOG:
        if audio_only and key in ("clean", "processed", "watermarked", "compressed", "anticopy", "captioned", "dubbed", "trimmed"):
            continue
        effective_label = "Video Ảnh + Nhạc" if (is_slideshow and key == "clean") else label
        path = _find_existing_variant_path(task, key)
        exists = bool(path and os.path.exists(path))
        if not exists and not include_missing:
            continue
        size = os.path.getsize(path) if exists else 0
        mtime = int(os.path.getmtime(path)) if exists else 0
        items.append({
            "key": key,
            "label": effective_label,
            "media_type": media_type,
            "exists": exists,
            "file_size": size,
            "mtime": mtime,
            "stream_url": f"/media/stream/{task_id}?variant={key}&v={mtime}" if exists else None,
            "download_url": f"/api/download/{task_id}?type={key}" if exists or key in ("clean", "processed", "compressed", "audio") else None,
        })
    return items


@app.get("/api/tasks")
async def api_get_tasks(limit: int = 50, status: Optional[str] = None, session_id: Optional[str] = None):
    tasks = get_tasks(limit=limit, status=status, session_id=session_id)
    for t in tasks:
        t["audio_only"] = _is_audio_only_task(t)
        pinfo = _get_task_photos_payload(t["id"])
        t["is_slideshow"] = pinfo["is_slideshow"]
        t["photo_count"] = pinfo["photo_count"]
        t["photos_zip_url"] = pinfo["photos_zip_url"]
        if t.get("status") in ("DONE", "READY"):
            t["available_variants"] = _get_task_variants(t, include_missing=False, is_slideshow=pinfo["is_slideshow"])
        else:
            t["available_variants"] = []
    return {"tasks": tasks}


@app.get("/api/tasks/{task_id}/variants")
async def api_get_task_variants(task_id: int):
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    pinfo = _get_task_photos_payload(task_id)
    variants = _get_task_variants(task, include_missing=True, is_slideshow=pinfo["is_slideshow"])
    audio_only = _is_audio_only_task(task)
    default_v = "audio" if (audio_only and not pinfo["is_slideshow"]) else (
        next((k for k in ("watermarked", "processed", "clean") if any(v["key"] == k and v["exists"] and task.get("final_path") == _find_existing_variant_path(task, k) for v in variants)), None)
        or next((v["key"] for v in variants if v["exists"]), "clean")
    )
    return {
        "task_id": task_id,
        "title": task.get("title") or f"Video #{task_id}",
        "audio_only": audio_only,
        "default_variant": default_v,
        "variants": variants,
        **pinfo,
    }


@app.get("/api/tasks/{task_id}/photo/{photo_index}")
async def api_get_task_single_photo(task_id: int, photo_index: int, download: int = 0):
    """Xem trước hoặc tải lẻ từng ảnh gốc độ nét tối đa từ bài TikTok Video Ảnh"""
    manifest = _get_task_photo_manifest(task_id)
    if not manifest:
        raise HTTPException(status_code=404, detail="Tác vụ này không có ảnh slideshow")
    paths = manifest["photo_abs_paths"]
    if photo_index < 1 or photo_index > len(paths):
        raise HTTPException(status_code=404, detail="Không tìm thấy chỉ số ảnh yêu cầu")
    fp = paths[photo_index - 1]
    if not os.path.exists(fp):
        raise HTTPException(status_code=404, detail="Tệp ảnh không còn tồn tại")
    ext = os.path.splitext(fp)[1].lower()
    mtype = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
    if download:
        return FileResponse(path=fp, filename=f"tiktok_{task_id}_anh_{photo_index:02d}{ext}", media_type="application/octet-stream")
    return FileResponse(path=fp, media_type=mtype, headers={"Cache-Control": "no-store"})


@app.post("/api/tasks/{task_id}/render-custom")
async def api_render_custom_variant(task_id: int, req: CustomRenderRequest):
    """
    Chỉnh sửa tùy chỉnh cho bất kỳ tính năng nào (Video Sạch/Nén, Đóng Dấu, Tách MP3, Lách 9:16, TikTok Video Ảnh Slideshow),
    lưu bản đã chỉnh sửa ra đĩa để có thể xem trước ngay và tải về sau bất cứ lúc nào!
    """
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")

    mode = (req.mode or "").lower().strip()
    manifest = _get_task_photo_manifest(task_id)
    raw_src = task.get("raw_path")
    fin_src = task.get("final_path")
    src_path = raw_src if (raw_src and os.path.exists(raw_src)) else fin_src
    if mode != "slideshow" and (not src_path or not os.path.exists(src_path)):
        raise HTTPException(status_code=400, detail="Không tìm thấy tệp gốc trên máy chủ để chỉnh sửa")

    audio_only = _is_audio_only_task(task)
    if audio_only and mode in ("clean", "compressed", "watermarked", "processed"):
        raise HTTPException(status_code=400, detail="Tác vụ này chỉ có luồng âm thanh MP3, không thể chỉnh sửa hình ảnh video")

    title = sanitize_filename(task.get("title") or f"video_{task_id}")
    sid = task.get("session_id", "default")

    def _run_render() -> Dict[str, object]:
        if mode == "clean":
            out_path = os.path.join(PROCESSED_DIR, f"clean_nometa_{task_id}.mp4")
            remux_clean_video(src_path, out_path, strip_metadata=bool(req.strip_metadata))
            return {"variant": "clean", "path": out_path, "label": "Video Sạch (Đã xóa Metadata)"}

        if mode == "compressed":
            out_path = os.path.join(PROCESSED_DIR, f"compressed_{task_id}.mp4")
            crf = max(18, min(34, int(req.compress_crf or 26)))
            h = max(360, min(1080, int(req.compress_height or 720)))
            compress_video(src_path, output_path=out_path, crf=crf, target_height=h)
            return {"variant": "compressed", "path": out_path, "label": f"Bản Nén Gọn ({h}p CRF {crf})"}

        if mode == "watermarked":
            out_path = os.path.join(WATERMARKED_DIR, f"wm_{task_id}.mp4")
            wm_img = get_setting("watermark_image_path", None)
            if not wm_img or not os.path.exists(str(wm_img)):
                wm_img = CUSTOM_LOGO_PATH if os.path.exists(CUSTOM_LOGO_PATH) else LOGO_PATH
            apply_custom_watermark(
                input_path=src_path,
                output_path=out_path,
                watermark_type=req.watermark_type or "text",
                watermark_text=req.watermark_text or "@PTH_Media",
                watermark_image_path=wm_img,
                position=req.position or "bottom_right",
                opacity=req.opacity if req.opacity is not None else 0.85,
                font_size=req.font_size or 36,
                font_color=req.font_color or "white",
                scale_factor=req.scale_factor or 0.20,
            )
            update_task(task_id, final_path=out_path, file_size=os.path.getsize(out_path), status="READY", speed="Đã đóng dấu", progress=100.0)
            return {"variant": "watermarked", "path": out_path, "label": "Bản Đã Đóng Dấu"}

        if mode == "audio":
            out_path = os.path.join(AUDIOS_DIR, f"clean_{task_id}.mp3")
            # Xóa bản MP3 cũ đặt tên theo title nếu có để luôn phát bản mới nhất vừa tùy chỉnh
            alt_mp3 = os.path.join(AUDIOS_DIR, f"{title}_{task_id}.mp3")
            if os.path.exists(alt_mp3) and os.path.abspath(alt_mp3) != os.path.abspath(out_path):
                try:
                    os.remove(alt_mp3)
                except Exception:
                    pass
            extract_audio_mp3(
                src_path,
                output_path=out_path,
                bitrate=req.audio_bitrate or "320k",
                speed_factor=float(req.audio_speed or 1.0),
                strip_metadata=bool(req.strip_metadata if req.strip_metadata is not None else True),
            )
            return {"variant": "audio", "path": out_path, "label": f"Bản MP3 ({req.audio_bitrate or '320k'})"}

        if mode == "processed":
            out_path = os.path.join(PROCESSED_DIR, f"clean_{task_id}.mp4")
            wm_img = get_setting("watermark_image_path", None)
            if not wm_img or not os.path.exists(str(wm_img)):
                wm_img = CUSTOM_LOGO_PATH if os.path.exists(CUSTOM_LOGO_PATH) else LOGO_PATH
            apply_anti_duplicate_filter(
                input_path=src_path,
                output_path=out_path,
                target_resolution=req.target_resolution or "1080x1920",
                speed_factor=float(req.speed_factor or 1.02),
                zoom_factor=float(req.zoom_factor or 1.02),
                blur_background=(req.crop_mode != "black"),
                watermark_path=wm_img if req.include_watermark else None,
                watermark_position=req.position or get_setting("watermark_position", "bottom_right"),
                watermark_opacity=float(req.opacity if req.opacity is not None else get_setting("watermark_opacity", 0.85)),
                crop_mode=req.crop_mode or "blur",
                mirror=bool(req.mirror),
                include_watermark=bool(req.include_watermark),
                strip_metadata=bool(req.strip_metadata if req.strip_metadata is not None else True),
            )
            update_task(task_id, final_path=out_path, file_size=os.path.getsize(out_path), status="READY", speed="Đã lách 9:16", progress=100.0)
            return {"variant": "processed", "path": out_path, "label": "Bản Đã Lách Bản Quyền"}

        if mode == "slideshow":
            if not manifest:
                raise HTTPException(status_code=400, detail="Tác vụ này không có bộ ảnh slideshow gốc để ghép lại")
            out_path = os.path.join(VIDEOS_DIR, f"slideshow_{task_id}.mp4")
            clean_nometa = os.path.join(PROCESSED_DIR, f"clean_nometa_{task_id}.mp4")
            if os.path.exists(clean_nometa):
                try:
                    os.remove(clean_nometa)
                except Exception:
                    pass
            mp3_src = manifest.get("music_path") or _find_existing_variant_path(task, "audio")
            use_live_flag = bool(req.slideshow_use_live)
            live_files: List[str] = []
            if use_live_flag and manifest.get("live_urls"):
                live_files = download_tiktok_live_clips(manifest.get("live_urls") or [], manifest["task_dir"])

            render_slideshow_video(
                photo_paths=manifest["photo_abs_paths"],
                output_path=out_path,
                audio_path=mp3_src if (mp3_src and os.path.exists(mp3_src)) else None,
                timing_mode=req.slideshow_timing or "fit_music",
                sec_per_slide=float(req.slideshow_sec_per_slide or 3.0),
                resolution=req.slideshow_resolution or "1080x1920",
                transition=req.slideshow_transition or "fade",
                include_music=bool(req.slideshow_include_music if req.slideshow_include_music is not None else True),
                live_video_paths=live_files,
                use_live=(use_live_flag and bool(live_files)),
            )
            # Cập nhật lại manifest với thông số vừa tùy chỉnh
            try:
                manifest_json_path = os.path.join(manifest["task_dir"], "manifest.json")
                with open(manifest_json_path, "r", encoding="utf-8") as mf:
                    m_raw = json.load(mf)
                m_raw.update({
                    "timing_mode": req.slideshow_timing or "fit_music",
                    "sec_per_slide": float(req.slideshow_sec_per_slide or 3.0),
                    "resolution": req.slideshow_resolution or "1080x1920",
                    "transition": req.slideshow_transition or "fade",
                    "include_music": bool(req.slideshow_include_music if req.slideshow_include_music is not None else True),
                    "use_live": use_live_flag,
                })
                with open(manifest_json_path, "w", encoding="utf-8") as mf:
                    json.dump(m_raw, mf, ensure_ascii=False, indent=2)
            except Exception:
                pass

            dur_s = int(round(_probe_media_duration(out_path)))
            upd_kwargs = {
                "final_path": out_path,
                "file_size": os.path.getsize(out_path),
                "duration": dur_s,
                "status": "DONE",
                "speed": "Hoàn tất",
                "progress": 100.0,
            }
            if not raw_src or str(raw_src).lower().endswith(".mp3") or str(raw_src) == out_path:
                upd_kwargs["raw_path"] = out_path
            update_task(task_id, **upd_kwargs)
            return {"variant": "clean", "path": out_path, "label": "Video Ảnh + Nhạc"}

        raise ValueError(f"Chế độ chỉnh sửa không hợp lệ: {mode}")

    try:
        res = await asyncio.to_thread(_run_render)
        out_path = str(res["path"])
        variant = str(res["variant"])
        mtime = int(os.path.getmtime(out_path)) if os.path.exists(out_path) else int(time.time())
        size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
        updated_task = get_task(task_id) or task
        pinfo = _get_task_photos_payload(task_id)
        variants = _get_task_variants(updated_task, include_missing=True, is_slideshow=pinfo["is_slideshow"])
        broadcast_sync({"event": "task_done", "session_id": sid, "data": {"id": task_id, "session_id": sid, "variant": variant}})
        return {
            "status": "success",
            "variant": variant,
            "label": res["label"],
            "file_size": size,
            "stream_url": f"/media/stream/{task_id}?variant={variant}&v={mtime}",
            "download_url": f"/api/download/{task_id}?type={variant}",
            "variants": variants,
            **pinfo,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi render bản chỉnh sửa: {str(e)[:200]}")


@app.post("/api/watermark/upload-logo")
async def api_upload_custom_logo(file: UploadFile = File(...)):
    """Tải lên Logo PNG/JPG/WebP riêng của người dùng để đóng dấu vào video"""
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Tệp logo bị rỗng")
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Ảnh logo tối đa 10MB")
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(raw)).convert("RGBA")
        if max(img.size) > 1024:
            img.thumbnail((1024, 1024), Image.LANCZOS)
        os.makedirs(os.path.dirname(CUSTOM_LOGO_PATH), exist_ok=True)
        img.save(CUSTOM_LOGO_PATH, format="PNG")
        set_setting("watermark_image_path", CUSTOM_LOGO_PATH)
        return {
            "status": "success",
            "has_custom": True,
            "width": img.size[0],
            "height": img.size[1],
            "preview_url": f"/api/watermark/logo-preview?t={int(time.time())}",
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Không thể đọc tệp ảnh logo: {str(e)[:120]}")


@app.get("/api/watermark/logo-info")
async def api_get_logo_info():
    has_custom = os.path.exists(CUSTOM_LOGO_PATH)
    active = CUSTOM_LOGO_PATH if has_custom else (LOGO_PATH if os.path.exists(LOGO_PATH) else None)
    mtime = int(os.path.getmtime(active)) if active else 0
    return {
        "has_custom": has_custom,
        "has_any": bool(active),
        "filename": "Logo riêng của bạn (PNG)" if has_custom else "assets/logo.png (Mặc định)",
        "preview_url": f"/api/watermark/logo-preview?t={mtime}" if active else None,
    }


@app.get("/api/watermark/logo-preview")
async def api_preview_logo():
    active = CUSTOM_LOGO_PATH if os.path.exists(CUSTOM_LOGO_PATH) else LOGO_PATH
    if not os.path.exists(active):
        raise HTTPException(status_code=404, detail="Chưa có tệp logo")
    return FileResponse(path=active, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.delete("/api/watermark/logo")
async def api_delete_custom_logo():
    if os.path.exists(CUSTOM_LOGO_PATH):
        try:
            os.remove(CUSTOM_LOGO_PATH)
        except Exception:
            pass
    set_setting("watermark_image_path", "")
    mtime = int(os.path.getmtime(LOGO_PATH)) if os.path.exists(LOGO_PATH) else 0
    return {
        "status": "success",
        "has_custom": False,
        "filename": "assets/logo.png (Mặc định)",
        "preview_url": f"/api/watermark/logo-preview?t={mtime}" if os.path.exists(LOGO_PATH) else None,
    }


@app.post("/api/tasks")
async def api_add_task(req: SingleTaskRequest):
    text = req.url.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Vui lòng nhập đường dẫn URL")

    sid = req.session_id or "default"
    quality = req.quality or "1080p"

    # Nhận diện thông minh: Cho phép dán đồng thời nhiều link cách nhau bởi khoảng trắng hoặc xuống dòng
    urls = re.findall(r'https?://[^\s,;"\'<>]+', text)
    if len(urls) > 1:
        added_ids = []
        for u in urls:
            t_id = add_task(u, format_type=req.format_type, session_id=sid, quality=quality)
            if t_id:
                added_ids.append(t_id)
        task_worker.wake()
        broadcast_sync({"event": "batch_added", "session_id": sid, "data": {"count": len(added_ids), "session_id": sid}})
        return {"status": "success", "count": len(added_ids), "ids": added_ids}

    # Nếu chỉ có 1 link
    target_url = urls[0] if urls else text
    task_id = add_task(target_url, format_type=req.format_type, session_id=sid, quality=quality)
    if not task_id:
        raise HTTPException(status_code=500, detail="Không thể tạo tác vụ tải")
    task_worker.wake()
    broadcast_sync({"event": "task_added", "session_id": sid, "data": {"id": task_id, "url": target_url, "session_id": sid}})
    return {"status": "success", "id": task_id}


@app.post("/api/tasks/batch")
async def api_add_batch(req: BatchTaskRequest):
    sid = req.session_id or "default"
    quality = req.quality or "1080p"
    added_ids = []
    for u in req.urls:
        clean_u = u.strip()
        if clean_u.startswith("http"):
            t_id = add_task(clean_u, format_type=req.format_type, session_id=sid, quality=quality)
            if t_id:
                added_ids.append(t_id)
    task_worker.wake()
    broadcast_sync({"event": "batch_added", "session_id": sid, "data": {"count": len(added_ids), "session_id": sid}})
    return {"status": "success", "count": len(added_ids), "ids": added_ids}


@app.post("/api/playlist/extract")
async def api_extract_playlist(req: PlaylistExtractRequest):
    """
    Bóc tách và tải hàng loạt video từ kênh hoặc playlist
    """
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Vui lòng cung cấp URL kênh hoặc playlist")
    sid = req.session_id or "default"
    quality = req.quality or "1080p"

    try:
        data = await asyncio.to_thread(extract_playlist_or_channel, url, max_items=req.max_items or 30)
        videos = data.get("videos", [])
        added_ids = []
        for v in videos:
            t_id = add_task(
                url=v["url"],
                format_type=req.format_type or "video",
                title=v.get("title"),
                session_id=sid,
                quality=quality
            )
            if t_id:
                added_ids.append(t_id)

        task_worker.wake()
        broadcast_sync({"event": "batch_added", "session_id": sid, "data": {"count": len(added_ids), "session_id": sid}})
        return {
            "status": "success",
            "title": data.get("title"),
            "uploader": data.get("uploader"),
            "total_found": data.get("count"),
            "added_count": len(added_ids),
            "ids": added_ids
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi bóc tách kênh/playlist: {str(e)[:200]}")


@app.delete("/api/tasks/{task_id}")
async def api_delete_task(task_id: int, delete_file: bool = False):
    task = get_task(task_id)
    sid = task.get("session_id", "default") if task else "default"
    success = delete_task(task_id, delete_file=delete_file)
    if not success:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    broadcast_sync({"event": "task_deleted", "session_id": sid, "data": {"id": task_id, "session_id": sid}})
    return {"status": "success"}


@app.post("/api/tasks/{task_id}/retry")
async def api_retry_task(task_id: int):
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    sid = task.get("session_id", "default")
    update_task(task_id, status="PENDING", retry_count=0, progress=0.0, speed="", error_log="")
    task_worker.wake()
    broadcast_sync({"event": "task_retry", "session_id": sid, "data": {"id": task_id, "session_id": sid}})
    return {"status": "success"}


@app.post("/api/tasks/{task_id}/process")
async def api_process_task(task_id: int, bg_tasks: BackgroundTasks):
    task = get_task(task_id)
    if not task or not task.get("raw_path") or not os.path.exists(task["raw_path"]):
        raise HTTPException(status_code=400, detail="Tệp gốc không tồn tại để xử lý")
    sid = task.get("session_id", "default")

    def run_proc():
        try:
            update_task(task_id, status="PROCESSING", progress=30.0, speed="FFmpeg")
            broadcast_sync({"event": "task_progress", "session_id": sid, "data": {"id": task_id, "session_id": sid, "status": "PROCESSING", "progress": 30.0}})
            out_processed = os.path.join(PROCESSED_DIR, f"clean_{task_id}.mp4")
            apply_anti_duplicate_filter(
                input_path=task["raw_path"],
                output_path=out_processed,
                target_resolution=get_setting("target_resolution", "1080x1920"),
                speed_factor=float(get_setting("speed_factor", 1.02)),
                zoom_factor=float(get_setting("zoom_factor", 1.02)),
                blur_background=bool(get_setting("blur_background", True))
            )
            update_task(task_id, final_path=out_processed, status="READY", progress=100.0, speed="Hoàn tất")
            broadcast_sync({"event": "task_done", "session_id": sid, "data": {"id": task_id, "session_id": sid, "status": "READY", "final_path": out_processed}})
        except Exception as e:
            update_task(task_id, status="FAILED", error_log=str(e)[:200])
            broadcast_sync({"event": "task_error", "session_id": sid, "data": {"id": task_id, "session_id": sid, "error": str(e)[:200]}})

    bg_tasks.add_task(run_proc)
    return {"status": "processing_started"}


@app.post("/api/tasks/{task_id}/extract-audio")
async def api_extract_audio(task_id: int, bg_tasks: BackgroundTasks):
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    src_path = task.get("final_path") or task.get("raw_path")
    if not src_path or not os.path.exists(src_path):
        raise HTTPException(status_code=400, detail="Không tìm thấy tệp video để tách nhạc")
    sid = task.get("session_id", "default")

    def run_audio():
        try:
            update_task(task_id, speed="Tách MP3", progress=50.0)
            out_mp3 = extract_audio_mp3(src_path)
            update_task(task_id, final_path=out_mp3, format_type="audio", speed="Đã tách MP3", progress=100.0, status="DONE")
            broadcast_sync({"event": "task_done", "session_id": sid, "data": {"id": task_id, "session_id": sid, "status": "DONE", "final_path": out_mp3}})
        except Exception as e:
            update_task(task_id, error_log=f"Lỗi tách MP3: {str(e)[:200]}")
            broadcast_sync({"event": "task_error", "session_id": sid, "data": {"id": task_id, "session_id": sid, "error": str(e)[:200]}})

    bg_tasks.add_task(run_audio)
    return {"status": "audio_extracting_started"}


@app.post("/api/tasks/{task_id}/compress")
async def api_compress_task(task_id: int, bg_tasks: BackgroundTasks):
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    src_path = task.get("raw_path") or task.get("final_path")
    if not src_path or not os.path.exists(src_path):
        raise HTTPException(status_code=400, detail="Tệp gốc không tồn tại để nén")
    sid = task.get("session_id", "default")

    def run_comp():
        try:
            update_task(task_id, speed="Đang nén", progress=50.0)
            comp_path = os.path.join(PROCESSED_DIR, f"compressed_{task_id}.mp4")
            compress_video(src_path, output_path=comp_path)
            update_task(task_id, speed="Đã nén", progress=100.0)
            broadcast_sync({"event": "task_done", "session_id": sid, "data": {"id": task_id, "session_id": sid, "status": "DONE", "final_path": comp_path}})
        except Exception as e:
            update_task(task_id, error_log=f"Lỗi nén: {str(e)[:150]}")
            broadcast_sync({"event": "task_error", "session_id": sid, "data": {"id": task_id, "session_id": sid, "error": str(e)[:150]}})

    bg_tasks.add_task(run_comp)
    return {"status": "compressing_started"}


@app.get("/api/ai/keys")
async def api_get_ai_keys():
    """Trả về thống kê và danh sách key AI đã che ký tự bí mật"""
    return {
        "status": "success",
        "encoder": get_active_encoder_name(),
        "providers": get_masked_summary(),
    }


@app.post("/api/ai/keys")
async def api_add_ai_keys(req: BulkKeysRequest):
    res = add_keys_bulk(req.raw_text, default_provider=req.provider or "auto")
    summary = await asyncio.to_thread(verify_all_keys) if req.verify else get_masked_summary()
    return {"status": "success", **res, "providers": summary}


@app.post("/api/ai/keys/test")
async def api_test_ai_keys(provider: Optional[str] = None):
    summary = await asyncio.to_thread(verify_all_keys, provider)
    return {"status": "success", "providers": summary}


@app.post("/api/ai/keys/clear-invalid")
async def api_clear_invalid_ai_keys(provider: Optional[str] = None):
    removed = clear_invalid_keys(provider)
    return {"status": "success", "removed": removed, "providers": get_masked_summary()}


@app.delete("/api/ai/keys/{provider}/{index}")
async def api_delete_ai_key(provider: str, index: int):
    ok = delete_key(provider, index)
    if not ok:
        raise HTTPException(status_code=400, detail="Không thể xóa key này (hoặc key đến từ biến môi trường)")
    return {"status": "success", "providers": get_masked_summary()}


@app.get("/api/tasks/{task_id}/frame")
async def api_get_task_video_frame(task_id: int):
    """Trích xuất 1 khung hình mẫu từ video để kéo chọn vùng che phụ đề cứng/logo trực quan"""
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    src_path = task.get("raw_path") or task.get("final_path")
    if not src_path or not os.path.exists(src_path):
        raise HTTPException(status_code=404, detail="Không tìm thấy tệp video")
    frame_path = os.path.join(PROCESSED_DIR, f"frame_{task_id}.jpg")
    if not os.path.exists(frame_path) or os.path.getsize(frame_path) < 1000:
        from core.config import FFMPEG_EXE
        dur = get_video_duration(src_path)
        ts = max(0.2, min(dur * 0.25, 4.0))
        def _grab():
            subprocess.run(
                [FFMPEG_EXE, "-y", "-ss", f"{ts:.2f}", "-i", src_path, "-vframes", "1", "-q:v", "3", frame_path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
            )
        await asyncio.to_thread(_grab)
    if not os.path.exists(frame_path):
        raise HTTPException(status_code=500, detail="Không trích xuất được khung hình")
    return FileResponse(path=frame_path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/ai/srt/{task_id}")
async def api_get_saved_srt(task_id: int):
    srt_path = os.path.join(PROCESSED_DIR, f"subs_{task_id}.srt")
    if os.path.exists(srt_path):
        with open(srt_path, "r", encoding="utf-8") as sf:
            return {"exists": True, "srt_text": sf.read()}
    return {"exists": False, "srt_text": ""}


@app.post("/api/ai/transcribe")
async def api_ai_transcribe(req: TranscribeRequest):
    """Nhận diện lời nói tạo SRT (Groq Whisper / Gemini) & tùy chọn dịch SRT sang ngôn ngữ đích"""
    task = get_task(req.task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    src_path = task.get("raw_path") or task.get("final_path")
    if not src_path or not os.path.exists(src_path):
        raise HTTPException(status_code=400, detail="Không tìm thấy tệp video/audio")

    def _work():
        if req.existing_srt and req.existing_srt.strip():
            segs = parse_srt_text(req.existing_srt)
            src_lang = req.source_lang or "auto"
            eng = "edited_srt"
        else:
            st = transcribe_to_segments(src_path, source_lang=req.source_lang)
            segs = st["segments"]
            src_lang = st.get("language", "auto")
            eng = st.get("engine", "groq")

        tgt = (req.target_lang or "keep").strip().lower()
        if tgt not in ("keep", "orig", "") and src_lang != tgt:
            segs = translate_segments_smart(segs, target_lang=tgt, source_lang=src_lang)

        srt_txt = segments_to_srt(segs)
        srt_path = os.path.join(PROCESSED_DIR, f"subs_{req.task_id}.srt")
        with open(srt_path, "w", encoding="utf-8") as sf:
            sf.write(srt_txt)
        return {"srt_text": srt_txt, "segment_count": len(segs), "language": src_lang, "engine": eng}

    try:
        res = await asyncio.to_thread(_work)
        return {"status": "success", **res}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)[:220])


@app.post("/api/ai/autocaptions")
async def api_autocaptions(req: AutoCaptionRequest, bg_tasks: BackgroundTasks):
    task = get_task(req.task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    src_path = task.get("raw_path") or task.get("final_path")
    if not src_path or not os.path.exists(src_path):
        raise HTTPException(status_code=400, detail="Không tìm thấy tệp video để tạo phụ đề")
    sid = task.get("session_id", "default")
    out_cap = os.path.join(PROCESSED_DIR, f"captioned_{req.task_id}.mp4")

    def run_captions():
        update_task(req.task_id, speed="AI Phụ Đề / Che Chữ", progress=30.0)
        broadcast_sync({"event": "task_progress", "session_id": sid, "data": {"id": req.task_id, "session_id": sid, "progress": 30.0, "speed": "AI Phụ Đề"}})
        apply_ai_autocaptions(
            video_path=src_path,
            output_path=out_cap,
            style_preset=req.style_preset or "capcut_yellow",
            position=req.position or "bottom",
            skip_if_exists=bool(req.skip_if_exists),
            target_lang=req.target_lang or "keep",
            srt_text=req.srt_text,
            blur_rect=req.blur_rect,
            task_id=req.task_id,
        )
        update_task(req.task_id, final_path=out_cap, file_size=os.path.getsize(out_cap), speed="Đã tạo phụ đề", progress=100.0, status="READY")
        broadcast_sync({"event": "task_done", "session_id": sid, "data": {"id": req.task_id, "session_id": sid, "status": "READY", "final_path": out_cap}})

    if req.sync:
        try:
            await asyncio.to_thread(run_captions)
            mt = int(os.path.getmtime(out_cap))
            return {
                "status": "success",
                "variant": "captioned",
                "stream_url": f"/media/stream/{req.task_id}?variant=captioned&v={mt}",
                "download_url": f"/api/download/{req.task_id}?type=captioned",
            }
        except Exception as e:
            update_task(req.task_id, error_log=f"Lỗi tạo phụ đề: {str(e)[:150]}")
            raise HTTPException(status_code=500, detail=f"Lỗi tạo phụ đề: {str(e)[:220]}")

    def run_bg():
        try:
            run_captions()
        except Exception as e:
            update_task(req.task_id, error_log=f"Lỗi tạo phụ đề: {str(e)[:150]}")
            broadcast_sync({"event": "task_error", "session_id": sid, "data": {"id": req.task_id, "session_id": sid, "error": str(e)[:150]}})

    bg_tasks.add_task(run_bg)
    return {"status": "autocaptions_started"}


@app.post("/api/ai/dubbing")
async def api_dubbing(req: VoiceoverDubbingRequest, bg_tasks: BackgroundTasks):
    task = get_task(req.task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    src_path = task.get("raw_path") or task.get("final_path")
    if not src_path or not os.path.exists(src_path):
        raise HTTPException(status_code=400, detail="Không tìm thấy tệp video để lồng tiếng")
    sid = task.get("session_id", "default")
    out_dub = os.path.join(PROCESSED_DIR, f"dubbed_{req.task_id}.mp4")

    def run_dub():
        update_task(req.task_id, speed="AI Lồng Tiếng", progress=30.0)
        broadcast_sync({"event": "task_progress", "session_id": sid, "data": {"id": req.task_id, "session_id": sid, "progress": 30.0, "speed": "AI Lồng Tiếng"}})
        apply_ai_voiceover_dubbing(
            video_path=src_path,
            output_path=out_dub,
            voice_type=req.voice_type or "vi_female",
            voice_engine=req.voice_engine or "auto",
            target_lang=req.target_lang or "vi",
            bg_volume=float(req.bg_volume if req.bg_volume is not None else 0.18),
            srt_text=req.srt_text,
            blur_rect=req.blur_rect,
        )
        update_task(req.task_id, final_path=out_dub, file_size=os.path.getsize(out_dub), speed="Đã lồng tiếng", progress=100.0, status="READY")
        broadcast_sync({"event": "task_done", "session_id": sid, "data": {"id": req.task_id, "session_id": sid, "status": "READY", "final_path": out_dub}})

    if req.sync:
        try:
            await asyncio.to_thread(run_dub)
            mt = int(os.path.getmtime(out_dub))
            return {
                "status": "success",
                "variant": "dubbed",
                "stream_url": f"/media/stream/{req.task_id}?variant=dubbed&v={mt}",
                "download_url": f"/api/download/{req.task_id}?type=dubbed",
            }
        except Exception as e:
            update_task(req.task_id, error_log=f"Lỗi lồng tiếng: {str(e)[:150]}")
            raise HTTPException(status_code=500, detail=f"Lỗi lồng tiếng: {str(e)[:220]}")

    def run_bg():
        try:
            run_dub()
        except Exception as e:
            update_task(req.task_id, error_log=f"Lỗi lồng tiếng: {str(e)[:150]}")
            broadcast_sync({"event": "task_error", "session_id": sid, "data": {"id": req.task_id, "session_id": sid, "error": str(e)[:150]}})

    bg_tasks.add_task(run_bg)
    return {"status": "dubbing_started"}


@app.post("/api/ai/silence-trim")
async def api_silence_trim(req: SilenceTrimRequest):
    task = get_task(req.task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    src_path = task.get("raw_path") or task.get("final_path")
    if not src_path or not os.path.exists(src_path):
        raise HTTPException(status_code=400, detail="Không tìm thấy tệp video")
    sid = task.get("session_id", "default")
    out_trim = os.path.join(PROCESSED_DIR, f"trimmed_{req.task_id}.mp4")
    try:
        res = await asyncio.to_thread(
            trim_video_silence,
            src_path,
            out_trim,
            noise_db=float(req.noise_db or -32.0),
            min_silence=float(req.min_silence or 0.45),
            crop_916=bool(req.crop_916),
        )
        update_task(req.task_id, final_path=out_trim, file_size=os.path.getsize(out_trim), duration=int(round(res["new_duration"])), status="READY", speed="Đã cắt khoảng lặng")
        broadcast_sync({"event": "task_done", "session_id": sid, "data": {"id": req.task_id, "session_id": sid, "status": "READY"}})
        mt = int(os.path.getmtime(out_trim))
        return {
            "status": "success",
            "variant": "trimmed",
            "removed_sec": res["removed_sec"],
            "kept_segments": res["kept_segments"],
            "new_duration": res["new_duration"],
            "stream_url": f"/media/stream/{req.task_id}?variant=trimmed&v={mt}",
            "download_url": f"/api/download/{req.task_id}?type=trimmed",
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi cắt khoảng lặng: {str(e)[:200]}")


@app.post("/api/ai/seo")
async def api_ai_seo(req: SeoRequest):
    task = get_task(req.task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    src_path = task.get("raw_path") or task.get("final_path") or ""
    srt_txt = req.srt_text
    if not srt_txt:
        srt_path = os.path.join(PROCESSED_DIR, f"subs_{req.task_id}.srt")
        if os.path.exists(srt_path):
            with open(srt_path, "r", encoding="utf-8") as sf:
                srt_txt = sf.read()
    try:
        data = await asyncio.to_thread(
            generate_seo_metadata,
            src_path,
            video_title=task.get("title") or "",
            target_lang=req.target_lang or "vi",
            srt_text=srt_txt,
        )
        return {"status": "success", "data": data}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi AI viết SEO: {str(e)[:200]}")


@app.post("/api/ai/highlights")
async def api_highlights(req: HighlightsRequest):
    task = get_task(req.task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    src_path = task.get("raw_path") or task.get("final_path")
    if not src_path or not os.path.exists(src_path):
        raise HTTPException(status_code=400, detail="Không tìm thấy tệp video để cắt Highlights")

    try:
        data = await asyncio.to_thread(
            extract_smart_viral_clips,
            video_path=src_path,
            task_id=req.task_id,
            num_clips=req.num_clips or 3,
            clip_duration=req.clip_duration or 45,
            crop_mode=req.crop_mode or "blur"
        )
        return {"status": "success", "data": data}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi cắt Highlights: {str(e)[:200]}")


@app.get("/api/highlights/{task_id}/clip/{clip_num}")
async def api_download_highlight_clip(task_id: int, clip_num: int):
    clip_filename = f"highlight_{task_id}_clip_{clip_num}.mp4"
    clip_path = os.path.join(PROCESSED_DIR, clip_filename)
    if not os.path.exists(clip_path):
        raise HTTPException(status_code=404, detail="Clip không tồn tại hoặc chưa được cắt")
    return FileResponse(path=clip_path, filename=clip_filename, media_type="video/mp4")


@app.get("/api/highlights/{task_id}/zip")
async def api_download_highlight_zip(task_id: int):
    zip_filename = f"viral_highlights_{task_id}.zip"
    zip_path = os.path.join(PROCESSED_DIR, zip_filename)
    if not os.path.exists(zip_path):
        raise HTTPException(status_code=404, detail="Gói ZIP không tồn tại hoặc chưa được tạo")
    return FileResponse(path=zip_path, filename=zip_filename, media_type="application/zip")


@app.get("/api/highlights/{task_id}/info")
def api_get_highlights_info(task_id: int):
    """
    Kiểm tra và lấy danh sách các clip highlights đã được cắt trước đó của tác vụ
    để người dùng có thể xem lại và tải về bất kỳ lúc nào mà không cần cắt lại.
    """
    import glob
    clip_files = glob.glob(os.path.join(PROCESSED_DIR, f"highlight_{task_id}_clip_*.mp4"))
    if not clip_files:
        return {"has_clips": False, "clips": []}

    clips = []
    # Sắp xếp theo thứ tự clip_1, clip_2...
    def get_clip_num(filepath):
        m = re.search(r"clip_(\d+)", os.path.basename(filepath))
        return int(m.group(1)) if m else 0

    for f in sorted(clip_files, key=get_clip_num):
        basename = os.path.basename(f)
        clip_num = get_clip_num(f)
        size = os.path.getsize(f)
        try:
            dur = int(get_video_duration(f))
        except Exception:
            dur = 45
        clips.append({
            "clip_number": clip_num,
            "filename": basename,
            "download_url": f"/api/highlights/{task_id}/clip/{clip_num}",
            "file_size": size,
            "duration": dur,
            "time_range": f"Clip #{clip_num} ({dur}s)"
        })

    zip_filename = f"viral_highlights_{task_id}.zip"
    zip_path = os.path.join(PROCESSED_DIR, zip_filename)
    has_zip = os.path.exists(zip_path) and os.path.getsize(zip_path) > 100

    return {
        "has_clips": True,
        "task_id": task_id,
        "total_clips": len(clips),
        "zip_url": f"/api/highlights/{task_id}/zip" if has_zip else None,
        "zip_size": os.path.getsize(zip_path) if has_zip else 0,
        "clips": clips
    }


# ==================== TÍNH NĂNG 3: AI TÁCH BEAT NHẠC & VOCAL ====================
@app.post("/api/ai/audio-separation")
async def api_audio_separation(req: AudioSeparationRequest):
    task = get_task(req.task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    src_path = task.get("raw_path") or task.get("final_path")
    if not src_path or not os.path.exists(src_path):
        raise HTTPException(status_code=400, detail="Không tìm thấy tệp để tách âm thanh")

    try:
        data = await asyncio.to_thread(separate_vocal_and_beat, src_path, task_id=req.task_id)
        return {"status": "success", "data": data}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi tách Beat & Vocal: {str(e)[:200]}")


@app.get("/api/audio-separation/{task_id}/download/{track_type}")
async def api_download_audio_track(task_id: int, track_type: str):
    if track_type == "beat":
        filename = f"audio_{task_id}_beat_karaoke.mp3"
        media_type = "audio/mpeg"
    elif track_type == "vocal":
        filename = f"audio_{task_id}_vocal_acapella.mp3"
        media_type = "audio/mpeg"
    elif track_type == "zip":
        filename = f"audio_separation_{task_id}.zip"
        media_type = "application/zip"
    else:
        raise HTTPException(status_code=400, detail="Loại track không hợp lệ")

    path = os.path.join(PROCESSED_DIR, filename)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Tệp âm thanh chưa được tạo hoặc đã bị xóa")
    return FileResponse(path=path, filename=filename, media_type=media_type)


# ==================== TÍNH NĂNG 4: BỘ LỌC LÁCH BẢN QUYỀN SIÊU CẤP ====================
@app.post("/api/ai/anti-copyright")
async def api_anti_copyright(req: AntiCopyrightRequest):
    task = get_task(req.task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    src_path = task.get("raw_path") or task.get("final_path")
    if not src_path or not os.path.exists(src_path):
        raise HTTPException(status_code=400, detail="Không tìm thấy tệp video để xử lý lách bản quyền")

    try:
        data = await asyncio.to_thread(
            apply_anti_copyright_shield,
            video_path=src_path,
            task_id=req.task_id,
            mirror=req.mirror if req.mirror is not None else True,
            speed_boost=req.speed_boost or 1.04
        )
        return {"status": "success", "data": data}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi xử lý lách bản quyền: {str(e)[:200]}")


# ==================== TÍNH NĂNG 5: ĐÓNG DẤU BẢN QUYỀN THƯƠNG HIỆU ====================
@app.post("/api/ai/watermark")
async def api_apply_watermark(req: WatermarkRequest, bg_tasks: BackgroundTasks):
    task = get_task(req.task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    src_path = task.get("raw_path") or task.get("final_path")
    if not src_path or not os.path.exists(src_path):
        raise HTTPException(status_code=400, detail="Không tìm thấy tệp video để đóng dấu")
    sid = task.get("session_id", "default")

    def run_wm():
        try:
            update_task(req.task_id, speed="Đang đóng dấu...", progress=30.0)
            broadcast_sync({"event": "task_progress", "session_id": sid, "data": {"id": req.task_id, "session_id": sid, "progress": 30.0, "speed": "Đang đóng dấu..."}})

            def cb(pct, msg):
                update_task(req.task_id, speed=msg, progress=pct)
                broadcast_sync({"event": "task_progress", "session_id": sid, "data": {"id": req.task_id, "session_id": sid, "progress": pct, "speed": msg}})

            out_wm = os.path.join(WATERMARKED_DIR, f"wm_{req.task_id}.mp4")
            wm_img = get_setting("watermark_image_path", None)
            if not wm_img or not os.path.exists(str(wm_img)):
                wm_img = CUSTOM_LOGO_PATH if os.path.exists(CUSTOM_LOGO_PATH) else LOGO_PATH
            apply_custom_watermark(
                input_path=src_path,
                output_path=out_wm,
                watermark_type=req.watermark_type or "text",
                watermark_text=req.watermark_text or "@PTH_Media",
                watermark_image_path=wm_img,
                position=req.position or "bottom_right",
                opacity=req.opacity if req.opacity is not None else 0.85,
                font_size=req.font_size or 36,
                font_color=req.font_color or "white",
                scale_factor=req.scale_factor or 0.20,
                progress_callback=cb
            )

            update_task(req.task_id, final_path=out_wm, file_size=os.path.getsize(out_wm), speed="Đã đóng dấu", progress=100.0, status="READY")
            broadcast_sync({"event": "task_done", "session_id": sid, "data": {"id": req.task_id, "session_id": sid, "status": "READY", "final_path": out_wm, "variant": "watermarked"}})
        except Exception as e:
            update_task(req.task_id, error_log=f"Lỗi đóng dấu: {str(e)[:150]}")
            broadcast_sync({"event": "task_error", "session_id": sid, "data": {"id": req.task_id, "session_id": sid, "error": str(e)[:150]}})

    bg_tasks.add_task(run_wm)
    return {"status": "watermarking_started"}


# ==================== TÍNH NĂNG 6: XÓA LOGO ẢNH AI (MỜ & ĐẬM KHÔNG CHE NỀN) ====================
def _cleanup_old_ai_images(max_age_sec: int = 7200):
    now = time.time()
    try:
        for fname in os.listdir(PROCESSED_DIR):
            if fname.startswith("clean_ai_"):
                fpath = os.path.join(PROCESSED_DIR, fname)
                if os.path.isfile(fpath) and (now - os.path.getmtime(fpath) > max_age_sec):
                    os.remove(fpath)
    except Exception:
        pass


@app.get("/api/ai/watermark-capabilities")
async def api_ai_watermark_capabilities():
    from core.watermark_remover import has_server_lama
    return {
        "server_lama": has_server_lama(),
        "lama_model_url": "https://huggingface.co/opencv/inpainting_lama/resolve/main/inpainting_lama_2025jan.onnx",
    }


@app.post("/api/ai/watermark-detect")
async def api_ai_watermark_detect(
    file: UploadFile = File(...),
    mask: Optional[UploadFile] = File(None),
    corner: str = Form("auto"),
    sensitivity: str = Form("medium"),
    tighten: str = Form("false"),
):
    """Tự động dò tìm logo/watermark AI ở góc ảnh (Gemini, Ovlab, Kling...) hoặc tách gọn nét từ vùng khung kéo tay"""
    from core.watermark_remover import (
        decode_image_bytes,
        decode_mask_bytes,
        detect_corner_watermark_mask,
        mask_to_overlay_png_bytes,
        tighten_selection_mask,
    )

    raw = await file.read()
    if len(raw) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Ảnh quá lớn (tối đa 25MB)")

    m_bytes = None
    if mask is not None and str(tighten).lower() in ("1", "true", "yes"):
        m_bytes = await mask.read()

    def _detect_work():
        bgr, _ = decode_image_bytes(raw)
        h, w = bgr.shape[:2]
        if m_bytes:
            rough_m = decode_mask_bytes(m_bytes, h, w)
            tight_m = tighten_selection_mask(bgr, rough_m, sensitivity=sensitivity)
            overlay_png = mask_to_overlay_png_bytes(tight_m)
            mask_b64 = "data:image/png;base64," + base64.b64encode(overlay_png).decode("ascii")
            return {
                "status": "success",
                "best_corner": corner,
                "detected_pixels": int((tight_m > 127).sum()),
                "estimated_type": "solid",
                "width": w,
                "height": h,
                "mask_data_url": mask_b64,
            }
        mask_255, meta = detect_corner_watermark_mask(bgr, corner=corner, sensitivity=sensitivity)
        overlay_png = mask_to_overlay_png_bytes(mask_255)
        mask_b64 = "data:image/png;base64," + base64.b64encode(overlay_png).decode("ascii")
        return {"status": "success", **meta, "mask_data_url": mask_b64}

    try:
        return await asyncio.to_thread(_detect_work)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Không thể phân tích ảnh: {str(e)[:180]}")


@app.post("/api/ai/watermark-remove")
async def api_ai_watermark_remove(
    file: UploadFile = File(...),
    mask: Optional[UploadFile] = File(None),
    corner: str = Form("auto"),
    mode: str = Form("auto"),
    refine_mask: str = Form("false"),
    sensitivity: str = Form("medium"),
    output_format: str = Form("auto"),
):
    """Xóa logo/watermark AI (cả mờ lẫn đậm) khỏi ảnh với công nghệ giải ngược Alpha + FSR_FAST + ShiftMap"""
    from core.watermark_remover import (
        decode_image_bytes,
        decode_mask_bytes,
        detect_corner_watermark_mask,
        encode_image_bytes,
        remove_watermark,
    )

    raw = await file.read()
    if len(raw) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Ảnh quá lớn (tối đa 25MB)")

    m_bytes = await mask.read() if mask is not None else None
    use_refine = str(refine_mask).lower() in ("1", "true", "yes", "on")

    def _remove_work():
        bgr, orig_ext = decode_image_bytes(raw)
        h, w = bgr.shape[:2]
        mask_255 = decode_mask_bytes(m_bytes, h, w) if m_bytes else None
        if mask_255 is None or int((mask_255 > 127).sum()) == 0:
            mask_255, _ = detect_corner_watermark_mask(bgr, corner=corner, sensitivity=sensitivity)
        if int((mask_255 > 127).sum()) == 0:
            raise HTTPException(
                status_code=400,
                detail="Chưa xác định được vùng logo cần xóa. Hãy tô cọ trực tiếp hoặc chọn đúng góc chứa logo!",
            )
        res = remove_watermark(bgr, mask_255, mode=mode, refine_mask=use_refine)
        fmt = orig_ext.lstrip(".") if output_format in ("", "auto") else output_format
        out_bytes, mime, ext = encode_image_bytes(res["result_bgr"], output_format=fmt)
        _cleanup_old_ai_images()
        out_name = f"clean_ai_{uuid.uuid4().hex[:12]}{ext}"
        out_path = os.path.join(PROCESSED_DIR, out_name)
        with open(out_path, "wb") as f:
            f.write(out_bytes)
        return {
            "status": "success",
            "filename": out_name,
            "result_url": f"/api/ai/image-file/{out_name}",
            "download_url": f"/api/ai/image-file/{out_name}?download=1",
            "mime_type": mime,
            "width": w,
            "height": h,
            "file_size": len(out_bytes),
            "erased_pixels": res["erased_pixels"],
            "islands": res["islands"],
            "mode_used": res["mode_used"],
            "elapsed_ms": res["elapsed_ms"],
        }

    try:
        return await asyncio.to_thread(_remove_work)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi xử lý xóa logo ảnh: {str(e)[:200]}")


@app.get("/api/ai/image-file/{filename}")
async def api_get_ai_image_file(filename: str, download: int = 0):
    safe_name = os.path.basename(filename)
    if safe_name != filename or not safe_name.startswith("clean_ai_"):
        raise HTTPException(status_code=403, detail="Tên tệp không hợp lệ")
    fpath = os.path.join(PROCESSED_DIR, safe_name)
    if not os.path.exists(fpath):
        raise HTTPException(status_code=404, detail="Tệp ảnh đã hết hạn hoặc không tồn tại")
    mime = mimetypes.guess_type(fpath)[0] or "image/png"
    headers = {"Cache-Control": "no-store"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{safe_name}"'
    return FileResponse(path=fpath, media_type=mime, headers=headers)




@app.get("/api/download/{task_id}")
async def api_download_file(task_id: int, type: Optional[str] = None):
    """
    Tải trực tiếp tệp về điện thoại hoặc máy tính cá nhân.
    Hỗ trợ các tùy chọn linh hoạt cho người dùng điện thoại:
    - type='clean' hoặc 'raw': Tải video gốc đã xóa sạch logo watermark
    - type='processed': Tải video đã lách bản quyền 9:16 (tự động render nếu chưa có)
    - type='audio': Tải file âm thanh MP3 320kbps (tự động trích xuất nếu chưa có)
    - type=None: Tải bản hoàn chỉnh hiện có
    """
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")

    target_path = None
    title = sanitize_filename(task.get("title") or f"video_{task_id}")

    if type == "audio":
        existing_mp3 = _find_existing_variant_path(task, "audio")
        if existing_mp3:
            target_path = existing_mp3
        else:
            mp3_path = os.path.join(AUDIOS_DIR, f"{title}_{task_id}.mp3")
            src_path = task.get("raw_path") or task.get("final_path")
            if src_path and os.path.exists(src_path):
                try:
                    target_path = await asyncio.to_thread(
                        extract_audio_mp3,
                        src_path,
                        output_path=mp3_path,
                        bitrate=str(get_setting("audio_bitrate", "320k")),
                        speed_factor=float(get_setting("audio_speed", 1.0)),
                        strip_metadata=bool(get_setting("strip_metadata", True)),
                    )
                except Exception as e:
                    raise HTTPException(status_code=500, detail=f"Lỗi tách MP3: {str(e)[:150]}")
            else:
                raise HTTPException(status_code=404, detail="Không tìm thấy file nguồn để tách nhạc")

    elif type == "processed":
        # Video đã lách bản quyền 9:16
        existing_proc = _find_existing_variant_path(task, "processed")
        if existing_proc:
            target_path = existing_proc
        else:
            # Chưa lách, render nhanh theo tùy chỉnh đã lưu
            proc_path = os.path.join(PROCESSED_DIR, f"clean_{task_id}.mp4")
            src_path = task.get("raw_path") or task.get("final_path")
            if src_path and os.path.exists(src_path):
                try:
                    await asyncio.to_thread(
                        apply_anti_duplicate_filter,
                        input_path=src_path,
                        output_path=proc_path,
                        target_resolution=get_setting("target_resolution", "1080x1920"),
                        speed_factor=float(get_setting("speed_factor", 1.02)),
                        zoom_factor=float(get_setting("zoom_factor", 1.02)),
                        blur_background=bool(get_setting("blur_background", True)),
                        crop_mode=get_setting("reup_crop_mode", "blur"),
                        mirror=bool(get_setting("reup_mirror", False)),
                        include_watermark=bool(get_setting("reup_include_watermark", False)),
                        watermark_position=get_setting("watermark_position", "bottom_right"),
                        watermark_opacity=float(get_setting("watermark_opacity", 0.85)),
                        strip_metadata=bool(get_setting("strip_metadata", True)),
                    )
                    update_task(task_id, final_path=proc_path, status="READY")
                    target_path = proc_path
                except Exception as e:
                    raise HTTPException(status_code=500, detail=f"Lỗi lách bản quyền: {str(e)[:150]}")
            else:
                raise HTTPException(status_code=404, detail="Không tìm thấy file nguồn để xử lý")

    elif type == "compressed":
        # Video nén siêu nhẹ tối ưu di động / Zalo
        existing_comp = _find_existing_variant_path(task, "compressed")
        if existing_comp:
            target_path = existing_comp
        else:
            comp_path = os.path.join(PROCESSED_DIR, f"compressed_{task_id}.mp4")
            src_path = task.get("raw_path") or task.get("final_path")
            if src_path and os.path.exists(src_path):
                try:
                    target_path = await asyncio.to_thread(
                        compress_video,
                        src_path,
                        output_path=comp_path,
                        crf=int(get_setting("compress_crf", 28)),
                        target_height=int(get_setting("compress_height", 720)),
                    )
                except Exception as e:
                    raise HTTPException(status_code=500, detail=f"Lỗi nén video: {str(e)[:150]}")
            else:
                raise HTTPException(status_code=404, detail="Không tìm thấy file nguồn để nén")

    elif type == "captioned":
        cap_path = os.path.join(PROCESSED_DIR, f"captioned_{task_id}.mp4")
        if os.path.exists(cap_path):
            target_path = cap_path
        else:
            src_path = task.get("raw_path") or task.get("final_path")
            if src_path and os.path.exists(src_path):
                try:
                    target_path = await asyncio.to_thread(apply_ai_autocaptions, src_path, output_path=cap_path)
                except Exception as e:
                    raise HTTPException(status_code=500, detail=f"Lỗi tạo phụ đề: {str(e)[:150]}")
            else:
                raise HTTPException(status_code=404, detail="Không tìm thấy file nguồn để tạo phụ đề")

    elif type == "dubbed":
        dub_path = os.path.join(PROCESSED_DIR, f"dubbed_{task_id}.mp4")
        if os.path.exists(dub_path):
            target_path = dub_path
        else:
            src_path = task.get("raw_path") or task.get("final_path")
            if src_path and os.path.exists(src_path):
                try:
                    target_path = await asyncio.to_thread(apply_ai_voiceover_dubbing, src_path, output_path=dub_path)
                except Exception as e:
                    raise HTTPException(status_code=500, detail=f"Lỗi lồng tiếng: {str(e)[:150]}")
            else:
                raise HTTPException(status_code=404, detail="Không tìm thấy file nguồn để lồng tiếng")

    elif type == "trimmed":
        trim_path = os.path.join(PROCESSED_DIR, f"trimmed_{task_id}.mp4")
        if os.path.exists(trim_path):
            target_path = trim_path
        else:
            src_path = task.get("raw_path") or task.get("final_path")
            if src_path and os.path.exists(src_path):
                res = await asyncio.to_thread(trim_video_silence, src_path, trim_path)
                target_path = res["output_path"]
            else:
                raise HTTPException(status_code=404, detail="Không tìm thấy file nguồn")

    elif type == "anticopy":
        anticopy_path = os.path.join(PROCESSED_DIR, f"anticopy_{task_id}.mp4")
        if os.path.exists(anticopy_path):
            target_path = anticopy_path
        else:
            src_path = task.get("raw_path") or task.get("final_path")
            if src_path and os.path.exists(src_path):
                try:
                    data = await asyncio.to_thread(apply_anti_copyright_shield, src_path, task_id=task_id)
                    target_path = data["file_path"]
                except Exception as e:
                    raise HTTPException(status_code=500, detail=f"Lỗi lách bản quyền: {str(e)[:150]}")
            else:
                raise HTTPException(status_code=404, detail="Không tìm thấy file nguồn để lách bản quyền")

    elif type == "watermarked":
        target_path = _find_existing_variant_path(task, "watermarked")
        if not target_path:
            out_wm = os.path.join(WATERMARKED_DIR, f"wm_{task_id}.mp4")
            src_path = task.get("raw_path") or task.get("final_path")
            if src_path and os.path.exists(src_path):
                try:
                    wm_img = get_setting("watermark_image_path", None)
                    if not wm_img or not os.path.exists(str(wm_img)):
                        wm_img = CUSTOM_LOGO_PATH if os.path.exists(CUSTOM_LOGO_PATH) else LOGO_PATH
                    target_path = await asyncio.to_thread(
                        apply_custom_watermark,
                        input_path=src_path,
                        output_path=out_wm,
                        watermark_type=get_setting("watermark_type", "text"),
                        watermark_text=get_setting("watermark_text", "@PTH_Media"),
                        watermark_image_path=wm_img,
                        position=get_setting("watermark_position", "bottom_right"),
                        opacity=float(get_setting("watermark_opacity", 0.85)),
                        font_size=int(get_setting("watermark_font_size", 36)),
                        font_color=get_setting("watermark_font_color", "white"),
                        scale_factor=float(get_setting("watermark_scale", 0.20)),
                    )
                    update_task(task_id, final_path=target_path, status="READY")
                except Exception as e:
                    raise HTTPException(status_code=500, detail=f"Lỗi đóng dấu bản quyền: {str(e)[:150]}")

    elif type == "photos_zip":
        manifest = _get_task_photo_manifest(task_id)
        if not manifest:
            raise HTTPException(status_code=404, detail="Tác vụ này không có ảnh slideshow")
        zip_path = os.path.join(PHOTOS_DIR, f"photos_{task_id}.zip")
        if not os.path.exists(zip_path):
            await asyncio.to_thread(package_photos_zip, manifest["photo_abs_paths"], zip_path)
        return FileResponse(
            path=zip_path,
            filename=f"anh_tiktok_{title}_{task_id}.zip",
            media_type="application/zip",
        )

    elif type in ("clean", "raw"):
        # Video sạch gốc không logo (hoặc Video Ảnh Slideshow + Nhạc)
        target_path = _find_existing_variant_path(task, "clean")
        if (not target_path or str(target_path).lower().endswith(".mp3")) and _get_task_photo_manifest(task_id):
            manifest = _get_task_photo_manifest(task_id)
            out_slide = os.path.join(VIDEOS_DIR, f"slideshow_{task_id}.mp4")
            mp3_src = manifest.get("music_path") or _find_existing_variant_path(task, "audio")
            target_path = await asyncio.to_thread(
                render_slideshow_video,
                photo_paths=manifest["photo_abs_paths"],
                output_path=out_slide,
                audio_path=mp3_src if (mp3_src and os.path.exists(mp3_src)) else None,
                timing_mode=manifest.get("timing_mode", "fit_music"),
                sec_per_slide=float(manifest.get("sec_per_slide", 3.0)),
                resolution=manifest.get("resolution", "1080x1920"),
                transition=manifest.get("transition", "fade"),
                include_music=bool(manifest.get("include_music", True)),
            )
    else:
        # Mặc định lấy bản hoàn chỉnh mới nhất
        target_path = _find_existing_variant_path(task, None)

    if not target_path or not os.path.exists(target_path):
        raise HTTPException(status_code=404, detail="Tệp không tồn tại trên hệ thống")

    filename = os.path.basename(target_path)
    return FileResponse(
        path=target_path,
        filename=filename,
        media_type="application/octet-stream"
    )


@app.get("/api/stats")
async def api_get_stats(session_id: Optional[str] = None):
    return get_stats(session_id=session_id)


_REGISTERED_TUNNEL_URL: Optional[str] = None
_REGISTERED_TUNNEL_TIME: float = 0.0


@app.post("/api/tunnel/register")
async def api_register_tunnel(req: Request):
    """API để máy tính cá nhân tự động báo cáo link Tunnel lên server Cloud Render"""
    global _REGISTERED_TUNNEL_URL, _REGISTERED_TUNNEL_TIME
    try:
        body = await req.json()
        t_url = (body.get("tunnel_url") or "").strip()
        if t_url.startswith("http"):
            _REGISTERED_TUNNEL_URL = t_url
            _REGISTERED_TUNNEL_TIME = time.time()
            from core.tunnel import set_remote_tunnel_url
            set_remote_tunnel_url(t_url)
            return {"status": "ok", "tunnel_url": _REGISTERED_TUNNEL_URL}
    except Exception as e:
        return {"status": "error", "detail": str(e)}
    return {"status": "error", "detail": "Invalid url"}


@app.get("/api/tunnel/status")
async def api_tunnel_status():
    """Kiểm tra xem máy tính cá nhân có đang online Tunnel không để web Cloud tự động hướng dẫn"""
    from core.tunnel import get_public_tunnel_url, get_remote_tunnel_url
    local_tunnel = get_public_tunnel_url()
    remote_tunnel = get_remote_tunnel_url()
    is_cloud = bool(os.environ.get("PORT") and sys.platform != "win32")

    effective_url = local_tunnel or remote_tunnel

    return {
        "is_cloud": is_cloud,
        "is_node_online": bool(effective_url),
        "node_online": bool(effective_url),
        "tunnel_url": effective_url,
        "mode": "cloud" if is_cloud else "desktop"
    }


@app.get("/api/tunnel")
async def api_get_tunnel():
    from core.tunnel import get_public_tunnel_url, get_remote_tunnel_url
    local_tunnel = get_public_tunnel_url()
    remote_tunnel = get_remote_tunnel_url()
    return {"public_url": local_tunnel or remote_tunnel}


@app.get("/api/settings")
async def api_get_settings():
    return get_all_settings()


@app.post("/api/settings")
async def api_save_settings(req: SettingsRequest):
    data = req.model_dump(exclude_unset=True)
    for k, v in data.items():
        if v is not None:
            set_setting(k, v)
    if "max_concurrent_downloads" in data:
        try:
            new_workers = int(data["max_concurrent_downloads"])
            task_worker.stop()
            await asyncio.sleep(0.5)
            task_worker.start(num_workers=new_workers)
        except Exception:
            pass
    broadcast_sync({"event": "settings_updated", "data": data})
    return {"status": "success", "settings": get_all_settings()}


@app.get("/api/cookies/status")
async def api_get_cookie_status():
    if not os.path.exists(COOKIE_FILE) or os.path.getsize(COOKIE_FILE) < 5:
        return {"has_cookies": False, "size": 0, "domains": [], "updated_at": None}

    try:
        size = os.path.getsize(COOKIE_FILE)
        mtime = time.strftime('%d/%m/%Y %H:%M:%S', time.localtime(os.path.getmtime(COOKIE_FILE)))
        domains = set()
        with open(COOKIE_FILE, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    parts = line.split("\t")
                    if parts:
                        d = parts[0].lstrip(".")
                        if d:
                            domains.add(d)
        if not domains:
            return {"has_cookies": False, "size": 0, "domains": [], "updated_at": None}
        return {
            "has_cookies": True,
            "size": size,
            "domains": list(domains),
            "updated_at": mtime
        }
    except Exception as e:
        return {"has_cookies": False, "error": str(e)}


@app.post("/api/cookies")
async def api_save_cookies(req: CookieRequest):
    raw = req.cookie_content.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Nội dung cookie không được để trống")

    # Đọc cookies hiện có để gộp (không ghi đè mất cookies mạng xã hội khác)
    cookies_map = {}
    if os.path.exists(COOKIE_FILE):
        try:
            with open(COOKIE_FILE, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split("\t")
                    if len(parts) >= 7:
                        cookies_map[(parts[0], parts[2], parts[5])] = (parts[1], parts[3], parts[4], parts[6])
        except Exception:
            pass

    # Xử lý nội dung mới (hỗ trợ dán gộp cả Netscape tab-delimited và chuỗi raw 'c_user=...; xs=...')
    expires = int(time.time()) + 90 * 86400  # 90 ngày
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "\t" in line:
            parts = line.split("\t")
            if len(parts) >= 7:
                cookies_map[(parts[0], parts[2], parts[5])] = (parts[1], parts[3], parts[4], parts[6])
            continue

        domains = [".facebook.com", ".instagram.com"]
        if any(k in line for k in ("LOGIN_INFO", "VISITOR_INFO1_LIVE", "SAPISID", "SSID", "APISID", "PREF", "__Secure-1PSID")):
            domains = [".youtube.com", ".google.com"]
        elif "sessionid" in line:
            domains = [".tiktok.com"]
        elif "auth_token" in line or "ct0" in line:
            domains = [".x.com", ".twitter.com"]

        for pair in line.split(";"):
            pair = pair.strip()
            if not pair or "=" not in pair:
                continue
            name, val = pair.split("=", 1)
            # Xử lý trường hợp người dùng gõ nhãn phía trước như 'fb   c_user=...'
            name_tokens = name.strip().split()
            name = name_tokens[-1] if name_tokens else ""
            val = val.strip()
            if not name or not re.match(r"^[A-Za-z0-9_.-]+$", name):
                continue
            for d in domains:
                cookies_map[(d, "/", name)] = ("TRUE", "TRUE", str(expires), val)

    lines = [
        "# Netscape HTTP Cookie File",
        "# Saved & Merged by PTH Media Pro Cookie Manager",
        ""
    ]
    all_domains = set()
    for (d, p, n), (flag, sec, exp, val) in cookies_map.items():
        lines.append(f"{d}\t{flag}\t{p}\t{sec}\t{exp}\t{n}\t{val}")
        cleaned_domain = d.lstrip(".")
        if cleaned_domain:
            all_domains.add(cleaned_domain)

    content = "\n".join(lines) + "\n"

    try:
        with open(COOKIE_FILE, "w", encoding="utf-8") as f:
            f.write(content)
        domain_list = ", ".join(sorted(all_domains))
        return {
            "status": "success",
            "message": f"Đã lưu & gộp Cookie thành công! Đang hỗ trợ: {domain_list}",
            "domains": list(all_domains)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi khi lưu file cookie: {str(e)}")


@app.delete("/api/cookies")
async def api_delete_cookies():
    if os.path.exists(COOKIE_FILE):
        try:
            os.remove(COOKIE_FILE)
            return {"status": "success", "message": "Đã xóa toàn bộ cookie đã lưu"}
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Lỗi khi xóa cookie: {str(e)}")
    return {"status": "success", "message": "Không có cookie nào để xóa"}


@app.post("/api/login-session")
async def api_trigger_login(bg_tasks: BackgroundTasks):
    """Kích hoạt mở trình duyệt để người dùng đăng nhập tài khoản một lần"""
    from core.reup_engine import run_login_session
    bg_tasks.add_task(run_login_session)
    return {"status": "success", "message": "Đang mở trình duyệt đăng nhập..."}


@app.post("/api/open-folder")
async def api_open_folder(req: OpenFolderRequest):
    folder = DOWNLOADS_DIR
    if req.type == "videos":
        folder = VIDEOS_DIR
    elif req.type == "audios":
        folder = AUDIOS_DIR
    elif req.type == "processed":
        folder = PROCESSED_DIR
    elif req.path:
        folder = req.path

    success = open_folder_in_explorer(folder)
    return {"status": "success" if success else "error", "path": folder}


def stream_file_with_range(path: str, range_header: Optional[str] = None):
    """
    Phát trực tuyến video/audio hỗ trợ chuẩn HTTP 206 Partial Content (Byte-Range requests).
    Đây là tiêu chuẩn bắt buộc của iOS Safari (iPhone / iPad / Mac) để xem trước video mượt mà.
    """
    if not path or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Tệp không tồn tại")

    file_size = os.path.getsize(path)
    content_type = mimetypes.guess_type(path)[0] or "video/mp4"

    if range_header:
        # Xử lý dải byte yêu cầu từ Safari e.g. "bytes=0-1" hoặc "bytes=0-"
        try:
            h_range = range_header.strip()
            if h_range.startswith("bytes="):
                h_range = h_range[6:]
            parts = h_range.split("-")
            start = int(parts[0]) if parts[0] else 0
            end = int(parts[1]) if len(parts) > 1 and parts[1] else file_size - 1
        except Exception:
            start = 0
            end = file_size - 1

        if start >= file_size:
            start = max(0, file_size - 1)
        if end >= file_size:
            end = file_size - 1
        if end < start:
            end = start

        chunk_length = (end - start) + 1

        def range_generator():
            with open(path, "rb") as f:
                f.seek(start)
                left = chunk_length
                while left > 0:
                    read_size = min(left, 1024 * 512)
                    chunk = f.read(read_size)
                    if not chunk:
                        break
                    left -= len(chunk)
                    yield chunk

        headers = {
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(chunk_length),
            "Content-Type": content_type,
        }
        return StreamingResponse(range_generator(), status_code=206, headers=headers)

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(file_size),
        "Content-Type": content_type,
    }

    def full_generator():
        with open(path, "rb") as f:
            while chunk := f.read(1024 * 512):
                yield chunk

    return StreamingResponse(full_generator(), status_code=200, headers=headers)


@app.get("/media/stream/{task_id}")
async def api_media_stream_by_id(task_id: int, variant: Optional[str] = None, range: Optional[str] = Header(None)):
    """Phát video/audio trực tiếp theo phiên bản đã chỉnh sửa qua ID tác vụ (hỗ trợ Byte-Range 206 cho iPhone/Android)"""
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ")
    path = _find_existing_variant_path(task, variant)
    if not path or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Tệp phương tiện cho phiên bản này chưa được tạo hoặc đã bị xóa")
    return stream_file_with_range(path, range)


@app.get("/media/preview")
async def api_media_preview(path: str, range: Optional[str] = Header(None)):
    """Xem trước video hoặc audio trực tiếp trên trình duyệt (hỗ trợ Safari)"""
    if not path or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Tệp không tồn tại")
    return stream_file_with_range(path, range)
