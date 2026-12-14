import array
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import wave
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
from curl_cffi import requests as creq
from gtts import gTTS

from core.ai_key_manager import run_with_key_rotation
from core.config import (
    AUDIOS_DIR,
    FFMPEG_EXE,
    FFPROBE_EXE,
    PROCESSED_DIR,
    VIDEOS_DIR,
)
from core.processor import _video_has_audio, get_h264_encoder_args, get_video_info

# Cache mô hình Whisper cục bộ (fallback cuối cùng nếu không dùng API key)
_WHISPER_MODEL = None

_LANG_NAMES = {
    "vi": "Tiếng Việt",
    "en": "English",
    "zh": "Tiếng Trung (Chinese)",
    "ja": "Tiếng Nhật (Japanese)",
    "ko": "Tiếng Hàn (Korean)",
    "es": "Spanish",
    "th": "Thai",
}

_VOICE_MAP = {
    # persona -> {edge, gemini, elevenlabs, rate}
    "vi_female": {"edge": "vi-VN-HoaiMyNeural", "gemini": "Aoede", "eleven": "21m00Tcm4TlvDq8ikWAM", "rate": "+0%", "lang": "vi"},
    "female_north": {"edge": "vi-VN-HoaiMyNeural", "gemini": "Aoede", "eleven": "21m00Tcm4TlvDq8ikWAM", "rate": "+0%", "lang": "vi"},
    "vi_male": {"edge": "vi-VN-NamMinhNeural", "gemini": "Charon", "eleven": "pNInz6obpgDQGcFmaJgB", "rate": "+0%", "lang": "vi"},
    "male_north": {"edge": "vi-VN-NamMinhNeural", "gemini": "Charon", "eleven": "pNInz6obpgDQGcFmaJgB", "rate": "+0%", "lang": "vi"},
    "vi_sweet": {"edge": "vi-VN-HoaiMyNeural", "gemini": "Kore", "eleven": "EXAVITQu4vr4xnSDxMaL", "rate": "+6%", "lang": "vi"},
    "female_sweet": {"edge": "vi-VN-HoaiMyNeural", "gemini": "Kore", "eleven": "EXAVITQu4vr4xnSDxMaL", "rate": "+6%", "lang": "vi"},
    "vi_dynamic": {"edge": "vi-VN-NamMinhNeural", "gemini": "Puck", "eleven": "ErXwobaYiN019PkySvjV", "rate": "+8%", "lang": "vi"},
    "male_dynamic": {"edge": "vi-VN-NamMinhNeural", "gemini": "Puck", "eleven": "ErXwobaYiN019PkySvjV", "rate": "+8%", "lang": "vi"},
    "en_female": {"edge": "en-US-JennyNeural", "gemini": "Aoede", "eleven": "21m00Tcm4TlvDq8ikWAM", "rate": "+0%", "lang": "en"},
    "en_male": {"edge": "en-US-GuyNeural", "gemini": "Fenrir", "eleven": "pNInz6obpgDQGcFmaJgB", "rate": "+0%", "lang": "en"},
    "zh_female": {"edge": "zh-CN-XiaoxiaoNeural", "gemini": "Kore", "eleven": "21m00Tcm4TlvDq8ikWAM", "rate": "+0%", "lang": "zh-CN"},
    "ja_female": {"edge": "ja-JP-NanamiNeural", "gemini": "Aoede", "eleven": "21m00Tcm4TlvDq8ikWAM", "rate": "+0%", "lang": "ja"},
    "ko_female": {"edge": "ko-KR-SunHiNeural", "gemini": "Kore", "eleven": "21m00Tcm4TlvDq8ikWAM", "rate": "+0%", "lang": "ko"},
}


def get_whisper_model():
    """Tải và lưu trữ mô hình Whisper tiny nếu môi trường có cài sẵn"""
    global _WHISPER_MODEL
    if _WHISPER_MODEL is None:
        try:
            import whisper
            print("[AIEngine] Đang khởi động mô hình Whisper AI cục bộ...")
            _WHISPER_MODEL = whisper.load_model("tiny")
        except Exception:
            _WHISPER_MODEL = None
    return _WHISPER_MODEL


def detect_existing_subtitles(video_path: str) -> bool:
    """Kiểm tra xem video đã có sẵn luồng phụ đề (subtitle stream) hay chưa"""
    if not os.path.exists(video_path):
        return False
    cmd = [
        FFPROBE_EXE, "-v", "error", "-select_streams", "s",
        "-show_entries", "stream=index", "-of", "csv=p=0", video_path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return len(res.stdout.strip()) > 0
    except Exception:
        return False


def get_video_duration(video_path: str) -> float:
    """Lấy thời lượng video/audio bằng ffprobe"""
    cmd = [
        FFPROBE_EXE, "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", video_path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return float(res.stdout.strip())
    except Exception:
        return 60.0


def translate_text(text: str, source: str = "auto", target: str = "vi") -> str:
    """Dịch nhanh 1 đoạn văn bản: Ưu tiên Gemini/Groq -> Fallback MyMemory API"""
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    res = translate_segments_smart([{"start": 0.0, "end": 1.0, "text": cleaned}], target_lang=target, source_lang=source)
    if res and res[0].get("text"):
        return res[0]["text"]
    return _mymemory_translate(cleaned, source=source, target=target)


def _mymemory_translate(cleaned: str, source: str = "auto", target: str = "vi") -> str:
    try:
        url = "https://api.mymemory.translated.net/get"
        langpair = f"{source}|{target}" if source != "auto" else f"en|{target}"
        r = requests.get(url, params={"q": cleaned[:450], "langpair": langpair}, timeout=8)
        if r.status_code == 200:
            res_data = r.json()
            if "responseData" in res_data and "translatedText" in res_data["responseData"]:
                return res_data["responseData"]["translatedText"]
    except Exception:
        pass
    return cleaned


def _extract_audio_for_stt(video_path: str) -> str:
    """Trích xuất luồng âm thanh 16kHz mono siêu nhẹ (~2.4MB/10 phút) để gửi Groq/Gemini STT."""
    tmp_mp3 = tempfile.mktemp(prefix="stt_", suffix=".mp3")
    cmd = [
        FFMPEG_EXE, "-y", "-i", video_path, "-vn",
        "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "32k", tmp_mp3,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0 or not os.path.exists(tmp_mp3) or os.path.getsize(tmp_mp3) < 500:
        raise Exception("Video không có âm thanh hoặc không thể tách tiếng để nhận diện lời nói")
    return tmp_mp3


def transcribe_to_segments(video_path: str, source_lang: Optional[str] = None) -> Dict[str, Any]:
    """
    Nhận diện lời nói thành phụ đề có mốc thời gian chuẩn:
    1. Groq Whisper `whisper-large-v3-turbo` (Xoay vòng 7+ key, siêu tốc 1-3 giây)
    2. Gemini `gemini-3-flash-preview` Audio Transcription (Xoay vòng 9+ key)
    3. Whisper cục bộ (nếu có cài trên PC)
    """
    if not os.path.exists(video_path):
        raise FileNotFoundError(f"Không tìm thấy tệp video: {video_path}")

    tmp_mp3 = _extract_audio_for_stt(video_path)
    try:
        # Tầng 1: Groq Whisper Large-v3-Turbo
        try:
            def _call_groq_whisper(api_key: str):
                with open(tmp_mp3, "rb") as af:
                    data_form: Dict[str, Any] = {
                        "model": "whisper-large-v3-turbo",
                        "response_format": "verbose_json",
                        "timestamp_granularities[]": "segment",
                    }
                    if source_lang and source_lang not in ("auto", "keep"):
                        data_form["language"] = source_lang
                    r = requests.post(
                        "https://api.groq.com/openai/v1/audio/transcriptions",
                        headers={"Authorization": f"Bearer {api_key}"},
                        files={"file": ("audio.mp3", af, "audio/mpeg")},
                        data=data_form,
                        timeout=60,
                    )
                if r.status_code != 200:
                    raise Exception(f"HTTP {r.status_code}: {r.text[:160]}")
                return r.json()

            js = run_with_key_rotation("groq", _call_groq_whisper)
            raw_segs = js.get("segments") or []
            segs = [
                {
                    "start": round(float(s.get("start", 0.0)), 2),
                    "end": round(float(s.get("end", s.get("start", 0.0) + 2.0)), 2),
                    "text": str(s.get("text") or "").strip(),
                }
                for s in raw_segs
                if str(s.get("text") or "").strip()
            ]
            if not segs and js.get("text"):
                dur = get_video_duration(video_path)
                segs = [{"start": 0.2, "end": max(2.5, dur - 0.2), "text": js["text"].strip()}]
            if segs:
                return {
                    "segments": segs,
                    "language": js.get("language") or "auto",
                    "engine": "groq_whisper_v3_turbo",
                }
        except Exception as gq_err:
            print(f"[AIEngine] Groq Whisper bỏ qua ({gq_err})")

        # Tầng 2: Gemini Audio Transcription
        try:
            mp3_size = os.path.getsize(tmp_mp3)
            if mp3_size <= 14 * 1024 * 1024:
                with open(tmp_mp3, "rb") as af:
                    b64_aud = base64.b64encode(af.read()).decode("ascii")

                def _call_gem_stt(api_key: str):
                    prompt = (
                        "Transcribe every spoken sentence in this audio accurately with start and end timestamps in seconds. "
                        "Return ONLY valid JSON matching: "
                        '{"language":"iso_code","segments":[{"start":0.0,"end":2.5,"text":"spoken sentence"}]}'
                    )
                    payload = {
                        "contents": [{
                            "parts": [
                                {"inlineData": {"mimeType": "audio/mp3", "data": b64_aud}},
                                {"text": prompt},
                            ]
                        }],
                        "generationConfig": {"responseMimeType": "application/json"},
                    }
                    r = creq.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent?key={api_key}",
                        json=payload,
                        impersonate="chrome124",
                        timeout=60,
                    )
                    if r.status_code != 200:
                        raise Exception(f"HTTP {r.status_code}: {r.text[:160]}")
                    txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                    return json.loads(txt)

                js = run_with_key_rotation("gemini", _call_gem_stt)
                segs = [
                    {
                        "start": round(float(s.get("start", 0.0)), 2),
                        "end": round(float(s.get("end", 2.0)), 2),
                        "text": str(s.get("text") or "").strip(),
                    }
                    for s in (js.get("segments") or [])
                    if str(s.get("text") or "").strip()
                ]
                if segs:
                    return {
                        "segments": segs,
                        "language": js.get("language") or "auto",
                        "engine": "gemini_3_flash_audio",
                    }
        except Exception as gem_err:
            print(f"[AIEngine] Gemini STT bỏ qua ({gem_err})")

        # Tầng 3: Local Whisper fallback
        model = get_whisper_model()
        if model is not None:
            result = model.transcribe(video_path, task="transcribe")
            segs = [
                {
                    "start": round(float(s["start"]), 2),
                    "end": round(float(s["end"]), 2),
                    "text": s["text"].strip(),
                }
                for s in (result.get("segments") or [])
                if (s.get("text") or "").strip()
            ]
            if segs:
                return {"segments": segs, "language": result.get("language", "auto"), "engine": "local_whisper"}

        raise Exception("Không nhận diện được lời nói (hãy kiểm tra API Key Groq/Gemini trong Cài Đặt)")
    finally:
        if os.path.exists(tmp_mp3):
            try:
                os.remove(tmp_mp3)
            except Exception:
                pass


def _strip_json_fences(txt: str) -> str:
    s = (txt or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
        s = re.sub(r"\n?```$", "", s)
    return s.strip()


def translate_segments_smart(
    segments: List[Dict[str, Any]],
    target_lang: str = "vi",
    source_lang: str = "auto",
) -> List[Dict[str, Any]]:
    """
    Dịch cả ngữ cảnh phụ đề đồng bộ xưng hô:
    1. Gemini 3 Flash / Flash-Lite (xoay vòng nhiều key)
    2. Groq Qwen3.8 / GPT-OSS-120B (xoay vòng nhiều key)
    3. Fallback MyMemory
    """
    if not segments or target_lang in ("", "keep", "orig"):
        return [dict(s) for s in segments]

    lang_label = _LANG_NAMES.get(target_lang, target_lang)
    out_segs = [dict(s) for s in segments]
    batch_size = 50

    for start_i in range(0, len(out_segs), batch_size):
        chunk = out_segs[start_i : start_i + batch_size]
        items = [{"i": idx, "t": c.get("text", "")} for idx, c in enumerate(chunk)]
        prompt = (
            f"Bạn là biên dịch viên phim/video chuyên nghiệp. Hãy dịch toàn bộ các câu phụ đề JSON sau sang {lang_label} "
            f"sao cho tự nhiên, thoát ý, ngắn gọn khớp nhịp đọc video và thống nhất đại từ xưng hô xuyên suốt.\n"
            f"Chỉ trả về đúng JSON array gồm object có khóa `i` (nguyên gốc) và `t` (câu đã dịch), không thêm giải thích:\n"
            f"{json.dumps(items, ensure_ascii=False)}"
        )

        translated_map: Dict[int, str] = {}

        # Tier 1: Gemini
        try:
            def _gem_tr(api_key: str):
                for model_id in ("gemini-3-flash-preview", "gemini-flash-lite-latest"):
                    r = creq.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent?key={api_key}",
                        json={
                            "contents": [{"parts": [{"text": prompt}]}],
                            "generationConfig": {"responseMimeType": "application/json"},
                        },
                        impersonate="chrome124",
                        timeout=35,
                    )
                    if r.status_code == 200:
                        raw = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                        return json.loads(_strip_json_fences(raw))
                    if r.status_code in (429, 401, 403):
                        raise Exception(f"HTTP {r.status_code}: {r.text[:120]}")
                raise Exception("Gemini batch dịch không khả dụng")

            arr = run_with_key_rotation("gemini", _gem_tr)
            if isinstance(arr, list):
                for row in arr:
                    if isinstance(row, dict) and "i" in row and "t" in row:
                        translated_map[int(row["i"])] = str(row["t"]).strip()
        except Exception as gem_e:
            print(f"[AIEngine] Gemini dịch chuyển sang Groq ({gem_e})")

        # Tier 2: Groq LLM
        if len(translated_map) < len(chunk):
            try:
                def _groq_tr(api_key: str):
                    for model_id in ("qwen/qwen3.8-27b", "openai/gpt-oss-120b"):
                        r = creq.post(
                            "https://api.groq.com/openai/v1/chat/completions",
                            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                            json={
                                "model": model_id,
                                "messages": [
                                    {"role": "system", "content": "Return ONLY valid JSON array of {\"i\": index, \"t\": translated_text}."},
                                    {"role": "user", "content": prompt},
                                ],
                                "temperature": 0.2,
                            },
                            impersonate="chrome124",
                            timeout=35,
                        )
                        if r.status_code == 200:
                            content = r.json()["choices"][0]["message"]["content"]
                            content = re.sub(r"<think>[\s\S]*?</think>", "", content).strip()
                            return json.loads(_strip_json_fences(content))
                        if r.status_code in (429, 401, 403):
                            raise Exception(f"HTTP {r.status_code}: {r.text[:120]}")
                    raise Exception("Groq LLM dịch không thành công")

                arr = run_with_key_rotation("groq", _groq_tr)
                if isinstance(arr, list):
                    for row in arr:
                        if isinstance(row, dict) and "i" in row and "t" in row:
                            translated_map[int(row["i"])] = str(row["t"]).strip()
            except Exception as gq_e:
                print(f"[AIEngine] Groq dịch chuyển sang MyMemory ({gq_e})")

        # Apply + MyMemory fallback cho câu còn thiếu
        for idx, c in enumerate(chunk):
            if idx in translated_map and translated_map[idx]:
                c["text"] = translated_map[idx]
            else:
                c["text"] = _mymemory_translate(c.get("text", ""), source=source_lang, target=target_lang)

    return out_segs


def format_srt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(float(seconds) * 1000)))
    hrs = ms_total // 3600000
    mins = (ms_total % 3600000) // 60000
    secs = (ms_total % 60000) // 1000
    ms = ms_total % 1000
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def _parse_srt_ts(ts_str: str) -> float:
    m = re.match(r"(\d+):(\d+):(\d+)[,.](\d+)", ts_str.strip())
    if not m:
        return 0.0
    h, mn, s, ms = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4).ljust(3, "0")[:3])
    return h * 3600.0 + mn * 60.0 + s + ms / 1000.0


def segments_to_srt(segments: List[Dict[str, Any]]) -> str:
    blocks = []
    for idx, seg in enumerate(segments, 1):
        txt = str(seg.get("text") or "").strip()
        if not txt:
            continue
        st = format_srt_timestamp(seg.get("start", 0.0))
        en = format_srt_timestamp(max(float(seg.get("start", 0.0)) + 0.3, float(seg.get("end", 1.0))))
        blocks.append(f"{idx}\n{st} --> {en}\n{txt}")
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def parse_srt_text(srt_text: str) -> List[Dict[str, Any]]:
    segments: List[Dict[str, Any]] = []
    raw_blocks = re.split(r"\r?\n\s*\r?\n", (srt_text or "").strip())
    for blk in raw_blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if not lines:
            continue
        ts_idx = 0 if "-->" in lines[0] else (1 if len(lines) > 1 and "-->" in lines[1] else -1)
        if ts_idx < 0:
            continue
        parts = lines[ts_idx].split("-->")
        if len(parts) != 2:
            continue
        st = _parse_srt_ts(parts[0])
        en = _parse_srt_ts(parts[1])
        txt = " ".join(lines[ts_idx + 1 :]).strip()
        if txt:
            segments.append({"start": st, "end": max(st + 0.3, en), "text": txt})
    return segments


def format_ass_timestamp(seconds: float) -> str:
    """Chuyển đổi giây sang định dạng thời gian ASS: H:MM:SS.cs"""
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    cs = int(round((seconds - int(seconds)) * 100))
    if cs >= 100:
        cs = 99
    return f"{hrs}:{mins:02d}:{secs:02d}.{cs:02d}"


def create_ass_subtitles(
    segments: List[Dict[str, Any]],
    output_path: str,
    style_preset: str = "capcut_yellow",
    position: str = "bottom",
) -> str:
    """Tạo tệp phụ đề .ASS đẹp chuẩn TikTok / CapCut hỗ trợ tiếng Việt Unicode đầy đủ"""
    if style_preset == "capcut_yellow":
        primary = "&H0000FFFF"
        outline = "&H00000000"
        shadow = "&H80000000"
        fontsize = "48"
    elif style_preset == "neon_green":
        primary = "&H0000FF00"
        outline = "&H00000000"
        shadow = "&H80000000"
        fontsize = "48"
    elif style_preset == "box_black":
        primary = "&H00FFFFFF"
        outline = "&H00000000"
        shadow = "&HC0000000"
        fontsize = "44"
    else:
        primary = "&H00FFFFFF"
        outline = "&H00000000"
        shadow = "&H80000000"
        fontsize = "46"

    alignment = "2"
    margin_v = "125"
    if position == "center":
        alignment = "5"
        margin_v = "0"
    elif position == "top":
        alignment = "8"
        margin_v = "110"

    border_style = "3" if style_preset == "box_black" else "1"

    ass_header = f"""[Script Info]
Title: PTH Media Pro AI Captions
ScriptType: v4.00+
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.601
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: CapCutStyle,Arial,{fontsize},{primary},&H000000FF,{outline},{shadow},-1,0,0,0,100,100,0,0,{border_style},3.5,2,{alignment},45,45,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    dialogues = []
    for seg in segments:
        start_str = format_ass_timestamp(seg.get("start", 0.0))
        end_str = format_ass_timestamp(seg.get("end", 0.0))
        txt = str(seg.get("text") or "").replace("\n", "\\N").strip()
        if txt:
            dialogues.append(f"Dialogue: 0,{start_str},{end_str},CapCutStyle,,0,0,0,,{txt}")

    full_content = ass_header + "\n".join(dialogues) + "\n"
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(full_content)
    return output_path


def apply_video_blur_and_subs(
    video_path: str,
    output_path: str,
    segments: Optional[List[Dict[str, Any]]] = None,
    srt_text: Optional[str] = None,
    blur_rect: Optional[Dict[str, Any]] = None,
    style_preset: str = "capcut_yellow",
    position: str = "bottom",
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> str:
    """
    Che vùng chữ cứng / logo cũ trên Video (Mờ Blur / Pixelate / Hộp đen)
    và/hoặc đốt phụ đề .ASS mới chuẩn CapCut bằng GPU hoặc CPU đa luồng!
    """
    if not os.path.exists(video_path):
        raise FileNotFoundError(f"Không tìm thấy video: {video_path}")

    segs = parse_srt_text(srt_text) if (srt_text and srt_text.strip()) else (segments or [])
    has_blur = bool(blur_rect and float(blur_rect.get("w", 0)) > 0.01 and float(blur_rect.get("h", 0)) > 0.01)

    if not segs and not has_blur:
        raise ValueError("Cần ít nhất phụ đề SRT hoặc vùng che chữ/logo để render video")

    ass_temp = None
    if segs:
        ass_temp = os.path.join(PROCESSED_DIR, f"temp_{int(time.time()*1000)}.ass")
        create_ass_subtitles(segs, ass_temp, style_preset=style_preset, position=position)
        rel_ass = os.path.relpath(ass_temp).replace("\\", "/").replace(":", "\\:")

    try:
        if progress_callback:
            progress_callback(60.0, "Đang xử lý che chữ & đốt phụ đề...")

        filter_chain = ""
        use_complex = False

        if has_blur:
            info = get_video_info(video_path)
            vw = max(64, int(info.get("width") or 1080))
            vh = max(64, int(info.get("height") or 1920))
            bx = float(blur_rect.get("x", 0.0))
            by = float(blur_rect.get("y", 0.78))
            bw = float(blur_rect.get("w", 0.9))
            bh = float(blur_rect.get("h", 0.16))
            bstyle = str(blur_rect.get("style") or "blur").lower()

            px = max(0, min(vw - 16, int(round(bx * vw))))
            py = max(0, min(vh - 16, int(round(by * vh))))
            pw = max(16, min(vw - px, int(round(bw * vw))))
            ph = max(16, min(vh - py, int(round(bh * vh))))
            pw -= pw % 2
            ph -= ph % 2
            px -= px % 2
            py -= py % 2

            if bstyle == "black":
                blur_expr = f"[0:v]drawbox=x={px}:y={py}:w={pw}:h={ph}:color=black@0.92:t=fill"
                if ass_temp:
                    blur_expr += f",subtitles='{rel_ass}'"
                blur_expr += "[v_out]"
                filter_chain = blur_expr
                use_complex = True
            elif bstyle == "pixelate":
                sw = max(4, pw // 14)
                sh = max(4, ph // 14)
                sub_tail = f",subtitles='{rel_ass}'" if ass_temp else ""
                filter_chain = (
                    f"[0:v]split[base][sub];"
                    f"[sub]crop={pw}:{ph}:{px}:{py},scale={sw}:{sh},scale={pw}:{ph}:flags=neighbor[bx];"
                    f"[base][bx]overlay={px}:{py}{sub_tail}[v_out]"
                )
                use_complex = True
            else:
                rad = max(2, min(18, pw // 4, ph // 4))
                sub_tail = f",subtitles='{rel_ass}'" if ass_temp else ""
                filter_chain = (
                    f"[0:v]split[base][sub];"
                    f"[sub]crop={pw}:{ph}:{px}:{py},boxblur={rad}:3[bx];"
                    f"[base][bx]overlay={px}:{py}{sub_tail}[v_out]"
                )
                use_complex = True
        else:
            filter_chain = f"subtitles='{rel_ass}'"
            use_complex = False

        cmd = [FFMPEG_EXE, "-y", "-i", video_path]
        if use_complex:
            cmd.extend(["-filter_complex", filter_chain, "-map", "[v_out]", "-map", "0:a?"])
        else:
            cmd.extend(["-vf", filter_chain])

        cmd.extend([
            *get_h264_encoder_args(crf=21, preset="veryfast"),
            "-pix_fmt", "yuv420p",
            "-c:a", "copy",
            "-movflags", "+faststart",
            output_path,
        ])

        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode != 0:
            err = p.stderr[-300:] if p.stderr else "Lỗi FFmpeg khi render phụ đề/che chữ"
            raise Exception(f"Lỗi render video phụ đề: {err}")

        if progress_callback:
            progress_callback(100.0, "Hoàn tất!")
        return output_path
    finally:
        if ass_temp and os.path.exists(ass_temp):
            try:
                os.remove(ass_temp)
            except Exception:
                pass


def apply_ai_autocaptions(
    video_path: str,
    output_path: Optional[str] = None,
    style_preset: str = "capcut_yellow",
    position: str = "bottom",
    skip_if_exists: bool = True,
    target_lang: str = "keep",
    srt_text: Optional[str] = None,
    blur_rect: Optional[Dict[str, Any]] = None,
    task_id: Optional[int] = None,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> str:
    """
    TÍNH NĂNG 1: TỰ ĐỘNG TẠO / DỊCH PHỤ ĐỀ CAPCUT + TÙY CHỌN CHE CHỮ CỨNG
    - Dùng Groq Whisper / Gemini Audio nhận diện lời nói chuẩn từng câu
    - Tùy chọn dịch sang Tiếng Việt/Anh/Nhật/Hàn hoặc dùng bản SRT đã sửa tay
    - Hỗ trợ che chữ/logo cũ bằng vùng Blur Box trước khi đốt chữ mới
    """
    if not os.path.exists(video_path):
        raise FileNotFoundError(f"Không tìm thấy video: {video_path}")

    has_blur = bool(blur_rect and float(blur_rect.get("w", 0)) > 0.01 and float(blur_rect.get("h", 0)) > 0.01)
    if skip_if_exists and not srt_text and not has_blur and detect_existing_subtitles(video_path):
        return video_path

    if not output_path:
        base = os.path.splitext(os.path.basename(video_path))[0]
        output_path = os.path.join(PROCESSED_DIR, f"captioned_{base}.mp4")

    segs: List[Dict[str, Any]] = []
    if srt_text and srt_text.strip():
        segs = parse_srt_text(srt_text)
    elif not (has_blur and target_lang == "none"):
        if progress_callback:
            progress_callback(20.0, "AI đang nhận diện giọng nói tạo SRT...")
        st_res = transcribe_to_segments(video_path)
        segs = st_res["segments"]
        src_lang = st_res.get("language", "auto")
        if target_lang and target_lang not in ("keep", "orig", "none") and src_lang != target_lang:
            if progress_callback:
                progress_callback(45.0, f"AI đang dịch phụ đề sang {target_lang}...")
            segs = translate_segments_smart(segs, target_lang=target_lang, source_lang=src_lang)

    if segs and task_id:
        srt_path = os.path.join(PROCESSED_DIR, f"subs_{task_id}.srt")
        with open(srt_path, "w", encoding="utf-8") as sf:
            sf.write(segments_to_srt(segs))

    return apply_video_blur_and_subs(
        video_path=video_path,
        output_path=output_path,
        segments=segs,
        blur_rect=blur_rect,
        style_preset=style_preset,
        position=position,
        progress_callback=progress_callback,
    )


def _edge_tts_save_sync(text: str, voice: str, out_path: str, rate: str = "+0%") -> None:
    import asyncio
    import edge_tts

    async def _run():
        comm = edge_tts.Communicate(text=text, voice=voice, rate=rate)
        await asyncio.wait_for(comm.save(out_path), timeout=16.0)

    # Luôn chạy trong luồng phụ có event loop riêng và thoát an toàn không treo shutdown
    ex = ThreadPoolExecutor(max_workers=1)
    try:
        fut = ex.submit(lambda: asyncio.run(_run()))
        fut.result(timeout=20)
    finally:
        ex.shutdown(wait=False, cancel_futures=True)


def _gemini_tts_save(text: str, voice_name: str, out_mp3_path: str) -> None:
    tmp_pcm = tempfile.mktemp(prefix="gtts_", suffix=".pcm")
    try:
        def _call(api_key: str):
            payload = {
                "contents": [{"parts": [{"text": text}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_name}}
                    },
                },
            }
            r = creq.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-preview-tts:generateContent?key={api_key}",
                json=payload,
                impersonate="chrome124",
                timeout=45,
            )
            if r.status_code != 200:
                raise Exception(f"HTTP {r.status_code}: {r.text[:160]}")
            parts = r.json()["candidates"][0]["content"]["parts"]
            for pt in parts:
                if "inlineData" in pt and pt["inlineData"].get("data"):
                    return base64.b64decode(pt["inlineData"]["data"])
            raise Exception("Gemini TTS không trả dữ liệu âm thanh")

        pcm_bytes = run_with_key_rotation("gemini", _call)
        with open(tmp_pcm, "wb") as pf:
            pf.write(pcm_bytes)
        subprocess.run(
            [FFMPEG_EXE, "-y", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", tmp_pcm, "-c:a", "libmp3lame", "-b:a", "192k", out_mp3_path],
            capture_output=True,
            check=True,
            timeout=30,
        )
    finally:
        if os.path.exists(tmp_pcm):
            try:
                os.remove(tmp_pcm)
            except Exception:
                pass


def _elevenlabs_tts_save(text: str, voice_id: str, out_mp3_path: str) -> None:
    def _call(api_key: str):
        r = creq.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}",
            headers={"xi-api-key": api_key, "Accept": "audio/mpeg", "Content-Type": "application/json"},
            json={"text": text, "model_id": "eleven_multilingual_v2"},
            impersonate="chrome124",
            timeout=45,
        )
        if r.status_code != 200:
            raise Exception(f"HTTP {r.status_code}: {r.text[:160]}")
        return r.content

    audio_bytes = run_with_key_rotation("elevenlabs", _call)
    with open(out_mp3_path, "wb") as f:
        f.write(audio_bytes)


def synthesize_tts_audio(
    text: str,
    out_mp3_path: str,
    voice_engine: str = "auto",
    voice_id: str = "vi_female",
    target_lang: str = "vi",
) -> str:
    """Tổng hợp giọng đọc tự nhiên với 4 tầng: Edge-TTS -> Gemini 2.5 Studio TTS -> ElevenLabs -> gTTS."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("Nội dung cần đọc bị rỗng")

    os.makedirs(os.path.dirname(out_mp3_path), exist_ok=True)
    prof = _VOICE_MAP.get(voice_id, _VOICE_MAP["vi_female"])

    # Điều chỉnh giọng Edge nếu dịch sang ngôn ngữ khác
    edge_voice = prof["edge"]
    if target_lang == "en" and not voice_id.startswith("en_"):
        edge_voice = "en-US-GuyNeural" if "male" in voice_id else "en-US-JennyNeural"
    elif target_lang == "zh" and not voice_id.startswith("zh_"):
        edge_voice = "zh-CN-YunxiNeural" if "male" in voice_id else "zh-CN-XiaoxiaoNeural"
    elif target_lang == "ja" and not voice_id.startswith("ja_"):
        edge_voice = "ja-JP-KeitaNeural" if "male" in voice_id else "ja-JP-NanamiNeural"
    elif target_lang == "ko" and not voice_id.startswith("ko_"):
        edge_voice = "ko-KR-InJoonNeural" if "male" in voice_id else "ko-KR-SunHiNeural"

    if voice_engine == "gemini_tts":
        order = ("gemini_tts", "edge_tts", "elevenlabs", "gtts")
    elif voice_engine == "elevenlabs":
        order = ("elevenlabs", "edge_tts", "gemini_tts", "gtts")
    elif voice_engine == "gtts":
        order = ("gtts",)
    else:
        order = ("edge_tts", "gemini_tts", "elevenlabs", "gtts")

    last_err = None
    for eng in order:
        try:
            if eng == "edge_tts":
                _edge_tts_save_sync(cleaned, edge_voice, out_mp3_path, rate=prof["rate"])
            elif eng == "gemini_tts":
                _gemini_tts_save(cleaned, prof["gemini"], out_mp3_path)
            elif eng == "elevenlabs":
                _elevenlabs_tts_save(cleaned, prof["eleven"], out_mp3_path)
            else:
                gtts_lang = "zh-CN" if target_lang == "zh" else (target_lang if len(target_lang) == 2 else "vi")
                gTTS(text=cleaned, lang=gtts_lang).save(out_mp3_path)

            if os.path.exists(out_mp3_path) and os.path.getsize(out_mp3_path) > 400:
                return eng
        except Exception as e:
            last_err = e
            continue

    raise Exception(f"Lỗi tạo giọng đọc AI: {last_err}")


def _decode_mp3_to_24k_pcm(audio_path: str, speed_up: float = 1.0) -> bytes:
    cmd = [FFMPEG_EXE, "-v", "error", "-i", audio_path]
    if speed_up > 1.02:
        cmd.extend(["-af", f"atempo={min(1.38, round(speed_up, 3))}"])
    cmd.extend(["-f", "s16le", "-ar", "24000", "-ac", "1", "-"])
    return subprocess.check_output(cmd, timeout=30)


def apply_ai_voiceover_dubbing(
    video_path: str,
    output_path: Optional[str] = None,
    voice_type: str = "vi_female",
    voice_engine: str = "auto",
    target_lang: str = "vi",
    bg_volume: float = 0.18,
    srt_text: Optional[str] = None,
    blur_rect: Optional[Dict[str, Any]] = None,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> str:
    """
    TÍNH NĂNG 2: AI LỒNG TIẾNG NEURAL ĐỒNG BỘ TIMELINE + TỰ GIẢM NHẠC NỀN (AUTO DUCKING)
    - Nhận diện lời nói chuẩn xác bằng Groq Whisper / Gemini
    - Dịch ngữ cảnh sang Tiếng Việt / Anh / Trung / Nhật / Hàn
    - Đọc từng câu bằng Edge-TTS / Gemini 2.5 Studio TTS / ElevenLabs khớp đúng timestamp video!
    """
    if not os.path.exists(video_path):
        raise FileNotFoundError(f"Không tìm thấy video: {video_path}")

    if not output_path:
        base = os.path.splitext(os.path.basename(video_path))[0]
        output_path = os.path.join(PROCESSED_DIR, f"dubbed_{base}.mp4")

    total_dur = max(2.0, get_video_duration(video_path))

    if progress_callback:
        progress_callback(15.0, "Đang phiên âm & căn thời gian lời thoại...")

    if srt_text and srt_text.strip():
        segs = parse_srt_text(srt_text)
    else:
        st_res = transcribe_to_segments(video_path)
        segs = st_res["segments"]
        src_lang = st_res.get("language", "auto")
        if target_lang not in ("keep", "orig", "") and src_lang != target_lang:
            if progress_callback:
                progress_callback(35.0, f"AI đang dịch lời thoại sang {target_lang}...")
            segs = translate_segments_smart(segs, target_lang=target_lang, source_lang=src_lang)

    if not segs:
        raise Exception("Không tìm thấy lời thoại để lồng tiếng")

    # Gộp bớt nếu quá >40 câu ngắn để tổng hợp nhanh & mượt
    if len(segs) > 40:
        merged = []
        for s in segs:
            if merged and len(merged[-1]["text"]) + len(s["text"]) < 140 and (s["start"] - merged[-1]["end"]) < 0.7:
                merged[-1]["end"] = s["end"]
                merged[-1]["text"] = merged[-1]["text"] + " " + s["text"]
            else:
                merged.append(dict(s))
        segs = merged

    if progress_callback:
        progress_callback(55.0, f"Đang tạo {len(segs)} đoạn giọng đọc AI ({voice_engine})...")

    work_dir = tempfile.mkdtemp(prefix="pth_dub_")
    timeline_wav = os.path.join(work_dir, "voice_timeline.wav")

    try:
        # Tạo âm thanh cho từng câu song song
        def _synth_cue(item: Tuple[int, Dict[str, Any]]) -> Tuple[int, Optional[str]]:
            idx, seg = item
            clip_mp3 = os.path.join(work_dir, f"cue_{idx:03d}.mp3")
            try:
                synthesize_tts_audio(seg["text"], clip_mp3, voice_engine=voice_engine, voice_id=voice_type, target_lang=target_lang)
                return idx, clip_mp3
            except Exception as ce:
                print(f"[AIEngine] Bỏ qua câu #{idx}: {ce}")
                return idx, None

        with ThreadPoolExecutor(max_workers=min(4, max(1, len(segs)))) as ex:
            clip_res = list(ex.map(_synth_cue, list(enumerate(segs))))
        clip_res.sort(key=lambda x: x[0])

        # Ghép toàn bộ các câu vào mảng PCM 24kHz chính xác theo mốc thời gian
        sr = 24000
        total_samples = int((total_dur + 2.0) * sr)
        mix_buf = array.array("h", [0]) * total_samples

        for idx, clip_path in clip_res:
            if not clip_path or not os.path.exists(clip_path):
                continue
            seg = segs[idx]
            st_sec = max(0.0, float(seg.get("start", 0.0)))
            next_st = float(segs[idx + 1]["start"]) if (idx + 1 < len(segs)) else total_dur
            avail_dur = max(1.0, next_st - st_sec)
            clip_dur = get_video_duration(clip_path)
            spd = (clip_dur / avail_dur) if (clip_dur > avail_dur * 1.05) else 1.0
            pcm_raw = _decode_mp3_to_24k_pcm(clip_path, speed_up=spd)
            cue_arr = array.array("h")
            cue_arr.frombytes(pcm_raw)

            offset = int(st_sec * sr)
            if offset + len(cue_arr) > total_samples:
                # Mở rộng nhẹ buffer nếu câu cuối nhích hơn tổng thời lượng 1 chút
                extra = (offset + len(cue_arr)) - len(mix_buf)
                if extra > 0 and len(mix_buf) + extra < int((total_dur + 12.0) * sr):
                    mix_buf.extend([0] * extra)
                    total_samples = len(mix_buf)

            limit = min(len(cue_arr), max(0, total_samples - offset))
            for k in range(limit):
                val = mix_buf[offset + k] + cue_arr[k]
                if val > 32767:
                    val = 32767
                elif val < -32768:
                    val = -32768
                mix_buf[offset + k] = val

        with wave.open(timeline_wav, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(mix_buf.tobytes())

        if progress_callback:
            progress_callback(82.0, "Đang phối giọng đọc AI & âm thanh nền video...")

        has_orig_audio = _video_has_audio(video_path)
        clamped_bg = max(0.0, min(1.0, float(bg_volume)))

        # Nếu có blur_rect -> xử lý che chữ cũ luôn cùng lúc
        video_src = video_path
        tmp_blurred = None
        if blur_rect and float(blur_rect.get("w", 0)) > 0.01 and float(blur_rect.get("h", 0)) > 0.01:
            tmp_blurred = os.path.join(work_dir, "blurred.mp4")
            apply_video_blur_and_subs(video_path, tmp_blurred, blur_rect=blur_rect)
            video_src = tmp_blurred

        cmd_merge = [FFMPEG_EXE, "-y", "-i", video_src, "-i", timeline_wav]
        if has_orig_audio and clamped_bg > 0.01:
            cmd_merge.extend([
                "-filter_complex",
                f"[0:a]volume={clamped_bg}[bg];[1:a]volume=1.25[vox];[bg][vox]amix=inputs=2:duration=first:normalize=0[aout]",
                "-map", "0:v:0",
                "-map", "[aout]",
            ])
        else:
            cmd_merge.extend(["-map", "0:v:0", "-map", "1:a:0"])

        cmd_merge.extend([
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", output_path
        ])
        p = subprocess.run(cmd_merge, capture_output=True, text=True, timeout=180)
        if p.returncode != 0:
            err = p.stderr[-250:] if p.stderr else "Lỗi khi phối âm thanh"
            raise Exception(f"Lỗi lồng tiếng: {err}")

        if progress_callback:
            progress_callback(100.0, "Hoàn tất lồng tiếng video!")
        return output_path
    finally:
        import shutil as _shutil
        _shutil.rmtree(work_dir, ignore_errors=True)


def trim_video_silence(
    video_path: str,
    output_path: str,
    noise_db: float = -32.0,
    min_silence: float = 0.45,
    crop_916: bool = False,
) -> Dict[str, Any]:
    """
    CẮT KHOẢNG LẶNG THÔNG MINH (AUTO SILENCE TRIMMER):
    Tìm các khoảng ngừng thở / im lặng dài bằng FFmpeg silencedetect,
    cắt gọt đồng bộ hình + tiếng để nhịp video nhanh gọn chuẩn TikTok/Shorts!
    """
    if not os.path.exists(video_path):
        raise FileNotFoundError(f"Không tìm thấy video: {video_path}")

    total_dur = max(1.0, get_video_duration(video_path))
    cmd_det = [
        FFMPEG_EXE, "-i", video_path,
        "-af", f"silencedetect=noise={float(noise_db):.1f}dB:d={max(0.2, float(min_silence)):.2f}",
        "-f", "null", "-",
    ]
    proc = subprocess.run(cmd_det, capture_output=True, text=True, timeout=120)
    log_txt = proc.stderr or ""

    starts = [float(x) for x in re.findall(r"silence_start:\s*([0-9.]+)", log_txt)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*([0-9.]+)", log_txt)]

    silences: List[Tuple[float, float]] = []
    for i, st in enumerate(starts):
        en = ends[i] if i < len(ends) else total_dur
        if en - st >= 0.25:
            silences.append((st, en))

    # Chuyển từ khoảng im lặng sang danh sách các đoạn CẦN GIỮ (active speech) kèm đệm 0.07s
    keep_spans: List[Tuple[float, float]] = []
    cur = 0.0
    pad = 0.07
    for st, en in silences:
        seg_end = min(total_dur, st + pad)
        if seg_end - cur >= 0.25:
            keep_spans.append((max(0.0, cur), seg_end))
        cur = max(cur, en - pad)
    if total_dur - cur >= 0.25:
        keep_spans.append((cur, total_dur))

    if not keep_spans or len(silences) == 0:
        # Không có khoảng im lặng đáng kể -> sao chép hoặc chỉ chuyển 9:16
        from core.processor import remux_clean_video, apply_anti_duplicate_filter
        if crop_916:
            apply_anti_duplicate_filter(video_path, output_path, target_resolution="1080x1920", speed_factor=1.0, zoom_factor=1.0)
        else:
            remux_clean_video(video_path, output_path, strip_metadata=True)
        return {"output_path": output_path, "removed_sec": 0.0, "kept_segments": 1, "new_duration": total_dur}

    # Giới hạn tối đa 35 đoạn cắt trong 1 filtergraph để tránh quá tải bộ nhớ
    if len(keep_spans) > 35:
        keep_spans = keep_spans[:35]

    has_aud = _video_has_audio(video_path)
    fc_parts = []
    concat_inputs = []
    for idx, (s0, s1) in enumerate(keep_spans):
        if crop_916:
            fc_parts.append(
                f"[0:v]trim=start={s0:.3f}:end={s1:.3f},setpts=PTS-STARTPTS,"
                f"scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black[v{idx}]"
            )
        else:
            fc_parts.append(f"[0:v]trim=start={s0:.3f}:end={s1:.3f},setpts=PTS-STARTPTS[v{idx}]")
        concat_inputs.append(f"[v{idx}]")
        if has_aud:
            fc_parts.append(f"[0:a]atrim=start={s0:.3f}:end={s1:.3f},asetpts=PTS-STARTPTS[a{idx}]")
            concat_inputs.append(f"[a{idx}]")

    n_seg = len(keep_spans)
    if has_aud:
        fc_parts.append(f"{''.join(concat_inputs)}concat=n={n_seg}:v=1:a=1[v_out][a_out]")
        cmd_trim = [
            FFMPEG_EXE, "-y", "-i", video_path, "-filter_complex", ";".join(fc_parts),
            "-map", "[v_out]", "-map", "[a_out]",
            *get_h264_encoder_args(crf=21, preset="veryfast"),
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", output_path,
        ]
    else:
        fc_parts.append(f"{''.join(concat_inputs)}concat=n={n_seg}:v=1:a=0[v_out]")
        cmd_trim = [
            FFMPEG_EXE, "-y", "-i", video_path, "-filter_complex", ";".join(fc_parts),
            "-map", "[v_out]",
            *get_h264_encoder_args(crf=21, preset="veryfast"),
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", output_path,
        ]

    p_tr = subprocess.run(cmd_trim, capture_output=True, text=True, timeout=240)
    if p_tr.returncode != 0:
        raise Exception(f"Lỗi cắt khoảng lặng: {p_tr.stderr[-250:] if p_tr.stderr else ''}")

    new_dur = get_video_duration(output_path)
    return {
        "output_path": output_path,
        "removed_sec": round(max(0.0, total_dur - new_dur), 2),
        "kept_segments": n_seg,
        "new_duration": round(new_dur, 2),
    }


def generate_seo_metadata(
    video_path: str,
    video_title: str = "",
    target_lang: str = "vi",
    srt_text: Optional[str] = None,
) -> Dict[str, Any]:
    """Tạo bộ SEO (Title YouTube, Caption TikTok/Reels, Mô tả, Tags, Prompt Thumbnail) bằng Gemini / Groq."""
    transcript = ""
    if srt_text and srt_text.strip():
        segs = parse_srt_text(srt_text)
        transcript = " ".join(s["text"] for s in segs)[:4000]
    elif os.path.exists(video_path):
        try:
            st = transcribe_to_segments(video_path)
            transcript = " ".join(s["text"] for s in st["segments"])[:4000]
        except Exception:
            transcript = ""

    lang_name = _LANG_NAMES.get(target_lang, "Tiếng Việt")
    prompt = (
        f"Dựa vào tiêu đề gốc: `{video_title}` và nội dung lời nói video:\n`{transcript or '(Không có lời nói, chỉ dựa theo tiêu đề)'}`\n\n"
        f"Hãy viết bộ nội dung SEO thu hút lượt xem bằng {lang_name}. Chỉ trả về JSON chuẩn với các khóa sau:\n"
        '{"youtube_title":"tiêu đề giật tít dưới 95 ký tự",'
        '"youtube_description":"mô tả hấp dẫn 2-3 đoạn + hashtag cuối",'
        '"tiktok_caption":"caption ngắn viral cho TikTok/Reels kèm hashtag",'
        '"tags":["từ khóa 1","từ khóa 2","từ khóa 3"],'
        '"thumbnail_prompt":"prompt tiếng Anh chi tiết để tạo ảnh thumbnail 16:9 hoặc 9:16 cực hút mắt"}'
    )

    try:
        def _gem_seo(api_key: str):
            r = creq.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent?key={api_key}",
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"responseMimeType": "application/json"},
                },
                impersonate="chrome124",
                timeout=30,
            )
            if r.status_code != 200:
                raise Exception(f"HTTP {r.status_code}")
            return json.loads(_strip_json_fences(r.json()["candidates"][0]["content"]["parts"][0]["text"]))

        return run_with_key_rotation("gemini", _gem_seo)
    except Exception:
        def _groq_seo(api_key: str):
            r = creq.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": "qwen/qwen3.8-27b",
                    "messages": [
                        {"role": "system", "content": "Return strictly valid JSON only."},
                        {"role": "user", "content": prompt},
                    ],
                },
                impersonate="chrome124",
                timeout=30,
            )
            if r.status_code != 200:
                raise Exception(f"HTTP {r.status_code}")
            txt = re.sub(r"<think>[\s\S]*?</think>", "", r.json()["choices"][0]["message"]["content"]).strip()
            return json.loads(_strip_json_fences(txt))

        return run_with_key_rotation("groq", _groq_seo)


def extract_smart_viral_clips(
    video_path: str,
    task_id: int,
    num_clips: int = 3,
    clip_duration: int = 45,
    crop_mode: str = "blur",
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """Cắt video dài thành các clip ngắn viral 9:16 và đóng gói .ZIP"""
    if not os.path.exists(video_path):
        raise FileNotFoundError(f"Không tìm thấy video: {video_path}")

    total_duration = get_video_duration(video_path)
    if total_duration < 30.0:
        clip_duration = min(int(total_duration), 30)
        num_clips = 1
    else:
        num_clips = max(1, min(num_clips, 5))
        clip_duration = max(15, min(clip_duration, 60))

    if progress_callback:
        progress_callback(10.0, "Đang phân tích các phân cảnh cao trào...")

    intro_offset = max(total_duration * 0.08, 3.0)
    effective_duration = max(total_duration - (intro_offset * 2) - clip_duration, 0)
    step = effective_duration / max(num_clips, 1)

    clips = []
    zip_filename = f"viral_highlights_{task_id}.zip"
    zip_path = os.path.join(PROCESSED_DIR, zip_filename)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zip_out:
        for i in range(num_clips):
            clip_num = i + 1
            pct = 15.0 + (clip_num / num_clips) * 75.0
            if progress_callback:
                progress_callback(pct, f"Đang cắt & render Clip #{clip_num} (dọc 9:16)...")

            start_sec = max(0, int(intro_offset + (step * i)))
            clip_filename = f"highlight_{task_id}_clip_{clip_num}.mp4"
            clip_path = os.path.join(PROCESSED_DIR, clip_filename)

            if crop_mode == "fill":
                cmd = [
                    FFMPEG_EXE, "-y", "-ss", str(start_sec), "-i", video_path, "-t", str(clip_duration),
                    "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
                    *get_h264_encoder_args(crf=22, preset="ultrafast"),
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", clip_path,
                ]
            elif crop_mode == "fit":
                cmd = [
                    FFMPEG_EXE, "-y", "-ss", str(start_sec), "-i", video_path, "-t", str(clip_duration),
                    "-vf", "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black",
                    *get_h264_encoder_args(crf=22, preset="ultrafast"),
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", clip_path,
                ]
            else:
                cmd = [
                    FFMPEG_EXE, "-y", "-ss", str(start_sec), "-i", video_path, "-t", str(clip_duration),
                    "-filter_complex",
                    "[0:v]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=10:2,scale=1080:1920[bg];"
                    "[0:v]scale=1080:1920:force_original_aspect_ratio=decrease[fg];"
                    "[bg][fg]overlay=(W-w)/2:(H-h)/2[merged]",
                    "-map", "[merged]", "-map", "0:a?",
                    *get_h264_encoder_args(crf=22, preset="ultrafast"),
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", clip_path,
                ]

            p = subprocess.run(cmd, capture_output=True, text=True)
            if p.returncode != 0:
                print(f"[AIEngine] Lỗi cắt clip #{clip_num}: {p.stderr[-200:]}")
                continue

            if os.path.exists(clip_path) and os.path.getsize(clip_path) > 1000:
                zip_out.write(clip_path, arcname=clip_filename)
                start_min, start_s = int(start_sec // 60), int(start_sec % 60)
                end_sec = start_sec + clip_duration
                end_min, end_s = int(end_sec // 60), int(end_sec % 60)
                clips.append({
                    "clip_number": clip_num, "filename": clip_filename, "file_path": clip_path,
                    "download_url": f"/api/highlights/{task_id}/clip/{clip_num}",
                    "time_range": f"{start_min:02d}:{start_s:02d} - {end_min:02d}:{end_s:02d}",
                    "duration": clip_duration, "file_size": os.path.getsize(clip_path),
                })

    if progress_callback:
        progress_callback(100.0, f"Đã hoàn thành cắt {len(clips)} clip ngắn viral!")

    return {
        "task_id": task_id, "total_clips": len(clips),
        "zip_url": f"/api/highlights/{task_id}/zip", "zip_path": zip_path,
        "zip_size": os.path.getsize(zip_path) if os.path.exists(zip_path) else 0, "clips": clips,
    }


def separate_vocal_and_beat(
    media_path: str,
    task_id: int,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """Tách riêng Beat Nhạc Nền (Karaoke) và Vocal Acapella + đóng gói .ZIP"""
    if not os.path.exists(media_path):
        raise FileNotFoundError(f"Không tìm thấy tệp: {media_path}")

    beat_filename = f"audio_{task_id}_beat_karaoke.mp3"
    vocal_filename = f"audio_{task_id}_vocal_acapella.mp3"
    zip_filename = f"audio_separation_{task_id}.zip"

    beat_path = os.path.join(PROCESSED_DIR, beat_filename)
    vocal_path = os.path.join(PROCESSED_DIR, vocal_filename)
    zip_path = os.path.join(PROCESSED_DIR, zip_filename)

    if progress_callback:
        progress_callback(15.0, "Đang xử lý & bóc tách Beat nhạc nền (Karaoke)...")

    cmd_beat = [
        FFMPEG_EXE, "-y", "-i", media_path, "-ac", "2",
        "-af", "stereotools=mlev=0.015625:slev=1.35:mode=ms,firequalizer=gain='if(between(f,250,3500),-18,0)',bass=g=3:f=110",
        "-c:a", "libmp3lame", "-b:a", "192k", beat_path,
    ]
    p_beat = subprocess.run(cmd_beat, capture_output=True, text=True)
    if p_beat.returncode != 0:
        cmd_beat_fb = [
            FFMPEG_EXE, "-y", "-i", media_path, "-ac", "2",
            "-af", "pan=stereo|c0=c0-c1|c1=c1-c0,volume=1.5,bass=g=3:f=110",
            "-c:a", "libmp3lame", "-b:a", "192k", beat_path,
        ]
        subprocess.run(cmd_beat_fb, capture_output=True)

    if progress_callback:
        progress_callback(55.0, "Đang cô lập Lời hát / Giọng ca sĩ (Vocal Acapella)...")

    cmd_vocal = [
        FFMPEG_EXE, "-y", "-i", media_path, "-ac", "2",
        "-af", "stereotools=slev=0.015625:mlev=1.4:mode=ms,highpass=f=160,lowpass=f=4200,equalizer=f=1200:t=q:w=1.5:g=4",
        "-c:a", "libmp3lame", "-b:a", "192k", vocal_path,
    ]
    p_vocal = subprocess.run(cmd_vocal, capture_output=True, text=True)
    if p_vocal.returncode != 0:
        cmd_vocal_fb = [
            FFMPEG_EXE, "-y", "-i", media_path,
            "-af", "highpass=f=180,lowpass=f=4000,volume=1.8",
            "-c:a", "libmp3lame", "-b:a", "192k", vocal_path,
        ]
        subprocess.run(cmd_vocal_fb, capture_output=True)

    if progress_callback:
        progress_callback(85.0, "Đang nén gói ZIP âm thanh...")

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zip_out:
        if os.path.exists(beat_path):
            zip_out.write(beat_path, arcname=beat_filename)
        if os.path.exists(vocal_path):
            zip_out.write(vocal_path, arcname=vocal_filename)

    if progress_callback:
        progress_callback(100.0, "Tách Beat và Vocal hoàn tất!")

    return {
        "task_id": task_id,
        "beat": {"filename": beat_filename, "path": beat_path, "size": os.path.getsize(beat_path) if os.path.exists(beat_path) else 0, "download_url": f"/api/audio-separation/{task_id}/download/beat"},
        "vocal": {"filename": vocal_filename, "path": vocal_path, "size": os.path.getsize(vocal_path) if os.path.exists(vocal_path) else 0, "download_url": f"/api/audio-separation/{task_id}/download/vocal"},
        "zip": {"filename": zip_filename, "path": zip_path, "size": os.path.getsize(zip_path) if os.path.exists(zip_path) else 0, "download_url": f"/api/audio-separation/{task_id}/download/zip"},
    }


def apply_anti_copyright_shield(
    video_path: str,
    task_id: int,
    mirror: bool = True,
    speed_boost: float = 1.04,
    pitch_shift: float = 1.025,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """Bộ lọc lách bản quyền Video & Âm thanh (Speed + Pitch + Zoom + Color Dither + Mirror)"""
    if not os.path.exists(video_path):
        raise FileNotFoundError(f"Không tìm thấy tệp: {video_path}")

    out_filename = f"anticopy_{task_id}.mp4"
    out_path = os.path.join(PROCESSED_DIR, out_filename)

    if progress_callback:
        progress_callback(20.0, "Đang áp dụng bộ lọc lách bản quyền video & âm thanh...")

    vf_parts = [
        "scale=1.02*iw:1.02*ih",
        "crop=iw:ih",
        "eq=contrast=1.03:saturation=1.05",
        f"setpts=PTS/{speed_boost}",
    ]
    if mirror:
        vf_parts.append("hflip")

    tempo_val = speed_boost / pitch_shift
    af_filter = f"asetrate=44100*{pitch_shift},aresample=44100,atempo={tempo_val}"

    cmd = [
        FFMPEG_EXE, "-y", "-i", video_path, "-vf", ",".join(vf_parts), "-af", af_filter,
        *get_h264_encoder_args(crf=22, preset="ultrafast"),
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out_path,
    ]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise Exception(f"Lỗi khi xử lý video lách bản quyền: {p.stderr[-200:]}")

    if progress_callback:
        progress_callback(100.0, "Xử lý lách bản quyền hoàn tất!")

    return {
        "task_id": task_id,
        "filename": out_filename,
        "file_path": out_path,
        "file_size": os.path.getsize(out_path) if os.path.exists(out_path) else 0,
        "download_url": f"/api/download/{task_id}?type=anticopy",
    }
