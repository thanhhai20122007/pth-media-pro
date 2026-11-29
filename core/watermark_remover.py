import os
import sys
import time
import io
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageOps

HAS_XPHOTO = hasattr(cv2, "xphoto")
try:
    import onnxruntime as ort
    HAS_ORT = True
except Exception:
    ort = None
    HAS_ORT = False

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAMA_MODEL_PATH = os.path.join(_BASE_DIR, "models", "inpainting_lama_2025jan.onnx")
_LAMA_SESSION = None


def _get_system_ram_mb() -> int:
    try:
        if sys.platform == "win32":
            import ctypes, ctypes.wintypes as wt
            class MEMSTAT(ctypes.Structure):
                _fields_ = [
                    ("dwLength", wt.DWORD), ("dwMemoryLoad", wt.DWORD),
                    ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
                    ("sullAvailExtendedVirtual", ctypes.c_uint64),
                ]
            ms = MEMSTAT(); ms.dwLength = ctypes.sizeof(ms)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
            return int(ms.ullTotalPhys // (1024 * 1024))
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    # Kiểm tra thêm giới hạn cgroup container nếu chạy Docker Render/Cloud
                    cg_limit = kb // 1024
                    for cg_path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
                        if os.path.exists(cg_path):
                            raw = open(cg_path).read().strip()
                            if raw.isdigit():
                                cg_mb = int(raw) // (1024 * 1024)
                                if 128 <= cg_mb < cg_limit:
                                    cg_limit = cg_mb
                    return cg_limit
    except Exception:
        pass
    return 512


def has_server_lama() -> bool:
    """Chỉ chạy LaMa trên server khi có onnxruntime + model sẵn VÀ RAM đủ lớn (>= 1.2GB, tránh OOM trên container 512MB)"""
    return HAS_ORT and os.path.exists(LAMA_MODEL_PATH) and _get_system_ram_mb() >= 1200


def _get_lama_session():
    global _LAMA_SESSION
    if _LAMA_SESSION is not None:
        return _LAMA_SESSION
    if not has_server_lama():
        return None
    ort.set_default_logger_severity(3)
    so = ort.SessionOptions()
    so.intra_op_num_threads = 2
    so.inter_op_num_threads = 1
    so.enable_cpu_mem_arena = False
    so.enable_mem_pattern = False
    _LAMA_SESSION = ort.InferenceSession(LAMA_MODEL_PATH, sess_options=so, providers=["CPUExecutionProvider"])
    return _LAMA_SESSION


def _lama_inpaint_full_res(img_bgr: np.ndarray, mask_255: np.ndarray) -> np.ndarray:
    """Chạy AI LaMa ONNX trên từng cụm crop 512x512 xung quanh logo, dán lại CHỈ trong vùng mask để giữ 100% độ nét phần ảnh còn lại"""
    sess = _get_lama_session()
    if sess is None:
        raise RuntimeError("Server LaMa không khả dụng")

    h, w = img_bgr.shape[:2]
    out = img_bgr.copy()
    islands = _cluster_mask_islands(mask_255, merge_dist=180)
    in_names = [i.name for i in sess.get_inputs()]

    for sub in islands:
        ys, xs = np.where(sub > 127)
        if len(ys) == 0:
            continue
        bx0, by0, bx1, by1 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
        bw, bh = bx1 - bx0, by1 - by0
        # Khung vuông tối thiểu 512px (giữ tỷ lệ 1:1 gốc không bị vỡ khi logo <= 340px)
        side = max(512, int(max(bw, bh) * 1.65))
        side = min(side, max(h, w, 512))

        cx, cy = (bx0 + bx1) // 2, (by0 + by1) // 2
        if w >= side:
            x0 = max(0, min(w - side, cx - side // 2))
            x1 = x0 + side
        else:
            x0, x1 = 0, w
        if h >= side:
            y0 = max(0, min(h - side, cy - side // 2))
            y1 = y0 + side
        else:
            y0, y1 = 0, h

        crop_bgr = out[y0:y1, x0:x1]
        crop_m = sub[y0:y1, x0:x1]
        ch, cw = crop_bgr.shape[:2]

        # Nếu ảnh gốc nhỏ hơn 512x512 thì đệm đối xứng (reflect padding), tuyệt đối không làm méo tỷ lệ
        if ch < 512 or cw < 512:
            pad_b = max(0, 512 - ch)
            pad_r = max(0, 512 - cw)
            sq_bgr = cv2.copyMakeBorder(crop_bgr, 0, pad_b, 0, pad_r, cv2.BORDER_REFLECT_101)
            sq_m = cv2.copyMakeBorder(crop_m, 0, pad_b, 0, pad_r, cv2.BORDER_CONSTANT, value=0)
            if sq_bgr.shape[0] != 512 or sq_bgr.shape[1] != 512:
                sq_bgr = cv2.resize(sq_bgr, (512, 512), interpolation=cv2.INTER_AREA)
                sq_m = cv2.resize(sq_m, (512, 512), interpolation=cv2.INTER_NEAREST)
        elif ch != 512 or cw != 512:
            sq_bgr = cv2.resize(crop_bgr, (512, 512), interpolation=cv2.INTER_AREA)
            sq_m = cv2.resize(crop_m, (512, 512), interpolation=cv2.INTER_NEAREST)
        else:
            sq_bgr, sq_m = crop_bgr, crop_m

        sq_m = cv2.dilate(sq_m, np.ones((3, 3), np.uint8), iterations=1)
        rgb = cv2.cvtColor(sq_bgr, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        img_blob = np.transpose(rgb, (2, 0, 1))[None, ...]
        msk_blob = (sq_m > 127).astype(np.float32)[None, None, ...]

        pred = sess.run(None, {in_names[0]: img_blob, in_names[1]: msk_blob})[0]
        res = np.transpose(pred[0], (1, 2, 0))
        if res.max() <= 1.5:
            res = res * 255.0
        res_bgr = cv2.cvtColor(np.clip(res, 0, 255).astype(np.uint8), cv2.COLOR_RGB2BGR)

        if ch < 512 or cw < 512:
            if crop_bgr.shape[0] <= 512 and crop_bgr.shape[1] <= 512:
                rec_crop = res_bgr[:ch, :cw]
            else:
                rec_crop = cv2.resize(res_bgr, (cw, ch), interpolation=cv2.INTER_LANCZOS4)
        elif ch != 512 or cw != 512:
            rec_crop = cv2.resize(res_bgr, (cw, ch), interpolation=cv2.INTER_LANCZOS4)
        else:
            rec_crop = res_bgr

        # CHỈ dán đè vào bên trong vùng mask mờ viền 5px — 100% ảnh ngoài mask giữ nguyên từng pixel gốc!
        feather = cv2.GaussianBlur(cv2.dilate(crop_m, np.ones((3, 3), np.uint8)).astype(np.float32) / 255.0, (7, 7), 0)[..., None]
        blended = feather * rec_crop.astype(np.float32) + (1.0 - feather) * crop_bgr.astype(np.float32)
        out[y0:y1, x0:x1] = np.clip(blended, 0, 255).astype(np.uint8)

    return out


def decode_image_bytes(raw_bytes: bytes) -> Tuple[np.ndarray, str]:
    """
    Giải mã bytes ảnh (PNG/JPG/WEBP) và tự xoay đúng hướng theo EXIF (quan trọng cho ảnh chụp/lưu từ ĐT).
    Trả về (bgr_uint8, original_format_ext).
    """
    if not raw_bytes:
        raise ValueError("Tệp ảnh trống")

    with Image.open(io.BytesIO(raw_bytes)) as pil_img:
        fmt = (pil_img.format or "PNG").upper()
        pil_img = ImageOps.exif_transpose(pil_img)
        if pil_img.mode in ("RGBA", "LA") or (pil_img.mode == "P" and "transparency" in pil_img.info):
            rgba = pil_img.convert("RGBA")
            arr = np.array(rgba)
            # Đưa nền alpha trong suốt (nếu có) về BGR hợp lệ để xử lý mượt
            bgr = cv2.cvtColor(arr, cv2.COLOR_RGBA2BGR)
        else:
            rgb = pil_img.convert("RGB")
            bgr = cv2.cvtColor(np.array(rgb), cv2.COLOR_RGB2BGR)

    ext_map = {"JPEG": ".jpg", "JPG": ".jpg", "WEBP": ".webp", "PNG": ".png"}
    return bgr, ext_map.get(fmt, ".png")


def encode_image_bytes(bgr: np.ndarray, output_format: str = "png") -> Tuple[bytes, str, str]:
    """Mã hóa ảnh BGR kết quả ra PNG/JPG/WEBP chất lượng gốc"""
    fmt = (output_format or "png").lower().lstrip(".")
    if fmt in ("jpg", "jpeg"):
        ok, buf = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, 96])
        mime, ext = "image/jpeg", ".jpg"
    elif fmt == "webp":
        ok, buf = cv2.imencode(".webp", bgr, [cv2.IMWRITE_WEBP_QUALITY, 96])
        mime, ext = "image/webp", ".webp"
    else:
        ok, buf = cv2.imencode(".png", bgr, [cv2.IMWRITE_PNG_COMPRESSION, 3])
        mime, ext = "image/png", ".png"

    if not ok:
        raise RuntimeError("Không thể mã hóa ảnh kết quả")
    return buf.tobytes(), mime, ext


def mask_to_overlay_png_bytes(mask_255: np.ndarray) -> bytes:
    """Chuyển mask nhị phân (0/255) thành ảnh RGBA màu đỏ bán trong suốt để hiển thị trực tiếp lên Canvas Web"""
    h, w = mask_255.shape[:2]
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    active = mask_255 > 127
    rgba[active] = [244, 63, 94, 155]  # Rose-500 semi-transparent overlay
    ok, buf = cv2.imencode(".png", cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA))
    if not ok:
        raise RuntimeError("Không thể tạo ảnh mask")
    return buf.tobytes()


def decode_mask_bytes(mask_bytes: bytes, target_h: int, target_w: int) -> np.ndarray:
    """Giải mã ảnh mask tải lên từ Canvas Web và co giãn khớp tuyệt đối (target_h, target_w)"""
    arr = np.frombuffer(mask_bytes, dtype=np.uint8)
    decoded = cv2.imdecode(arr, cv2.IMREAD_UNCHANGED)
    if decoded is None:
        raise ValueError("Dữ liệu vùng chọn (mask) không hợp lệ")

    if decoded.ndim == 3 and decoded.shape[2] == 4:
        # Canvas có thể vẽ màu nét hoặc nền alpha
        gray = np.maximum(decoded[:, :, 3], np.max(decoded[:, :, :3], axis=2))
    elif decoded.ndim == 3:
        gray = cv2.cvtColor(decoded, cv2.COLOR_BGR2GRAY)
    else:
        gray = decoded

    if gray.shape[0] != target_h or gray.shape[1] != target_w:
        gray = cv2.resize(gray, (target_w, target_h), interpolation=cv2.INTER_NEAREST)

    return np.where(gray > 40, 255, 0).astype(np.uint8)


def _fsr_fast_roi(roi_bgr: np.ndarray, mask_255: np.ndarray) -> np.ndarray:
    """Frequency Selective Reconstruction (FSR_FAST) giữ nguyên tỷ lệ 1:1 sắc nét, không thu phóng làm vỡ ảnh"""
    area = int(cv2.countNonZero(mask_255))
    if HAS_XPHOTO and area <= 18000:
        valid_mask = np.where(mask_255 > 127, 0, 255).astype(np.uint8)
        dst = np.empty_like(roi_bgr)
        cv2.xphoto.inpaint(roi_bgr, valid_mask, dst, cv2.xphoto.INPAINT_FSR_FAST)
        return dst
    return cv2.inpaint(roi_bgr, mask_255, 6, cv2.INPAINT_NS)


def _hybrid_structure_texture_inpaint(
    roi_bgr: np.ndarray,
    mask_255: np.ndarray,
    fsr_cached: Optional[np.ndarray] = None,
) -> np.ndarray:
    """
    Khôi phục vùng che ở độ phân giải gốc 1:1 (không ShiftMap xé mảng, không thu nhỏ 0.42x gây vỡ ảnh):
    - Dùng FSR_FAST / Navier-Stokes biên mượt ở độ phân giải gốc.
    - Bù thêm nhiễu hạt tự nhiên (film grain) khớp với vùng viền xung quanh để bề mặt không bị bệt nhựa.
    - Dán hòa trộn viền 3px, giữ nguyên 100% điểm ảnh ngoài vùng mask.
    """
    m = (mask_255 > 127).astype(np.uint8) * 255
    fsr = (fsr_cached if fsr_cached is not None else _fsr_fast_roi(roi_bgr, m)).astype(np.float32)

    ring = cv2.dilate(m, np.ones((19, 19), np.uint8)) - cv2.dilate(m, np.ones((3, 3), np.uint8))
    ring_bool = ring > 127
    if np.any(ring_bool):
        ring_f = roi_bgr.astype(np.float32)
        ring_hf = ring_f - cv2.GaussianBlur(ring_f, (5, 5), 0)
        noise_std = float(np.clip(np.median(np.abs(ring_hf[ring_bool])) * 1.15, 0.0, 5.5))
        if noise_std > 0.8:
            rng = np.random.default_rng(42)
            grain = rng.normal(0.0, noise_std, size=fsr.shape).astype(np.float32)
            fsr = fsr + grain

    feather = cv2.GaussianBlur((m > 127).astype(np.float32), (5, 5), 0)[..., None]
    out = feather * np.clip(fsr, 0, 255) + (1.0 - feather) * roi_bgr.astype(np.float32)
    return np.clip(out, 0, 255).astype(np.uint8)


def _erase_single_roi(roi_bgr: np.ndarray, rmask_255: np.ndarray, mode: str = "auto") -> Tuple[np.ndarray, str]:
    """
    Xử lý một vùng ROI logo đơn lẻ theo 3 chế độ (chỉ chạy FSR_FAST 1 lần và bỏ qua ShiftMap nếu logo mờ):
    """
    rmask = (rmask_255 > 127).astype(np.uint8) * 255
    core = rmask > 127
    if not np.any(core):
        return roi_bgr.copy(), "none"

    soft_zone = core.astype(np.float32)[..., None]
    fsr_base = _fsr_fast_roi(roi_bgr, rmask)

    if mode == "solid":
        return _hybrid_structure_texture_inpaint(roi_bgr, rmask, fsr_cached=fsr_base), "solid_hybrid"

    bg_ref = fsr_base.astype(np.float32)
    cur = roi_bgr.astype(np.float32)
    diff = cur - bg_ref
    mag = np.linalg.norm(diff, axis=2)

    gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    lap = np.abs(cv2.Laplacian(gray, cv2.CV_32F))
    eroded = cv2.erode(rmask, np.ones((3, 3), np.uint8), iterations=1)
    ring = cv2.dilate(rmask, np.ones((17, 17), np.uint8)) - cv2.dilate(rmask, np.ones((3, 3), np.uint8))
    interior_mask = eroded > 127
    ring_mask = ring > 127

    var_interior = float(np.median(lap[interior_mask])) if np.any(interior_mask) else 0.0
    var_ring = float(np.median(lap[ring_mask])) + 1e-4 if np.any(ring_mask) else 1.0
    texture_survival = var_interior / var_ring

    med_mag = float(np.median(mag[core]))
    color_spread = float(np.std(diff[core]))
    mean_luma_diff = float(np.median(np.mean(diff[core], axis=1)))

    sat_zone = interior_mask if np.any(interior_mask) else core
    has_pure_white = float(np.percentile(np.min(cur[sat_zone], axis=1), 75)) > 232.0 and float(np.percentile(np.mean(cur[sat_zone] - bg_ref[sat_zone], axis=1), 75)) > 22.0
    has_pure_black = float(np.percentile(np.max(cur[sat_zone], axis=1), 25)) < 28.0 and float(np.percentile(np.mean(bg_ref[sat_zone] - cur[sat_zone], axis=1), 75)) > 22.0
    is_opaque_region = (mode == "auto") and (
        med_mag > 95.0
        or color_spread > 36.0
        or has_pure_white
        or has_pure_black
        or (np.any(interior_mask) and float(np.median(lap[ring_mask])) > 4.0 and texture_survival < 0.28)
    )
    if is_opaque_region:
        inpainted = _hybrid_structure_texture_inpaint(roi_bgr, rmask, fsr_cached=fsr_base)
        return inpainted, "auto_solid_hybrid"

    top_k = core & (mag >= np.percentile(mag[core], 75))
    if mean_luma_diff >= 0:
        w_est = np.array([255.0, 255.0, 255.0], dtype=np.float32)
        if np.any(top_k):
            denom_a = np.linalg.norm(w_est - bg_ref[top_k], axis=1).mean() + 1e-4
            est_a = float(np.clip(np.median(mag[top_k]) / denom_a, 0.08, 0.90))
            cand_w = np.clip(bg_ref[top_k].mean(axis=0) + diff[top_k].mean(axis=0) / est_a, 0, 255)
            if np.min(cand_w) <= 220:
                w_est = cand_w
    else:
        w_est = np.array([0.0, 0.0, 0.0], dtype=np.float32)

    wb = w_est.reshape(1, 1, 3) - bg_ref
    denom = np.sum(wb * wb, axis=2) + 50.0
    alpha = np.sum(diff * wb, axis=2) / denom
    alpha = np.clip(alpha, 0.0, 0.95) * core.astype(np.float32)

    alpha_u8 = np.clip(alpha * 255.0, 0, 255).astype(np.uint8)
    alpha_smooth = cv2.bilateralFilter(alpha_u8, 5, 25, 25).astype(np.float32) / 255.0
    alpha_eff = np.where(alpha > 0.04, 0.65 * alpha_smooth + 0.35 * alpha, 0.0)

    alpha_safe = np.clip(alpha_eff, 0.0, 0.80)[..., None]
    deblended = np.clip((cur - alpha_safe * w_est.reshape(1, 1, 3)) / np.maximum(1.0 - alpha_safe, 0.20), 0, 255)

    if mode == "faint":
        solid_w = np.clip((alpha_eff - 0.78) / 0.16, 0.0, 1.0)[..., None]
        used_label = "faint_deblend"
    elif float(np.percentile(alpha_eff[core], 80)) > 0.72:
        # Nếu phần lớn nét logo đặc đậm (alpha >= 0.72), dùng hoàn toàn hybrid inpaint để tránh sót viền chữ trên nền sáng/hoa
        solid_w = np.ones_like(alpha_eff)[..., None]
        used_label = "auto_solid_hybrid"
    else:
        solid_w = np.clip((alpha_eff - 0.60) / 0.20, 0.0, 1.0)[..., None]
        used_label = "auto_deblend_hybrid"

    if float(np.max(solid_w)) > 0.05:
        inpainted_f = _hybrid_structure_texture_inpaint(roi_bgr, rmask, fsr_cached=fsr_base).astype(np.float32)
        roi_final = solid_w * inpainted_f + (1.0 - solid_w) * deblended
    else:
        roi_final = deblended
    roi_final = soft_zone * roi_final + (1.0 - soft_zone) * cur
    return np.clip(roi_final, 0, 255).astype(np.uint8), used_label


def _extract_polarity_clusters(
    saliency_map: np.ndarray,
    ph: int,
    pw: int,
    adaptive_th: Any,
    inner_edges: Tuple[str, ...] = (),
    keep_all_valid: bool = False,
) -> List[Tuple[np.ndarray, float]]:
    """Tách thành phần chữ/icon trên 1 kênh cực tính (sáng riêng hoặc tối riêng) dùng ngưỡng thích ứng cục bộ"""
    raw = np.where(saliency_map > adaptive_th, 255, 0).astype(np.uint8)
    raw[:6, :] = 0
    raw[-6:, :] = 0
    raw[:, :6] = 0
    raw[:, -6:] = 0

    n_lbl, labels, stats, _ = cv2.connectedComponentsWithStats(raw, connectivity=8)
    clean = np.zeros_like(raw)
    for i in range(1, n_lbl):
        area = int(stats[i, cv2.CC_STAT_AREA])
        w_c = int(stats[i, cv2.CC_STAT_WIDTH])
        h_c = int(stats[i, cv2.CC_STAT_HEIGHT])
        if area < 15:
            continue
        if not keep_all_valid and (h_c > ph * 0.70 or w_c > pw * 0.85):
            continue
        clean[labels == i] = 255

    if cv2.countNonZero(clean) < 25:
        return []

    # Chỉ nối ngang các ký tự gần nhau (13x3), tránh dính dọc sang mép nền/tóc/thảm
    grouped = cv2.dilate(clean, cv2.getStructuringElement(cv2.MORPH_RECT, (13, 3)))
    ng, lg, sg, _ = cv2.connectedComponentsWithStats(grouped, connectivity=8)
    clusters: List[Tuple[np.ndarray, float]] = []
    for i in range(1, ng):
        bx, by, bw, bh, _ = [int(v) for v in sg[i]]
        sub_strokes = np.where(lg == i, clean, np.uint8(0))
        c_pixels = int(cv2.countNonZero(sub_strokes))
        if c_pixels < 35:
            continue

        mean_sal = float(np.mean(saliency_map[sub_strokes > 0]))
        compact_bonus = 1.4 if (bh <= ph * 0.55 and bw <= pw * 0.88) else 0.7

        if not keep_all_valid:
            touches_inner = (
                ("top" in inner_edges and by <= 4)
                or ("bottom" in inner_edges and (by + bh) >= ph - 5)
                or ("left" in inner_edges and bx <= 4)
                or ("right" in inner_edges and (bx + bw) >= pw - 5)
            )
            if touches_inner:
                compact_bonus *= 0.18

        # Dùng sqrt(c_pixels) để cụm chữ/logo đầy đặn thắng tuyệt đối các lỗ nhỏ 30-50px
        score = mean_sal * float(np.sqrt(c_pixels)) * compact_bonus
        clusters.append((sub_strokes, score))
    return clusters


def _segment_watermark_strokes(
    patch_bgr: np.ndarray,
    sensitivity: str = "medium",
    detect_enclosing_badge: bool = True,
    keep_all_clusters: bool = False,
    corner_name: str = "",
) -> Tuple[np.ndarray, float]:
    """
    Tách riêng nét logo/chữ/icon AI (mờ hoặc đậm) và tự động mở rộng ôm trọn khối badge (nếu chữ nằm trong khung nền phẳng).
    Dùng bản đồ nhiễu cục bộ theo từng vùng (local MAD) giúp bắt sao/chữ trên nền nhiều vân (thảm, cỏ, tóc) mà không dính hạt nền.
    """
    ph, pw = patch_bgr.shape[:2]
    gray = cv2.cvtColor(patch_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    lab = cv2.cvtColor(patch_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)

    ker_s = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (13, 13))
    ker_m = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (25, 25))
    ker_l = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (39, 39))
    tophat = np.maximum(
        cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, ker_s),
        np.maximum(cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, ker_m), cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, ker_l)),
    )
    blackhat = np.maximum(
        cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, ker_s),
        np.maximum(cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, ker_m), cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, ker_l)),
    )

    blur_bg = cv2.medianBlur(patch_bgr, 19).astype(np.float32)
    color_diff = np.linalg.norm(patch_bgr.astype(np.float32) - blur_bg, axis=2)

    thresh_map = {"low": 21.0, "medium": 13.5, "high": 9.0}
    base_th = thresh_map.get(sensitivity, 13.5)
    # Ngưỡng nhiễu thích ứng theo từng điểm ảnh: vùng nền trơn dùng ngưỡng thấp (nhạy chữ mờ), vùng thảm/cỏ tăng nhẹ tránh nhiễu hạt
    hf = np.abs(gray - cv2.GaussianBlur(gray, (5, 5), 0))
    local_noise = cv2.GaussianBlur(hf, (21, 21), 0)
    adaptive_th = np.maximum(base_th, local_noise * 2.2 + 5.0)

    inner_map = {
        "bottom_right": ("top", "left"),
        "bottom_left": ("top", "right"),
        "top_right": ("bottom", "left"),
        "top_left": ("bottom", "right"),
    }
    inner_edges = inner_map.get(corner_name, ())

    top_clusters = _extract_polarity_clusters(tophat, ph, pw, adaptive_th, inner_edges, keep_all_clusters)
    blk_clusters = _extract_polarity_clusters(blackhat, ph, pw, adaptive_th, inner_edges, keep_all_clusters)
    col_clusters = _extract_polarity_clusters(color_diff * 0.72, ph, pw, adaptive_th, inner_edges, keep_all_clusters)

    if keep_all_clusters:
        # Khi tách nét trong khung người dùng kéo tay: chọn cực tính mạnh nhất (chữ trắng OR chữ đen) để tránh ăn nhầm hoa/tóc nền
        top_sc = sum(c[1] for c in top_clusters)
        blk_sc = sum(c[1] for c in blk_clusters)
        chosen = top_clusters if top_sc >= blk_sc * 0.85 else blk_clusters
        if not chosen:
            chosen = col_clusters
        if not chosen:
            return np.zeros((ph, pw), dtype=np.uint8), 0.0
        merged = np.zeros((ph, pw), dtype=np.uint8)
        best_score = 0.0
        for sub_m, sc in chosen:
            merged = cv2.bitwise_or(merged, sub_m)
            best_score = max(best_score, sc)
        final_patch = cv2.dilate(merged, np.ones((3, 3), np.uint8), iterations=1)
        return final_patch, best_score

    all_clusters: List[Tuple[np.ndarray, float]] = top_clusters + blk_clusters + col_clusters

    if not all_clusters:
        return np.zeros((ph, pw), dtype=np.uint8), 0.0

    best_cluster_mask, best_cluster_score = max(all_clusters, key=lambda it: it[1])
    ys0, xs0 = np.where(best_cluster_mask > 127)
    row_y0, row_y1 = max(0, int(ys0.min()) - 22), min(ph, int(ys0.max()) + 23)
    combined_strokes = best_cluster_mask.copy()
    for sub_m, sc in all_clusters:
        if sc < best_cluster_score * 0.20:
            continue
        ys_s, _ = np.where(sub_m > 127)
        if len(ys_s) > 0 and ys_s.max() >= row_y0 and ys_s.min() <= row_y1:
            combined_strokes = cv2.bitwise_or(combined_strokes, sub_m)

    final_patch = cv2.dilate(combined_strokes, np.ones((3, 3), np.uint8), iterations=1)
    final_patch = cv2.morphologyEx(final_patch, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))

    if detect_enclosing_badge:
        ys, xs = np.where(combined_strokes > 127)
        if len(ys) > 0:
            y0, y1 = max(0, int(ys.min()) - 3), min(ph, int(ys.max()) + 4)
            x0, x1 = max(0, int(xs.min()) - 3), min(pw, int(xs.max()) + 4)
            box_mask = np.zeros((ph, pw), dtype=np.uint8)
            box_mask[y0:y1, x0:x1] = 255
            inter_bg = (box_mask > 127) & (cv2.dilate(combined_strokes, np.ones((5, 5), np.uint8)) == 0)
            outer_ring = cv2.dilate(box_mask, np.ones((45, 45), np.uint8)) & (
                cv2.dilate(box_mask, np.ones((21, 21), np.uint8)) == 0
            )
            if np.sum(inter_bg) >= 50 and np.sum(outer_ring) >= 80:
                inter_vals = lab[inter_bg]
                inter_std = float(np.mean(np.std(inter_vals, axis=0)))
                inter_med = np.median(inter_vals, axis=0)
                outer_med = np.median(lab[outer_ring], axis=0)
                contrast_to_outside = float(np.linalg.norm(inter_med - outer_med))
                if inter_std < 6.0 and contrast_to_outside >= 32.0:
                    search_pad_y = max(28, int((y1 - y0) * 0.95))
                    search_pad_x = max(48, int((y1 - y0) * 1.8))
                    sy0, sy1 = max(0, y0 - search_pad_y), min(ph, y1 + search_pad_y)
                    sx0, sx1 = max(0, x0 - search_pad_x), min(pw, x1 + search_pad_x)
                    search_zone = np.zeros((ph, pw), dtype=np.uint8)
                    search_zone[sy0:sy1, sx0:sx1] = 255
                    # Chặn tràn vào tóc/vật thể tối bằng ngưỡng Lab chặt (< 9.0) + biên gradient
                    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
                    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
                    grad_mag = np.hypot(gx, gy)
                    flat_interior = (np.linalg.norm(lab - inter_med.reshape(1, 1, 3), axis=2) < 9.5) & (grad_mag < 28.0) & (search_zone > 127)
                    # Gắn kết chữ bên trong bằng close nhỏ rồi lấy thành phần giao với cụm chữ
                    badge_u8 = cv2.bitwise_or(flat_interior.astype(np.uint8) * 255, combined_strokes)
                    badge_u8 = cv2.morphologyEx(badge_u8, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
                    nb2, lb2, st2, _ = cv2.connectedComponentsWithStats(badge_u8, connectivity=8)
                    valid_pill = np.zeros_like(badge_u8)
                    for j in range(1, nb2):
                        if np.any((lb2 == j) & (box_mask > 127)):
                            bx_j, by_j, bw_j, bh_j, b_area_j = [int(v) for v in st2[j]]
                            if bh_j <= (y1 - y0) + search_pad_y * 2 and bw_j <= (x1 - x0) + search_pad_x * 2:
                                # Nếu khối có dạng chữ nhật/pill đầy đặn (> 72% khung bao), điền gọn trọn khối bao để xóa sạch cả đường viền badge
                                rect_area = max(1, bw_j * bh_j)
                                if b_area_j / rect_area >= 0.72:
                                    valid_pill[by_j:by_j + bh_j, bx_j:bx_j + bw_j] = 255
                                else:
                                    valid_pill[lb2 == j] = 255
                    if cv2.countNonZero(valid_pill) > cv2.countNonZero(final_patch):
                        final_patch = cv2.dilate(valid_pill, np.ones((5, 5), np.uint8), iterations=1)

    return final_patch, best_cluster_score


def detect_corner_watermark_mask(
    img_bgr: np.ndarray,
    corner: str = "auto",
    sensitivity: str = "medium",
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """
    Tự động quét góc ảnh để khoanh vùng logo/watermark AI (Gemini ✦, Ovlab, Kling, Dreamina, ChatGPT...).
    """
    h, w = img_bgr.shape[:2]
    # Khung quét góc thích ứng theo độ phân giải ảnh
    cw = min(max(int(w * 0.30), 220), int(w * 0.45))
    ch = min(max(int(h * 0.18), 110), int(h * 0.28))

    boxes = {
        "bottom_right": (max(0, w - cw), max(0, h - ch), w, h),
        "bottom_left": (0, max(0, h - ch), min(w, cw), h),
        "top_right": (max(0, w - cw), 0, w, min(h, ch)),
        "top_left": (0, 0, min(w, cw), min(h, ch)),
    }

    if corner in boxes:
        targets = [corner]
    else:
        targets = ["bottom_right", "bottom_left", "top_right", "top_left"]

    candidates: Dict[str, Tuple[np.ndarray, Tuple[int, int, int, int], float]] = {}
    for c_name in targets:
        x0, y0, x1, y1 = boxes[c_name]
        patch = img_bgr[y0:y1, x0:x1]
        pmask, score = _segment_watermark_strokes(patch, sensitivity=sensitivity, corner_name=c_name)
        if cv2.countNonZero(pmask) > 0:
            candidates[c_name] = (pmask, (x0, y0, x1, y1), score)

    full_mask = np.zeros((h, w), dtype=np.uint8)
    best_corner = corner if corner in boxes else "bottom_right"
    if candidates:
        if corner == "all_corners":
            for _, (pm, (x0, y0, x1, y1), _) in candidates.items():
                full_mask[y0:y1, x0:x1] = cv2.bitwise_or(full_mask[y0:y1, x0:x1], pm)
            best_corner = max(candidates.items(), key=lambda kv: kv[1][2])[0]
        else:
            # Nếu chế độ "auto", ưu tiên rõ rệt bottom_right (nơi Gemini & đa số AI đặt logo) và tránh bắt tóc/nền rèm chạm biên
            def rank_fn(item):
                cname, (pm, _, sc) = item
                ys_c, xs_c = np.where(pm > 127)
                aspect_ok = 1.0
                if len(ys_c) > 0:
                    bh_c = int(ys_c.max() - ys_c.min())
                    bw_c = int(xs_c.max() - xs_c.min())
                    # Logo góc thường nằm gọn theo chiều ngang hoặc vuông nhỏ, không cao sọc quá 65% vùng góc
                    if bh_c > ch * 0.65:
                        aspect_ok = 0.25
                    elif bw_c >= bh_c * 1.1:
                        aspect_ok = 1.25
                return sc * aspect_ok * (1.85 if cname == "bottom_right" else 1.0)

            best_corner, (best_pm, (x0, y0, x1, y1), _) = max(candidates.items(), key=rank_fn)
            full_mask[y0:y1, x0:x1] = best_pm

    px_count = int(cv2.countNonZero(full_mask))
    est_type = "faint"
    bbox = None
    if px_count > 0:
        ys, xs = np.where(full_mask > 127)
        bbox = [int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())]
        # Đánh giá sơ bộ mờ vs đậm
        pad = 24
        ry0, ry1 = max(0, int(ys.min()) - pad), min(h, int(ys.max()) + pad + 1)
        rx0, rx1 = max(0, int(xs.min()) - pad), min(w, int(xs.max()) + pad + 1)
        roi = img_bgr[ry0:ry1, rx0:rx1]
        rm = full_mask[ry0:ry1, rx0:rx1]
        ring = cv2.dilate(rm, np.ones((15, 15), np.uint8)) - cv2.dilate(rm, np.ones((3, 3), np.uint8))
        bg = cv2.inpaint(roi, rm, 3, cv2.INPAINT_TELEA).astype(np.float32)
        diff = np.linalg.norm(roi.astype(np.float32) - bg, axis=2)
        if np.median(diff[rm > 127]) > 95.0 or (np.any(ring > 127) and float(np.std(diff[rm > 127])) > 40.0):
            est_type = "solid"

    return full_mask, {
        "best_corner": best_corner,
        "detected_pixels": px_count,
        "estimated_type": est_type,
        "bbox": bbox,
        "width": w,
        "height": h,
    }


def tighten_selection_mask(img_bgr: np.ndarray, rough_mask_255: np.ndarray, sensitivity: str = "medium") -> np.ndarray:
    """
    Khi người dùng kéo khung chữ nhật rộng trùm lên chữ/logo, tách gọn lại đúng các nét logo bên trong
    để KHÔNG làm hỏng nền thật ở kẽ giữa các chữ cái. Nếu không tách được rõ ràng thì giữ mask gốc.
    """
    ys, xs = np.where(rough_mask_255 > 127)
    if len(ys) == 0:
        return rough_mask_255

    h, w = img_bgr.shape[:2]
    y0, y1 = max(0, int(ys.min()) - 10), min(h, int(ys.max()) + 11)
    x0, x1 = max(0, int(xs.min()) - 10), min(w, int(xs.max()) + 11)
    patch = img_bgr[y0:y1, x0:x1]
    rough_patch = rough_mask_255[y0:y1, x0:x1]
    rough_area = int(cv2.countNonZero(rough_patch))

    tight_patch, _ = _segment_watermark_strokes(patch, sensitivity=sensitivity, detect_enclosing_badge=False, keep_all_clusters=True)
    tight_patch = cv2.bitwise_and(tight_patch, cv2.dilate(rough_patch, np.ones((3, 3), np.uint8)))
    tight_area = int(cv2.countNonZero(tight_patch))

    # Chỉ dùng tight_patch nếu tách được tỷ lệ hợp lý (6% - 85% vùng chọn); tránh mất nét nếu logo quá mờ nhạt
    if rough_area > 0 and (0.06 * rough_area <= tight_area <= 0.88 * rough_area):
        out = np.zeros_like(rough_mask_255)
        out[y0:y1, x0:x1] = tight_patch
        return out
    return rough_mask_255


def _cluster_mask_islands(mask_255: np.ndarray, merge_dist: int = 64) -> List[np.ndarray]:
    """Tách các vùng logo ở các góc/vị trí khác nhau thành cụm độc lập để xử lý nhanh, tốn ít RAM"""
    h, w = mask_255.shape[:2]
    grouped = cv2.dilate(mask_255, cv2.getStructuringElement(cv2.MORPH_RECT, (merge_dist, merge_dist)))
    n_lbl, labels, stats, _ = cv2.connectedComponentsWithStats(grouped, connectivity=8)
    islands: List[np.ndarray] = []
    for i in range(1, n_lbl):
        if int(stats[i, cv2.CC_STAT_AREA]) < 10:
            continue
        sub = np.zeros((h, w), dtype=np.uint8)
        sub[labels == i] = 255
        sub = cv2.bitwise_and(sub, mask_255)
        if cv2.countNonZero(sub) > 0:
            islands.append(sub)
    return islands


def remove_watermark(
    img_bgr: np.ndarray,
    mask_255: np.ndarray,
    mode: str = "auto",
    refine_mask: bool = False,
    padding_px: int = 28,
) -> Dict[str, Any]:
    """
    API chính xóa logo/watermark AI trên ảnh:
    - Tách từng cụm vùng logo độc lập (tiết kiệm RAM & tốc độ cao kể cả trên ảnh 4K).
    - Tự chọn hoặc kết hợp giải ngược alpha (logo mờ) & FSR_FAST + ShiftMap (logo đậm).
    """
    t0 = time.time()
    work_mask = (mask_255 > 127).astype(np.uint8) * 255
    if refine_mask and cv2.countNonZero(work_mask) > 0:
        work_mask = tighten_selection_mask(img_bgr, work_mask)

    erased_total = int(cv2.countNonZero(work_mask))
    if erased_total == 0:
        return {
            "result_bgr": img_bgr.copy(),
            "final_mask": work_mask,
            "erased_pixels": 0,
            "islands": 0,
            "mode_used": "none",
            "elapsed_ms": 0,
        }

    h, w = img_bgr.shape[:2]
    # Nếu chạy trên máy có đủ RAM + mô hình AI LaMa và không ép riêng chế độ nhanh/mờ -> dùng AI LaMa giữ nguyên ảnh gốc!
    if mode in ("auto", "solid", "ai_lama") and has_server_lama():
        out = _lama_inpaint_full_res(img_bgr, work_mask)
        islands_cnt = len(_cluster_mask_islands(work_mask, merge_dist=180))
        elapsed_ms = int((time.time() - t0) * 1000)
        return {
            "result_bgr": out,
            "final_mask": work_mask,
            "erased_pixels": erased_total,
            "islands": islands_cnt,
            "mode_used": "server_lama_ai",
            "elapsed_ms": elapsed_ms,
        }

    out = img_bgr.copy()
    islands = _cluster_mask_islands(work_mask, merge_dist=64)
    modes_used: List[str] = []

    for sub_mask in islands:
        ys, xs = np.where(sub_mask > 127)
        if len(ys) == 0:
            continue
        y0, y1 = max(0, int(ys.min()) - padding_px), min(h, int(ys.max()) + padding_px + 1)
        x0, x1 = max(0, int(xs.min()) - padding_px), min(w, int(xs.max()) + padding_px + 1)

        roi = out[y0:y1, x0:x1].copy()
        rmask = cv2.dilate(sub_mask[y0:y1, x0:x1], np.ones((3, 3), np.uint8), iterations=1)
        res_roi, used = _erase_single_roi(roi, rmask, mode=mode)
        out[y0:y1, x0:x1] = res_roi
        modes_used.append(used)

    elapsed_ms = int((time.time() - t0) * 1000)
    return {
        "result_bgr": out,
        "final_mask": work_mask,
        "erased_pixels": erased_total,
        "islands": len(islands),
        "mode_used": ",".join(sorted(set(modes_used))) if modes_used else mode,
        "elapsed_ms": elapsed_ms,
    }
