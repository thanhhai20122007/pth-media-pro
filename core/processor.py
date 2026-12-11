import os
import subprocess
import time
from typing import Dict, Any, Optional, Callable
from core.config import (
    FFMPEG_EXE,
    FFPROBE_EXE,
    PROCESSED_DIR,
    AUDIOS_DIR,
    LOGO_PATH,
    CUSTOM_LOGO_PATH,
)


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
        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "0", "-crf", "22",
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
        "-c:v", "libx264",
        "-preset", "faster",
        "-crf", str(crf),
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
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "22",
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
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "22",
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


