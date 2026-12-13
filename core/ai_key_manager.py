import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple

from curl_cffi import requests as creq

from core.config import API_KEYS_FILE

PROVIDERS = ("groq", "gemini", "elevenlabs")
_VAULT_LOCK = threading.Lock()
_COOLDOWN_UNTIL: Dict[str, float] = {}


def mask_key(key: str) -> str:
    k = (key or "").strip()
    if len(k) <= 10:
        return "***"
    return f"{k[:7]}••••{k[-4:]}"


def _empty_vault() -> Dict[str, List[Dict[str, Any]]]:
    return {p: [] for p in PROVIDERS}


def _load_env_keys() -> Dict[str, List[Dict[str, Any]]]:
    env_map = {
        "groq": os.environ.get("GROQ_API_KEYS", "") or os.environ.get("GROQ_API_KEY", ""),
        "gemini": os.environ.get("GEMINI_API_KEYS", "") or os.environ.get("GEMINI_API_KEY", ""),
        "elevenlabs": os.environ.get("ELEVENLABS_API_KEYS", "") or os.environ.get("ELEVENLABS_API_KEY", ""),
    }
    res = _empty_vault()
    for prov, raw in env_map.items():
        if not raw:
            continue
        for token in re.split(r"[\s,;]+", raw.strip()):
            tok = token.strip()
            if len(tok) >= 16:
                res[prov].append({
                    "key": tok,
                    "note": "Env Variable",
                    "enabled": True,
                    "status": "unknown",
                    "last_error": "",
                    "source": "env",
                })
    return res


def load_vault() -> Dict[str, List[Dict[str, Any]]]:
    with _VAULT_LOCK:
        data = _empty_vault()
        if os.path.exists(API_KEYS_FILE):
            try:
                with open(API_KEYS_FILE, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    for p in PROVIDERS:
                        items = raw.get(p, [])
                        if isinstance(items, list):
                            for it in items:
                                if isinstance(it, dict) and it.get("key"):
                                    data[p].append({
                                        "key": str(it["key"]).strip(),
                                        "note": str(it.get("note") or ""),
                                        "enabled": bool(it.get("enabled", True)),
                                        "status": str(it.get("status") or "unknown"),
                                        "last_error": str(it.get("last_error") or ""),
                                        "source": "local",
                                    })
            except Exception as e:
                print(f"[KeyVault] Lỗi đọc api_keys.json: {e}")

        # Merge thêm key từ biến môi trường nếu chưa có trong file
        env_data = _load_env_keys()
        for p in PROVIDERS:
            seen = {it["key"] for it in data[p]}
            for eit in env_data[p]:
                if eit["key"] not in seen:
                    data[p].append(eit)
                    seen.add(eit["key"])
        return data


def save_vault(data: Dict[str, List[Dict[str, Any]]]) -> None:
    with _VAULT_LOCK:
        os.makedirs(os.path.dirname(API_KEYS_FILE), exist_ok=True)
        out = _empty_vault()
        for p in PROVIDERS:
            for it in data.get(p, []):
                if it.get("source") == "env":
                    continue
                k = str(it.get("key") or "").strip()
                if not k:
                    continue
                out[p].append({
                    "key": k,
                    "note": str(it.get("note") or ""),
                    "enabled": bool(it.get("enabled", True)),
                    "status": str(it.get("status") or "unknown"),
                    "last_error": str(it.get("last_error") or ""),
                })
        with open(API_KEYS_FILE, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)


def _infer_provider(key_str: str, fallback: str) -> str:
    k = key_str.strip()
    if k.startswith("gsk_"):
        return "groq"
    if k.startswith("AQ.") or k.startswith("AIza"):
        return "gemini"
    if k.startswith("sk_"):
        return "elevenlabs"
    return fallback if fallback in PROVIDERS else "gemini"


def add_keys_bulk(raw_text: str, default_provider: str = "auto") -> Dict[str, Any]:
    """
    Phân tích chuỗi nhiều dòng (hỗ trợ cả dạng `email` ở dòng trên + `key` ở dòng dưới),
    tự nhận diện Groq (gsk_), Gemini (AIza / AQ.), ElevenLabs (sk_), lưu an toàn không trùng lặp.
    """
    vault = load_vault()
    seen_by_prov = {p: {it["key"] for it in vault[p]} for p in PROVIDERS}
    added = {p: 0 for p in PROVIDERS}
    pending_note = ""

    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue

        # Nếu dòng là email hoặc ghi chú trước key
        if "@" in line and not any(line.startswith(pre) for pre in ("gsk_", "sk_", "AIza", "AQ.")):
            pending_note = line
            continue

        tokens = re.findall(r"(?:gsk_[A-Za-z0-9_-]{20,}|AQ\.[A-Za-z0-9_-]{20,}|AIza[A-Za-z0-9_-]{20,}|sk_[A-Za-z0-9_-]{20,})", line)
        if not tokens and len(line) >= 24 and " " not in line and default_provider in PROVIDERS:
            tokens = [line]

        if not tokens:
            # Có thể là ghi chú chữ thông thường ngay trên dòng key
            if len(line) <= 60:
                pending_note = line
            continue

        for tok in tokens:
            prov = _infer_provider(tok, default_provider) if default_provider == "auto" else default_provider
            if prov not in PROVIDERS:
                continue
            if tok in seen_by_prov[prov]:
                pending_note = ""
                continue
            vault[prov].append({
                "key": tok,
                "note": pending_note or f"Key #{len(vault[prov]) + 1}",
                "enabled": True,
                "status": "unknown",
                "last_error": "",
                "source": "local",
            })
            seen_by_prov[prov].add(tok)
            added[prov] += 1
            pending_note = ""

    save_vault(vault)
    return {"added": added, "total_added": sum(added.values())}


def get_masked_summary() -> Dict[str, Any]:
    vault = load_vault()
    summary: Dict[str, Any] = {}
    for p in PROVIDERS:
        items = vault[p]
        summary[p] = {
            "total": len(items),
            "live": sum(1 for it in items if it.get("status") == "live"),
            "enabled": sum(1 for it in items if it.get("enabled", True) and it.get("status") not in ("invalid", "missing_permission")),
            "keys": [
                {
                    "index": idx,
                    "masked": mask_key(it["key"]),
                    "note": it.get("note") or "",
                    "enabled": bool(it.get("enabled", True)),
                    "status": it.get("status") or "unknown",
                    "last_error": it.get("last_error") or "",
                    "source": it.get("source") or "local",
                }
                for idx, it in enumerate(items)
            ],
        }
    return summary


def delete_key(provider: str, index: int) -> bool:
    if provider not in PROVIDERS:
        return False
    vault = load_vault()
    if 0 <= index < len(vault[provider]):
        if vault[provider][index].get("source") == "env":
            return False
        vault[provider].pop(index)
        save_vault(vault)
        return True
    return False


def clear_invalid_keys(provider: Optional[str] = None) -> int:
    vault = load_vault()
    removed = 0
    targets = (provider,) if provider in PROVIDERS else PROVIDERS
    for p in targets:
        kept = []
        for it in vault[p]:
            if it.get("status") in ("invalid", "missing_permission") and it.get("source") != "env":
                removed += 1
            else:
                kept.append(it)
        vault[p] = kept
    save_vault(vault)
    return removed


def _probe_one_key(provider: str, key: str) -> Tuple[str, str]:
    try:
        if provider == "groq":
            r = creq.get(
                "https://api.groq.com/openai/v1/models",
                headers={"Authorization": f"Bearer {key}"},
                impersonate="chrome124",
                timeout=10,
            )
            if r.status_code == 200:
                return "live", f"{len(r.json().get('data', []))} models"
            if r.status_code == 429:
                return "quota", "Đang giới hạn tốc độ (429)"
            return "invalid", f"HTTP {r.status_code}"

        if provider == "gemini":
            r = creq.get(
                f"https://generativelanguage.googleapis.com/v1beta/models?key={key}",
                impersonate="chrome124",
                timeout=10,
            )
            if r.status_code == 200:
                return "live", "Sẵn sàng (Gemini 3 Flash / TTS)"
            if r.status_code == 429:
                return "quota", "Hết quota tạm thời (429)"
            err_msg = ""
            try:
                err_msg = (r.json().get("error") or {}).get("message") or ""
            except Exception:
                pass
            return "invalid", (err_msg or f"HTTP {r.status_code}")[:110]

        if provider == "elevenlabs":
            r = creq.post(
                "https://api.elevenlabs.io/v1/text-to-speech/21m00Tcm4TlvDq8ikWAM",
                headers={"xi-api-key": key, "Accept": "audio/mpeg", "Content-Type": "application/json"},
                json={"text": ".", "model_id": "eleven_multilingual_v2"},
                impersonate="chrome124",
                timeout=12,
            )
            if r.status_code == 200:
                return "live", "Quyền TTS đầy đủ & sẵn sàng"
            body = r.text.lower()
            if "missing the permission" in body or "text_to_speech" in body:
                return "missing_permission", "Thiếu quyền text_to_speech khi tạo key"
            if r.status_code == 429 or "quota" in body:
                return "quota", "Hết ký tự miễn phí"
            return "invalid", f"HTTP {r.status_code}"
    except Exception as e:
        return "error", str(e)[:100]
    return "error", "Không xác định"


def verify_all_keys(provider: Optional[str] = None) -> Dict[str, Any]:
    """Kiểm tra sống/quota toàn bộ API key song song và cập nhật trạng thái vào vault"""
    vault = load_vault()
    targets = (provider,) if provider in PROVIDERS else PROVIDERS
    jobs: List[Tuple[str, int, str]] = []
    for p in targets:
        for idx, it in enumerate(vault[p]):
            if it.get("enabled", True):
                jobs.append((p, idx, it["key"]))

    if jobs:
        with ThreadPoolExecutor(max_workers=min(10, len(jobs))) as ex:
            results = list(ex.map(lambda j: (j[0], j[1], _probe_one_key(j[0], j[2])), jobs))
        for p, idx, (st, msg) in results:
            vault[p][idx]["status"] = st
            vault[p][idx]["last_error"] = "" if st == "live" else msg
        save_vault(vault)

    return get_masked_summary()


def get_ordered_keys(provider: str) -> List[str]:
    """Lấy danh sách key khả dụng theo thứ tự ưu tiên (live trước -> unknown -> đang hết cooldown)"""
    vault = load_vault()
    now = time.time()
    fresh: List[str] = []
    cooled: List[str] = []

    items = [it for it in vault.get(provider, []) if it.get("enabled", True) and it.get("status") not in ("invalid", "missing_permission")]
    # Ưu tiên key status == 'live' trước 'unknown'/'quota'
    items.sort(key=lambda it: 0 if it.get("status") == "live" else 1)

    for it in items:
        k = it["key"]
        if _COOLDOWN_UNTIL.get(k, 0.0) > now:
            cooled.append(k)
        else:
            fresh.append(k)
    return fresh + cooled


def mark_key_result(provider: str, key: str, status: str, error_msg: str = "", cooldown_sec: float = 0.0):
    if cooldown_sec > 0:
        _COOLDOWN_UNTIL[key] = time.time() + cooldown_sec
    if status in ("live", "invalid", "missing_permission", "quota"):
        vault = load_vault()
        changed = False
        for it in vault.get(provider, []):
            if it["key"] == key:
                if it.get("status") != status or it.get("last_error") != error_msg:
                    it["status"] = status
                    it["last_error"] = "" if status == "live" else error_msg[:120]
                    changed = True
                break
        if changed:
            save_vault(vault)


def run_with_key_rotation(provider: str, fn: Callable[[str], Any]) -> Any:
    """
    Thực thi tác vụ AI với cơ chế tự động xoay key khi gặp lỗi quota (429), quá tải (503) hoặc key chết (401/403).
    """
    keys = get_ordered_keys(provider)
    if not keys:
        raise Exception(f"Chưa có API key {provider.upper()} khả dụng trong Cài Đặt")

    last_err = None
    for k in keys:
        try:
            res = fn(k)
            mark_key_result(provider, k, "live")
            return res
        except Exception as e:
            msg = str(e)
            low = msg.lower()
            last_err = e
            if any(w in low for w in ("429", "resource_exhausted", "rate limit", "quota", "too many")):
                mark_key_result(provider, k, "quota", msg, cooldown_sec=65.0)
                print(f"[KeyRotation] {provider} {mask_key(k)} hết lượt/429 -> tự chuyển sang key tiếp theo...")
                continue
            if "missing_permission" in low or "missing the permission" in low:
                mark_key_result(provider, k, "missing_permission", msg)
                continue
            if any(w in low for w in ("401", "unauthorized", "invalid api key", "deleted or disabled", "api_key_invalid")):
                mark_key_result(provider, k, "invalid", msg)
                print(f"[KeyRotation] {provider} {mask_key(k)} không hợp lệ -> chuyển sang key tiếp theo...")
                continue
            if any(w in low for w in ("503", "unavailable", "high demand", "timeout")):
                mark_key_result(provider, k, "quota", msg, cooldown_sec=15.0)
                continue
            # Lỗi logic không liên quan key -> thử nhẹ key tiếp theo nếu còn, hoặc báo lỗi
            continue

    raise Exception(f"{provider.upper()}: Đã thử hết {len(keys)} key nhưng chưa thành công ({str(last_err)[:140]})")
