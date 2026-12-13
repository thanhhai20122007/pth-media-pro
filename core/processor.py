import os
import sys
import subprocess
import time
import tempfile
import shutil
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, Optional, Callable, List
from core.config import (
    FFMPEG_EXE,
    FFPROBE_EXE,
    PROCESSED_DIR,
    AUDIOS_DIR,
    LOGO_PATH,
    CUSTOM_LOGO_PATH,
)


_HW_ENC_LOCK = threading.Lock()
_CACHED_HW_ENC: Optional[str] = None


def _is_low_ram_cloud() -> bool:
    """Nhận diện môi trường Cloud container giới hạn RAM/CPU (Render Free 512MB, container < 1.5GB)."""
    if os.environ.get("RENDER") or os.environ.get("DYNO"):
        return True
    if os.environ.get("PORT") and sys.platform != "win32":
        return True
    if sys.platform != "win32":
        for cg in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
            try:
                if os.path.exists(cg):
                    with open(cg, "r", encoding="utf-8") as cf:
                        val = cf.read().strip()
                    if val.isdigit() and int(val) <= 1_600_000_000:
                        return True
            except Exception:
                pass
    return False


_FFMPEG_HEAVY_SEM = threading.Semaphore(1 if _is_low_ram_cloud() else 3)


def _detect_best_h264_encoder() -> str:
    """Tự động dò card đồ họa GPU (NVIDIA NVENC / Intel QSV / AMD AMF) trên PC bằng smoke test 0.1s."""
    global _CACHED_HW_ENC
    if _CACHED_HW_ENC is not None:
        return _CACHED_HW_ENC
    with _HW_ENC_LOCK:
        if _CACHED_HW_ENC is not None:
            return _CACHED_HW_ENC
        # Trên Render Docker Cloud dùng CPU libx264 nhẹ ổn định
        if os.environ.get("PORT") and sys.platform != "win32":
            _CACHED_HW_ENC = "libx264"
            return _CACHED_HW_ENC
        try:
            enc_out = subprocess.check_output([FFMPEG_EXE, "-hide_banner", "-encoders"], stderr=subprocess.DEVNULL, timeout=5).decode(errors="ignore")
            for cand in ("h264_nvenc", "h264_qsv", "h264_amf"):
                if cand in enc_out:
                    test_cmd = [
                        FFMPEG_EXE, "-y", "-f", "lavfi", "-i", "color=black:s=128x128:d=0.1",
                        "-frames:v", "2", "-c:v", cand, "-pix_fmt", "yuv420p", "-f", "null", "-",
                    ]
                    p = subprocess.run(test_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                    if p.returncode == 0:
                        _CACHED_HW_ENC = cand
                        print(f"[Processor] 🚀 Đã kích hoạt tăng tốc phần cứng GPU: {cand}")
                        return _CACHED_HW_ENC
        except Exception:
            pass
        _CACHED_HW_ENC = "libx264"
        return _CACHED_HW_ENC


def get_active_encoder_name() -> str:
    enc = _detect_best_h264_encoder()
    labels = {
        "h264_nvenc": "GPU NVIDIA (h264_nvenc)",
        "h264_qsv": "GPU Intel QuickSync (h264_qsv)",
        "h264_amf": "GPU AMD (h264_amf)",
        "libx264": "CPU Đa Luồng (libx264)",
    }
    return labels.get(enc, enc)


def get_h264_encoder_args(crf: int = 22, preset: str = "veryfast", stillimage: bool = False) -> List[str]:
    """Trả về tham số encode chuẩn tối ưu cho GPU hoặc CPU hiện có (giới hạn RAM an toàn trên Cloud)."""
    enc = "libx264" if stillimage else _detect_best_h264_encoder()
    if enc == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", str(crf)]
    if enc == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "fast", "-global_quality", str(crf)]
    if enc == "h264_amf":
        return ["-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp", "-qp_i", str(crf), "-qp_p", str(crf)]
    low_ram = _is_low_ram_cloud()
    if low_ram:
        args = [
            "-c:v", "libx264",
            "-preset", "ultrafast" if stillimage else preset,
            "-crf", str(crf),
            "-threads", "2",
            "-x264-params", "rc-lookahead=6:sync-lookahead=0:ref=1:bframes=0",
        ]
    else:
        threads = "2" if stillimage else "0"
        args = ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-threads", threads]
        if stillimage:
            args.extend(["-x264-params", "rc-lookahead=8:ref=1:bframes=0"])
    if stillimage:
        args.extend(["-tune", "stillimage"])
    return args


def _video_has_audio(input_path: str) -> bool:
    """Kiểm tra tệp nguồn có luồng âm thanh hay không để FFmpeg không lỗi với clip im lặng"""
    try:
        out = subprocess.check_output(
            [
                FFPROBE_EXE, "-v", "error", "-select_streams", "a",
                "-show_entries", "stream=codec_type", "-of", "csv=p=0", input_path,
            ],
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).decode(errors="ignore").strip()
        return "audio" in out.lower()
    except Exception:
        return True


def get_video_info(input_path: str) -> Dict[str, Any]:
    """Lấy thông tin độ phân giải, thời lượng của video bằng ffprobe"""
    bin_dir = os.path.dirname(FFMPEG_EXE)
    ffprobe = os.path.join(bin_dir, "ffprobe.exe")
    if not os.path.exists(ffprobe):
        ffprobe = "ffprobe"

    cmd = [
        ffprobe,
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        input_path
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        lines = res.stdout.strip().splitlines()
        w = int(lines[0]) if len(lines) > 0 and lines[0].isdigit() else 1080
        h = int(lines[1]) if len(lines) > 1 and lines[1].isdigit() else 1920
        d = float(lines[2]) if len(lines) > 2 else 0.0
        return {"width": w, "height": h, "duration": d}
    except Exception:
        return {"width": 1080, "height": 1920, "duration": 0.0}


def apply_anti_duplicate_filter(
    input_path: str,
    output_path: str,
    target_resolution: str = "1080x1920",
    speed_factor: float = 1.02,
    zoom_factor: float = 1.02,
    blur_background: bool = True,
    watermark_path: Optional[str] = None,
    watermark_position: str = "top_right",
    watermark_opacity: float = 0.85,
    progress_callback: Optional[Callable[[float, str], None]] = None,
    crop_mode: Optional[str] = None,
    mirror: bool = False,
    include_watermark: bool = False,
    strip_metadata: bool = True,
) -> str:
    """
    Bộ xử lý FFmpeg chống quét trùng lặp / lách bản quyền:
    - Chuẩn hóa khung hình dọc 1080x1920 (Nền mờ, Viền đen hoặc Tràn viền) hoặc giữ tỉ lệ gốc
    - Tùy chọn lật gương (Mirror), Zoom, đổi tốc độ PTS/atempo, xóa Metadata cũ
    - Chỉ đóng dấu logo thương hiệu khi người dùng chủ động bật (tránh đóng đè ngoài ý muốn)
    """
    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Không tìm thấy file nguồn: {input_path}")

    spd = max(0.85, min(1.25, float(speed_factor or 1.0)))
    zoom = max(1.0, min(1.25, float(zoom_factor or 1.0)))
    pts_factor = round(1.0 / spd, 4)
    atempo = round(spd, 4)

    wm_positions = {
        "top_right": "W-w-30:30",
        "top_left": "30:30",
        "bottom_right": "W-w-30:H-h-30",
        "bottom_left": "30:H-h-30",
        "center": "(W-w)/2:(H-h)/2",
    }
    wm_pos_str = wm_positions.get(watermark_position, "W-w-30:30")

    has_watermark = bool(watermark_path and os.path.exists(watermark_path))
    if not has_watermark and include_watermark:
        cand_logo = CUSTOM_LOGO_PATH if os.path.exists(CUSTOM_LOGO_PATH) else LOGO_PATH
        if os.path.exists(cand_logo):
            watermark_path = cand_logo
            has_watermark = True

    effective_crop = crop_mode or ("blur" if blur_background else "black")
    mirror_expr = ",hflip" if mirror else ""

    if target_resolution == "1080x1920":
        zw = int(round(1080 * zoom))
        zh = int(round(1920 * zoom))
        zw += zw % 2
        zh += zh % 2
        if effective_crop == "fill":
            filter_complex = (
                f"[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
                f"crop=1080:1920{mirror_expr},"
                f"scale={zw}:{zh},crop=1080:1920,setpts={pts_factor}*PTS[v_out]"
            )
        elif effective_crop == "blur":
            filter_complex = (
                f"[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=25:5[bg];"
                f"[0:v]scale=1080:1920:force_original_aspect_ratio=decrease[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2{mirror_expr},"
                f"scale={zw}:{zh},crop=1080:1920,setpts={pts_factor}*PTS[v_out]"
            )
        else:
            filter_complex = (
                f"[0:v]scale=1080:1920:force_original_aspect_ratio=decrease,"
                f"pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black{mirror_expr},"
                f"scale={zw}:{zh},crop=1080:1920,setpts={pts_factor}*PTS[v_out]"
            )
    else:
        if zoom > 1.001:
            filter_complex = (
                f"[0:v]scale=trunc(iw*{zoom}/2)*2:trunc(ih*{zoom}/2)*2,"
                f"crop=trunc(iw/{zoom}/2)*2:trunc(ih/{zoom}/2)*2{mirror_expr},"
                f"setpts={pts_factor}*PTS[v_out]"
            )
        else:
            filter_complex = (
                f"[0:v]scale=trunc(iw/2)*2:trunc(ih/2)*2{mirror_expr},"
                f"setpts={pts_factor}*PTS[v_out]"
            )

    has_audio = _video_has_audio(input_path)
    meta_args = ["-map_metadata", "-1"] if strip_metadata else []

    if has_watermark:
        cmd = [
            FFMPEG_EXE, "-y",
            "-i", input_path,
            "-i", watermark_path,
            "-filter_complex",
            f"{filter_complex};[1:v]scale=180:-1,format=rgba,colorchannelmixer=aa={watermark_opacity}[wm];[v_out][wm]overlay={wm_pos_str}[v_fin]",
            "-map", "[v_fin]",
        ]
    else:
        cmd = [
            FFMPEG_EXE, "-y",
            "-i", input_path,
            "-filter_complex", filter_complex,
            "-map", "[v_out]",
        ]

    if has_audio:
        cmd.extend(["-map", "0:a?"])
        if abs(atempo - 1.0) > 0.002:
            cmd.extend(["-af", f"atempo={atempo},equalizer=f=1000:t=q:w=1:g=0.3"])
        cmd.extend(["-c:a", "aac", "-b:a", "192k"])

    cmd.extend([
        *meta_args,
        *get_h264_encoder_args(crf=22, preset="ultrafast"),
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        output_path,
    ])

    if progress_callback:
        progress_callback(10.0, "Đang khởi tạo FFmpeg...")

    process = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True
    )

    if process.returncode != 0:
        err_msg = process.stderr[-300:] if process.stderr else "Lỗi không xác định khi render"
        raise Exception(f"FFmpeg thất bại: {err_msg}")

    if progress_callback:
        progress_callback(100.0, "Hoàn tất render")

    return output_path


def extract_audio_mp3(
    input_path: str,
    output_path: Optional[str] = None,
    bitrate: str = "320k",
    speed_factor: float = 1.0,
    strip_metadata: bool = True,
) -> str:
    """Tách âm thanh từ video sang định dạng MP3 chất lượng tùy chỉnh (320k/192k/128k)"""
    if not output_path:
        base = os.path.splitext(os.path.basename(input_path))[0]
        output_path = os.path.join(AUDIOS_DIR, f"{base}.mp3")

    br = bitrate if bitrate in ("320k", "192k", "128k") else "320k"
    spd = max(0.85, min(1.25, float(speed_factor or 1.0)))

    cmd = [FFMPEG_EXE, "-y", "-i", input_path, "-vn"]
    if abs(spd - 1.0) > 0.005:
        cmd.extend(["-af", f"atempo={round(spd, 4)}"])
    cmd.extend(["-c:a", "libmp3lame", "-b:a", br])
    if strip_metadata:
        cmd.extend(["-map_metadata", "-1"])
    cmd.append(output_path)

    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise Exception(f"FFmpeg lỗi tách MP3: {proc.stderr[-250:] if proc.stderr else ''}")
    return output_path


def remux_clean_video(input_path: str, output_path: str, strip_metadata: bool = True) -> str:
    """Xuất bản video sạch gốc đã xóa metadata/tags nhanh chóng không làm giảm nét"""
    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Không tìm thấy file nguồn: {input_path}")
    cmd = [FFMPEG_EXE, "-y", "-i", input_path, "-c", "copy"]
    if strip_metadata:
        cmd.extend(["-map_metadata", "-1"])
    cmd.extend(["-movflags", "+faststart", output_path])
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise Exception(f"FFmpeg lỗi xuất video sạch: {proc.stderr[-200:] if proc.stderr else ''}")
    return output_path


def compress_video(
    input_path: str,
    output_path: Optional[str] = None,
    crf: int = 28,
    target_height: int = 720,
    progress_callback: Optional[Callable[[float, str], None]] = None
) -> str:
    """
    Bộ nén video thông minh siêu nhẹ (Smart Video Compression):
    - Tối ưu cho thiết bị di động, chia sẻ qua Zalo, Messenger, Telegram
    - Giảm 50% - 75% dung lượng tệp tin mà vẫn giữ độ nét sắc sảo trên màn hình điện thoại
    - Hạn chế chiều cao tối đa target_height (mặc định 720p), H.264 CRF 28, preset faster, AAC 96k, +faststart
    """
    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Không tìm thấy file nguồn để nén: {input_path}")

    if not output_path:
        base = os.path.splitext(os.path.basename(input_path))[0]
        output_path = os.path.join(PROCESSED_DIR, f"compressed_{base}.mp4")

    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    # Co tỉ lệ nếu chiều cao > target_height, đảm bảo kích thước chẵn
    vf_filter = f"scale='if(gt(ih,{target_height}),-2,iw)':'if(gt(ih,{target_height}),{target_height},-2)'"

    cmd = [
        FFMPEG_EXE, "-y",
        "-i", input_path,
        "-vf", vf_filter,
        *get_h264_encoder_args(crf=crf, preset="faster"),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "96k",
        "-movflags", "+faststart",
        output_path
    ]

    if progress_callback:
        progress_callback(10.0, "Đang nén video...")

    process = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if process.returncode != 0:
        err_msg = process.stderr[-300:] if process.stderr else "Lỗi FFmpeg khi nén"
        raise Exception(f"Lỗi nén video: {err_msg}")

    if progress_callback:
        progress_callback(100.0, "Hoàn tất nén video")

    return output_path


def apply_custom_watermark(
    input_path: str,
    output_path: Optional[str] = None,
    watermark_type: str = "text",          # "text" | "image"
    watermark_text: str = "@PTH_Media",
    watermark_image_path: Optional[str] = None,
    position: str = "bottom_right",        # "top_left" | "top_right" | "bottom_left" | "bottom_right" | "center"
    opacity: float = 0.85,                 # 0.1 to 1.0
    font_size: int = 36,                   # 18 to 72
    font_color: str = "white",             # white, yellow, cyan, red, green, orange
    scale_factor: float = 0.20,            # 0.05 to 0.50 (cho logo ảnh)
    progress_callback: Optional[Callable[[float, str], None]] = None
) -> str:
    """
    BỘ ĐÓNG DẤU BẢN QUYỀN THƯƠNG HIỆU CHUYÊN NGHIỆP (Custom Watermark & Brand Overlay):
    - Đóng dấu chữ (Text Watermark): @tên_kênh, hotline, bio
    - Đóng dấu logo ảnh (PNG Watermark): logo thương hiệu trong suốt
    - Tùy chỉnh vị trí (4 góc / chính giữa), chỉnh độ mờ (Opacity) và kích thước
    - Tối ưu tốc độ cao: sao chép âm thanh (-c:a copy), encode video đa luồng veryfast
    """
    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Không tìm thấy file nguồn: {input_path}")

    if not output_path:
        base = os.path.splitext(os.path.basename(input_path))[0]
        output_path = os.path.join(PROCESSED_DIR, f"watermarked_{base}.mp4")

    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    if progress_callback:
        progress_callback(10.0, "Đang khởi tạo bộ đóng dấu bản quyền...")

    clamped_opacity = max(0.1, min(1.0, float(opacity)))

    # Tọa độ vị trí cho Text (drawtext)
    text_pos_map = {
        "top_left": "x=30:y=30",
        "top_right": "x=w-tw-30:y=30",
        "bottom_left": "x=30:y=h-th-30",
        "bottom_right": "x=w-tw-30:y=h-th-30",
        "center": "x=(w-tw)/2:y=(h-th)/2",
    }

    # Tọa độ vị trí cho Image (overlay)
    image_pos_map = {
        "top_left": "30:30",
        "top_right": "W-w-30:30",
        "bottom_left": "30:H-h-30",
        "bottom_right": "W-w-30:H-h-30",
        "center": "(W-w)/2:(H-h)/2",
    }

    cmd = [FFMPEG_EXE, "-y"]

    if watermark_type == "image":
        if watermark_image_path and os.path.exists(watermark_image_path):
            logo_file = watermark_image_path
        elif os.path.exists(CUSTOM_LOGO_PATH):
            logo_file = CUSTOM_LOGO_PATH
        else:
            logo_file = LOGO_PATH
        if not os.path.exists(logo_file):
            watermark_type = "text"

    if watermark_type == "image":
        pos_str = image_pos_map.get(position, "W-w-30:H-h-30")
        scale = max(0.05, min(0.60, float(scale_factor)))
        filter_str = (
            f"[1:v]format=rgba,colorchannelmixer=aa={clamped_opacity},"
            f"scale=iw*{scale}:-1[wm];"
            f"[0:v][wm]overlay={pos_str}"
        )
        cmd.extend([
            "-i", input_path,
            "-i", logo_file,
            "-filter_complex", filter_str,
            *get_h264_encoder_args(crf=22, preset="veryfast"),
            "-pix_fmt", "yuv420p",
            "-c:a", "copy",
            "-movflags", "+faststart",
            output_path
        ])
    else:
        safe_text = watermark_text.strip() or "@PTH_Media"
        escaped_text = safe_text.replace('\\', '\\\\').replace("'", "'\\\\''").replace(':', '\\:').replace('%', '\\%')
        pos_str = text_pos_map.get(position, "x=w-tw-30:y=h-th-30")
        font_sz = max(16, min(96, int(font_size)))
        color = font_color.lower() if font_color in ("white", "yellow", "cyan", "red", "green", "orange") else "white"

        vf = (
            f"drawtext=text='{escaped_text}':"
            f"fontsize={font_sz}:"
            f"fontcolor={color}@{clamped_opacity}:"
            f"{pos_str}:"
            f"shadowcolor=black@0.7:shadowx=2:shadowy=2:"
            f"box=1:boxcolor=black@0.3:boxborderw=6"
        )
        cmd.extend([
            "-i", input_path,
            "-vf", vf,
            *get_h264_encoder_args(crf=22, preset="veryfast"),
            "-pix_fmt", "yuv420p",
            "-c:a", "copy",
            "-movflags", "+faststart",
            output_path
        ])

    if progress_callback:
        progress_callback(35.0, "Đang đóng dấu và xuất video...")

    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        err = proc.stderr[-300:] if proc.stderr else "Lỗi FFmpeg khi đóng dấu"
        raise Exception(f"Lỗi đóng dấu bản quyền: {err}")

    if progress_callback:
        progress_callback(100.0, "Hoàn tất đóng dấu bản quyền")

    return output_path


def _probe_media_duration(file_path: str) -> float:
    """Đọc thời lượng chính xác (giây) của file audio hoặc video bằng ffprobe"""
    if not file_path or not os.path.exists(file_path):
        return 0.0
    try:
        out = subprocess.check_output(
            [
                FFPROBE_EXE, "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                file_path,
            ],
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).decode(errors="ignore").strip()
        val = float(out.splitlines()[0].strip()) if out else 0.0
        return val if val > 0 else 0.0
    except Exception:
        return 0.0


def package_photos_zip(photo_paths: List[str], zip_path: str) -> str:
    """Đóng gói toàn bộ ảnh gốc sắc nét vào một tệp .zip để tải về một lần"""
    valid = [p for p in photo_paths if p and os.path.exists(p)]
    if not valid:
        raise FileNotFoundError("Không có ảnh hợp lệ để đóng gói ZIP")
    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for idx, p in enumerate(valid, 1):
            ext = os.path.splitext(p)[1] or ".jpg"
            zf.write(p, arcname=f"anh_{idx:02d}{ext}")
    return zip_path


def _prepare_slideshow_frames(
    photo_paths: List[str],
    work_dir: str,
    resolution: str = "1080x1920",
) -> tuple[List[str], int, int]:
    """
    Chuẩn hóa danh sách ảnh đầu vào (sửa xoay EXIF, dựng nền mờ hoặc giữ tỉ lệ gốc nét chuẩn,
    kích thước chẵn đồng bộ) bằng Pillow, xử lý tiết kiệm RAM không giữ toàn bộ ảnh trong bộ nhớ.
    """
    from PIL import Image, ImageOps, ImageFilter

    valid_imgs = [p for p in photo_paths if p and os.path.exists(p)]
    if not valid_imgs:
        raise FileNotFoundError("Không có tệp ảnh nào để dựng video slideshow")

    if resolution == "1080x1920":
        canvas_w, canvas_h = 1080, 1920
    else:
        with Image.open(valid_imgs[0]) as im0:
            im0_t = ImageOps.exif_transpose(im0)
            w0, h0 = im0_t.size
            if im0_t is not im0:
                im0_t.close()
        scale = min(1920.0 / max(w0, h0), 1.0)
        canvas_w = max(320, int(round(w0 * scale)))
        canvas_h = max(320, int(round(h0 * scale)))
        canvas_w -= canvas_w % 2
        canvas_h -= canvas_h % 2

    out_frames: List[Optional[str]] = [None] * len(valid_imgs)

    def _compose_one(item):
        idx, src_path = item
        im = None
        canvas = None
        try:
            raw_im = Image.open(src_path)
            im = ImageOps.exif_transpose(raw_im).convert("RGB")
            if raw_im is not im:
                raw_im.close()
            iw, ih = im.size
            ratio_diff = abs((iw / max(1, ih)) - (canvas_w / max(1, canvas_h)))
            if ratio_diff < 0.03:
                canvas = im.resize((canvas_w, canvas_h), Image.LANCZOS)
            else:
                bg_scale = max(canvas_w / max(1, iw), canvas_h / max(1, ih))
                bg_w = int(round(iw * bg_scale))
                bg_h = int(round(ih * bg_scale))
                bg = im.resize((bg_w, bg_h), Image.BILINEAR)
                left = max(0, (bg_w - canvas_w) // 2)
                top = max(0, (bg_h - canvas_h) // 2)
                bg = bg.crop((left, top, left + canvas_w, top + canvas_h))
                small_bg = bg.resize((max(64, canvas_w // 6), max(64, canvas_h // 6)), Image.BILINEAR)
                bg.close()
                blurred = small_bg.filter(ImageFilter.GaussianBlur(radius=8))
                small_bg.close()
                canvas = blurred.resize((canvas_w, canvas_h), Image.BILINEAR)
                blurred.close()

                fg_scale = min(canvas_w / max(1, iw), canvas_h / max(1, ih))
                fg_w = max(2, int(round(iw * fg_scale)))
                fg_h = max(2, int(round(ih * fg_scale)))
                fg = im.resize((fg_w, fg_h), Image.LANCZOS)
                canvas.paste(fg, ((canvas_w - fg_w) // 2, (canvas_h - fg_h) // 2))
                fg.close()

            frame_path = os.path.join(work_dir, f"frame_{idx + 1:03d}.jpg")
            canvas.save(frame_path, format="JPEG", quality=92, optimize=True)
            out_frames[idx] = frame_path
        finally:
            for obj in (canvas, im):
                if obj is not None:
                    try:
                        obj.close()
                    except Exception:
                        pass

    if len(valid_imgs) > 1 and not _is_low_ram_cloud():
        with ThreadPoolExecutor(max_workers=min(2, len(valid_imgs))) as ex:
            list(ex.map(_compose_one, list(enumerate(valid_imgs))))
    else:
        for pair in enumerate(valid_imgs):
            _compose_one(pair)

    final_frames = [p for p in out_frames if p]
    return final_frames, canvas_w, canvas_h


def _run_ffmpeg_with_progress(
    cmd: List[str],
    total_dur_sec: float,
    progress_callback: Optional[Callable[[float, str], None]],
    pct_start: float,
    pct_end: float,
    msg_label: str,
    timeout: int = 180,
) -> tuple[int, str]:
    """Chạy FFmpeg an toàn (không deadlock stderr, cập nhật tiến độ liên tục theo out_time_us)."""
    full_cmd = list(cmd)
    # Chèn -progress pipe:1 -nostats ngay sau FFmpeg exe nếu chưa có
    if "-progress" not in full_cmd:
        full_cmd = [full_cmd[0], "-progress", "pipe:1", "-nostats", *full_cmd[1:]]

    err_file = tempfile.TemporaryFile(mode="w+b")
    proc = None
    timed_out = False

    def _kill_on_timeout():
        nonlocal timed_out
        timed_out = True
        try:
            if proc and proc.poll() is None:
                proc.kill()
        except Exception:
            pass

    timer = threading.Timer(timeout, _kill_on_timeout)
    timer.daemon = True
    try:
        proc = subprocess.Popen(
            full_cmd,
            stdout=subprocess.PIPE,
            stderr=err_file,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        timer.start()
        last_emit = 0.0
        dur = max(0.5, float(total_dur_sec or 1.0))
        if proc.stdout:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                    try:
                        us = int(line.split("=", 1)[1])
                        ratio = max(0.0, min(1.0, (us / 1_000_000.0) / dur))
                        now = time.time()
                        if progress_callback and (now - last_emit >= 0.45):
                            pct = pct_start + ratio * (pct_end - pct_start)
                            progress_callback(round(pct, 1), msg_label)
                            last_emit = now
                    except Exception:
                        pass
        rc = proc.wait()
        err_file.seek(0)
        err_tail = err_file.read()[-800:].decode("utf-8", errors="replace")
        if timed_out:
            return -1, f"FFmpeg vượt quá thời gian chờ ({timeout}s). {err_tail[-200:]}"
        return rc, err_tail
    finally:
        timer.cancel()
        try:
            err_file.close()
        except Exception:
            pass


def render_slideshow_video(
    photo_paths: List[str],
    output_path: str,
    audio_path: Optional[str] = None,
    timing_mode: str = "fit_music",       # fit_music | per_slide_loop | per_slide_trim
    sec_per_slide: float = 3.0,
    resolution: str = "1080x1920",        # 1080x1920 | original
    transition: str = "fade",             # fade | cut
    include_music: bool = True,
    live_video_paths: Optional[List[str]] = None,
    use_live: bool = False,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> str:
    """
    Dựng video MP4 mượt mà từ bài TikTok Video Ảnh / Carousel kèm trọn vẹn nhạc nền gốc.
    - Tối ưu RAM (< 70MB PeakRAM trên Cloud Render 512MB) bằng xử lý từng phân đoạn / giới hạn luồng.
    - Hỗ trợ bài 1 ảnh lẫn nhiều ảnh (tự chia đều thời lượng khớp 100% độ dài bài nhạc).
    - Hỗ trợ Live Photo động (khi bài có live_images và bật tùy chọn use_live).
    """
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    has_audio = bool(include_music and audio_path and os.path.exists(audio_path))
    audio_dur = _probe_media_duration(audio_path) if has_audio else 0.0
    if has_audio and audio_dur <= 0.1:
        audio_dur = max(6.0, len(photo_paths) * float(sec_per_slide or 3.0))

    timing = timing_mode if timing_mode in ("fit_music", "per_slide_loop", "per_slide_trim") else "fit_music"
    slide_sec = max(1.5, min(15.0, float(sec_per_slide or 3.0)))
    low_ram = _is_low_ram_cloud()
    enc_threads = "1" if low_ram else "2"
    x264_low = ["-x264-params", "rc-lookahead=2:sync-lookahead=0:ref=1:bframes=0"]

    work_dir = tempfile.mkdtemp(prefix="pth_slide_")
    try:
        with _FFMPEG_HEAVY_SEM:
            if progress_callback:
                progress_callback(10.0, "Đang chuẩn hóa khung hình ảnh...")

            # Tùy chọn dựng từ các đoạn Live Photo động (nếu bài có và user bật)
            valid_live = [lp for lp in (live_video_paths or []) if lp and os.path.exists(lp)]
            if use_live and valid_live:
                norm_clips: List[str] = []
                live_fps = 20 if low_ram else 30
                for idx, lp in enumerate(valid_live, 1):
                    nc = os.path.join(work_dir, f"live_{idx:03d}.mp4")
                    if resolution == "1080x1920":
                        vf = (
                            f"[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:4[bg];"
                            f"[0:v]scale=1080:1920:force_original_aspect_ratio=decrease[fg];"
                            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,fps={live_fps},format=yuv420p"
                        )
                    else:
                        vf = f"scale=trunc(iw/2)*2:trunc(ih/2)*2,fps={live_fps},format=yuv420p"
                    subprocess.run(
                        [
                            FFMPEG_EXE, "-y", "-threads", enc_threads, "-i", lp,
                            "-an", ("-filter_complex" if resolution == "1080x1920" else "-vf"), vf,
                            "-c:v", "libx264", "-preset", "ultrafast" if low_ram else "veryfast",
                            "-crf", "22", "-threads", enc_threads, *x264_low, "-pix_fmt", "yuv420p", nc,
                        ],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90,
                    )
                    if os.path.exists(nc) and os.path.getsize(nc) > 4000:
                        norm_clips.append(nc)

                if norm_clips:
                    total_clip_dur = sum(_probe_media_duration(c) or 3.0 for c in norm_clips)
                    loop_count = max(1, int((audio_dur // max(1.0, total_clip_dur)) + 2)) if (has_audio and timing != "per_slide_trim") else 1
                    concat_txt = os.path.join(work_dir, "live_concat.txt")
                    with open(concat_txt, "w", encoding="utf-8") as cf:
                        for _ in range(min(loop_count, 20)):
                            for c in norm_clips:
                                safe_c = c.replace("\\", "/").replace("'", "'\\''")
                                cf.write(f"file '{safe_c}'\n")

                    cmd_live = [FFMPEG_EXE, "-y", "-threads", enc_threads, "-f", "concat", "-safe", "0", "-i", concat_txt]
                    if has_audio:
                        cmd_live += ["-i", audio_path, "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "192k"]
                        if timing != "per_slide_trim" and audio_dur > 0.2:
                            cmd_live += ["-t", f"{audio_dur:.3f}"]
                        else:
                            cmd_live += ["-shortest"]
                    cmd_live += [
                        "-c:v", "libx264", "-preset", "ultrafast" if low_ram else "veryfast",
                        "-crf", "22", "-threads", enc_threads, *x264_low, "-pix_fmt", "yuv420p", "-movflags", "+faststart", output_path,
                    ]
                    rc_l, err_l = _run_ffmpeg_with_progress(
                        cmd_live, audio_dur or total_clip_dur, progress_callback, 30.0, 98.0, "Đang ghép video Live Photo...", timeout=180
                    )
                    if rc_l == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 10000:
                        if progress_callback:
                            progress_callback(100.0, "Hoàn tất video Live Photo")
                        return output_path

            # Dựng từ ảnh gốc độ nét tối đa
            frames, _, _ = _prepare_slideshow_frames(photo_paths, work_dir, resolution=resolution)
            n = len(frames)

            if progress_callback:
                progress_callback(25.0, f"Đang dựng video từ {n} ảnh + nhạc...")

            # Trường hợp 1 ảnh duy nhất: mã hóa siêu nhẹ RAM + siêu nhanh với -tune stillimage
            if n == 1:
                dur = audio_dur if (has_audio and timing in ("fit_music", "per_slide_loop")) else max(3.0, slide_sec)
                fps_one = "6" if low_ram else "15"
                cmd = [
                    FFMPEG_EXE, "-y", "-threads", enc_threads,
                    "-loop", "1", "-framerate", fps_one, "-i", frames[0],
                ]
                if has_audio:
                    cmd += ["-i", audio_path, "-c:a", "aac", "-b:a", "160k" if low_ram else "192k", "-t", f"{dur:.3f}"]
                else:
                    cmd += ["-t", f"{dur:.3f}"]
                cmd += [
                    "-c:v", "libx264", "-preset", "ultrafast" if low_ram else "veryfast", "-tune", "stillimage",
                    "-threads", enc_threads, *x264_low,
                    "-pix_fmt", "yuv420p", "-crf", "22", "-r", fps_one, "-movflags", "+faststart",
                    output_path,
                ]
                rc_1, err_1 = _run_ffmpeg_with_progress(
                    cmd, dur, progress_callback, 28.0, 98.0, "Đang ghép ảnh + nhạc thành Video...", timeout=180
                )
                if rc_1 != 0:
                    raise Exception(f"FFmpeg slideshow 1 ảnh thất bại: {err_1[-250:]}")
                if progress_callback:
                    progress_callback(100.0, "Hoàn tất")
                return output_path

            # Tính danh sách slide & thời lượng mỗi slide cho N >= 2 ảnh
            use_fade = (transition == "fade")
            if timing == "fit_music" and has_audio:
                xf = min(0.45, max(0.2, audio_dur / (n * 3.2))) if (not low_ram and use_fade and n <= 10) else 0.0
                per_d = max(1.0, (audio_dur + (n - 1) * xf) / n)
                seq_frames = list(frames)
                target_total = audio_dur
            elif timing == "per_slide_loop" and has_audio:
                per_d = slide_sec
                repeats = max(1, int(audio_dur // (n * per_d)) + 1)
                seq_frames = (frames * min(repeats, 8))[:30]
                xf = min(0.4, per_d * 0.25) if (not low_ram and use_fade and len(seq_frames) <= 10) else 0.0
                target_total = audio_dur
            else:
                per_d = slide_sec
                seq_frames = list(frames)
                xf = min(0.4, per_d * 0.25) if (not low_ram and use_fade and len(seq_frames) <= 10) else 0.0
                target_total = max(2.0, len(seq_frames) * per_d - max(0, len(seq_frames) - 1) * xf)

            m = len(seq_frames)
            rendered_ok = False

            # Nhánh A (Desktop PC đủ RAM): xfade mượt mà giới hạn 18fps + threads=2 tránh ngốn 1GB RAM
            if (not low_ram) and use_fade and 2 <= m <= 10 and xf >= 0.15:
                try:
                    cmd = [FFMPEG_EXE, "-y", "-threads", "2"]
                    for fp in seq_frames:
                        cmd += ["-loop", "1", "-framerate", "18", "-t", f"{per_d:.3f}", "-i", fp]
                    if has_audio:
                        cmd += ["-i", audio_path]

                    fc_parts = []
                    for idx in range(m):
                        fc_parts.append(f"[{idx}:v]fps=18,format=yuv420p,setsar=1[s{idx}]")

                    prev_lbl = "[s0]"
                    acc_offset = 0.0
                    for idx in range(1, m):
                        acc_offset += (per_d - xf)
                        out_lbl = "[v_out]" if idx == m - 1 else f"[xf{idx}]"
                        fc_parts.append(
                            f"{prev_lbl}[s{idx}]xfade=transition=fade:duration={xf:.3f}:offset={max(0.1, acc_offset):.3f}{out_lbl}"
                        )
                        prev_lbl = out_lbl

                    cmd += ["-filter_complex", ";".join(fc_parts), "-map", "[v_out]"]
                    if has_audio:
                        cmd += ["-map", f"{m}:a:0", "-c:a", "aac", "-b:a", "192k"]
                    if timing in ("fit_music", "per_slide_loop") and has_audio:
                        cmd += ["-t", f"{target_total:.3f}"]
                    else:
                        cmd += ["-shortest"] if has_audio else ["-t", f"{target_total:.3f}"]
                    cmd += [
                        "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", "-crf", "21",
                        "-threads", "2", *x264_low,
                        "-pix_fmt", "yuv420p", "-movflags", "+faststart", output_path,
                    ]
                    rc_xf, _ = _run_ffmpeg_with_progress(
                        cmd, target_total, progress_callback, 30.0, 96.0, f"Đang ghép {n} ảnh (Fade) + nhạc...", timeout=240
                    )
                    if rc_xf == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 10000:
                        rendered_ok = True
                except Exception:
                    rendered_ok = False

            # Nhánh B (Cloud RAM thấp <= 512MB như Render Free): dựng từng ảnh một (< 61MB PeakRAM) + -c:v copy siêu nhẹ!
            if (not rendered_ok) and low_ram and use_fade and 2 <= m <= 12:
                try:
                    seg_files: List[str] = []
                    slide_dur = (audio_dur / m) if (timing == "fit_music" and has_audio) else per_d
                    slide_dur = max(1.0, slide_dur)
                    fd = min(0.25, slide_dur * 0.14)
                    seg_ok = True
                    for idx, fp in enumerate(seq_frames):
                        seg_out = os.path.join(work_dir, f"seg_{idx:03d}.mp4")
                        # Thêm 0.12s đệm ở slide cuối để -t target_total cắt chuẩn khít độ dài nhạc
                        this_d = slide_dur + (0.15 if idx == m - 1 else 0.0)
                        f_chain = ["fps=8", "format=yuv420p", "setsar=1"]
                        if idx > 0 and fd >= 0.1:
                            f_chain.append(f"fade=t=in:st=0:d={fd:.2f}")
                        if idx < m - 1 and fd >= 0.1:
                            f_chain.append(f"fade=t=out:st={max(0.2, this_d - fd):.2f}:d={fd:.2f}")
                        cmd_s = [
                            FFMPEG_EXE, "-y", "-threads", "1",
                            "-loop", "1", "-framerate", "8", "-t", f"{this_d:.3f}", "-i", fp,
                            "-vf", ",".join(f_chain), "-an",
                            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
                            "-threads", "1", *x264_low, "-crf", "22", "-video_track_timescale", "10000",
                            seg_out,
                        ]
                        if progress_callback:
                            pct_seg = 28.0 + (idx / max(1, m)) * 58.0
                            progress_callback(round(pct_seg, 1), f"Đang dựng khung hình {idx + 1}/{m}...")
                        ps = subprocess.run(cmd_s, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
                        if ps.returncode != 0 or not os.path.exists(seg_out) or os.path.getsize(seg_out) < 2000:
                            seg_ok = False
                            break
                        seg_files.append(seg_out)

                    if seg_ok and len(seg_files) == m:
                        seg_txt = os.path.join(work_dir, "seg_list.txt")
                        with open(seg_txt, "w", encoding="utf-8") as sf:
                            for s in seg_files:
                                safe_s = s.replace("\\", "/").replace("'", "'\\''")
                                sf.write(f"file '{safe_s}'\n")
                        cmd_join = [FFMPEG_EXE, "-y", "-threads", "1", "-f", "concat", "-safe", "0", "-i", seg_txt]
                        if has_audio:
                            cmd_join += ["-i", audio_path, "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k"]
                            if timing in ("fit_music", "per_slide_loop"):
                                cmd_join += ["-t", f"{audio_dur:.3f}"]
                            else:
                                cmd_join += ["-shortest"]
                        else:
                            cmd_join += ["-c:v", "copy"]
                        cmd_join += ["-movflags", "+faststart", output_path]
                        if progress_callback:
                            progress_callback(90.0, "Đang ghép hoàn thiện Video + Nhạc...")
                        pj = subprocess.run(cmd_join, capture_output=True, text=True, timeout=120)
                        if pj.returncode == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 10000:
                            rendered_ok = True
                except Exception:
                    rendered_ok = False

            # Nhánh C (Fallback / Cut nhanh / Nhiều ảnh): concat demuxer siêu nhẹ RAM (< 56MB PeakRAM)
            if not rendered_ok:
                slide_durations = [per_d] * m
                if timing == "fit_music" and has_audio:
                    slide_durations = [max(1.0, audio_dur / m)] * m
                concat_txt = os.path.join(work_dir, "slides.txt")
                with open(concat_txt, "w", encoding="utf-8") as cf:
                    for fp, sd in zip(seq_frames, slide_durations):
                        safe_p = fp.replace("\\", "/").replace("'", "'\\''")
                        cf.write(f"file '{safe_p}'\n")
                        cf.write(f"duration {sd:.3f}\n")
                    safe_last = seq_frames[-1].replace("\\", "/").replace("'", "'\\''")
                    cf.write(f"file '{safe_last}'\n")

                fps_concat = "4" if low_ram else "12"
                cmd_c = [FFMPEG_EXE, "-y", "-threads", enc_threads, "-f", "concat", "-safe", "0", "-i", concat_txt]
                if has_audio:
                    cmd_c += ["-i", audio_path, "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "160k" if low_ram else "192k"]
                    if timing in ("fit_music", "per_slide_loop"):
                        cmd_c += ["-t", f"{audio_dur:.3f}"]
                    else:
                        cmd_c += ["-shortest"]
                else:
                    cmd_c += ["-t", f"{sum(slide_durations):.3f}"]
                cmd_c += [
                    "-r", fps_concat, "-c:v", "libx264", "-preset", "ultrafast" if low_ram else "veryfast",
                    "-tune", "stillimage", "-threads", enc_threads, *x264_low,
                    "-crf", "22", "-pix_fmt", "yuv420p", "-movflags", "+faststart", output_path,
                ]
                rc_c, err_c = _run_ffmpeg_with_progress(
                    cmd_c,
                    audio_dur if (has_audio and timing in ("fit_music", "per_slide_loop")) else sum(slide_durations),
                    progress_callback,
                    40.0,
                    98.0,
                    f"Đang ghép {n} ảnh + nhạc...",
                    timeout=180,
                )
                if rc_c != 0:
                    raise Exception(f"FFmpeg slideshow concat thất bại: {err_c[-250:]}")

            if progress_callback:
                progress_callback(100.0, "Hoàn tất video ảnh")
            return output_path
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


