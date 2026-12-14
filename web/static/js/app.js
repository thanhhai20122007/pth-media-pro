let currentFilter = 'all';
let tasksCache = [];
let ws = null;
let currentPreviewPath = '';
let currentPreviewTaskId = null;
let _lastWsActivity = Date.now();
let _loadingTasks = false;
let _loadingStats = false;
let _checkingSmartMode = false;
let _lastSmartBannerKey = '';

async function fetchWithTimeout(url, options = {}, timeoutMs = 15000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
        return await fetch(url, { ...options, signal: controller.signal });
    } finally {
        clearTimeout(timer);
    }
}

// ==================== QUẢN LÝ PHIÊN THIẾT BỊ / NGƯỜI DÙNG (SESSION ISOLATION) ====================
function getSessionId() {
    let sid = localStorage.getItem('pth_session_id');
    if (!sid) {
        sid = 'usr_' + Math.random().toString(36).substring(2, 9) + '_' + Date.now().toString(36);
        localStorage.setItem('pth_session_id', sid);
    }
    return sid;
}

// ==================== KHỞI TẠO HỆ THỐNG ====================
document.addEventListener('DOMContentLoaded', () => {
    const sid = getSessionId();
    const sessionBadge = document.getElementById('sessionBadge');
    if (sessionBadge) {
        sessionBadge.textContent = sid.substring(0, 10) + '...';
        sessionBadge.title = `Mã phiên của bạn: ${sid}`;
    }

    initWebSocket();
    loadTasks();
    loadStats();
    loadSettings();
    checkSmartModeStatus();

    // Lắng nghe toggle clipboard
    const cbToggle = document.getElementById('clipboardToggle');
    if (cbToggle) {
        cbToggle.addEventListener('change', async (e) => {
            await fetch('/api/settings', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ auto_clipboard: e.target.checked })
            });
            showToast(e.target.checked ? 'Đã bật tự động bắt link Clipboard' : 'Đã tắt bắt link Clipboard', 'info');
        });
    }

    // Tự động đồng bộ thống kê mỗi 5s (tạm dừng khi tab ẩn để tiết kiệm CPU/pin)
    setInterval(() => {
        if (!document.hidden) loadStats();
    }, 5000);

    // Kiểm tra trạng thái Node máy tính mỗi 30s (chỉ render lại khi có thay đổi)
    setInterval(() => {
        if (!document.hidden) checkSmartModeStatus();
    }, 30000);
});

// ==================== WEBSOCKET ====================
function initWebSocket() {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const sid = getSessionId();
    const wsUrl = `${protocol}//${window.location.host}/ws?session_id=${encodeURIComponent(sid)}`;

    ws = new WebSocket(wsUrl);

    ws.onopen = () => {
        console.log('[WebSocket] Đã kết nối với phiên riêng tư:', sid);
        loadTasks();
        loadStats();
    };

    ws.onmessage = (event) => {
        try {
            const data = JSON.parse(event.data);
            handleWsMessage(data);
        } catch (e) {
            console.error('Lỗi phân tích WebSocket message:', e);
        }
    };

    ws.onclose = () => {
        console.warn('[WebSocket] Mất kết nối, đang thử kết nối lại sau 2s...');
        setTimeout(initWebSocket, 2000);
    };

    ws.onerror = (err) => {
        console.error('[WebSocket] Lỗi kết nối:', err);
        ws.close();
    };
}

function handleWsMessage(payload) {
    const { event, data, session_id } = payload;
    const mySid = getSessionId();

    // Kiểm tra tính độc lập phiên: Nếu thông điệp chỉ dành cho phiên khác thì bỏ qua
    const targetSid = session_id || (data && data.session_id);
    if (targetSid && targetSid !== mySid && targetSid !== 'default') {
        return;
    }

    switch (event) {
        case 'clipboard_detected':
            showToast(`🔥 Đã bắt link: ${data.url}`, 'success');
            loadTasks();
            loadStats();
            break;

        case 'task_added':
        case 'batch_added':
        case 'task_retry':
            loadTasks();
            loadStats();
            break;

        case 'task_start':
            _lastWsActivity = Date.now();
            if (data && data.id) {
                updateTaskProgressInDom(data.id, data.progress || 2, 'Khởi động...', data.status || 'DOWNLOADING');
            }
            break;

        case 'task_progress':
            _lastWsActivity = Date.now();
            if (data && data.id) {
                const cached = tasksCache.find(t => t.id === data.id);
                if (cached) {
                    cached.progress = data.progress;
                    if (data.speed) cached.speed = data.speed;
                    if (data.status) cached.status = data.status;
                }
                updateTaskProgressInDom(data.id, data.progress, data.speed, data.status);
            }
            break;

        case 'task_done':
            _lastWsActivity = Date.now();
            showToast(`✅ Đã tải xong video!`, 'success');
            loadTasks();
            loadStats();
            break;

        case 'task_error':
            _lastWsActivity = Date.now();
            showToast(`❌ Lỗi ID #${data.id}: ${data.error}`, 'error');
            loadTasks();
            loadStats();
            break;

        case 'server_info':
            handleServerVersion(data);
            break;

        case 'settings_updated':
            // Cài đặt chung
            break;

        default:
            loadTasks();
            break;
    }
}

// ==================== AUTO UPDATE ENGINE ====================
let updateDetected = false;

function handleServerVersion(data) {
    if (!data || !data.build_id) return;
    const serverBuildId = String(data.build_id).trim();
    const clientBuildId = String(window.APP_BUILD_ID || '').trim();

    // Nếu chưa khởi tạo hoặc build_id giống hệt nhau thì bỏ qua
    if (!clientBuildId || clientBuildId.includes('__BUILD_ID__') || serverBuildId === clientBuildId) {
        return;
    }

    if (updateDetected) return;
    updateDetected = true;

    console.log(`[AutoUpdate] Máy chủ vừa build phiên bản mới: ${clientBuildId} -> ${serverBuildId}`);

    const isDownloading = tasksCache.some(t => t.status === 'DOWNLOADING' || t.status === 'PROCESSING');
    if (!isDownloading) {
        showToast('🚀 Hệ thống vừa được cập nhật bản mới nhất! Đang tự động làm mới...', 'success');
        setTimeout(() => {
            window.location.reload(true);
        }, 1500);
    } else {
        const banner = document.getElementById('updateBanner');
        if (banner) banner.classList.remove('hidden');
    }
}

// Tự động kiểm tra bản cập nhật định kỳ mỗi 45 giây (bỏ qua khi tab ẩn)
setInterval(async () => {
    if (document.hidden) return;
    try {
        const res = await fetchWithTimeout('/api/version', {}, 8000);
        if (res.ok) {
            const data = await res.json();
            handleServerVersion(data);
        }
    } catch (e) {}
}, 45000);

// Khi người dùng mở lại tab hoặc quay lại màn hình điện thoại
document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') {
        fetchWithTimeout('/api/version', {}, 8000)
            .then(res => res.json())
            .then(handleServerVersion)
            .catch(() => {});
        loadStats();
    }
});

// Cập nhật mượt mà thanh tiến trình trực tiếp trong DOM
function updateTaskProgressInDom(taskId, progress, speed, status) {
    const bar = document.getElementById(`bar-${taskId}`);
    const pct = document.getElementById(`pct-${taskId}`);
    const spd = document.getElementById(`spd-${taskId}`);
    const badge = document.getElementById(`badge-${taskId}`);

    if (bar && progress !== undefined && progress !== null) bar.style.width = `${progress}%`;
    if (pct && progress !== undefined && progress !== null) pct.textContent = `${progress}%`;
    if (spd && speed) spd.textContent = speed;
    if (badge && status) {
        if (status === 'PROCESSING') {
            badge.className = 'px-2 py-0.5 rounded text-[11px] font-bold bg-purple-500/20 text-purple-400 border border-purple-500/30 animate-pulse';
            badge.textContent = 'ĐANG RENDER';
        } else if (status === 'DOWNLOADING') {
            badge.className = 'px-2 py-0.5 rounded text-[11px] font-bold bg-amber-500/20 text-amber-400 border border-amber-500/30 animate-pulse';
            badge.textContent = 'ĐANG TẢI';
        }
    }
}

// ==================== TẢI DỮ LIỆU TÁC VỤ ====================
async function loadTasks() {
    if (_loadingTasks) return;
    _loadingTasks = true;
    try {
        const sid = getSessionId();
        const res = await fetchWithTimeout(`/api/tasks?limit=100&session_id=${encodeURIComponent(sid)}`, {}, 12000);
        if (!res.ok) return;
        const data = await res.json();
        tasksCache = data.tasks || [];
        renderTasks();
    } catch (err) {
        console.error('Lỗi nạp tác vụ:', err);
    } finally {
        _loadingTasks = false;
    }
}

async function loadStats() {
    if (_loadingStats) return;
    _loadingStats = true;
    try {
        const sid = getSessionId();
        const res = await fetchWithTimeout(`/api/stats?session_id=${encodeURIComponent(sid)}`, {}, 10000);
        if (!res.ok) return;
        const stats = await res.json();
        document.getElementById('statTotal').textContent = stats.total || 0;
        document.getElementById('statCompleted').textContent = stats.completed || 0;
        document.getElementById('statPending').textContent = stats.pending || 0;
        document.getElementById('statSize').textContent = formatBytes(stats.total_size || 0);
        document.getElementById('taskCountBadge').textContent = stats.total || 0;

        // Chỉ gọi loadTasks() khi có thay đổi số lượng/trạng thái hoặc WebSocket im ắng quá 4.5s lúc đang tải
        const localDone = tasksCache.filter(t => ['DONE', 'READY'].includes(t.status)).length;
        const localFailed = tasksCache.filter(t => t.status === 'FAILED').length;
        const hasActiveLocal = tasksCache.some(t => ['PENDING', 'DOWNLOADING', 'PROCESSING'].includes(t.status));
        const countChanged = (
            Number(stats.total || 0) !== tasksCache.length ||
            Number(stats.completed || 0) !== localDone ||
            Number(stats.failed || 0) !== localFailed
        );
        const wsSilentTooLong = (hasActiveLocal || Number(stats.pending || 0) > 0) && (Date.now() - _lastWsActivity > 4500);
        if (countChanged || wsSilentTooLong) {
            await loadTasks();
        }
    } catch (err) {
        console.error('Lỗi nạp thống kê:', err);
    } finally {
        _loadingStats = false;
    }
}

let globalSettingsCache = {};
let wmLogoImageObj = null;

async function loadLogoInfo() {
    try {
        const res = await fetch('/api/watermark/logo-info');
        if (!res.ok) return;
        const info = await res.json();
        const nameEl = document.getElementById('wmLogoFilenameText');
        const thumbEl = document.getElementById('wmLogoThumbImg');
        const resetBtn = document.getElementById('btnResetCustomLogo');
        if (nameEl) nameEl.textContent = info.filename || 'assets/logo.png';
        if (resetBtn) resetBtn.classList.toggle('hidden', !info.has_custom);
        if (info.preview_url) {
            if (thumbEl) {
                thumbEl.src = info.preview_url;
                thumbEl.style.display = '';
            }
            const img = new Image();
            img.onload = () => {
                wmLogoImageObj = img;
                renderWmPreviewCanvas();
            };
            img.src = info.preview_url;
        }
    } catch (_) {}
}

async function uploadCustomLogoFile(input) {
    const f = input?.files?.[0];
    if (!f) return;
    if (f.size > 10 * 1024 * 1024) {
        showToast('Ảnh logo tối đa 10MB!', 'warning');
        return;
    }
    const fd = new FormData();
    fd.append('file', f);
    showToast('Đang tải lên logo thương hiệu...', 'info');
    try {
        const res = await fetch('/api/watermark/upload-logo', { method: 'POST', body: fd });
        const data = await res.json();
        if (res.ok) {
            showToast('✅ Đã lưu logo thương hiệu riêng của bạn!', 'success');
            await loadLogoInfo();
            const pedType = document.getElementById('pedWmType');
            if (pedType) pedType.value = 'image';
            const inType = document.getElementById('inlineWmType');
            if (inType) inType.value = 'image';
        } else {
            showToast(data.detail || 'Lỗi khi tải logo', 'error');
        }
    } catch (e) {
        showToast('Lỗi kết nối khi tải logo', 'error');
    } finally {
        if (input) input.value = '';
    }
}

async function deleteCustomLogoFile() {
    try {
        const res = await fetch('/api/watermark/logo', { method: 'DELETE' });
        if (res.ok) {
            showToast('Đã khôi phục logo mặc định', 'info');
            await loadLogoInfo();
        }
    } catch (_) {}
}

function syncControlsFromSettings(settings) {
    if (!settings) return;
    globalSettingsCache = settings;

    const setVal = (id, val) => {
        const el = document.getElementById(id);
        if (el && val !== undefined && val !== null) el.value = String(val);
    };
    const setChk = (id, val) => {
        const el = document.getElementById(id);
        if (el && val !== undefined && val !== null) el.checked = Boolean(val);
    };

    setChk('clipboardToggle', settings.auto_clipboard);
    setChk('settingAntiDup', settings.anti_duplicate);
    setChk('settingAutoWatermark', settings.auto_watermark);
    setChk('settingBlurBg', settings.blur_background);
    setVal('settingHashtags', settings.custom_hashtags);
    setVal('settingMaxWorkers', settings.max_concurrent_downloads);

    // Sync inline 4-mode customizer
    setChk('inlineStripMeta', settings.strip_metadata !== undefined ? settings.strip_metadata : true);
    setChk('inlineAutoCompress', settings.auto_compress);
    setVal('inlineCompressCrf', settings.compress_crf || 26);

    setVal('inlineWmType', settings.watermark_type || 'text');
    setVal('inlineWmText', settings.watermark_text || '@PTH_Media');
    setVal('inlineWmPos', settings.watermark_position || 'bottom_right');
    setVal('inlineWmOpacity', settings.watermark_opacity !== undefined ? String(Number(settings.watermark_opacity).toFixed(2).replace(/\.00$/, '.0').replace(/0$/, '')) : '0.85');
    // Match closest select option for inlineWmOpacity
    const opSel = document.getElementById('inlineWmOpacity');
    if (opSel && settings.watermark_opacity !== undefined) {
        const opv = parseFloat(settings.watermark_opacity);
        opSel.value = opv >= 0.95 ? '1.0' : (opv >= 0.75 ? '0.85' : (opv >= 0.55 ? '0.65' : '0.40'));
    }

    setVal('inlineAudioBitrate', settings.audio_bitrate || '320k');
    if (settings.audio_speed !== undefined) {
        const aSpd = parseFloat(settings.audio_speed);
        setVal('inlineAudioSpeed', Math.abs(aSpd - 1.0) < 0.005 ? '1.0' : String(aSpd));
    }

    setVal('inlineReupRes', settings.target_resolution || '1080x1920');
    setVal('inlineReupCrop', settings.reup_crop_mode || 'blur');
    if (settings.speed_factor !== undefined) {
        const sf = Number(settings.speed_factor).toFixed(2);
        setVal('inlineReupSpeed', ['1.00', '1.02', '1.04', '1.06'].includes(sf) ? sf : '1.02');
    }
    if (settings.zoom_factor !== undefined) {
        const zf = Number(settings.zoom_factor).toFixed(2);
        setVal('inlineReupZoom', ['1.00', '1.02', '1.04'].includes(zf) ? zf : '1.02');
    }
    setChk('inlineReupMirror', settings.reup_mirror);
    setChk('inlineReupWm', settings.reup_include_watermark);

    // Sync inline TikTok Slideshow customizer
    setVal('inlineSlideTiming', settings.slideshow_timing || 'fit_music');
    if (settings.slideshow_sec_per_slide !== undefined) {
        const sVal = Number(settings.slideshow_sec_per_slide).toFixed(1);
        setVal('inlineSlideSec', ['2.0', '3.0', '4.0', '5.0', '6.0'].includes(sVal) ? sVal : '3.0');
    }
    setVal('inlineSlideRes', settings.slideshow_resolution || '1080x1920');
    setVal('inlineSlideTrans', settings.slideshow_transition || 'fade');
    setChk('inlineSlideMusic', settings.slideshow_include_music !== undefined ? settings.slideshow_include_music : true);
    setChk('inlineSlideLive', settings.slideshow_use_live ?? false);

    // Sync watermarkModal controls
    setVal('wmTextInput', settings.watermark_text || '@PTH_Media');
    setVal('wmFontSize', settings.watermark_font_size || 36);
    setVal('wmFontColor', settings.watermark_font_color || 'white');
    setVal('wmScaleFactor', settings.watermark_scale !== undefined ? Number(settings.watermark_scale).toFixed(2) : '0.20');
    if (settings.watermark_opacity !== undefined) {
        const pct = Math.round(parseFloat(settings.watermark_opacity) * 100);
        setVal('wmOpacitySlider', pct);
        const lbl = document.getElementById('wmOpacityLabel');
        if (lbl) lbl.textContent = `${pct}%`;
    }
    if (settings.watermark_position) {
        const r = document.querySelector(`input[name="wmPosition"][value="${settings.watermark_position}"]`);
        if (r) r.checked = true;
    }
}

async function loadSettings() {
    try {
        const res = await fetch('/api/settings');
        const settings = await res.json();
        syncControlsFromSettings(settings);
        const curMode = document.querySelector('input[name="downloadMode"]:checked')?.value || 'video';
        onDownloadModeChange(curMode);
        await loadCookieStatus();
        loadLogoInfo();
    } catch (err) {
        console.error('Lỗi nạp cài đặt:', err);
    }
}

async function loadCookieStatus() {
    try {
        const res = await fetch('/api/cookies/status');
        const data = await res.json();
        const badge = document.getElementById('cookieStatusBadge');
        const infoText = document.getElementById('cookieInfoText');
        const btnClear = document.getElementById('btnClearCookie');

        if (data.has_cookies) {
            if (badge) {
                badge.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/30';
                badge.innerHTML = '<i class="fa-solid fa-circle-check mr-1"></i>Đã kích hoạt Cookie';
            }
            if (infoText) {
                const doms = data.domains && data.domains.length > 0 ? data.domains.join(', ') : 'facebook.com';
                infoText.textContent = `🟢 Đã lưu (${data.size} B) - Miền: ${doms} - Cập nhật: ${data.updated_at || 'Mới nhất'}`;
            }
            if (btnClear) btnClear.classList.remove('hidden');
        } else {
            if (badge) {
                badge.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/30';
                badge.innerHTML = '<i class="fa-solid fa-shield-halved mr-1"></i>Chế độ Không Cookie';
            }
            if (infoText) {
                infoText.textContent = '🟢 Hệ thống tự động lách không cần Cookie cho mọi nền tảng công khai';
            }
            if (btnClear) btnClear.classList.add('hidden');
        }
    } catch (e) {
        console.error('Lỗi kiểm tra cookie:', e);
    }
}

async function saveCookies() {
    const input = document.getElementById('settingCookieInput');
    if (!input) return;
    const content = input.value.trim();
    if (!content) {
        showToast('Vui lòng dán chuỗi cookie (c_user=...; xs=...) hoặc file cookies.txt!', 'warning');
        return;
    }

    try {
        const res = await fetch('/api/cookies', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ cookie_content: content })
        });
        const data = await res.json();
        if (res.ok) {
            showToast(data.message || '✅ Đã lưu và kích hoạt Cookie thành công!', 'success');
            input.value = '';
            await loadCookieStatus();
        } else {
            showToast(data.detail || 'Lỗi khi lưu cookie', 'error');
        }
    } catch (e) {
        showToast('Lỗi mạng khi lưu cookie', 'error');
    }
}

async function clearCookies() {
    if (!confirm('Bạn có chắc muốn xóa Cookie Facebook đã lưu không?')) return;
    try {
        const res = await fetch('/api/cookies', { method: 'DELETE' });
        const data = await res.json();
        showToast(data.message || 'Đã xóa cookie', 'info');
        await loadCookieStatus();
    } catch (e) {
        showToast('Lỗi khi xóa cookie', 'error');
    }
}

async function pasteCookieFromClipboard() {
    try {
        const text = await navigator.clipboard.readText();
        if (text) {
            const inp = document.getElementById('settingCookieInput');
            if (inp) {
                inp.value = text.trim();
                showToast('Đã dán Cookie từ bộ nhớ tạm! Bấm "Lưu Cookie" để kích hoạt.', 'info');
            }
        }
    } catch (e) {
        showToast('Vui lòng cấp quyền truy cập Clipboard cho trình duyệt', 'warning');
    }
}

async function saveSettings() {
    const payload = {
        anti_duplicate: document.getElementById('settingAntiDup').checked,
        auto_watermark: document.getElementById('settingAutoWatermark')?.checked || false,
        blur_background: document.getElementById('settingBlurBg').checked,
        custom_hashtags: document.getElementById('settingHashtags').value.trim(),
        max_concurrent_downloads: parseInt(document.getElementById('settingMaxWorkers').value) || 4
    };
    try {
        await fetch('/api/settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        showToast('Đã lưu cấu hình thành công!', 'success');
        closeModal('settingsModal');
    } catch (e) {
        showToast('Lỗi khi lưu cài đặt', 'error');
    }
}

let modeCustomizerExpanded = true;

function onDownloadModeChange(mode) {
    const bar = document.getElementById('modeCustomizerBar');
    const titleEl = document.getElementById('modeCustomizerTitle');
    const iconEl = document.getElementById('modeCustomizerIcon');
    const panels = {
        video: {
            id: 'inlineCfgVideo',
            title: 'Tùy chỉnh: Video Sạch (Không Logo)',
            border: 'border-emerald-500/35',
            text: 'text-emerald-400',
            icon: 'fa-solid fa-video text-emerald-400',
        },
        watermarked: {
            id: 'inlineCfgWatermarked',
            title: 'Tùy chỉnh: Đóng Dấu Bản Quyền (Chữ / Logo PNG)',
            border: 'border-pink-500/35',
            text: 'text-pink-400',
            icon: 'fa-solid fa-stamp text-pink-400',
        },
        audio: {
            id: 'inlineCfgAudio',
            title: 'Tùy chỉnh: Tách Nhạc MP3 320k',
            border: 'border-teal-500/35',
            text: 'text-teal-400',
            icon: 'fa-solid fa-music text-teal-400',
        },
        processed: {
            id: 'inlineCfgProcessed',
            title: 'Tùy chỉnh: Lách Bản Quyền 9:16 (FFmpeg)',
            border: 'border-purple-500/35',
            text: 'text-purple-400',
            icon: 'fa-solid fa-wand-magic-sparkles text-purple-400',
        },
        slideshow: {
            id: 'inlineCfgSlideshow',
            title: 'Tùy chỉnh: TikTok Video Ảnh & Nhạc (Slideshow)',
            border: 'border-sky-500/35',
            text: 'text-sky-400',
            icon: 'fa-solid fa-images text-sky-400',
        },
    };
    const cfg = panels[mode] || panels.video;

    Object.values(panels).forEach(p => {
        document.getElementById(p.id)?.classList.toggle('hidden', p.id !== cfg.id);
    });
    if (bar) {
        bar.className = `p-3 rounded-xl bg-slate-900/90 border ${cfg.border} space-y-2.5 text-xs transition-all`;
    }
    if (titleEl) {
        titleEl.textContent = cfg.title;
        titleEl.className = `font-bold ${cfg.text}`;
    }
    if (iconEl) {
        iconEl.className = cfg.icon;
    }
    if (!modeCustomizerExpanded) {
        toggleModeCustomizerBody(true);
    }
}

function toggleModeCustomizerBody(forceOpen = null) {
    const body = document.getElementById('modeCustomizerBody');
    const btn = document.getElementById('btnToggleModeCustomizer');
    if (!body) return;
    modeCustomizerExpanded = (forceOpen !== null) ? forceOpen : body.classList.contains('hidden');
    body.classList.toggle('hidden', !modeCustomizerExpanded);
    if (btn) {
        btn.innerHTML = modeCustomizerExpanded
            ? '<i class="fa-solid fa-chevron-up"></i>'
            : '<i class="fa-solid fa-chevron-down"></i>';
    }
}

function toggleWatermarkInlineBar(show) {
    if (show) onDownloadModeChange('watermarked');
}

function collectInlineSettingsPayload(mode) {
    return {
        download_mode: mode || (document.querySelector('input[name="downloadMode"]:checked')?.value || 'video'),
        strip_metadata: document.getElementById('inlineStripMeta')?.checked ?? true,
        auto_compress: document.getElementById('inlineAutoCompress')?.checked ?? false,
        compress_crf: parseInt(document.getElementById('inlineCompressCrf')?.value || '26', 10),
        watermark_type: document.getElementById('inlineWmType')?.value || 'text',
        watermark_text: document.getElementById('inlineWmText')?.value.trim() || '@PTH_Media',
        watermark_position: document.getElementById('inlineWmPos')?.value || 'bottom_right',
        watermark_opacity: parseFloat(document.getElementById('inlineWmOpacity')?.value || '0.85'),
        audio_bitrate: document.getElementById('inlineAudioBitrate')?.value || '320k',
        audio_speed: parseFloat(document.getElementById('inlineAudioSpeed')?.value || '1.0'),
        target_resolution: document.getElementById('inlineReupRes')?.value || '1080x1920',
        reup_crop_mode: document.getElementById('inlineReupCrop')?.value || 'blur',
        blur_background: (document.getElementById('inlineReupCrop')?.value || 'blur') === 'blur',
        speed_factor: parseFloat(document.getElementById('inlineReupSpeed')?.value || '1.02'),
        zoom_factor: parseFloat(document.getElementById('inlineReupZoom')?.value || '1.02'),
        reup_mirror: document.getElementById('inlineReupMirror')?.checked ?? false,
        reup_include_watermark: document.getElementById('inlineReupWm')?.checked ?? false,
        slideshow_timing: document.getElementById('inlineSlideTiming')?.value || 'fit_music',
        slideshow_sec_per_slide: parseFloat(document.getElementById('inlineSlideSec')?.value || '3.0'),
        slideshow_resolution: document.getElementById('inlineSlideRes')?.value || '1080x1920',
        slideshow_transition: document.getElementById('inlineSlideTrans')?.value || 'fade',
        slideshow_include_music: document.getElementById('inlineSlideMusic')?.checked ?? true,
        slideshow_use_live: document.getElementById('inlineSlideLive')?.checked ?? false,
    };
}

async function saveInlineModePreset(silent = false) {
    const mode = document.querySelector('input[name="downloadMode"]:checked')?.value || 'video';
    const payload = collectInlineSettingsPayload(mode);
    try {
        const res = await fetch('/api/settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
        const data = await res.json();
        if (res.ok && data.settings) {
            globalSettingsCache = data.settings;
            if (!silent) showToast('✅ Đã lưu tùy chỉnh cho chế độ đang chọn!', 'success');
        }
    } catch (_) {
        if (!silent) showToast('Không thể lưu cấu hình', 'error');
    }
}

// ==================== RENDER DANH SÁCH (CẬP NHẬT TỐI ƯU KHÔNG GIẬT NHÁY) ====================
function _taskStructSig(task) {
    const vars = Array.isArray(task.available_variants)
        ? task.available_variants.map(v => `${v.key}:${v.file_size || 0}`).join(',')
        : '';
    const raw = [
        task.id,
        task.status,
        task.title || '',
        task.author || '',
        task.thumbnail || '',
        task.file_size || 0,
        task.duration || 0,
        task.error_log || '',
        task.is_slideshow ? 1 : 0,
        task.photo_count || 0,
        task.audio_only ? 1 : 0,
        vars,
    ].join('|');
    let h = 2166136261;
    for (let i = 0; i < raw.length; i++) {
        h ^= raw.charCodeAt(i);
        h = Math.imul(h, 16777619);
    }
    return (h >>> 0).toString(36);
}

function buildTaskCardHtml(task, sig) {
    const isDone = ['DONE', 'READY'].includes(task.status);
    const isProcessing = ['DOWNLOADING', 'PROCESSING'].includes(task.status);
    const isFailed = task.status === 'FAILED';
    const isAudioOnly = Boolean(task.audio_only) || (String(task.final_path || '').toLowerCase().endsWith('.mp3') && String(task.raw_path || '').toLowerCase().endsWith('.mp3'));

    // Icon nền tảng
    let platformIcon = '<i class="fa-solid fa-globe text-slate-400"></i>';
    if (task.platform === 'tiktok') platformIcon = '<i class="fa-brands fa-tiktok text-pink-400"></i>';
    else if (task.platform === 'youtube') platformIcon = '<i class="fa-brands fa-youtube text-red-500"></i>';
    else if (task.platform === 'facebook') platformIcon = '<i class="fa-brands fa-facebook text-blue-500"></i>';
    else if (task.platform === 'instagram') platformIcon = '<i class="fa-brands fa-instagram text-fuchsia-400"></i>';
    else if (task.platform === 'threads') platformIcon = '<i class="fa-brands fa-threads text-white"></i>';
    else if (task.platform === 'telegram') platformIcon = '<i class="fa-brands fa-telegram text-sky-400"></i>';
    else if (task.platform === 'twitter') platformIcon = '<i class="fa-brands fa-x-twitter text-slate-200"></i>';
    else if (task.platform === 'douyin') platformIcon = '<i class="fa-solid fa-play text-orange-400"></i>';

    // Badge trạng thái
    let statusBadge = '';
    if (task.status === 'DONE') {
        statusBadge = `<span id="badge-${task.id}" class="px-2 py-0.5 rounded text-[11px] font-bold bg-emerald-500/20 text-emerald-400 border border-emerald-500/30">HOÀN TẤT</span>`;
    } else if (task.status === 'READY') {
        statusBadge = `<span id="badge-${task.id}" class="px-2 py-0.5 rounded text-[11px] font-bold bg-purple-500/20 text-purple-400 border border-purple-500/30">ĐÃ CHỈNH SỬA</span>`;
    } else if (task.status === 'DOWNLOADING') {
        statusBadge = `<span id="badge-${task.id}" class="px-2 py-0.5 rounded text-[11px] font-bold bg-amber-500/20 text-amber-400 border border-amber-500/30 animate-pulse">ĐANG TẢI</span>`;
    } else if (task.status === 'PROCESSING') {
        statusBadge = `<span id="badge-${task.id}" class="px-2 py-0.5 rounded text-[11px] font-bold bg-purple-500/20 text-purple-400 border border-purple-500/30 animate-pulse">ĐANG RENDER</span>`;
    } else if (task.status === 'PENDING') {
        statusBadge = `<span id="badge-${task.id}" class="px-2 py-0.5 rounded text-[11px] font-bold bg-slate-700 text-slate-300">CHỜ TẢI</span>`;
    } else if (isFailed) {
        statusBadge = `<span id="badge-${task.id}" class="px-2 py-0.5 rounded text-[11px] font-bold bg-red-500/20 text-red-400 border border-red-500/30">THẤT BẠI</span>`;
    }

    const thumb = task.thumbnail || 'https://images.unsplash.com/photo-1618005182384-a83a8bd57fbe?w=200&auto=format&fit=crop&q=60';
    const finalFile = task.final_path || task.raw_path || '';
    const titleText = task.title || task.url;
    const variants = Array.isArray(task.available_variants) ? task.available_variants : [];
    const hasWatermarked = variants.some(v => v.key === 'watermarked');
    const isSlideshow = Boolean(task.is_slideshow && task.photo_count > 0);

    const photoGalleryChip = (isDone && isSlideshow) ? `
        <button type="button" onclick="openPlayerEditor(${task.id}, 'photos', false)" class="px-2 py-0.5 rounded-md bg-sky-500/20 hover:bg-sky-500/35 text-[10px] font-bold text-sky-300 border border-sky-400/35 flex items-center space-x-1 transition" title="Xem & tải từng ảnh gốc">
            <i class="fa-solid fa-images text-sky-400"></i>
            <span>${task.photo_count} Ảnh Gốc</span>
        </button>
    ` : '';

    const variantChipsHtml = isDone && (variants.length > 0 || isSlideshow) ? `
        <div class="flex flex-wrap items-center gap-1 pt-1">
            ${photoGalleryChip}
            ${variants.map(v => `
                <button type="button" onclick="openPlayerEditor(${task.id}, '${v.key}', false)" class="px-2 py-0.5 rounded-md bg-slate-800/90 hover:bg-indigo-600/30 text-[10px] font-semibold text-emerald-300 border border-emerald-500/25 flex items-center space-x-1 transition" title="Nhấn để xem trước bản ${v.label}">
                    <i class="fa-solid ${v.media_type === 'audio' ? 'fa-music text-teal-400' : 'fa-circle-play text-emerald-400'}"></i>
                    <span>${v.label} (${formatBytes(v.file_size)})</span>
                </button>
            `).join('')}
        </div>
    ` : '';

    return `
        <div id="task-card-${task.id}" data-sig="${sig}" class="task-card-item bg-slate-900/90 hover:bg-slate-900 border border-slate-700/80 rounded-2xl p-3.5 sm:p-4 transition-smooth flex flex-col gap-3 group shadow-md">
            <!-- Top Row: Thumbnail + Info -->
            <div class="flex items-center space-x-3.5 w-full min-w-0">
                <div class="relative w-16 h-16 sm:w-20 sm:h-20 rounded-xl overflow-hidden bg-slate-950 flex-shrink-0 border border-slate-800">
                    <img src="${thumb}" alt="thumb" loading="lazy" decoding="async" class="w-full h-full object-cover" onerror="this.src='https://images.unsplash.com/photo-1618005182384-a83a8bd57fbe?w=200&auto=format&fit=crop&q=60'">
                    ${isDone && finalFile ? `
                        <button onclick="openPlayerEditor(${task.id})" class="absolute inset-0 bg-black/40 hover:bg-black/60 flex items-center justify-center text-white text-lg transition opacity-90 sm:opacity-0 sm:group-hover:opacity-100" title="Xem &amp; Chỉnh sửa">
                            <i class="fa-solid ${isAudioOnly ? 'fa-headphones' : 'fa-play'}"></i>
                        </button>
                    ` : ''}
                </div>

                <div class="flex-1 min-w-0 space-y-1">
                    <div class="flex items-center space-x-2">
                        ${platformIcon}
                        <span class="text-xs text-slate-400 truncate max-w-[120px] sm:max-w-none">${task.author || task.platform}</span>
                        ${statusBadge}
                    </div>
                    <h4 class="text-sm font-semibold text-white truncate max-w-xl" title="${titleText}">${titleText}</h4>
                    
                    <!-- Progress bar or File info -->
                    ${isProcessing || task.status === 'PENDING' ? `
                        <div class="space-y-1 pt-1">
                            <div class="w-full bg-slate-800 rounded-full h-2 overflow-hidden border border-slate-700">
                                <div id="bar-${task.id}" class="bg-gradient-to-r from-emerald-500 to-teal-400 h-2 rounded-full transition-all duration-300" style="width: ${task.progress || 0}%"></div>
                            </div>
                            <div class="flex justify-between text-[11px] text-slate-400">
                                <span id="spd-${task.id}">${task.speed || 'Đang chuẩn bị...'}</span>
                                <span id="pct-${task.id}" class="font-bold text-emerald-400">${task.progress || 0}%</span>
                            </div>
                        </div>
                    ` : `
                        <div class="flex flex-wrap items-center gap-3 text-xs text-slate-400 pt-0.5">
                            ${task.file_size ? `<span><i class="fa-regular fa-file text-slate-500 mr-1"></i>${formatBytes(task.file_size)}</span>` : ''}
                            ${task.duration ? `<span><i class="fa-regular fa-clock text-slate-500 mr-1"></i>${Math.round(task.duration)}s</span>` : ''}
                            <span class="text-slate-500">${task.created_at || ''}</span>
                        </div>
                        ${variantChipsHtml}
                    `}

                    ${isFailed && task.error_log ? `
                        <p class="text-xs text-red-400 truncate max-w-lg"><i class="fa-solid fa-triangle-exclamation mr-1"></i>${task.error_log}</p>
                    ` : ''}
                </div>
            </div>

            <!-- Bottom Row: Các Nút Xem Trước, Chỉnh Sửa & Tải Từng Phiên Bản -->
            ${isDone && finalFile ? `
                <div class="pt-2.5 border-t border-slate-800/80 flex flex-col sm:flex-row items-stretch sm:items-center justify-between gap-2">
                    ${isAudioOnly ? `
                        <div class="flex flex-wrap gap-1.5 flex-1">
                            <button onclick="openPlayerEditor(${task.id}, 'audio', true)" class="py-2 px-3 rounded-lg bg-teal-500/20 hover:bg-teal-500/30 text-teal-300 text-xs font-bold transition flex items-center space-x-1.5 border border-teal-500/30 active:scale-95">
                                <i class="fa-solid fa-headphones"></i>
                                <span>Nghe Thử &amp; Tùy Chỉnh MP3</span>
                            </button>
                            <a href="/api/download/${task.id}?type=audio" download class="py-2 px-3 rounded-lg bg-cyan-500/20 hover:bg-cyan-500/30 text-cyan-300 text-xs font-bold transition flex items-center space-x-1.5 border border-cyan-500/30 active:scale-95">
                                <i class="fa-solid fa-cloud-arrow-down"></i>
                                <span>Tải MP3 Về Máy</span>
                            </a>
                            ${isSlideshow ? `
                                <button onclick="openPlayerEditor(${task.id}, 'photos', true)" class="py-2 px-3 rounded-lg bg-sky-500/20 hover:bg-sky-500/30 text-sky-300 text-xs font-bold transition flex items-center space-x-1.5 border border-sky-500/35 active:scale-95">
                                    <i class="fa-solid fa-images"></i>
                                    <span>Xem &amp; Tải ${task.photo_count} Ảnh</span>
                                </button>
                                <a href="/api/download/${task.id}?type=clean" download class="py-2 px-3 rounded-lg bg-emerald-500/20 hover:bg-emerald-500/30 text-emerald-300 text-xs font-bold transition flex items-center space-x-1.5 border border-emerald-500/30 active:scale-95">
                                    <i class="fa-solid fa-video"></i>
                                    <span>Ghép Video + Nhạc</span>
                                </a>
                            ` : ''}
                        </div>
                    ` : `
                        <div class="grid grid-cols-2 ${isSlideshow ? 'sm:grid-cols-6' : 'sm:grid-cols-5'} gap-1.5 flex-1">
                            <a href="/api/download/${task.id}?type=clean" download class="py-2 px-2 rounded-lg bg-emerald-500/20 hover:bg-emerald-500/30 text-emerald-400 hover:text-emerald-300 text-[11px] sm:text-xs font-bold transition flex items-center justify-center space-x-1 border border-emerald-500/30 text-center active:scale-95" title="${isSlideshow ? 'Tải Video Ảnh Slideshow có đủ nhạc nền' : 'Tải video sạch gốc không logo'}">
                                <i class="fa-solid fa-video"></i>
                                <span>${isSlideshow ? 'Video + Nhạc' : 'Video Sạch'}</span>
                            </a>

                            ${isSlideshow ? `
                                <button onclick="openPlayerEditor(${task.id}, 'photos', false)" class="py-2 px-2 rounded-lg bg-sky-500/20 hover:bg-sky-500/30 text-sky-300 hover:text-white text-[11px] sm:text-xs font-bold transition flex items-center justify-center space-x-1 border border-sky-500/35 text-center active:scale-95" title="Xem trước và tải ảnh gốc (hoặc gói ZIP)">
                                    <i class="fa-solid fa-images"></i>
                                    <span>Tải ${task.photo_count} Ảnh</span>
                                </button>
                            ` : ''}

                            <a href="/api/download/${task.id}?type=processed" download class="py-2 px-2 rounded-lg bg-purple-500/20 hover:bg-purple-500/30 text-purple-400 hover:text-purple-300 text-[11px] sm:text-xs font-bold transition flex items-center justify-center space-x-1 border border-purple-500/30 text-center active:scale-95" title="Tải video 9:16 đã lách bản quyền">
                                <i class="fa-solid fa-wand-magic-sparkles"></i>
                                <span>Lách 9:16</span>
                            </a>

                            ${hasWatermarked ? `
                                <a href="/api/download/${task.id}?type=watermarked" download class="py-2 px-2 rounded-lg bg-pink-500/20 hover:bg-pink-500/30 text-pink-300 text-[11px] sm:text-xs font-bold transition flex items-center justify-center space-x-1 border border-pink-500/35 text-center active:scale-95" title="Tải bản đã đóng dấu thương hiệu">
                                    <i class="fa-solid fa-stamp"></i>
                                    <span>Bản Đóng Dấu</span>
                                </a>
                            ` : `
                                <button onclick="openWatermarkModal(${task.id})" class="py-2 px-2 rounded-lg bg-pink-500/15 hover:bg-pink-500/25 text-pink-300 text-[11px] sm:text-xs font-bold transition flex items-center justify-center space-x-1 border border-pink-500/30 text-center active:scale-95" title="Đóng dấu &amp; xem trước">
                                    <i class="fa-solid fa-stamp"></i>
                                    <span>Đóng Dấu</span>
                                </button>
                            `}

                            <a href="/api/download/${task.id}?type=compressed" download class="py-2 px-2 rounded-lg bg-amber-500/20 hover:bg-amber-500/30 text-amber-400 hover:text-amber-300 text-[11px] sm:text-xs font-bold transition flex items-center justify-center space-x-1 border border-amber-500/30 text-center active:scale-95" title="Nén siêu nhẹ giảm 60-70% dung lượng gửi Zalo/Telegram">
                                <i class="fa-solid fa-file-zipper"></i>
                                <span>Nén Gọn</span>
                            </a>

                            <a href="/api/download/${task.id}?type=audio" download class="py-2 px-2 rounded-lg bg-cyan-500/20 hover:bg-cyan-500/30 text-cyan-400 hover:text-cyan-300 text-[11px] sm:text-xs font-bold transition flex items-center justify-center space-x-1 border border-cyan-500/30 text-center active:scale-95" title="Tách và tải âm thanh MP3">
                                <i class="fa-solid fa-music"></i>
                                <span>Tải MP3</span>
                            </a>
                        </div>
                    `}

                    <!-- Các công cụ: Xem & Chỉnh Sửa, AI Studio, Highlights, mở thư mục, xóa -->
                    <div class="flex items-center justify-end space-x-1.5 pt-1 sm:pt-0">
                        <button onclick="openPlayerEditor(${task.id}, null, true)" class="px-2.5 py-1.5 rounded-lg bg-indigo-500/25 hover:bg-indigo-500/40 text-indigo-300 hover:text-white text-[11px] sm:text-xs font-bold transition flex items-center space-x-1 border border-indigo-400/40 active:scale-95" title="Mở trình Xem Trước Các Bản Đã Chỉnh Sửa &amp; Tùy Chỉnh 4 Tính Năng">
                            <i class="fa-solid fa-sliders"></i>
                            <span>Xem &amp; Chỉnh Sửa</span>
                        </button>
                        ${!isAudioOnly ? `
                            <button onclick="openAiStudio(${task.id})" class="px-2.5 py-1.5 rounded-lg bg-purple-500/20 hover:bg-purple-500/30 text-purple-400 hover:text-purple-300 text-[11px] sm:text-xs font-bold transition flex items-center space-x-1 border border-purple-500/30 active:scale-95" title="Tạo phụ đề CapCut &amp; Lồng tiếng AI">
                                <i class="fa-solid fa-wand-magic-sparkles"></i>
                                <span class="hidden sm:inline">AI Studio</span>
                            </button>
                            <button onclick="openHighlightsModal(${task.id})" class="px-2.5 py-1.5 rounded-lg bg-cyan-500/20 hover:bg-cyan-500/30 text-cyan-400 hover:text-cyan-300 text-[11px] sm:text-xs font-bold transition flex items-center space-x-1 border border-cyan-500/30 active:scale-95" title="AI Cắt 3-5 clip ngắn 9:16 Shorts/TikTok">
                                <i class="fa-solid fa-scissors"></i>
                                <span class="hidden sm:inline">Highlights</span>
                            </button>
                        ` : ''}
                        <button onclick="openFolder('${encodeURIComponent(finalFile)}')" class="hidden sm:inline-flex p-2 rounded-lg bg-slate-800 hover:bg-slate-700 text-amber-400 hover:text-amber-300 text-xs font-semibold transition" title="Mở trong Thư mục Windows">
                            <i class="fa-regular fa-folder-open"></i>
                        </button>
                        <button onclick="deleteTask(${task.id}, true)" class="p-2 rounded-lg bg-slate-800 hover:bg-red-500/20 text-slate-400 hover:text-red-400 text-xs font-semibold transition" title="Xóa">
                            <i class="fa-regular fa-trash-can"></i>
                        </button>
                    </div>
                </div>
            ` : `
                <div class="flex items-center justify-end space-x-1.5">
                    ${isFailed ? `
                        <button onclick="retryTask(${task.id})" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-amber-400 hover:text-amber-300 text-xs font-semibold transition flex items-center space-x-1" title="Thử lại">
                            <i class="fa-solid fa-rotate-right"></i>
                            <span>Thử lại</span>
                        </button>
                    ` : ''}
                    <button onclick="deleteTask(${task.id}, true)" class="p-2 rounded-lg bg-slate-800 hover:bg-red-500/20 text-slate-400 hover:text-red-400 text-xs font-semibold transition" title="Xóa">
                        <i class="fa-regular fa-trash-can"></i>
                    </button>
                </div>
            `}
        </div>
    `;
}

function renderTasks() {
    const listEl = document.getElementById('taskList');
    if (!listEl) return;

    let filtered = tasksCache;
    if (currentFilter === 'processing') {
        filtered = tasksCache.filter(t => ['PENDING', 'DOWNLOADING', 'PROCESSING'].includes(t.status));
    } else if (currentFilter === 'done') {
        filtered = tasksCache.filter(t => ['DONE', 'READY'].includes(t.status));
    } else if (currentFilter === 'failed') {
        filtered = tasksCache.filter(t => t.status === 'FAILED');
    }

    if (filtered.length === 0) {
        if (!listEl.dataset.emptyRendered) {
            listEl.dataset.emptyRendered = '1';
            listEl.innerHTML = `
                <div class="text-center py-12 text-slate-500 space-y-2">
                    <i class="fa-solid fa-cloud-arrow-down text-4xl text-slate-600"></i>
                    <p class="text-sm">Chưa có video nào trong mục này của bạn.</p>
                </div>
            `;
        }
        return;
    }
    delete listEl.dataset.emptyRendered;

    // Kiểm tra có thể cập nhật từng thẻ (incremental) mà không phá hủy DOM cũ hay nháy ảnh thumbnail
    const existingCards = Array.from(listEl.children);
    const sameOrder = (
        existingCards.length === filtered.length &&
        existingCards.every((el, idx) => el.id === `task-card-${filtered[idx].id}`)
    );

    if (sameOrder) {
        filtered.forEach((task, idx) => {
            const cardEl = existingCards[idx];
            const sig = _taskStructSig(task);
            if (cardEl.dataset.sig !== sig) {
                cardEl.outerHTML = buildTaskCardHtml(task, sig);
            } else if (['PENDING', 'DOWNLOADING', 'PROCESSING'].includes(task.status)) {
                updateTaskProgressInDom(task.id, task.progress, task.speed, task.status);
            }
        });
        return;
    }

    listEl.innerHTML = filtered.map(task => buildTaskCardHtml(task, _taskStructSig(task))).join('');
}

// ==================== HÀNH ĐỘNG NGƯỜI DÙNG ====================
async function handleDownloadSubmit(e) {
    e.preventDefault();
    const urlInput = document.getElementById('urlInput');
    const url = urlInput.value.trim();
    if (!url) return;

    const mode = document.querySelector('input[name="downloadMode"]:checked')?.value || 'video';
    const quality = document.getElementById('qualitySelect')?.value || '1080p';

    const btn = document.getElementById('btnSubmit');

    btn.disabled = true;
    btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin"></i><span>ĐANG NẠP...</span>`;

    try {
        const [, res] = await Promise.all([
            saveInlineModePreset(true),
            fetchWithTimeout('/api/tasks', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ url: url, format_type: mode, quality: quality, session_id: getSessionId() })
            }, 15000),
        ]);
        const data = await res.json();
        if (res.ok) {
            if (data.count && data.count > 1) {
                showToast(`⚡ Đã nhận diện và nạp ${data.count} link để tải song song!`, 'success');
            } else {
                showToast('Đã nạp link vào hàng đợi tải!', 'success');
            }
            urlInput.value = '';
            loadTasks();
            loadStats();
        } else {
            showToast(data.detail || 'Lỗi khi nạp link', 'error');
        }
    } catch (err) {
        showToast('Không thể kết nối đến máy chủ', 'error');
    } finally {
        btn.disabled = false;
        btn.innerHTML = `<i class="fa-solid fa-bolt"></i><span>TẢI NGAY</span>`;
    }
}

async function handlePasteFromClipboard() {
    try {
        const text = await navigator.clipboard.readText();
        if (text) {
            const trimmed = text.trim();
            if (trimmed.includes('c_user=') || trimmed.includes('# Netscape') || (trimmed.includes('xs=') && trimmed.includes(';'))) {
                openModal('settingsModal');
                const inp = document.getElementById('settingCookieInput');
                if (inp) inp.value = trimmed;
                showToast('💡 Phát hiện Cookie! Đã tự động điền vào Cài đặt, bấm "Lưu Cookie" để kích hoạt!', 'success');
                return;
            }
            document.getElementById('urlInput').value = trimmed;
            showToast('Đã dán từ bộ nhớ tạm!', 'info');
        }
    } catch (e) {
        showToast('Vui lòng cấp quyền truy cập Clipboard cho trình duyệt', 'warning');
    }
}

function updateBatchCounter() {
    const text = document.getElementById('batchUrls')?.value || '';
    const urls = text.match(/https?:\/\/[^\s,;"'<>]+/g) || [];
    const badge = document.getElementById('batchCountBadge');
    if (badge) {
        badge.textContent = `${urls.length} link hợp lệ`;
    }
}

async function pasteAllFromClipboardToBatch() {
    try {
        const text = await navigator.clipboard.readText();
        if (text) {
            const ta = document.getElementById('batchUrls');
            if (ta) {
                ta.value = (ta.value ? ta.value + '\n' : '') + text.trim();
                updateBatchCounter();
                showToast('Đã dán các link từ Clipboard!', 'success');
            }
        }
    } catch (e) {
        showToast('Vui lòng cho phép truy cập Clipboard trên trình duyệt', 'warning');
    }
}

async function submitBatchDownload() {
    const text = document.getElementById('batchUrls').value.trim();
    if (!text) return;

    // Tách thông minh mọi link bằng Regex (chấp nhận cả xuống dòng, dấu phẩy, khoảng trắng)
    const urls = text.match(/https?:\/\/[^\s,;"'<>]+/g) || [];
    if (urls.length === 0) {
        showToast('Không tìm thấy link hợp lệ nào!', 'warning');
        return;
    }

    const mode = document.getElementById('batchFormat').value;
    const quality = document.getElementById('batchQuality')?.value || '1080p';

    try {
        const res = await fetch('/api/tasks/batch', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ urls: urls, format_type: mode, quality: quality, session_id: getSessionId() })
        });
        const data = await res.json();
        showToast(`⚡ Đã nạp ${data.count} link vào hệ thống tải song song!`, 'success');
        closeModal('batchModal');
        document.getElementById('batchUrls').value = '';
        updateBatchCounter();
        loadTasks();
        loadStats();
    } catch (e) {
        showToast('Lỗi khi nạp danh sách link', 'error');
    }
}

// Chuyển đổi tab trong Modal Tải Hàng Loạt & Playlist
function switchBatchTab(tab) {
    const linksDiv = document.getElementById('batchTabLinks');
    const playlistDiv = document.getElementById('batchTabPlaylist');
    const linksBtn = document.getElementById('tabBatchLinksBtn');
    const playlistBtn = document.getElementById('tabBatchPlaylistBtn');

    if (tab === 'playlist') {
        if (linksDiv) linksDiv.classList.add('hidden');
        if (playlistDiv) playlistDiv.classList.remove('hidden');
        if (linksBtn) {
            linksBtn.className = 'flex-1 py-2 rounded-lg text-slate-400 hover:text-white transition flex items-center justify-center space-x-1.5';
        }
        if (playlistBtn) {
            playlistBtn.className = 'flex-1 py-2 rounded-lg bg-slate-800 text-cyan-400 shadow transition flex items-center justify-center space-x-1.5';
        }
    } else {
        if (playlistDiv) playlistDiv.classList.add('hidden');
        if (linksDiv) linksDiv.classList.remove('hidden');
        if (playlistBtn) {
            playlistBtn.className = 'flex-1 py-2 rounded-lg text-slate-400 hover:text-white transition flex items-center justify-center space-x-1.5';
        }
        if (linksBtn) {
            linksBtn.className = 'flex-1 py-2 rounded-lg bg-slate-800 text-emerald-400 shadow transition flex items-center justify-center space-x-1.5';
        }
    }
}

// Bóc tách và nạp toàn bộ video của Kênh hoặc Playlist
async function submitPlaylistDownload() {
    const urlInput = document.getElementById('playlistUrlInput');
    const url = urlInput ? urlInput.value.trim() : '';
    if (!url) {
        showToast('Vui lòng nhập đường dẫn Kênh hoặc Playlist!', 'warning');
        return;
    }

    const maxItems = parseInt(document.getElementById('playlistMaxItems')?.value || '20');
    const format = document.getElementById('playlistFormat')?.value || 'video';
    const quality = document.getElementById('playlistQuality')?.value || '1080p';
    const btn = document.getElementById('btnPlaylistExtract');

    if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin mr-1"></i> Đang bóc tách kênh...`;
    }

    showToast('Đang kết nối và phân tích toàn bộ video của Kênh/Playlist...', 'info');

    try {
        const res = await fetch('/api/playlist/extract', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                url: url,
                max_items: maxItems,
                format_type: format,
                quality: quality,
                session_id: getSessionId()
            })
        });
        const data = await res.json();
        if (res.ok) {
            showToast(`🎉 Bóc tách thành công: "${data.title || 'Kênh'}" - Đã nạp ${data.added_count} video vào hàng đợi!`, 'success');
            closeModal('batchModal');
            if (urlInput) urlInput.value = '';
            loadTasks();
            loadStats();
        } else {
            showToast(data.detail || 'Không thể bóc tách kênh/playlist này', 'error');
        }
    } catch (e) {
        showToast('Lỗi kết nối khi bóc tách kênh/playlist', 'error');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = `<i class="fa-solid fa-cloud-arrow-down mr-1"></i> Bóc Tách & Tải Toàn Bộ Kênh`;
        }
    }
}

async function deleteTask(taskId, deleteFile = true) {
    if (!confirm('Bạn có chắc muốn xóa tác vụ này?')) return;
    try {
        await fetch(`/api/tasks/${taskId}?delete_file=${deleteFile}`, { method: 'DELETE' });
        showToast('Đã xóa tác vụ', 'info');
        loadTasks();
        loadStats();
    } catch (e) {
        showToast('Lỗi khi xóa', 'error');
    }
}

async function retryTask(taskId) {
    try {
        await fetch(`/api/tasks/${taskId}/retry`, { method: 'POST' });
        showToast('Đang thử lại tác vụ...', 'info');
        loadTasks();
    } catch (e) {
        showToast('Lỗi khi thử lại', 'error');
    }
}

async function processAntiDuplicate(taskId) {
    try {
        await fetch(`/api/tasks/${taskId}/process`, { method: 'POST' });
        showToast('Bắt đầu xử lý lách bản quyền FFmpeg 9:16...', 'info');
        loadTasks();
    } catch (e) {
        showToast('Lỗi khi kích hoạt render', 'error');
    }
}

async function extractAudio(taskId) {
    try {
        await fetch(`/api/tasks/${taskId}/extract-audio`, { method: 'POST' });
        showToast('Đang trích xuất tệp âm thanh MP3...', 'info');
        loadTasks();
    } catch (e) {
        showToast('Lỗi khi tách âm thanh', 'error');
    }
}

async function openFolder(typeOrPath) {
    try {
        let payload = {};
        if (['all', 'videos', 'audios', 'processed'].includes(typeOrPath)) {
            payload.type = typeOrPath;
        } else {
            payload.path = decodeURIComponent(typeOrPath);
        }
        await fetch('/api/open-folder', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
    } catch (e) {
        console.error('Lỗi mở thư mục:', e);
    }
}

function triggerLoginSession() {
    openModal('settingsModal');
    setTimeout(() => {
        const inp = document.getElementById('settingCookieInput');
        if (inp) {
            inp.focus();
            inp.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
    }, 150);
}

function openCurrentVideoFolder() {
    if (currentPreviewPath) {
        openFolder(currentPreviewPath);
    }
}

// ==================== VIDEO / AUDIO / SLIDESHOW PREVIEW & CUSTOM EDITOR STUDIO ====================
let currentPreviewVariants = [];
let currentActiveVariantKey = 'clean';
let currentPreviewPhotos = [];
let currentPreviewPhotoMeta = null;

function playVideo(taskId, encodedPath, encodedTitle) {
    if (taskId) {
        openPlayerEditor(taskId, null, false);
        return;
    }
    const rawPath = encodedPath ? decodeURIComponent(encodedPath) : '';
    const title = encodedTitle ? decodeURIComponent(encodedTitle) : 'Xem trước';
    currentPreviewPath = rawPath;
    currentPreviewTaskId = null;

    const modal = document.getElementById('playerModal');
    const video = document.getElementById('videoElement');
    const titleEl = document.getElementById('playerTitle');
    if (titleEl) titleEl.textContent = title;
    document.getElementById('playerVideoWrap')?.classList.remove('hidden');
    document.getElementById('playerAudioWrap')?.classList.add('hidden');
    document.getElementById('playerPhotosWrap')?.classList.add('hidden');
    if (video) {
        video.src = `/media/preview?path=${encodeURIComponent(rawPath)}`;
        video.load();
        video.play().catch(() => {});
    }
    openModal('playerModal');
}

function populatePlayerEditorDefaults(meta = null) {
    const s = globalSettingsCache || {};
    const setVal = (id, v) => {
        const el = document.getElementById(id);
        if (el && v !== undefined && v !== null) el.value = String(v);
    };
    const setChk = (id, v) => {
        const el = document.getElementById(id);
        if (el && v !== undefined && v !== null) el.checked = Boolean(v);
    };

    setVal('pedCompressHeight', s.compress_height || 720);
    setVal('pedCompressCrf', s.compress_crf || 26);

    setVal('pedWmType', document.getElementById('inlineWmType')?.value || s.watermark_type || 'text');
    setVal('pedWmText', document.getElementById('inlineWmText')?.value || s.watermark_text || '@PTH_Media');
    setVal('pedWmPos', document.getElementById('inlineWmPos')?.value || s.watermark_position || 'bottom_right');
    setVal('pedWmColor', s.watermark_font_color || 'white');
    const opPct = s.watermark_opacity !== undefined ? Math.round(parseFloat(s.watermark_opacity) * 100) : 85;
    setVal('pedWmOpacity', opPct);
    const pedOpLbl = document.getElementById('pedWmOpLbl');
    if (pedOpLbl) pedOpLbl.textContent = `${opPct}%`;

    setVal('pedAudioBitrate', document.getElementById('inlineAudioBitrate')?.value || s.audio_bitrate || '320k');
    setVal('pedAudioSpeed', document.getElementById('inlineAudioSpeed')?.value || s.audio_speed || '1.0');
    setChk('pedAudioStripMeta', s.strip_metadata !== undefined ? s.strip_metadata : true);

    setVal('pedReupRes', document.getElementById('inlineReupRes')?.value || s.target_resolution || '1080x1920');
    setVal('pedReupCrop', document.getElementById('inlineReupCrop')?.value || s.reup_crop_mode || 'blur');
    setVal('pedReupSpeed', document.getElementById('inlineReupSpeed')?.value || '1.02');
    setVal('pedReupZoom', document.getElementById('inlineReupZoom')?.value || '1.02');
    setChk('pedReupMirror', document.getElementById('inlineReupMirror')?.checked ?? s.reup_mirror ?? false);
    setChk('pedReupIncludeWm', document.getElementById('inlineReupWm')?.checked ?? s.reup_include_watermark ?? false);

    // Slideshow defaults
    const sc = (meta && meta.slideshow_config) || {};
    setVal('pedSlideTiming', sc.timing_mode || document.getElementById('inlineSlideTiming')?.value || s.slideshow_timing || 'fit_music');
    setVal('pedSlideSec', String(Math.round(sc.sec_per_slide || parseFloat(document.getElementById('inlineSlideSec')?.value || s.slideshow_sec_per_slide || 3))));
    setVal('pedSlideRes', sc.resolution || document.getElementById('inlineSlideRes')?.value || s.slideshow_resolution || '1080x1920');
    setVal('pedSlideTrans', sc.transition || document.getElementById('inlineSlideTrans')?.value || s.slideshow_transition || 'fade');
    setChk('pedSlideMusic', sc.include_music !== undefined ? sc.include_music : (s.slideshow_include_music ?? true));
    setChk('pedSlideLive', sc.use_live !== undefined ? sc.use_live : (s.slideshow_use_live ?? false));
    const liveWrap = document.getElementById('pedSlideLiveWrap');
    if (liveWrap) liveWrap.classList.toggle('hidden', !(meta && meta.has_live_photos));
}

function renderPlayerPhotosGallery(data) {
    const grid = document.getElementById('playerPhotosGrid');
    const heading = document.getElementById('playerPhotosHeading');
    const zipBtn = document.getElementById('playerPhotosZipBtn');
    const mp3Btn = document.getElementById('playerPhotosMp3Btn');
    if (!grid) return;

    const photos = Array.isArray(data?.photos) ? data.photos : [];
    const taskId = data?.task_id || currentPreviewTaskId;
    if (heading) heading.textContent = `Bộ Ảnh Gốc Sắc Nét (${photos.length} ảnh)`;
    if (zipBtn && taskId) {
        zipBtn.href = data?.photos_zip_url || `/api/download/${taskId}?type=photos_zip`;
    }
    if (mp3Btn && taskId) {
        mp3Btn.href = `/api/download/${taskId}?type=audio`;
    }

    if (photos.length === 0) {
        grid.innerHTML = '<div class="col-span-full text-center py-6 text-slate-500 text-xs">Chưa có ảnh gốc trong tác vụ này.</div>';
        return;
    }

    grid.innerHTML = photos.map(ph => `
        <div class="bg-slate-900 border border-slate-800 rounded-xl overflow-hidden flex flex-col">
            <a href="${ph.url}" target="_blank" class="aspect-[3/4] bg-black flex items-center justify-center overflow-hidden group" title="Mở ảnh #${ph.index} cỡ gốc">
                <img src="${ph.url}" alt="Ảnh ${ph.index}" class="w-full h-full object-contain group-hover:scale-105 transition duration-300" loading="lazy">
            </a>
            <div class="p-2 flex items-center justify-between gap-1 text-[11px] border-t border-slate-800">
                <span class="text-slate-400 font-medium">#${ph.index} • ${formatBytes(ph.file_size)}</span>
                <a href="${ph.download_url}" download class="px-2 py-1 rounded bg-sky-600/30 hover:bg-sky-600 text-sky-300 hover:text-white font-bold flex items-center space-x-1 transition">
                    <i class="fa-solid fa-download"></i>
                    <span>Tải Ảnh</span>
                </a>
            </div>
        </div>
    `).join('');
}

async function openPlayerEditor(taskId, defaultVariant = null, openEditor = false) {
    currentPreviewTaskId = taskId;
    const task = tasksCache.find(t => t.id === taskId) || {};
    currentPreviewPath = task.final_path || task.raw_path || '';
    currentPreviewPhotos = [];
    currentPreviewPhotoMeta = null;

    const modal = document.getElementById('playerModal');
    const titleEl = document.getElementById('playerTitle');
    if (titleEl) titleEl.textContent = task.title || task.url || `Video #${taskId}`;

    if (document.getElementById('playerDlClean')) document.getElementById('playerDlClean').href = `/api/download/${taskId}?type=clean`;
    if (document.getElementById('playerDlProcessed')) document.getElementById('playerDlProcessed').href = `/api/download/${taskId}?type=processed`;
    if (document.getElementById('playerDlWatermarked')) document.getElementById('playerDlWatermarked').href = `/api/download/${taskId}?type=watermarked`;
    if (document.getElementById('playerDlCompressed')) document.getElementById('playerDlCompressed').href = `/api/download/${taskId}?type=compressed`;
    if (document.getElementById('playerDlAudio')) document.getElementById('playerDlAudio').href = `/api/download/${taskId}?type=audio`;

    populatePlayerEditorDefaults();
    const customSec = document.getElementById('playerCustomizerSection');
    if (customSec) customSec.classList.toggle('hidden', !openEditor);
    const bar = document.getElementById('playerVariantBar');
    if (bar) {
        bar.innerHTML = `<span class="text-xs text-slate-400 px-2 py-1"><i class="fa-solid fa-spinner fa-spin mr-1 text-emerald-400"></i>Đang tải các phiên bản...</span>`;
    }

    openModal('playerModal');

    try {
        const res = await fetchWithTimeout(`/api/tasks/${taskId}/variants`, {}, 15000);
        const data = await res.json();
        if (res.ok && Array.isArray(data.variants)) {
            currentPreviewVariants = data.variants;
            currentPreviewPhotos = Array.isArray(data.photos) ? data.photos : [];
            currentPreviewPhotoMeta = data;
            populatePlayerEditorDefaults(data);

            const isSl = Boolean(data.is_slideshow && currentPreviewPhotos.length > 0);
            document.getElementById('pedBtnSlideshow')?.classList.toggle('hidden', !isSl);
            const dlZipEl = document.getElementById('playerDlPhotosZip');
            if (dlZipEl) {
                dlZipEl.classList.toggle('hidden', !isSl);
                if (isSl) dlZipEl.href = data.photos_zip_url || `/api/download/${taskId}?type=photos_zip`;
            }
            const cleanLbl = document.querySelector('#playerDlClean span');
            if (cleanLbl) cleanLbl.textContent = isSl ? 'Video + Nhạc' : 'Video Sạch';

            if (isSl) {
                renderPlayerPhotosGallery(data);
                if (openEditor) switchPlayerEditTab('slideshow');
            } else {
                switchPlayerEditTab('clean');
            }

            const pick = defaultVariant || data.default_variant || 'clean';
            renderPlayerVariantTabs(pick);
            loadVariantIntoPlayer(pick);
            return;
        }
    } catch (_) {}

    loadVariantIntoPlayer('clean');
}

function renderPlayerVariantTabs(activeKey) {
    const bar = document.getElementById('playerVariantBar');
    if (!bar) return;

    const tabs = [...currentPreviewVariants];
    if (currentPreviewPhotos.length > 0) {
        tabs.unshift({
            key: 'photos',
            label: `Thư Viện Ảnh (${currentPreviewPhotos.length} ảnh)`,
            media_type: 'photos',
            exists: true,
            file_size: currentPreviewPhotos.reduce((acc, p) => acc + (p.file_size || 0), 0),
        });
    }

    bar.innerHTML = tabs.map(v => {
        const isActive = v.key === activeKey;
        const sizeTxt = v.exists ? ` (${formatBytes(v.file_size)})` : ' (Chưa tạo)';
        const cls = isActive
            ? 'px-2.5 py-1.5 rounded-lg bg-emerald-600 text-white text-[11px] font-bold shadow flex items-center space-x-1.5 transition'
            : (v.exists
                ? 'px-2.5 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-200 border border-emerald-500/35 text-[11px] font-semibold flex items-center space-x-1.5 transition'
                : 'px-2.5 py-1.5 rounded-lg bg-slate-950 hover:bg-slate-800 text-slate-400 border border-dashed border-slate-700 text-[11px] font-medium flex items-center space-x-1.5 transition');
        const dot = v.key === 'photos'
            ? '<i class="fa-solid fa-images text-[10px] text-sky-400"></i>'
            : (v.exists
                ? '<span class="w-1.5 h-1.5 rounded-full bg-emerald-400"></span>'
                : '<i class="fa-solid fa-plus text-[9px] text-slate-500"></i>');
        return `<button type="button" onclick="onClickVariantPill('${v.key}')" class="${cls}">${dot}<span>${v.label}${sizeTxt}</span></button>`;
    }).join('');
}

function onClickVariantPill(variantKey) {
    if (variantKey === 'photos') {
        loadVariantIntoPlayer('photos');
        return;
    }
    const info = currentPreviewVariants.find(v => v.key === variantKey);
    if (info && info.exists) {
        loadVariantIntoPlayer(variantKey);
    } else {
        // Mở ngay tab chỉnh sửa tương ứng để tạo & xem trước
        const sec = document.getElementById('playerCustomizerSection');
        if (sec) sec.classList.remove('hidden');
        const mapTab = { clean: 'clean', compressed: 'clean', watermarked: 'watermarked', audio: 'audio', processed: 'processed' };
        const tabKey = (variantKey === 'clean' && currentPreviewPhotos.length > 0) ? 'slideshow' : (mapTab[variantKey] || 'clean');
        switchPlayerEditTab(tabKey);
        if (variantKey === 'compressed') {
            const act = document.getElementById('pedCleanAction');
            if (act) act.value = 'compressed';
        }
        sec?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        showToast(`Bản "${info?.label || variantKey}" chưa tạo — bấm nút Áp Dụng bên dưới để tạo & xem trước ngay!`, 'info');
    }
}

function loadVariantIntoPlayer(variantKey) {
    currentActiveVariantKey = variantKey;
    renderPlayerVariantTabs(variantKey);

    const badge = document.getElementById('playerActiveBadge');
    const statusEl = document.getElementById('playerPreviewStatus');
    const dlCurrent = document.getElementById('playerDlCurrent');
    const dlCurrentLbl = document.getElementById('playerDlCurrentLabel');
    const videoWrap = document.getElementById('playerVideoWrap');
    const audioWrap = document.getElementById('playerAudioWrap');
    const photosWrap = document.getElementById('playerPhotosWrap');
    const video = document.getElementById('videoElement');
    const audio = document.getElementById('audioElement');

    if (variantKey === 'photos') {
        if (video) { video.pause(); video.removeAttribute('src'); }
        if (audio) { audio.pause(); audio.removeAttribute('src'); }
        videoWrap?.classList.add('hidden');
        audioWrap?.classList.add('hidden');
        photosWrap?.classList.remove('hidden');
        if (badge) badge.textContent = `Thư Viện ${currentPreviewPhotos.length} Ảnh`;
        if (statusEl) statusEl.textContent = `Đang xem ${currentPreviewPhotos.length} ảnh gốc sắc nét`;
        if (dlCurrent && currentPreviewTaskId) {
            if (currentPreviewPhotos.length === 1 && currentPreviewPhotos[0].download_url) {
                dlCurrent.href = currentPreviewPhotos[0].download_url;
                if (dlCurrentLbl) dlCurrentLbl.textContent = 'Tải Ảnh Gốc Về Máy';
            } else {
                dlCurrent.href = `/api/download/${currentPreviewTaskId}?type=photos_zip`;
                if (dlCurrentLbl) dlCurrentLbl.textContent = `Tải Trọn Bộ ${currentPreviewPhotos.length} Ảnh (.ZIP)`;
            }
        }
        return;
    }

    photosWrap?.classList.add('hidden');

    const info = currentPreviewVariants.find(v => v.key === variantKey) || { key: variantKey, label: variantKey, media_type: variantKey === 'audio' ? 'audio' : 'video', exists: true };

    if (badge) badge.textContent = info.label || variantKey;
    if (statusEl) {
        statusEl.textContent = info.exists
            ? `Đang phát: ${info.label} • ${formatBytes(info.file_size)}`
            : `Đang phát: ${info.label}`;
    }
    if (dlCurrent && currentPreviewTaskId) {
        dlCurrent.href = info.download_url || `/api/download/${currentPreviewTaskId}?type=${variantKey}`;
    }
    if (dlCurrentLbl) {
        dlCurrentLbl.textContent = `Tải ${info.label} Về Máy`;
    }

    const streamSrc = info.stream_url || `/media/stream/${currentPreviewTaskId}?variant=${variantKey}&t=${Date.now()}`;

    if (info.media_type === 'audio' || variantKey === 'audio') {
        if (video) {
            video.pause();
            video.removeAttribute('src');
        }
        videoWrap?.classList.add('hidden');
        audioWrap?.classList.remove('hidden');
        const aTitle = document.getElementById('audioPreviewTitle');
        const aMeta = document.getElementById('audioPreviewMeta');
        if (aTitle) aTitle.textContent = document.getElementById('playerTitle')?.textContent || 'Nghe thử MP3';
        if (aMeta) aMeta.textContent = `${info.label} • ${info.file_size ? formatBytes(info.file_size) : 'MP3'}`;
        if (audio) {
            audio.src = streamSrc;
            audio.load();
            audio.play().catch(() => {});
        }
    } else {
        if (audio) {
            audio.pause();
            audio.removeAttribute('src');
        }
        audioWrap?.classList.add('hidden');
        videoWrap?.classList.remove('hidden');
        if (video) {
            video.src = streamSrc;
            video.load();
            video.play().catch(() => {});
        }
    }
}

function togglePlayerCustomizer() {
    const sec = document.getElementById('playerCustomizerSection');
    if (sec) sec.classList.toggle('hidden');
}

function switchPlayerEditTab(tab) {
    const map = {
        clean: { div: 'pedTabClean', btn: 'pedBtnClean', cls: 'text-emerald-400' },
        watermarked: { div: 'pedTabWatermarked', btn: 'pedBtnWatermarked', cls: 'text-pink-400' },
        audio: { div: 'pedTabAudio', btn: 'pedBtnAudio', cls: 'text-teal-400' },
        processed: { div: 'pedTabProcessed', btn: 'pedBtnProcessed', cls: 'text-purple-400' },
        slideshow: { div: 'pedTabSlideshow', btn: 'pedBtnSlideshow', cls: 'text-sky-400' },
    };
    Object.entries(map).forEach(([k, cfg]) => {
        document.getElementById(cfg.div)?.classList.toggle('hidden', k !== tab);
        const btn = document.getElementById(cfg.btn);
        if (btn) {
            const isHidden = btn.classList.contains('hidden');
            btn.className = `${isHidden ? 'hidden ' : ''}` + ((k === tab)
                ? `py-1.5 px-2 rounded-lg bg-slate-800 ${cfg.cls} shadow flex items-center justify-center space-x-1`
                : 'py-1.5 px-2 rounded-lg text-slate-400 hover:text-white flex items-center justify-center space-x-1');
        }
    });
}

async function submitPlayerCustomEdit(modeType) {
    if (!currentPreviewTaskId) return;
    const prog = document.getElementById('playerRenderProgress');
    const progTxt = document.getElementById('playerRenderProgressText');

    let payload = {};
    if (modeType === 'clean_or_compress') {
        const act = document.getElementById('pedCleanAction')?.value || 'compressed';
        payload = {
            mode: act,
            strip_metadata: true,
            compress_height: parseInt(document.getElementById('pedCompressHeight')?.value || '720', 10),
            compress_crf: parseInt(document.getElementById('pedCompressCrf')?.value || '26', 10),
        };
    } else if (modeType === 'watermarked') {
        const sizeVal = (document.getElementById('pedWmSize')?.value || '36|0.20').split('|');
        payload = {
            mode: 'watermarked',
            watermark_type: document.getElementById('pedWmType')?.value || 'text',
            watermark_text: document.getElementById('pedWmText')?.value.trim() || '@PTH_Media',
            position: document.getElementById('pedWmPos')?.value || 'bottom_right',
            font_size: parseInt(sizeVal[0] || '36', 10),
            scale_factor: parseFloat(sizeVal[1] || '0.20'),
            font_color: document.getElementById('pedWmColor')?.value || 'white',
            opacity: (parseInt(document.getElementById('pedWmOpacity')?.value || '85', 10)) / 100.0,
        };
    } else if (modeType === 'audio') {
        payload = {
            mode: 'audio',
            audio_bitrate: document.getElementById('pedAudioBitrate')?.value || '320k',
            audio_speed: parseFloat(document.getElementById('pedAudioSpeed')?.value || '1.0'),
            strip_metadata: document.getElementById('pedAudioStripMeta')?.checked ?? true,
        };
    } else if (modeType === 'slideshow') {
        payload = {
            mode: 'slideshow',
            slideshow_timing: document.getElementById('pedSlideTiming')?.value || 'fit_music',
            slideshow_sec_per_slide: parseFloat(document.getElementById('pedSlideSec')?.value || '3.0'),
            slideshow_resolution: document.getElementById('pedSlideRes')?.value || '1080x1920',
            slideshow_transition: document.getElementById('pedSlideTrans')?.value || 'fade',
            slideshow_include_music: document.getElementById('pedSlideMusic')?.checked ?? true,
            slideshow_use_live: document.getElementById('pedSlideLive')?.checked ?? false,
        };
    } else {
        payload = {
            mode: 'processed',
            target_resolution: document.getElementById('pedReupRes')?.value || '1080x1920',
            crop_mode: document.getElementById('pedReupCrop')?.value || 'blur',
            speed_factor: parseFloat(document.getElementById('pedReupSpeed')?.value || '1.02'),
            zoom_factor: parseFloat(document.getElementById('pedReupZoom')?.value || '1.02'),
            mirror: document.getElementById('pedReupMirror')?.checked ?? false,
            include_watermark: document.getElementById('pedReupIncludeWm')?.checked ?? false,
            strip_metadata: true,
        };
    }

    if (prog) prog.classList.remove('hidden');
    if (progTxt) progTxt.textContent = modeType === 'slideshow'
        ? 'Đang ghép ảnh & nhạc đầy đủ bằng FFmpeg để xem trước...'
        : 'Đang xử lý FFmpeg bản chỉnh sửa để xem trước...';

    try {
        const res = await fetch(`/api/tasks/${currentPreviewTaskId}/render-custom`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
        const data = await res.json();
        if (res.ok && data.status === 'success') {
            if (Array.isArray(data.variants)) {
                currentPreviewVariants = data.variants;
            }
            if (Array.isArray(data.photos)) {
                currentPreviewPhotos = data.photos;
                currentPreviewPhotoMeta = data;
            }
            loadVariantIntoPlayer(data.variant);
            showToast(`✅ Đã tạo & phát bản "${data.label}"! Bấm Tải hoặc quay lại tải bất kỳ lúc nào!`, 'success');
            loadTasks();
            loadStats();
        } else {
            showToast(data.detail || 'Lỗi khi tạo bản chỉnh sửa', 'error');
        }
    } catch (e) {
        showToast('Lỗi kết nối máy chủ khi render xem trước', 'error');
    } finally {
        if (prog) prog.classList.add('hidden');
    }
}

function _syncBodyModalLock() {
    const anyOpen = Array.from(document.querySelectorAll('[id$="Modal"]')).some(m => !m.classList.contains('hidden'));
    document.body.classList.toggle('modal-locked', anyOpen);
}

function closePlayerModal() {
    const modal = document.getElementById('playerModal');
    const video = document.getElementById('videoElement');
    const audio = document.getElementById('audioElement');
    if (video) {
        video.pause();
        video.removeAttribute('src');
        video.load();
    }
    if (audio) {
        audio.pause();
        audio.removeAttribute('src');
        audio.load();
    }
    document.getElementById('playerPhotosWrap')?.classList.add('hidden');
    modal?.classList.add('hidden');
    _syncBodyModalLock();
}

// ==================== TIỆN ÍCH GIAO DIỆN ====================
function setFilter(filter) {
    currentFilter = filter;
    ['all', 'processing', 'done', 'failed'].forEach(f => {
        const btn = document.getElementById('tab' + f.charAt(0).toUpperCase() + f.slice(1));
        if (btn) {
            if (f === filter) {
                btn.className = 'px-3 py-1.5 rounded-lg text-white bg-slate-800 shadow';
            } else {
                btn.className = 'px-3 py-1.5 rounded-lg text-slate-400 hover:text-white';
            }
        }
    });
    renderTasks();
}

function openModal(id) {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.remove('hidden');
    _syncBodyModalLock();
    if (id === 'settingsModal') {
        loadCookieStatus();
        loadAiKeysStatus();
    }
}

// ==================== TRUNG TÂM QUẢN LÝ API KEY AI ====================
async function loadAiKeysStatus() {
    try {
        const res = await fetch('/api/ai/keys');
        if (!res.ok) return;
        const data = await res.json();
        renderAiKeysSummary(data);
    } catch (_) {}
}

function renderAiKeysSummary(data) {
    const encBadge = document.getElementById('aiEncoderBadge');
    if (encBadge && data.encoder) {
        encBadge.textContent = data.encoder;
    }
    const sumEl = document.getElementById('aiKeyVaultSummary');
    const listEl = document.getElementById('aiKeysMaskedList');
    const provs = data?.providers || {};
    const cfg = [
        { k: 'groq', name: 'Groq Whisper/LLM', cls: 'text-emerald-300 border-emerald-500/30 bg-emerald-500/10' },
        { k: 'gemini', name: 'Gemini Studio', cls: 'text-sky-300 border-sky-500/30 bg-sky-500/10' },
        { k: 'elevenlabs', name: 'ElevenLabs TTS', cls: 'text-purple-300 border-purple-500/30 bg-purple-500/10' },
    ];
    if (sumEl) {
        sumEl.innerHTML = cfg.map(c => {
            const p = provs[c.k] || { total: 0, live: 0 };
            return `<div class="p-2 rounded-lg border ${c.cls} text-center">
                <div class="font-bold truncate">${c.name}</div>
                <div class="text-white font-extrabold">${p.live} / ${p.total} sống</div>
            </div>`;
        }).join('');
    }
    if (listEl) {
        const rows = [];
        cfg.forEach(c => {
            const items = (provs[c.k]?.keys) || [];
            items.forEach(it => {
                const stColor = it.status === 'live' ? 'text-emerald-400' : (it.status === 'missing_permission' ? 'text-amber-400' : (it.status === 'invalid' ? 'text-rose-400' : 'text-slate-400'));
                const delBtn = it.source === 'local'
                    ? `<button type="button" onclick="deleteAiKeyItem('${c.k}', ${it.index})" class="text-slate-500 hover:text-rose-400 ml-1" title="Xóa key"><i class="fa-solid fa-xmark"></i></button>`
                    : '';
                rows.push(`<div class="flex items-center justify-between bg-slate-950/90 px-2 py-1 rounded border border-slate-800 gap-1">
                    <span class="truncate text-slate-300"><b class="uppercase text-indigo-300">${c.k}</b> ${it.note ? '(' + it.note + ')' : ''} <code class="text-slate-400">${it.masked}</code></span>
                    <span class="${stColor} font-bold whitespace-nowrap flex items-center">${it.status}${it.last_error ? ' • ' + it.last_error.slice(0, 26) : ''}${delBtn}</span>
                </div>`);
            });
        });
        listEl.innerHTML = rows.join('');
        listEl.classList.toggle('hidden', rows.length === 0);
    }
}

async function saveBulkAiKeys() {
    const inp = document.getElementById('aiKeysBulkInput');
    const txt = inp?.value.trim() || '';
    if (!txt) {
        showToast('Hãy dán ít nhất 1 API key Groq / Gemini / ElevenLabs!', 'warning');
        return;
    }
    const btn = document.getElementById('btnSaveAiKeys');
    if (btn) { btn.disabled = true; btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin mr-1"></i>Đang kiểm tra...'; }
    try {
        const res = await fetch('/api/ai/keys', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ raw_text: txt, provider: 'auto', verify: true }),
        });
        const data = await res.json();
        if (res.ok) {
            if (inp) inp.value = '';
            renderAiKeysSummary(data);
            showToast(`✅ Đã thêm ${data.total_added || 0} API key mới & kiểm tra trạng thái!`, 'success');
        } else {
            showToast(data.detail || 'Lỗi lưu key', 'error');
        }
    } catch (_) {
        showToast('Lỗi kết nối khi lưu API key', 'error');
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fa-solid fa-plus mr-1"></i>Lưu &amp; Kiểm Tra Key'; }
    }
}

async function testAllAiKeys() {
    const btn = document.getElementById('btnTestAiKeys');
    if (btn) { btn.disabled = true; btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin mr-1"></i>Đang test...'; }
    try {
        const res = await fetch('/api/ai/keys/test', { method: 'POST' });
        const data = await res.json();
        if (res.ok) {
            renderAiKeysSummary(data);
            showToast('✅ Đã kiểm tra xong toàn bộ API Key!', 'success');
        }
    } catch (_) {
        showToast('Lỗi kiểm tra key', 'error');
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fa-solid fa-rotate mr-1"></i>Kiểm Tra Lại'; }
    }
}

async function clearInvalidAiKeys() {
    try {
        const res = await fetch('/api/ai/keys/clear-invalid', { method: 'POST' });
        const data = await res.json();
        if (res.ok) {
            renderAiKeysSummary(data);
            showToast(`Đã dọn ${data.removed || 0} key bị lỗi hoặc thiếu quyền`, 'info');
        }
    } catch (_) {}
}

async function deleteAiKeyItem(provider, index) {
    try {
        const res = await fetch(`/api/ai/keys/${provider}/${index}`, { method: 'DELETE' });
        const data = await res.json();
        if (res.ok) renderAiKeysSummary(data);
    } catch (_) {}
}

function closeModal(id) {
    if (id === 'playerModal') {
        closePlayerModal();
        return;
    }
    const el = document.getElementById(id);
    if (el) el.classList.add('hidden');
    _syncBodyModalLock();
}

// Đóng modal khi bấm Escape hoặc bấm ra vùng mờ bên ngoài
window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
        document.querySelectorAll('[id$="Modal"]').forEach(m => {
            if (!m.classList.contains('hidden')) closeModal(m.id);
        });
    }
});

document.addEventListener('click', (e) => {
    if (e.target && e.target.id && e.target.id.endsWith('Modal')) {
        closeModal(e.target.id);
    }
});

function showToast(message, type = 'info') {
    const container = document.getElementById('toastContainer');
    if (!container) return;

    const toast = document.createElement('div');
    let bg = 'bg-slate-800 border-slate-700 text-white';
    let icon = '<i class="fa-solid fa-circle-info text-blue-400"></i>';

    if (type === 'success') {
        bg = 'bg-slate-800/95 border-emerald-500/50 text-white shadow-emerald-500/10';
        icon = '<i class="fa-solid fa-circle-check text-emerald-400"></i>';
    } else if (type === 'error') {
        bg = 'bg-slate-800/95 border-red-500/50 text-white shadow-red-500/10';
        icon = '<i class="fa-solid fa-circle-xmark text-red-400"></i>';
    } else if (type === 'warning') {
        bg = 'bg-slate-800/95 border-amber-500/50 text-white shadow-amber-500/10';
        icon = '<i class="fa-solid fa-triangle-exclamation text-amber-400"></i>';
    }

    toast.className = `flex items-center space-x-2.5 px-4 py-3 rounded-xl border shadow-xl text-xs font-semibold pointer-events-auto transition-all duration-300 transform translate-y-2 opacity-0 ${bg}`;
    toast.innerHTML = `${icon}<span>${message}</span>`;

    container.appendChild(toast);

    setTimeout(() => {
        toast.classList.remove('translate-y-2', 'opacity-0');
    }, 10);

    setTimeout(() => {
        toast.classList.add('opacity-0', 'translate-y-2');
        setTimeout(() => toast.remove(), 300);
    }, 4000);
}

function formatBytes(bytes, decimals = 1) {
    if (!+bytes) return '0 B';
    const k = 1024;
    const dm = decimals < 0 ? 0 : decimals;
    const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return `${parseFloat((bytes / Math.pow(k, i)).toFixed(dm))} ${sizes[i]}`;
}

// ==================== KIỂM TRA CHẾ ĐỘ & ĐỒNG BỘ CLOUD - DESKTOP ====================
async function checkSmartModeStatus() {
    if (_checkingSmartMode) return;
    _checkingSmartMode = true;
    try {
        const res = await fetchWithTimeout('/api/tunnel/status', {}, 8000);
        if (!res.ok) return;
        const data = await res.json();
        const banner = document.getElementById('smartModeBanner');
        if (!banner) return;

        const nextKey = `${data.is_cloud ? 1 : 0}|${data.is_node_online ? 1 : 0}|${data.tunnel_url || ''}`;
        if (nextKey === _lastSmartBannerKey && !banner.classList.contains('hidden')) {
            return;
        }
        _lastSmartBannerKey = nextKey;

        if (data.is_cloud) {
            // Mở trên máy chủ Cloud Render
            if (data.is_node_online && data.tunnel_url) {
                banner.className = "flex flex-col sm:flex-row items-center justify-between gap-3 bg-gradient-to-r from-emerald-950/80 to-teal-950/80 border border-emerald-500/50 rounded-xl p-3.5 shadow-lg text-emerald-300";
                banner.innerHTML = `
                    <div class="flex items-center space-x-2.5 text-xs sm:text-sm">
                        <span class="flex h-3 w-3 relative">
                            <span class="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75"></span>
                            <span class="relative inline-flex rounded-full h-3 w-3 bg-emerald-500"></span>
                        </span>
                        <div>
                            <b class="text-white">Máy tính cá nhân của bạn đang ONLINE!</b>
                            <div class="text-[11px] text-emerald-400">Tải YouTube 4K, video dài, TikTok 100% Không Cần Đăng Nhập / Không Cần Cookie</div>
                        </div>
                    </div>
                    <a href="${data.tunnel_url}" target="_blank" class="w-full sm:w-auto px-4 py-2 bg-emerald-600 hover:bg-emerald-500 text-white font-bold text-xs rounded-xl transition shadow flex items-center justify-center space-x-1.5 active:scale-95">
                        <i class="fa-solid fa-bolt"></i>
                        <span>Mở Bản Siêu Tốc Ngay</span>
                    </a>
                `;
                banner.classList.remove('hidden');
            } else {
                banner.className = "flex items-center space-x-2.5 bg-emerald-950/40 border border-emerald-500/30 rounded-xl p-3 text-slate-300 text-xs";
                banner.innerHTML = `
                    <i class="fa-solid fa-bolt text-emerald-400 text-base"></i>
                    <div>
                        <span class="text-white font-semibold">Chế độ Cloud Đa Tầng Siêu Tốc (100% Không Cần Cookie):</span>
                        <div class="text-[11px] text-emerald-400">🚀 Tải trực tiếp YouTube Shorts/Video, Facebook Reels/Watch, TikTok &amp; Douyin không logo, Instagram, Threads mà không cần đăng nhập hay cài đặt!</div>
                    </div>
                `;
                banner.classList.remove('hidden');
            }
        } else {
            // Đang mở trên Máy tính hoặc qua Cloudflare Tunnel cá nhân
            banner.className = "flex items-center justify-between bg-emerald-950/40 border border-emerald-500/30 rounded-xl p-2.5 text-emerald-300 text-xs";
            banner.innerHTML = `
                <div class="flex items-center space-x-2">
                    <i class="fa-solid fa-circle-check text-emerald-400 text-sm"></i>
                    <span><b>Chế độ Siêu Tốc Trực Tiếp:</b> Tải mọi MXH & YouTube 4K/Dài <b>100% Không Cần Đăng Nhập / Không Cần Cookie</b>!</span>
                </div>
                <button onclick="openMobileModal()" class="text-[11px] font-bold text-cyan-400 hover:text-cyan-300 underline ml-2 whitespace-nowrap">
                    <i class="fa-solid fa-mobile-screen mr-1"></i>Dùng trên ĐT
                </button>
            `;
            banner.classList.remove('hidden');
        }
    } catch (e) {} finally {
        _checkingSmartMode = false;
    }
}

// ==================== MỞ LIÊN KẾT ĐIỆN THOẠI ====================
async function openMobileModal() {
    let finalUrl = window.location.origin;
    const txt = document.getElementById('mobileUrlText');
    const qr = document.getElementById('mobileQrImg');
    if (txt) txt.textContent = finalUrl;
    if (qr) qr.src = `https://api.qrserver.com/v1/create-qr-code/?size=160x160&data=${encodeURIComponent(finalUrl)}`;
    openModal('mobileModal');

    try {
        const res = await fetchWithTimeout('/api/tunnel', {}, 6000);
        const data = await res.json();
        if (data.public_url && data.public_url !== finalUrl) {
            finalUrl = data.public_url;
            if (txt) txt.textContent = finalUrl;
            if (qr) qr.src = `https://api.qrserver.com/v1/create-qr-code/?size=160x160&data=${encodeURIComponent(finalUrl)}`;
        }
    } catch (e) {}
}

function copyMobileUrl() {
    const txt = document.getElementById('mobileUrlText')?.textContent;
    if (txt) {
        navigator.clipboard.writeText(txt);
        showToast('Đã sao chép liên kết cho điện thoại!', 'success');
    }
}

// ==================== PTH AI STUDIO PRO ====================
let currentAiTaskId = null;
let currentHighlightsTaskId = null;
let currentAntiCopyDownloadUrl = '';
let aiBlurBox = { x: 0.05, y: 0.78, w: 0.90, h: 0.16 };
let aiBlurFrameImg = null;
let aiBlurDragging = false;
let aiBlurDragStart = null;
let _aiBlurRafPending = false;

function scheduleAiBlurDraw() {
    if (_aiBlurRafPending) return;
    _aiBlurRafPending = true;
    requestAnimationFrame(() => {
        _aiBlurRafPending = false;
        drawAiBlurPreview();
    });
}

function initAiBlurCanvasListeners() {
    const cv = document.getElementById('aiBlurPreviewCanvas');
    if (!cv || cv.dataset.bound === '1') return;
    cv.dataset.bound = '1';

    const getNorm = (e) => {
        const r = cv.getBoundingClientRect();
        const clientX = e.touches ? e.touches[0].clientX : e.clientX;
        const clientY = e.touches ? e.touches[0].clientY : e.clientY;
        return {
            x: Math.max(0, Math.min(1, (clientX - r.left) / Math.max(1, r.width))),
            y: Math.max(0, Math.min(1, (clientY - r.top) / Math.max(1, r.height))),
        };
    };

    const onDown = (e) => {
        aiBlurDragging = true;
        aiBlurDragStart = getNorm(e);
    };
    const onMove = (e) => {
        if (!aiBlurDragging || !aiBlurDragStart) return;
        const cur = getNorm(e);
        aiBlurBox = {
            x: Math.min(aiBlurDragStart.x, cur.x),
            y: Math.min(aiBlurDragStart.y, cur.y),
            w: Math.max(0.04, Math.abs(cur.x - aiBlurDragStart.x)),
            h: Math.max(0.03, Math.abs(cur.y - aiBlurDragStart.y)),
        };
        scheduleAiBlurDraw();
    };
    const onUp = () => { aiBlurDragging = false; };

    cv.addEventListener('mousedown', onDown);
    window.addEventListener('mousemove', onMove, { passive: true });
    window.addEventListener('mouseup', onUp);
    cv.addEventListener('touchstart', onDown, { passive: true });
    cv.addEventListener('touchmove', onMove, { passive: true });
    cv.addEventListener('touchend', onUp);
}

function toggleAiBlurBox(show) {
    const wrap = document.getElementById('aiBlurConfigWrap');
    if (wrap) wrap.classList.toggle('hidden', !show);
    if (show) {
        initAiBlurCanvasListeners();
        loadAiBlurFrameImage();
    }
}

function setAiBlurPreset(x, y, w, h) {
    aiBlurBox = { x, y, w, h };
    drawAiBlurPreview();
}

function loadAiBlurFrameImage() {
    if (!currentAiTaskId) return;
    const img = new Image();
    img.onload = () => {
        aiBlurFrameImg = img;
        const cv = document.getElementById('aiBlurPreviewCanvas');
        if (cv) {
            const maxH = 220;
            const scale = Math.min(340 / img.width, maxH / img.height);
            cv.width = Math.max(120, Math.round(img.width * scale));
            cv.height = Math.max(120, Math.round(img.height * scale));
        }
        drawAiBlurPreview();
    };
    img.src = `/api/tasks/${currentAiTaskId}/frame?t=${Date.now()}`;
}

function drawAiBlurPreview() {
    const cv = document.getElementById('aiBlurPreviewCanvas');
    if (!cv) return;
    const ctx = cv.getContext('2d');
    const W = cv.width, H = cv.height;
    ctx.clearRect(0, 0, W, H);

    if (aiBlurFrameImg) {
        ctx.drawImage(aiBlurFrameImg, 0, 0, W, H);
    } else {
        ctx.fillStyle = '#0f172a';
        ctx.fillRect(0, 0, W, H);
        ctx.fillStyle = '#64748b';
        ctx.font = '12px sans-serif';
        ctx.textAlign = 'center';
        ctx.fillText('Khung hình mẫu Video', W / 2, H / 2);
    }

    const bx = aiBlurBox.x * W, by = aiBlurBox.y * H, bw = aiBlurBox.w * W, bh = aiBlurBox.h * H;
    const style = document.getElementById('aiBlurStyle')?.value || 'blur';
    ctx.save();
    if (style === 'black') {
        ctx.fillStyle = 'rgba(0,0,0,0.88)';
    } else {
        ctx.fillStyle = 'rgba(15,23,42,0.55)';
    }
    ctx.fillRect(bx, by, bw, bh);
    ctx.strokeStyle = '#22d3ee';
    ctx.lineWidth = 2;
    ctx.setLineDash([5, 3]);
    ctx.strokeRect(bx, by, bw, bh);
    ctx.fillStyle = '#22d3ee';
    ctx.font = 'bold 10px sans-serif';
    ctx.textAlign = 'center';
    ctx.fillText(`CHE VÙNG (${style.toUpperCase()})`, bx + bw / 2, by + bh / 2 + 3);
    ctx.restore();
}

async function openAiStudio(taskId, defaultTab = 'captions') {
    currentAiTaskId = taskId;
    aiBlurFrameImg = null;
    document.getElementById('separationResultContainer')?.classList.add('hidden');
    document.getElementById('antiCopyResultContainer')?.classList.add('hidden');
    document.getElementById('silenceTrimResult')?.classList.add('hidden');
    document.getElementById('seoResultFields')?.classList.add('hidden');

    const srtEl = document.getElementById('captionSrtEditor');
    if (srtEl) srtEl.value = '';

    // Mở modal tức thì ngay khi click, sau đó tải SRT & khung hình song song
    switchAiTab(defaultTab);
    openModal('aiStudioModal');

    if (document.getElementById('aiBlurEnable')?.checked) {
        loadAiBlurFrameImage();
    }

    try {
        const r = await fetchWithTimeout(`/api/ai/srt/${taskId}`, {}, 8000);
        if (!r.ok) return;
        const d = await r.json();
        if (currentAiTaskId === taskId && d.exists && d.srt_text && srtEl) {
            srtEl.value = d.srt_text;
        }
    } catch (_) {}
}

function switchAiTab(tab) {
    const tabs = ['Captions', 'Dubbing', 'Silence', 'Seo', 'Separation', 'AntiCopy'];
    const colors = {
        captions: 'text-yellow-400',
        dubbing: 'text-purple-400',
        silence: 'text-sky-400',
        seo: 'text-orange-400',
        separation: 'text-teal-400',
        anticopy: 'text-rose-400',
    };
    tabs.forEach(t => {
        const div = document.getElementById(`aiTab${t}`);
        const btn = document.getElementById(`tabAi${t}Btn`);
        if (t.toLowerCase() === tab.toLowerCase()) {
            div?.classList.remove('hidden');
            if (btn) btn.className = `py-2 px-1 rounded-lg bg-slate-800 ${colors[t.toLowerCase()] || 'text-white'} shadow transition flex items-center justify-center space-x-1 text-center`;
        } else {
            div?.classList.add('hidden');
            if (btn) btn.className = 'py-2 px-1 rounded-lg text-slate-400 hover:text-white transition flex items-center justify-center space-x-1 text-center';
        }
    });
}

function _getAiBlurPayload() {
    if (!document.getElementById('aiBlurEnable')?.checked) return null;
    return {
        x: Number(aiBlurBox.x.toFixed(4)),
        y: Number(aiBlurBox.y.toFixed(4)),
        w: Number(aiBlurBox.w.toFixed(4)),
        h: Number(aiBlurBox.h.toFixed(4)),
        style: document.getElementById('aiBlurStyle')?.value || 'blur',
    };
}

async function generateAiSrtPreview() {
    if (!currentAiTaskId) return;
    const btn = document.getElementById('btnGenSrtPreview');
    const srtEl = document.getElementById('captionSrtEditor');
    const tgtLang = document.getElementById('captionTargetLang')?.value || 'vi';
    if (btn) { btn.disabled = true; btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin mr-1"></i>Đang nghe & dịch...'; }
    try {
        const res = await fetch('/api/ai/transcribe', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                task_id: currentAiTaskId,
                target_lang: (tgtLang === 'none' ? 'keep' : tgtLang),
                existing_srt: srtEl?.value.trim() || null,
            }),
        });
        const data = await res.json();
        if (res.ok && data.srt_text !== undefined) {
            if (srtEl) srtEl.value = data.srt_text;
            showToast(`✅ Đã tạo ${data.segment_count} dòng phụ đề (${data.engine})! Bạn có thể sửa chữ rồi bấm Xuất Video.`, 'success');
        } else {
            showToast(data.detail || 'Không thể nhận diện phụ đề', 'error');
        }
    } catch (_) {
        showToast('Lỗi kết nối máy chủ khi tạo SRT', 'error');
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fa-solid fa-microphone mr-1"></i>AI Nghe &amp; Tạo/Dịch SRT'; }
    }
}

async function triggerAiCaptions() {
    if (!currentAiTaskId) return;
    const style = document.getElementById('captionStylePreset')?.value || 'capcut_yellow';
    const pos = document.getElementById('captionPosition')?.value || 'bottom';
    const skip = document.getElementById('captionSkipIfExists')?.checked ?? false;
    const tgtLang = document.getElementById('captionTargetLang')?.value || 'vi';
    const srtTxt = document.getElementById('captionSrtEditor')?.value.trim() || null;
    const blurRect = _getAiBlurPayload();
    const btn = document.getElementById('btnRunCaptions');

    if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin mr-1"></i> Đang render phụ đề & che chữ...`;
    }

    try {
        const res = await fetch('/api/ai/autocaptions', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                task_id: currentAiTaskId,
                style_preset: style,
                position: pos,
                skip_if_exists: skip,
                target_lang: tgtLang,
                srt_text: srtTxt,
                blur_rect: blurRect,
                sync: true,
            })
        });
        const data = await res.json();
        if (res.ok) {
            showToast('✅ Đã xuất xong video phụ đề / che chữ! Đang mở trình xem trước...', 'success');
            const tid = currentAiTaskId;
            closeModal('aiStudioModal');
            await loadTasks();
            openPlayerEditor(tid, data.variant || 'captioned', false);
        } else {
            showToast(data.detail || 'Lỗi khi tạo phụ đề', 'error');
        }
    } catch (e) {
        showToast('Lỗi kết nối máy chủ', 'error');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = `<i class="fa-solid fa-wand-magic-sparkles mr-1"></i> Xuất Video &amp; Xem Trước Ngay`;
        }
    }
}

async function triggerAiDubbing() {
    if (!currentAiTaskId) return;
    const voice = document.getElementById('dubbingVoiceType')?.value || 'vi_female';
    const engine = document.getElementById('dubbingVoiceEngine')?.value || 'auto';
    const tgtLang = document.getElementById('dubbingTargetLang')?.value || 'vi';
    const bgVol = (parseInt(document.getElementById('dubbingBgVol')?.value || '18', 10)) / 100.0;
    const useExtras = document.getElementById('dubUseTab1Extras')?.checked ?? true;
    const srtTxt = useExtras ? (document.getElementById('captionSrtEditor')?.value.trim() || null) : null;
    const blurRect = useExtras ? _getAiBlurPayload() : null;
    const btn = document.getElementById('btnRunDubbing');

    if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin mr-1"></i> Đang dịch & lồng tiếng AI...`;
    }

    try {
        const res = await fetch('/api/ai/dubbing', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                task_id: currentAiTaskId,
                voice_type: voice,
                voice_engine: engine,
                target_lang: tgtLang,
                bg_volume: bgVol,
                srt_text: srtTxt,
                blur_rect: blurRect,
                sync: true,
            })
        });
        const data = await res.json();
        if (res.ok) {
            showToast('🎙️ Đã lồng tiếng AI thành công! Đang mở trình xem trước...', 'success');
            const tid = currentAiTaskId;
            closeModal('aiStudioModal');
            await loadTasks();
            openPlayerEditor(tid, data.variant || 'dubbed', false);
        } else {
            showToast(data.detail || 'Lỗi khi lồng tiếng', 'error');
        }
    } catch (e) {
        showToast('Lỗi kết nối máy chủ', 'error');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = `<i class="fa-solid fa-microphone-lines mr-1"></i> Lồng Tiếng &amp; Xem Trước Ngay`;
        }
    }
}

async function triggerAiSilenceTrim() {
    if (!currentAiTaskId) return;
    const noiseDb = parseFloat(document.getElementById('trimNoiseDb')?.value || '-32');
    const minSec = parseFloat(document.getElementById('trimMinSec')?.value || '0.45');
    const crop916 = document.getElementById('trimCrop916')?.checked ?? false;
    const btn = document.getElementById('btnRunSilenceTrim');
    const resEl = document.getElementById('silenceTrimResult');

    if (btn) { btn.disabled = true; btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin mr-1"></i>Đang cắt khoảng lặng...'; }
    try {
        const res = await fetch('/api/ai/silence-trim', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ task_id: currentAiTaskId, noise_db: noiseDb, min_silence: minSec, crop_916: crop916 }),
        });
        const data = await res.json();
        if (res.ok) {
            if (resEl) {
                resEl.classList.remove('hidden');
                resEl.innerHTML = `✅ Đã cắt bỏ <b>${data.removed_sec}s</b> im lặng (còn ${data.new_duration}s) &rarr;
                    <button type="button" onclick="const tid=currentAiTaskId; closeModal('aiStudioModal'); openPlayerEditor(tid, 'trimmed', false)" class="ml-2 px-3 py-1 rounded bg-emerald-600 text-white font-bold">Xem Thử Ngay</button>`;
            }
            showToast(`✂️ Đã cắt bỏ ${data.removed_sec}s khoảng lặng!`, 'success');
            loadTasks();
        } else {
            showToast(data.detail || 'Lỗi cắt khoảng lặng', 'error');
        }
    } catch (_) {
        showToast('Lỗi kết nối khi cắt khoảng lặng', 'error');
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fa-solid fa-scissors mr-1"></i>Cắt Khoảng Lặng &amp; Xem Thử'; }
    }
}

async function triggerAiSeoGenerator() {
    if (!currentAiTaskId) return;
    const lang = document.getElementById('seoTargetLang')?.value || 'vi';
    const srtTxt = document.getElementById('captionSrtEditor')?.value.trim() || null;
    const btn = document.getElementById('btnRunSeo');
    const fields = document.getElementById('seoResultFields');
    if (btn) { btn.disabled = true; btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin mr-1"></i>Đang viết SEO...'; }
    try {
        const res = await fetch('/api/ai/seo', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ task_id: currentAiTaskId, target_lang: lang, srt_text: srtTxt }),
        });
        const js = await res.json();
        if (res.ok && js.data) {
            const d = js.data;
            if (document.getElementById('seoYoutubeTitle')) document.getElementById('seoYoutubeTitle').value = d.youtube_title || '';
            if (document.getElementById('seoTiktokCaption')) document.getElementById('seoTiktokCaption').value = d.tiktok_caption || '';
            if (document.getElementById('seoYoutubeDesc')) document.getElementById('seoYoutubeDesc').value = d.youtube_description || '';
            if (document.getElementById('seoTags')) document.getElementById('seoTags').value = Array.isArray(d.tags) ? d.tags.join(', ') : (d.tags || '');
            if (document.getElementById('seoThumbPrompt')) document.getElementById('seoThumbPrompt').value = d.thumbnail_prompt || '';
            fields?.classList.remove('hidden');
            showToast('🚀 AI đã viết xong bộ SEO Viral + Prompt Thumbnail!', 'success');
        } else {
            showToast(js.detail || 'Lỗi AI SEO', 'error');
        }
    } catch (_) {
        showToast('Lỗi kết nối khi viết SEO', 'error');
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fa-solid fa-wand-magic-sparkles mr-1"></i><span>Tạo Ngay</span>'; }
    }
}

function copyFieldText(elId) {
    const el = document.getElementById(elId);
    if (!el || !el.value) return;
    navigator.clipboard.writeText(el.value).then(() => showToast('📋 Đã copy vào bộ nhớ tạm!', 'success')).catch(() => {});
}

async function triggerAiAudioSeparation() {
    if (!currentAiTaskId) return;
    const btn = document.getElementById('btnRunSeparation');
    const resContainer = document.getElementById('separationResultContainer');

    if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin mr-1"></i> Đang tách Beat & Vocal...`;
    }

    try {
        const res = await fetch('/api/ai/audio-separation', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ task_id: currentAiTaskId })
        });
        const data = await res.json();
        if (res.ok && data.data) {
            showToast('🎵 Đã tách thành công Beat Karaoke & Vocal Acapella!', 'success');
            const d = data.data;
            const btnBeat = document.getElementById('btnDlBeat');
            const btnVocal = document.getElementById('btnDlVocal');
            const btnZip = document.getElementById('btnDlAudioZip');

            if (btnBeat) btnBeat.href = d.beat.download_url;
            if (btnVocal) btnVocal.href = d.vocal.download_url;
            if (btnZip) btnZip.href = d.zip.download_url;

            if (resContainer) resContainer.classList.remove('hidden');
        } else {
            showToast(data.detail || 'Không thể tách âm thanh', 'error');
        }
    } catch (e) {
        showToast('Lỗi kết nối máy chủ', 'error');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = `<i class="fa-solid fa-wand-magic-sparkles mr-1"></i> Bắt Đầu Tách Beat & Vocal`;
        }
    }
}

async function triggerAiAntiCopyright() {
    if (!currentAiTaskId) return;
    const mirror = document.getElementById('antiCopyMirrorToggle')?.checked ?? true;
    const speedBoost = parseFloat(document.getElementById('antiCopySpeedBoost')?.value || '1.04');
    const btn = document.getElementById('btnRunAntiCopy');
    const resContainer = document.getElementById('antiCopyResultContainer');

    if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin mr-1"></i> Đang xử lý lách bản quyền...`;
    }

    try {
        const res = await fetch('/api/ai/anti-copyright', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                task_id: currentAiTaskId,
                mirror: mirror,
                speed_boost: speedBoost
            })
        });
        const data = await res.json();
        if (res.ok && data.data) {
            showToast('🛡️ Đã tạo video lách bản quyền thành công!', 'success');
            const d = data.data;
            currentAntiCopyDownloadUrl = d.download_url;
            const btnDl = document.getElementById('btnDlAntiCopy');
            if (btnDl) btnDl.href = d.download_url;
            if (resContainer) resContainer.classList.remove('hidden');
            loadTasks();
        } else {
            showToast(data.detail || 'Lỗi khi xử lý video', 'error');
        }
    } catch (e) {
        showToast('Lỗi kết nối máy chủ', 'error');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = `<i class="fa-solid fa-shield-halved mr-1"></i> Áp Dụng Lách Bản Quyền`;
        }
    }
}

function previewAntiCopyVideo() {
    if (currentAiTaskId) {
        closeModal('aiStudioModal');
        openPlayerEditor(currentAiTaskId, 'anticopy', false);
        return;
    }
    if (!currentAntiCopyDownloadUrl) return;
    document.getElementById('playerVideoWrap')?.classList.remove('hidden');
    document.getElementById('playerAudioWrap')?.classList.add('hidden');
    const video = document.getElementById('videoElement');
    const titleEl = document.getElementById('playerTitle');
    if (titleEl) titleEl.textContent = 'Video Đã Lách Bản Quyền';
    if (video) {
        video.src = currentAntiCopyDownloadUrl;
        video.load();
        video.play().catch(e => console.log(e));
    }
    openModal('playerModal');
}

function openHighlightsModal(taskId) {
    currentHighlightsTaskId = taskId;
    const zipSec = document.getElementById('hlZipSection');
    if (zipSec) zipSec.classList.add('hidden');
    closeHlPreviewPlayer();

    const container = document.getElementById('hlClipsContainer');
    if (container) {
        container.innerHTML = `
            <div class="text-center py-10 text-slate-500 text-xs space-y-1">
                <i class="fa-solid fa-spinner fa-spin text-2xl text-cyan-400 mb-2"></i>
                <p>Đang kiểm tra các clip highlights đã cắt...</p>
            </div>
        `;
    }
    openModal('highlightsModal');

    // Tự động kiểm tra và tải lại các clip đã cắt trước đó để tải về bất kỳ lúc nào
    fetch(`/api/highlights/${taskId}/info`)
        .then(res => res.json())
        .then(data => {
            if (data.has_clips && data.clips && data.clips.length > 0) {
                renderHighlightClipsList(data);
            } else {
                if (container) {
                    container.innerHTML = `
                        <div class="text-center py-10 text-slate-500 text-xs space-y-1">
                            <i class="fa-solid fa-clapperboard text-3xl text-slate-600 mb-2"></i>
                            <p>Bấm nút <b>"Quét & Cắt Highlights"</b> ở trên để AI tự động tìm đoạn hay nhất!</p>
                            <p class="text-slate-600 text-[11px]">Clip sau khi cắt được lưu trữ để bạn có thể xem lại và tải về sau bất cứ lúc nào!</p>
                        </div>
                    `;
                }
            }
        })
        .catch(() => {
            if (container) {
                container.innerHTML = `
                    <div class="text-center py-10 text-slate-500 text-xs space-y-1">
                        <i class="fa-solid fa-clapperboard text-3xl text-slate-600 mb-2"></i>
                        <p>Bấm nút <b>"Quét & Cắt Highlights"</b> ở trên để AI tự động tìm đoạn hay nhất!</p>
                    </div>
                `;
            }
        });
}

function renderHighlightClipsList(hData) {
    const container = document.getElementById('hlClipsContainer');
    const zipSec = document.getElementById('hlZipSection');
    const zipBtn = document.getElementById('hlZipDownloadBtn');
    const zipTitle = document.getElementById('hlZipTitle');

    if (zipSec && zipBtn) {
        zipSec.classList.remove('hidden');
        zipBtn.href = hData.zip_url || `/api/highlights/${hData.task_id}/zip`;
        if (zipTitle) zipTitle.textContent = `Đã cắt thành công ${hData.total_clips} clip (${formatBytes(hData.zip_size)})`;
    }

    if (container) {
        container.innerHTML = hData.clips.map(clip => `
            <div class="bg-slate-950 border border-slate-800 rounded-xl p-3 flex items-center justify-between gap-3 hover:border-cyan-500/40 transition">
                <div class="flex items-center space-x-3 min-w-0">
                    <div class="w-10 h-10 rounded-lg bg-cyan-500/10 border border-cyan-500/20 text-cyan-400 flex items-center justify-center font-bold text-sm flex-shrink-0">
                        #${clip.clip_number}
                    </div>
                    <div class="min-w-0">
                        <div class="text-white font-bold text-xs truncate">Clip Viral #${clip.clip_number} (Dọc 9:16)</div>
                        <div class="text-slate-400 text-[11px] flex items-center space-x-2 pt-0.5">
                            <span><i class="fa-regular fa-clock mr-1 text-slate-500"></i>${clip.time_range || clip.duration + 's'}</span>
                            <span>•</span>
                            <span>${formatBytes(clip.file_size)}</span>
                        </div>
                    </div>
                </div>

                <div class="flex items-center space-x-2 flex-shrink-0">
                    <button onclick="playHighlightClipInline('${clip.download_url}', 'Clip Viral #${clip.clip_number}')" class="py-1.5 px-3 rounded-lg bg-cyan-500/20 hover:bg-cyan-500/30 text-cyan-300 text-xs font-bold transition flex items-center space-x-1.5 border border-cyan-500/30 active:scale-95 shadow-sm" title="Xem trước clip trực tiếp">
                        <i class="fa-solid fa-play text-cyan-400"></i>
                        <span>Xem Thử</span>
                    </button>
                    <a href="${clip.download_url}" download class="py-1.5 px-3 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-200 hover:text-white text-xs font-bold transition flex items-center space-x-1 border border-slate-700 active:scale-95" title="Tải clip về máy">
                        <i class="fa-solid fa-cloud-arrow-down text-emerald-400"></i>
                        <span>Tải Về</span>
                    </a>
                </div>
            </div>
        `).join('');
    }
}

function playHighlightClipInline(clipUrl, title) {
    const sec = document.getElementById('hlPlayerSection');
    const video = document.getElementById('hlVideoElement');
    const titleEl = document.getElementById('hlPlayerTitle');

    if (titleEl) titleEl.textContent = `Đang xem: ${title}`;
    if (sec) sec.classList.remove('hidden');

    if (video) {
        video.src = clipUrl;
        video.load();
        video.play().catch(e => console.log('Autoplay:', e));
    }
    sec?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function closeHlPreviewPlayer() {
    const sec = document.getElementById('hlPlayerSection');
    const video = document.getElementById('hlVideoElement');
    if (video) {
        video.pause();
        video.src = '';
    }
    if (sec) sec.classList.add('hidden');
}

async function generateViralHighlights() {
    if (!currentHighlightsTaskId) return;
    const numClips = parseInt(document.getElementById('hlNumClips')?.value || '3');
    const duration = parseInt(document.getElementById('hlClipDuration')?.value || '45');
    const cropMode = document.getElementById('hlCropMode')?.value || 'blur';
    const btn = document.getElementById('btnGenerateHighlights');
    const container = document.getElementById('hlClipsContainer');

    if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin mr-1"></i> Đang quét cao trào...`;
    }

    if (container) {
        container.innerHTML = `
            <div class="text-center py-10 text-cyan-400 text-xs space-y-2">
                <i class="fa-solid fa-spinner fa-spin text-3xl"></i>
                <p class="font-bold">AI đang phân tích âm thanh, chuyển cảnh và render clip 9:16 (${cropMode === 'fill' ? 'Tràn viền' : (cropMode === 'fit' ? 'Viền đen' : 'Nền mờ')})...</p>
                <p class="text-slate-500 text-[11px]">Tốc độ siêu tốc tối ưu hoá chỉ mất 3-8 giây</p>
            </div>
        `;
    }

    try {
        const res = await fetch('/api/ai/highlights', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                task_id: currentHighlightsTaskId,
                num_clips: numClips,
                clip_duration: duration,
                crop_mode: cropMode
            })
        });
        const data = await res.json();
        if (res.ok && data.data) {
            const hData = data.data;
            showToast(`🎉 Đã tạo thành công ${hData.total_clips} clip ngắn viral!`, 'success');
            renderHighlightClipsList(hData);

            // Tự động phát clip đầu tiên để người dùng xem thử ngay lập tức!
            if (hData.clips && hData.clips.length > 0) {
                playHighlightClipInline(hData.clips[0].download_url, `Clip Viral #${hData.clips[0].clip_number}`);
            }
        } else {
            showToast(data.detail || 'Không thể tạo clip viral từ video này', 'error');
            if (container) {
                container.innerHTML = `<div class="text-center py-8 text-red-400 text-xs">${data.detail || 'Lỗi khi cắt video'}</div>`;
            }
        }
    } catch (e) {
        showToast('Lỗi kết nối máy chủ', 'error');
        if (container) {
            container.innerHTML = `<div class="text-center py-8 text-red-400 text-xs">Lỗi kết nối máy chủ</div>`;
        }
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = `<i class="fa-solid fa-bolt mr-1"></i> Quét & Cắt Highlights`;
        }
    }
}

function playHighlightClip(clipUrl, title) {
    playHighlightClipInline(clipUrl, title);
}

// ==================== BỘ ĐÓNG DẤU BẢN QUYỀN THƯƠNG HIỆU ====================
let currentWmTab = 'text';

function renderWmPreviewCanvas() {
    const canvas = document.getElementById('wmPreviewCanvas');
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    const W = canvas.width, H = canvas.height;

    // Vẽ khung nền video mẫu 16:9 gradient chuyên nghiệp
    const grad = ctx.createLinearGradient(0, 0, W, H);
    grad.addColorStop(0, '#0f172a');
    grad.addColorStop(0.55, '#1e1b4b');
    grad.addColorStop(1, '#111827');
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, W, H);

    // Lưới trang trí nhẹ giả lập khung video
    ctx.strokeStyle = 'rgba(255,255,255,0.06)';
    ctx.lineWidth = 1;
    ctx.strokeRect(12, 12, W - 24, H - 24);
    ctx.fillStyle = 'rgba(255,255,255,0.16)';
    ctx.font = 'bold 14px sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText('KHUNG HÌNH VIDEO MẪU (16:9)', W / 2, H / 2);

    const pos = document.querySelector('input[name="wmPosition"]:checked')?.value || 'bottom_right';
    const opacity = (parseInt(document.getElementById('wmOpacitySlider')?.value || '85', 10)) / 100.0;
    const pad = 16;

    ctx.save();
    ctx.globalAlpha = Math.max(0.1, Math.min(1.0, opacity));

    if (currentWmTab === 'image' && wmLogoImageObj && wmLogoImageObj.naturalWidth > 0) {
        const scale = parseFloat(document.getElementById('wmScaleFactor')?.value || '0.20');
        const drawW = Math.max(24, W * scale);
        const drawH = drawW * (wmLogoImageObj.naturalHeight / wmLogoImageObj.naturalWidth);
        let x = W - drawW - pad, y = H - drawH - pad;
        if (pos === 'top_left') { x = pad; y = pad; }
        else if (pos === 'top_right') { x = W - drawW - pad; y = pad; }
        else if (pos === 'bottom_left') { x = pad; y = H - drawH - pad; }
        else if (pos === 'center') { x = (W - drawW) / 2; y = (H - drawH) / 2; }
        ctx.drawImage(wmLogoImageObj, x, y, drawW, drawH);
    } else {
        const txt = document.getElementById('wmTextInput')?.value.trim() || '@PTH_Media';
        const fontPx = Math.round((parseInt(document.getElementById('wmFontSize')?.value || '36', 10)) * 0.48);
        const colorMap = { white: '#ffffff', yellow: '#fde047', cyan: '#22d3ee', red: '#f87171', green: '#4ade80' };
        const color = colorMap[document.getElementById('wmFontColor')?.value || 'white'] || '#ffffff';

        ctx.font = `bold ${fontPx}px monospace`;
        const metrics = ctx.measureText(txt);
        const tw = metrics.width;
        const th = fontPx;

        let tx = W - tw - pad, ty = H - pad;
        if (pos === 'top_left') { tx = pad; ty = pad + th; }
        else if (pos === 'top_right') { tx = W - tw - pad; ty = pad + th; }
        else if (pos === 'bottom_left') { tx = pad; ty = H - pad; }
        else if (pos === 'center') { tx = (W - tw) / 2; ty = (H + th) / 2; }

        ctx.fillStyle = 'rgba(0,0,0,0.45)';
        ctx.fillRect(tx - 6, ty - th - 2, tw + 12, th + 8);
        ctx.textAlign = 'left';
        ctx.textBaseline = 'alphabetic';
        ctx.fillStyle = color;
        ctx.fillText(txt, tx, ty);
    }
    ctx.restore();
}

function openWatermarkModal(taskId = null) {
    const wmTaskIdInput = document.getElementById('wmTaskId');
    const numericId = taskId ? parseInt(taskId, 10) : 0;
    if (wmTaskIdInput) wmTaskIdInput.value = numericId ? String(numericId) : '';

    const subtitleEl = document.getElementById('wmModalSubtitle');
    const btnLbl = document.getElementById('btnSubmitWmLabel');
    if (numericId > 0) {
        const task = tasksCache.find(t => t.id === numericId);
        if (subtitleEl) subtitleEl.textContent = `Đóng dấu cho Video #${numericId}: ${(task?.title || '').substring(0, 45)}`;
        if (btnLbl) btnLbl.textContent = 'Đóng Dấu & Xem Trước Video Ngay';
    } else {
        if (subtitleEl) subtitleEl.textContent = 'Cấu hình mẫu đóng dấu mặc định trước khi tải video (tự lưu)';
        if (btnLbl) btnLbl.textContent = 'Lưu Cấu Hình & Xem Mẫu';
    }

    // Đồng bộ giá trị từ thanh tùy chỉnh nhanh phía ngoài nếu đang cài đặt preset
    const inText = document.getElementById('inlineWmText')?.value.trim();
    const wmTextInput = document.getElementById('wmTextInput');
    if (wmTextInput && inText) wmTextInput.value = inText;
    const inPos = document.getElementById('inlineWmPos')?.value;
    if (inPos) {
        const r = document.querySelector(`input[name="wmPosition"][value="${inPos}"]`);
        if (r) r.checked = true;
    }
    const inType = document.getElementById('inlineWmType')?.value;
    if (inType) switchWmTab(inType);

    loadLogoInfo();
    openModal('watermarkModal');
    setTimeout(renderWmPreviewCanvas, 40);
}

function switchWmTab(type) {
    currentWmTab = type;
    const textSec = document.getElementById('wmTextSection');
    const imgSec = document.getElementById('wmImageSection');
    const textBtn = document.getElementById('tabWmTextBtn');
    const imgBtn = document.getElementById('tabWmImageBtn');

    if (type === 'text') {
        textSec?.classList.remove('hidden');
        imgSec?.classList.add('hidden');
        if (textBtn) textBtn.className = 'flex-1 py-2 rounded-lg bg-slate-800 text-pink-400 shadow transition flex items-center justify-center space-x-1.5';
        if (imgBtn) imgBtn.className = 'flex-1 py-2 rounded-lg text-slate-400 hover:text-white transition flex items-center justify-center space-x-1.5';
    } else {
        textSec?.classList.add('hidden');
        imgSec?.classList.remove('hidden');
        if (imgBtn) imgBtn.className = 'flex-1 py-2 rounded-lg bg-slate-800 text-pink-400 shadow transition flex items-center justify-center space-x-1.5';
        if (textBtn) textBtn.className = 'flex-1 py-2 rounded-lg text-slate-400 hover:text-white transition flex items-center justify-center space-x-1.5';
    }
    renderWmPreviewCanvas();
}

async function submitCustomWatermark() {
    const taskId = parseInt(document.getElementById('wmTaskId')?.value || '0', 10);
    const wmText = document.getElementById('wmTextInput')?.value.trim() || '@PTH_Media';
    const fontSize = parseInt(document.getElementById('wmFontSize')?.value, 10) || 36;
    const fontColor = document.getElementById('wmFontColor')?.value || 'white';
    const scaleFactor = parseFloat(document.getElementById('wmScaleFactor')?.value) || 0.20;
    const position = document.querySelector('input[name="wmPosition"]:checked')?.value || 'bottom_right';
    const opacity = (parseInt(document.getElementById('wmOpacitySlider')?.value, 10) || 85) / 100.0;

    // Luôn đồng bộ cài đặt vào thanh ngoài + Settings server
    const settingsPayload = {
        watermark_type: currentWmTab,
        watermark_text: wmText,
        watermark_position: position,
        watermark_opacity: opacity,
        watermark_font_size: fontSize,
        watermark_font_color: fontColor,
        watermark_scale: scaleFactor,
    };

    const btn = document.getElementById('btnSubmitWatermark');
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin mr-1"></i><span>${taskId ? 'Đang đóng dấu &amp; tạo xem trước...' : 'Đang lưu mẫu...'}</span>`;
    }

    try {
        // Lưu cấu hình chung để dùng lại lần sau
        const sRes = await fetch('/api/settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(settingsPayload),
        });
        if (sRes.ok) {
            const sd = await sRes.json();
            if (sd.settings) syncControlsFromSettings(sd.settings);
        }

        // Nếu mở trước khi tải (chế độ Preset)
        if (!taskId) {
            const wmRadio = document.querySelector('input[name="downloadMode"][value="watermarked"]');
            if (wmRadio) {
                wmRadio.checked = true;
                onDownloadModeChange('watermarked');
            }
            showToast('✅ Đã lưu mẫu Đóng Dấu! Dán link rồi bấm TẢI NGAY để áp dụng!', 'success');
            closeModal('watermarkModal');
            return;
        }

        // Nếu đang chỉnh sửa Video đã tải -> render ngay & mở trình xem bản đã đóng dấu!
        const res = await fetch(`/api/tasks/${taskId}/render-custom`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                mode: 'watermarked',
                watermark_type: currentWmTab,
                watermark_text: wmText,
                position: position,
                opacity: opacity,
                font_size: fontSize,
                font_color: fontColor,
                scale_factor: scaleFactor,
            }),
        });
        const data = await res.json();
        if (res.ok && data.status === 'success') {
            showToast('✅ Đã đóng dấu xong! Đang mở bản xem trước &amp; nút tải về...', 'success');
            closeModal('watermarkModal');
            await loadTasks();
            await loadStats();
            openPlayerEditor(taskId, 'watermarked', true);
        } else {
            showToast(data.detail || 'Lỗi khi đóng dấu video', 'error');
        }
    } catch (e) {
        showToast('Lỗi mạng khi kết nối máy chủ', 'error');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = `<i class="fa-solid fa-stamp"></i><span id="btnSubmitWmLabel">${taskId ? 'Đóng Dấu &amp; Xem Trước Video Ngay' : 'Lưu Cấu Hình &amp; Xem Mẫu'}</span>`;
        }
    }
}

// ==================== AI IMAGE WATERMARK REMOVER STUDIO ====================
let aiWmState = {
    file: null,
    origUrl: null,
    resultUrl: null,
    resultBlobUrl: null,
    resultFilename: null,
    tool: 'brush',      // 'brush' | 'box' | 'eraser'
    drawing: false,
    startX: 0,
    startY: 0,
    lastX: 0,
    lastY: 0,
    boxSnapCanvas: null,
    moveRaf: 0,
    pendingMoveEvent: null,
    history: [],        // Array of ImageData (max 12)
    eventsBound: false,
    serverLama: null,
    lamaModelUrl: 'https://huggingface.co/opencv/inpainting_lama/resolve/main/inpainting_lama_2025jan.onnx',
    lamaSession: null,
    ortPromise: null
};

async function openAiWmModal() {
    openModal('aiWmModal');
    bindAiWmEventsOnce();
    if (aiWmState.serverLama === null) {
        try {
            const res = await fetch('/api/ai/watermark-capabilities');
            if (res.ok) {
                const cap = await res.json();
                aiWmState.serverLama = !!cap.server_lama;
                if (cap.lama_model_url) aiWmState.lamaModelUrl = cap.lama_model_url;
            }
        } catch (_) {
            aiWmState.serverLama = false;
        }
    }
}

function bindAiWmEventsOnce() {
    if (aiWmState.eventsBound) return;
    aiWmState.eventsBound = true;

    const dropZone = document.getElementById('aiWmDropZone');
    if (dropZone) {
        dropZone.addEventListener('dragover', (e) => {
            e.preventDefault();
            dropZone.classList.add('border-fuchsia-400', 'bg-slate-900/90');
        });
        dropZone.addEventListener('dragleave', () => {
            dropZone.classList.remove('border-fuchsia-400', 'bg-slate-900/90');
        });
        dropZone.addEventListener('drop', (e) => {
            e.preventDefault();
            dropZone.classList.remove('border-fuchsia-400', 'bg-slate-900/90');
            const f = e.dataTransfer?.files?.[0];
            if (f && f.type.startsWith('image/')) loadAiWmFile(f);
        });
    }

    window.addEventListener('paste', (e) => {
        const modal = document.getElementById('aiWmModal');
        if (!modal || modal.classList.contains('hidden')) return;
        const items = e.clipboardData?.items || [];
        for (const it of items) {
            if (it.type && it.type.startsWith('image/')) {
                const blob = it.getAsFile();
                if (blob) {
                    loadAiWmFile(new File([blob], `pasted_${Date.now()}.png`, { type: blob.type || 'image/png' }));
                    e.preventDefault();
                    break;
                }
            }
        }
    });

    window.addEventListener('keydown', (e) => {
        const modal = document.getElementById('aiWmModal');
        if (!modal || modal.classList.contains('hidden')) return;
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z') {
            e.preventDefault();
            undoAiWmMask();
        }
    });

    const maskCanvas = document.getElementById('aiWmMaskCanvas');
    if (maskCanvas) {
        maskCanvas.addEventListener('pointerdown', onAiWmPointerDown);
        maskCanvas.addEventListener('pointermove', onAiWmPointerMove);
        maskCanvas.addEventListener('pointerup', onAiWmPointerUp);
        maskCanvas.addEventListener('pointercancel', onAiWmPointerUp);
    }

    const holdBtn = document.getElementById('aiWmHoldOrigBtn');
    if (holdBtn) {
        const showOrig = (e) => {
            if (!aiWmState.origUrl) return;
            e.preventDefault();
            setAiWmPreviewMode('clean');
            const img = document.getElementById('aiWmCleanPreviewImg');
            const lbl = document.getElementById('aiWmCleanPeekLabel');
            if (img) img.src = aiWmState.origUrl;
            if (lbl) {
                lbl.textContent = 'ẢNH GỐC (CÓ LOGO)';
                lbl.className = 'absolute top-2 left-2 px-2.5 py-0.5 rounded-md bg-rose-600/90 text-white text-[10px] font-bold shadow pointer-events-none';
            }
        };
        const showClean = () => {
            if (!aiWmState.resultUrl) return;
            const img = document.getElementById('aiWmCleanPreviewImg');
            const lbl = document.getElementById('aiWmCleanPeekLabel');
            if (img) img.src = aiWmState.resultUrl;
            if (lbl) {
                lbl.textContent = 'ẢNH ĐÃ XÓA LOGO';
                lbl.className = 'absolute top-2 left-2 px-2.5 py-0.5 rounded-md bg-emerald-600/90 text-white text-[10px] font-bold shadow pointer-events-none';
            }
        };
        holdBtn.addEventListener('pointerdown', showOrig);
        holdBtn.addEventListener('pointerup', showClean);
        holdBtn.addEventListener('pointerleave', showClean);
        holdBtn.addEventListener('pointercancel', showClean);
    }
}

function handleAiWmFileSelect(event) {
    const f = event.target?.files?.[0];
    if (f) loadAiWmFile(f);
}

function loadAiWmFile(file) {
    if (file.size > 25 * 1024 * 1024) {
        showToast('Ảnh quá lớn (tối đa 25MB)!', 'error');
        return;
    }
    if (aiWmState.origUrl) URL.revokeObjectURL(aiWmState.origUrl);

    aiWmState.file = file;
    aiWmState.origUrl = URL.createObjectURL(file);
    aiWmState.resultUrl = null;
    aiWmState.history = [];

    const img = new Image();
    img.onload = () => {
        const base = document.getElementById('aiWmBaseCanvas');
        const mask = document.getElementById('aiWmMaskCanvas');
        if (!base || !mask) return;

        base.width = img.naturalWidth;
        base.height = img.naturalHeight;
        mask.width = img.naturalWidth;
        mask.height = img.naturalHeight;

        const bctx = base.getContext('2d');
        bctx.clearRect(0, 0, base.width, base.height);
        bctx.drawImage(img, 0, 0);

        const mctx = mask.getContext('2d');
        mctx.clearRect(0, 0, mask.width, mask.height);

        document.getElementById('aiWmDropZone')?.classList.add('hidden');
        document.getElementById('aiWmWorkspace')?.classList.remove('hidden');
        document.getElementById('aiWmEditorStage')?.classList.remove('hidden');
        document.getElementById('aiWmCompareStage')?.classList.add('hidden');
        document.getElementById('aiWmDownloadLink')?.classList.add('hidden');

        // Scale brush size gracefully relative to high-res images
        const suggestedBrush = Math.max(12, Math.min(80, Math.round(Math.min(img.naturalWidth, img.naturalHeight) * 0.032)));
        const brushSlider = document.getElementById('aiWmBrushSize');
        const brushLabel = document.getElementById('aiWmBrushLabel');
        if (brushSlider) brushSlider.value = suggestedBrush;
        if (brushLabel) brushLabel.textContent = `${suggestedBrush}px`;

        showToast(`Đã nạp ảnh (${img.naturalWidth}×${img.naturalHeight}). Tô logo hoặc bấm "Tự động tìm"!`, 'info');
    };
    img.onerror = () => showToast('Không thể đọc định dạng ảnh này!', 'error');
    img.src = aiWmState.origUrl;
}

function resetAiWmUpload() {
    const inp = document.getElementById('aiWmFileInput');
    if (inp) inp.value = '';
    if (aiWmState.origUrl) URL.revokeObjectURL(aiWmState.origUrl);
    if (aiWmState.resultBlobUrl) URL.revokeObjectURL(aiWmState.resultBlobUrl);
    aiWmState.file = null;
    aiWmState.origUrl = null;
    aiWmState.resultUrl = null;
    aiWmState.resultBlobUrl = null;
    aiWmState.history = [];
    document.getElementById('aiWmDropZone')?.classList.remove('hidden');
    document.getElementById('aiWmWorkspace')?.classList.add('hidden');
}

function setAiWmTool(tool) {
    aiWmState.tool = tool;
    const map = {
        brush: ['aiWmToolBrushBtn', 'bg-rose-600 text-white font-bold shadow'],
        box: ['aiWmToolBoxBtn', 'bg-rose-600 text-white font-bold shadow'],
        eraser: ['aiWmToolEraserBtn', 'bg-amber-600 text-white font-bold shadow']
    };
    const idleCls = 'bg-slate-900 text-slate-300 hover:text-white border border-slate-700 font-semibold';
    for (const [k, [id, activeCls]] of Object.entries(map)) {
        const el = document.getElementById(id);
        if (!el) continue;
        el.className = `px-2.5 py-1.5 rounded-lg transition flex items-center space-x-1 ${k === tool ? activeCls : idleCls}`;
    }
    const refineEl = document.getElementById('aiWmRefineMask');
    if (refineEl) {
        refineEl.checked = (tool === 'box');
    }
}

function pushAiWmHistory() {
    const mask = document.getElementById('aiWmMaskCanvas');
    if (!mask) return;
    const ctx = mask.getContext('2d', { willReadFrequently: true });
    aiWmState.history.push(ctx.getImageData(0, 0, mask.width, mask.height));
    if (aiWmState.history.length > 12) aiWmState.history.shift();
}

function undoAiWmMask() {
    if (!aiWmState.history.length) return;
    const mask = document.getElementById('aiWmMaskCanvas');
    if (!mask) return;
    const ctx = mask.getContext('2d');
    const prev = aiWmState.history.pop();
    ctx.putImageData(prev, 0, 0);
}

function clearAiWmMask() {
    const mask = document.getElementById('aiWmMaskCanvas');
    if (!mask) return;
    pushAiWmHistory();
    mask.getContext('2d').clearRect(0, 0, mask.width, mask.height);
}

function getAiWmCoords(e) {
    const mask = document.getElementById('aiWmMaskCanvas');
    const rect = mask.getBoundingClientRect();
    return {
        x: (e.clientX - rect.left) * (mask.width / Math.max(rect.width, 1)),
        y: (e.clientY - rect.top) * (mask.height / Math.max(rect.height, 1))
    };
}

function onAiWmPointerDown(e) {
    if (!aiWmState.file) return;
    e.preventDefault();
    const mask = document.getElementById('aiWmMaskCanvas');
    mask.setPointerCapture(e.pointerId);
    pushAiWmHistory();

    const { x, y } = getAiWmCoords(e);
    aiWmState.drawing = true;
    aiWmState.startX = x;
    aiWmState.startY = y;
    aiWmState.lastX = x;
    aiWmState.lastY = y;

    const ctx = mask.getContext('2d');
    if (aiWmState.tool === 'box') {
        if (!aiWmState.boxSnapCanvas) {
            aiWmState.boxSnapCanvas = document.createElement('canvas');
        }
        aiWmState.boxSnapCanvas.width = mask.width;
        aiWmState.boxSnapCanvas.height = mask.height;
        aiWmState.boxSnapCanvas.getContext('2d').drawImage(mask, 0, 0);
    } else {
        drawAiWmStroke(ctx, x, y, x, y);
    }
}

function _flushAiWmMove(clientX, clientY) {
    if (!aiWmState.drawing) return;
    const mask = document.getElementById('aiWmMaskCanvas');
    if (!mask) return;
    const ctx = mask.getContext('2d');
    const rect = mask.getBoundingClientRect();
    const x = (clientX - rect.left) * (mask.width / Math.max(rect.width, 1));
    const y = (clientY - rect.top) * (mask.height / Math.max(rect.height, 1));

    if (aiWmState.tool === 'box') {
        if (aiWmState.boxSnapCanvas) {
            ctx.clearRect(0, 0, mask.width, mask.height);
            ctx.drawImage(aiWmState.boxSnapCanvas, 0, 0);
        }
        ctx.save();
        ctx.globalCompositeOperation = 'source-over';
        ctx.fillStyle = '#f43f5e';
        const rx = Math.min(aiWmState.startX, x);
        const ry = Math.min(aiWmState.startY, y);
        const rw = Math.abs(x - aiWmState.startX);
        const rh = Math.abs(y - aiWmState.startY);
        ctx.fillRect(rx, ry, rw, rh);
        ctx.restore();
    } else {
        drawAiWmStroke(ctx, aiWmState.lastX, aiWmState.lastY, x, y);
        aiWmState.lastX = x;
        aiWmState.lastY = y;
    }
}

function onAiWmPointerMove(e) {
    if (!aiWmState.drawing) return;
    e.preventDefault();
    aiWmState.pendingMoveEvent = { clientX: e.clientX, clientY: e.clientY };
    if (aiWmState.moveRaf) return;
    aiWmState.moveRaf = requestAnimationFrame(() => {
        aiWmState.moveRaf = 0;
        const pt = aiWmState.pendingMoveEvent;
        if (pt) _flushAiWmMove(pt.clientX, pt.clientY);
    });
}

function onAiWmPointerUp(e) {
    if (!aiWmState.drawing) return;
    if (aiWmState.moveRaf) {
        cancelAnimationFrame(aiWmState.moveRaf);
        aiWmState.moveRaf = 0;
    }
    if (e && e.clientX !== undefined) {
        _flushAiWmMove(e.clientX, e.clientY);
    }
    aiWmState.drawing = false;
    aiWmState.pendingMoveEvent = null;
    try {
        document.getElementById('aiWmMaskCanvas')?.releasePointerCapture(e.pointerId);
    } catch (_) {}
}

function drawAiWmStroke(ctx, x0, y0, x1, y1) {
    const brushPx = parseInt(document.getElementById('aiWmBrushSize')?.value) || 28;
    ctx.save();
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    ctx.lineWidth = brushPx;
    if (aiWmState.tool === 'eraser') {
        ctx.globalCompositeOperation = 'destination-out';
        ctx.strokeStyle = '#000000';
    } else {
        ctx.globalCompositeOperation = 'source-over';
        ctx.strokeStyle = '#f43f5e';
    }
    ctx.beginPath();
    ctx.moveTo(x0, y0);
    ctx.lineTo(x1, y1);
    ctx.stroke();
    ctx.restore();
}

function maskCanvasHasPixels(maskCanvas) {
    const ctx = maskCanvas.getContext('2d', { willReadFrequently: true });
    const data = ctx.getImageData(0, 0, maskCanvas.width, maskCanvas.height).data;
    for (let i = 3; i < data.length; i += 16) {
        if (data[i] > 20) return true;
    }
    return false;
}

async function detectAiWmCorner(corner) {
    if (!aiWmState.file) {
        showToast('Vui lòng chọn ảnh trước!', 'warning');
        return;
    }
    backToAiWmEditor();
    showToast('🔍 Đang dò tìm vị trí logo AI...', 'info');

    const fd = new FormData();
    fd.append('file', aiWmState.file);
    fd.append('corner', corner || 'auto');
    fd.append('sensitivity', 'medium');

    try {
        const res = await fetch('/api/ai/watermark-detect', { method: 'POST', body: fd });
        const data = await res.json();
        if (!res.ok) {
            showToast(data.detail || 'Không tìm thấy logo rõ ràng ở góc này', 'warning');
            return;
        }
        if (!data.detected_pixels || !data.mask_data_url) {
            showToast('Chưa phát hiện logo rõ ở góc này — hãy dùng Cọ Tô hoặc Khoanh Khung trực tiếp!', 'warning');
            return;
        }

        const maskImg = new Image();
        maskImg.onload = () => {
            const maskCanvas = document.getElementById('aiWmMaskCanvas');
            if (!maskCanvas) return;
            pushAiWmHistory();
            const ctx = maskCanvas.getContext('2d');
            if (corner !== 'all_corners') {
                ctx.clearRect(0, 0, maskCanvas.width, maskCanvas.height);
            }
            ctx.drawImage(maskImg, 0, 0, maskCanvas.width, maskCanvas.height);

            const refineEl = document.getElementById('aiWmRefineMask');
            if (refineEl) refineEl.checked = false;

            const typeTxt = data.estimated_type === 'faint' ? 'Logo Mờ' : 'Logo Đậm';
            showToast(`🎯 Đã khoanh vùng (${typeTxt} • ${data.best_corner}). Bạn có thể tô thêm hoặc bấm "Xóa Logo Ngay"!`, 'success');
        };
        maskImg.src = data.mask_data_url;
    } catch (e) {
        showToast('Lỗi kết nối khi dò tìm logo', 'error');
    }
}

function showAiWmProgress(visible, text = '', pct = 0) {
    const wrap = document.getElementById('aiWmProgressWrap');
    const txtEl = document.getElementById('aiWmProgressText');
    const pctEl = document.getElementById('aiWmProgressPct');
    const barEl = document.getElementById('aiWmProgressBar');
    if (!wrap) return;
    wrap.classList.toggle('hidden', !visible);
    if (txtEl && text) txtEl.textContent = text;
    const p = Math.max(0, Math.min(100, Math.round(pct)));
    if (pctEl) pctEl.textContent = `${p}%`;
    if (barEl) barEl.style.width = `${p}%`;
}

function ensureOrtWebLoaded() {
    if (window.ort) return Promise.resolve(window.ort);
    if (aiWmState.ortPromise) return aiWmState.ortPromise;
    aiWmState.ortPromise = new Promise((resolve, reject) => {
        const sc = document.createElement('script');
        sc.src = 'https://cdn.jsdelivr.net/npm/onnxruntime-web@1.20.1/dist/ort.wasm.min.js';
        sc.async = true;
        sc.onload = () => {
            if (window.ort) {
                window.ort.env.wasm.wasmPaths = 'https://cdn.jsdelivr.net/npm/onnxruntime-web@1.20.1/dist/';
                window.ort.env.wasm.numThreads = 1;
                resolve(window.ort);
            } else {
                reject(new Error('Không thể khởi tạo onnxruntime-web'));
            }
        };
        sc.onerror = () => reject(new Error('Không tải được thư viện AI trình duyệt'));
        document.head.appendChild(sc);
    });
    return aiWmState.ortPromise;
}

async function getBrowserLamaSession() {
    if (aiWmState.lamaSession) return aiWmState.lamaSession;
    showAiWmProgress(true, '🧠 Đang nạp thư viện AI LaMa...', 5);
    const ort = await ensureOrtWebLoaded();

    const modelUrl = aiWmState.lamaModelUrl;
    let modelBuf = null;

    if ('caches' in window) {
        try {
            const cache = await caches.open('pth-lama-onnx-v1');
            const hit = await cache.match(modelUrl);
            if (hit) {
                showAiWmProgress(true, '⚡ Đang mở mô hình AI LaMa từ bộ nhớ đệm trình duyệt...', 65);
                modelBuf = await hit.arrayBuffer();
            }
        } catch (_) {}
    }

    if (!modelBuf) {
        const resp = await fetch(modelUrl, { mode: 'cors' });
        if (!resp.ok) throw new Error(`Tải mô hình AI thất bại (HTTP ${resp.status})`);

        const total = parseInt(resp.headers.get('content-length') || '0', 10) || 92591623;
        if (resp.body && resp.body.getReader) {
            const reader = resp.body.getReader();
            const chunks = [];
            let received = 0;
            while (true) {
                const { done, value } = await reader.read();
                if (done) break;
                chunks.push(value);
                received += value.byteLength;
                const pct = Math.min(82, 10 + (received / total) * 72);
                const mbDone = (received / (1024 * 1024)).toFixed(1);
                const mbAll = (total / (1024 * 1024)).toFixed(0);
                showAiWmProgress(true, `📥 Tải AI LaMa (chỉ tải 1 lần đầu: ${mbDone}/${mbAll} MB)...`, pct);
            }
            const merged = new Uint8Array(received);
            let off = 0;
            for (const c of chunks) {
                merged.set(c, off);
                off += c.byteLength;
            }
            modelBuf = merged.buffer;
        } else {
            modelBuf = await resp.arrayBuffer();
        }

        if ('caches' in window) {
            try {
                const cache = await caches.open('pth-lama-onnx-v1');
                await cache.put(modelUrl, new Response(modelBuf.slice(0), { headers: { 'Content-Type': 'application/octet-stream' } }));
            } catch (_) {}
        }
    }

    showAiWmProgress(true, '⚙️ Đang khởi động mạng nơ-ron LaMa (lần đầu ~3s)...', 88);
    aiWmState.lamaSession = await ort.InferenceSession.create(new Uint8Array(modelBuf), {
        executionProviders: ['wasm'],
        graphOptimizationLevel: 'all'
    });
    return aiWmState.lamaSession;
}

function clusterBrowserMaskIslands(maskCanvas) {
    const W = maskCanvas.width, H = maskCanvas.height;
    const step = 4;
    const gw = Math.ceil(W / step), gh = Math.ceil(H / step);
    const data = maskCanvas.getContext('2d', { willReadFrequently: true }).getImageData(0, 0, W, H).data;
    const grid = new Uint8Array(gw * gh);
    let any = false;
    for (let gy = 0; gy < gh; gy++) {
        const y = Math.min(H - 1, gy * step);
        for (let gx = 0; gx < gw; gx++) {
            const x = Math.min(W - 1, gx * step);
            if (data[(y * W + x) * 4 + 3] > 35) {
                grid[gy * gw + gx] = 1;
                any = true;
            }
        }
    }
    if (!any) return [];

    // Gom nhóm các vùng logo cách nhau <= 140px để xử lý từng góc ở độ nét tối đa
    const visited = new Uint8Array(gw * gh);
    const mergeRadius = Math.ceil(140 / step);
    const boxes = [];
    for (let i = 0; i < gw * gh; i++) {
        if (!grid[i] || visited[i]) continue;
        const queue = [i];
        visited[i] = 1;
        let minX = gw, maxX = 0, minY = gh, maxY = 0;
        while (queue.length) {
            const cur = queue.pop();
            const cx = cur % gw, cy = (cur / gw) | 0;
            if (cx < minX) minX = cx;
            if (cx > maxX) maxX = cx;
            if (cy < minY) minY = cy;
            if (cy > maxY) maxY = cy;
            // Tìm lân cận trong phạm vi mergeRadius
            const yLo = Math.max(0, cy - mergeRadius), yHi = Math.min(gh - 1, cy + mergeRadius);
            const xLo = Math.max(0, cx - mergeRadius), xHi = Math.min(gw - 1, cx + mergeRadius);
            for (let ny = yLo; ny <= yHi; ny++) {
                const rowOff = ny * gw;
                for (let nx = xLo; nx <= xHi; nx++) {
                    const idx = rowOff + nx;
                    if (grid[idx] && !visited[idx]) {
                        visited[idx] = 1;
                        queue.push(idx);
                    }
                }
            }
        }
        boxes.push({
            x0: Math.max(0, minX * step - 4),
            y0: Math.max(0, minY * step - 4),
            x1: Math.min(W, (maxX + 1) * step + 4),
            y1: Math.min(H, (maxY + 1) * step + 4)
        });
    }
    return boxes;
}

async function runBrowserLamaInpaint(baseCanvas, maskCanvas) {
    const sess = await getBrowserLamaSession();
    const ort = window.ort;
    const W = baseCanvas.width, H = baseCanvas.height;
    const islands = clusterBrowserMaskIslands(maskCanvas);
    if (!islands.length) throw new Error('Vùng chọn logo bị trống');

    const workCanvas = document.createElement('canvas');
    workCanvas.width = W;
    workCanvas.height = H;
    const workCtx = workCanvas.getContext('2d');
    workCtx.drawImage(baseCanvas, 0, 0);

    const sqImg = document.createElement('canvas');
    sqImg.width = 512; sqImg.height = 512;
    const sqImgCtx = sqImg.getContext('2d', { willReadFrequently: true });

    const sqMsk = document.createElement('canvas');
    sqMsk.width = 512; sqMsk.height = 512;
    const sqMskCtx = sqMsk.getContext('2d', { willReadFrequently: true });

    const predCanvas = document.createElement('canvas');
    predCanvas.width = 512; predCanvas.height = 512;
    const predCtx = predCanvas.getContext('2d');

    const inImgName = sess.inputNames[0];
    const inMskName = sess.inputNames[1];
    const outName = sess.outputNames[0];

    for (let idx = 0; idx < islands.length; idx++) {
        const isl = islands[idx];
        showAiWmProgress(true, `✨ AI LaMa đang khôi phục vùng logo (${idx + 1}/${islands.length})...`, 90 + Math.round((idx / islands.length) * 8));

        const bw = isl.x1 - isl.x0, bh = isl.y1 - isl.y0;
        const side = Math.max(512, Math.min(Math.max(W, H), Math.ceil(Math.max(bw, bh) * 1.7)));
        const cx = Math.round((isl.x0 + isl.x1) / 2), cy = Math.round((isl.y0 + isl.y1) / 2);

        const cw = Math.min(side, W);
        const ch = Math.min(side, H);
        const x0 = W >= cw ? Math.max(0, Math.min(W - cw, cx - Math.floor(cw / 2))) : 0;
        const y0 = H >= ch ? Math.max(0, Math.min(H - ch, cy - Math.floor(ch / 2))) : 0;

        // Vẽ vùng cắt lên 512x512 (giữ tỷ lệ đồng nhất, đệm biên mượt nếu ảnh < 512px)
        sqImgCtx.clearRect(0, 0, 512, 512);
        sqMskCtx.clearRect(0, 0, 512, 512);
        const fitW = (cw < 512 && ch <= 512) ? cw : 512;
        const fitH = (ch < 512 && cw <= 512) ? ch : 512;
        if (fitW < 512 || fitH < 512) {
            // Đệm biên bằng ảnh lặp cạnh để AI hiểu ngữ cảnh viền không bị đen
            sqImgCtx.drawImage(workCanvas, x0, y0, cw, ch, 0, 0, 512, 512);
            sqImgCtx.drawImage(workCanvas, x0, y0, cw, ch, 0, 0, cw, ch);
        } else {
            sqImgCtx.drawImage(workCanvas, x0, y0, cw, ch, 0, 0, 512, 512);
        }
        // Giãn nhẹ mask 1.5px khi đưa vào AI để nuốt sạch viền chống răng cưa của logo đậm
        sqMskCtx.filter = 'blur(1.2px)';
        sqMskCtx.drawImage(maskCanvas, x0, y0, cw, ch, 0, 0, fitW, fitH);
        sqMskCtx.filter = 'none';

        const imgData = sqImgCtx.getImageData(0, 0, 512, 512).data;
        const mskData = sqMskCtx.getImageData(0, 0, 512, 512).data;

        const imgFloat = new Float32Array(3 * 512 * 512);
        const mskFloat = new Float32Array(512 * 512);
        const plane = 512 * 512;
        for (let p = 0; p < plane; p++) {
            const p4 = p * 4;
            imgFloat[p] = imgData[p4] / 255.0;
            imgFloat[plane + p] = imgData[p4 + 1] / 255.0;
            imgFloat[2 * plane + p] = imgData[p4 + 2] / 255.0;
            mskFloat[p] = mskData[p4 + 3] > 18 ? 1.0 : 0.0;
        }

        const outMap = await sess.run({
            [inImgName]: new ort.Tensor('float32', imgFloat, [1, 3, 512, 512]),
            [inMskName]: new ort.Tensor('float32', mskFloat, [1, 1, 512, 512])
        });
        const outTensor = outMap[outName].data;
        let peak = 0;
        for (let i = 0; i < 4096 && i < outTensor.length; i += 17) {
            if (outTensor[i] > peak) peak = outTensor[i];
        }
        const scaleOut = peak <= 1.5 ? 255.0 : 1.0;

        const outImgData = predCtx.createImageData(512, 512);
        const od = outImgData.data;
        for (let p = 0; p < plane; p++) {
            const p4 = p * 4;
            od[p4] = Math.max(0, Math.min(255, Math.round(outTensor[p] * scaleOut)));
            od[p4 + 1] = Math.max(0, Math.min(255, Math.round(outTensor[plane + p] * scaleOut)));
            od[p4 + 2] = Math.max(0, Math.min(255, Math.round(outTensor[2 * plane + p] * scaleOut)));
            od[p4 + 3] = 255;
        }
        predCtx.putImageData(outImgData, 0, 0);

        // CHỈ dán kết quả AI vào đúng vùng mask đã tô (làm mềm viền 2px), toàn bộ phần ảnh gốc còn lại GIỮ NGUYÊN 100%!
        const roiPatch = document.createElement('canvas');
        roiPatch.width = cw; roiPatch.height = ch;
        const rpCtx = roiPatch.getContext('2d');
        rpCtx.imageSmoothingEnabled = true;
        rpCtx.imageSmoothingQuality = 'high';
        rpCtx.drawImage(predCanvas, 0, 0, fitW, fitH, 0, 0, cw, ch);

        const maskFeather = document.createElement('canvas');
        maskFeather.width = cw; maskFeather.height = ch;
        const mfCtx = maskFeather.getContext('2d');
        mfCtx.filter = 'blur(3.5px)';
        mfCtx.drawImage(maskCanvas, x0, y0, cw, ch, 0, 0, cw, ch);
        mfCtx.filter = 'none';

        rpCtx.globalCompositeOperation = 'destination-in';
        rpCtx.drawImage(maskFeather, 0, 0);
        rpCtx.globalCompositeOperation = 'source-over';

        workCtx.drawImage(roiPatch, x0, y0);
    }

    const outType = (aiWmState.file?.type === 'image/jpeg') ? 'image/jpeg' : (aiWmState.file?.type === 'image/webp' ? 'image/webp' : 'image/png');
    const outExt = outType === 'image/jpeg' ? 'jpg' : (outType === 'image/webp' ? 'webp' : 'png');
    const outBlob = await new Promise((resolve) => workCanvas.toBlob(resolve, outType, 0.96));
    return { blob: outBlob, filename: `clean_ai_${Date.now()}.${outExt}`, elapsedMs: 0 };
}

async function submitAiWatermarkRemove() {
    if (!aiWmState.file) {
        showToast('Vui lòng chọn ảnh cần xóa logo!', 'warning');
        return;
    }

    const baseCanvas = document.getElementById('aiWmBaseCanvas');
    const maskCanvas = document.getElementById('aiWmMaskCanvas');
    const mode = document.getElementById('aiWmModeSelect')?.value || 'auto';
    const refineMask = document.getElementById('aiWmRefineMask')?.checked ? 'true' : 'false';
    let hasDrawnMask = maskCanvas && maskCanvasHasPixels(maskCanvas);

    const btn = document.getElementById('btnAiWmProcess');
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin"></i><span>Đang xử lý...</span>`;
    }

    const tStart = performance.now();
    try {
        // Nếu người dùng chưa tô mask thủ công, tự động dò góc trước để có vùng khoanh chính xác
        if (!hasDrawnMask) {
            showAiWmProgress(true, '🔍 Đang dò tìm chính xác vị trí logo...', 8);
            const detFd = new FormData();
            detFd.append('file', aiWmState.file);
            detFd.append('corner', 'auto');
            detFd.append('sensitivity', 'medium');
            const detRes = await fetch('/api/ai/watermark-detect', { method: 'POST', body: detFd });
            const detData = await detRes.json();
            if (!detRes.ok || !detData.detected_pixels || !detData.mask_data_url) {
                showAiWmProgress(false);
                showToast('Chưa tự nhận diện được logo — hãy dùng Cọ Tô hoặc Khoanh Khung trực tiếp vào logo!', 'warning');
                return;
            }
            await new Promise((resolve) => {
                const mImg = new Image();
                mImg.onload = () => {
                    const ctx = maskCanvas.getContext('2d');
                    ctx.clearRect(0, 0, maskCanvas.width, maskCanvas.height);
                    ctx.drawImage(mImg, 0, 0, maskCanvas.width, maskCanvas.height);
                    resolve();
                };
                mImg.onerror = resolve;
                mImg.src = detData.mask_data_url;
            });
            hasDrawnMask = true;
        }

        // Nhánh 1: AI LaMa WASM ngay trên trình duyệt (chạy khi chọn Auto và Server không tự gánh LaMa)
        let usedBrowserLama = false;
        let finalResultUrl = null;
        let finalDownloadUrl = null;
        let finalFilename = 'clean_ai.png';
        let modeDesc = '';
        let elapsedMs = 0;

        if (mode === 'auto' && !aiWmState.serverLama) {
            try {
                // Nếu bật Tách nét thông minh từ khung kéo tay -> nhờ Server tách gọn nét chữ trước khi đưa vào AI LaMa
                if (refineMask === 'true') {
                    const roughBlob = await new Promise((resolve) => maskCanvas.toBlob(resolve, 'image/png'));
                    if (roughBlob) {
                        const tFd = new FormData();
                        tFd.append('file', aiWmState.file);
                        tFd.append('mask', roughBlob, 'rough.png');
                        tFd.append('tighten', 'true');
                        const tRes = await fetch('/api/ai/watermark-detect', { method: 'POST', body: tFd });
                        if (tRes.ok) {
                            const tData = await tRes.json();
                            if (tData.detected_pixels > 0 && tData.mask_data_url) {
                                await new Promise((resolve) => {
                                    const mImg = new Image();
                                    mImg.onload = () => {
                                        const ctx = maskCanvas.getContext('2d');
                                        ctx.clearRect(0, 0, maskCanvas.width, maskCanvas.height);
                                        ctx.drawImage(mImg, 0, 0, maskCanvas.width, maskCanvas.height);
                                        resolve();
                                    };
                                    mImg.onerror = resolve;
                                    mImg.src = tData.mask_data_url;
                                });
                            }
                        }
                    }
                }

                const lamaRes = await runBrowserLamaInpaint(baseCanvas, maskCanvas);
                if (aiWmState.resultBlobUrl) URL.revokeObjectURL(aiWmState.resultBlobUrl);
                aiWmState.resultBlobUrl = URL.createObjectURL(lamaRes.blob);
                finalResultUrl = aiWmState.resultBlobUrl;
                finalDownloadUrl = aiWmState.resultBlobUrl;
                finalFilename = lamaRes.filename;
                modeDesc = 'AI LaMa Siêu Nét (Giữ nguyên ảnh gốc)';
                elapsedMs = Math.round(performance.now() - tStart);
                usedBrowserLama = true;
            } catch (wasmErr) {
                console.warn('Browser LaMa fallback sang Server:', wasmErr);
            }
        }

        // Nhánh 2: Chạy qua Backend Server (Server LaMa trên PC, hoặc Logo Mờ Reverse Alpha, hoặc Fallback 1:1 sạch)
        if (!usedBrowserLama) {
            showAiWmProgress(true, '⚙️ Đang xử lý ảnh trên máy chủ...', 60);
            const fd = new FormData();
            fd.append('file', aiWmState.file);
            fd.append('corner', 'auto');
            fd.append('mode', mode === 'fast_server' ? 'solid' : mode);
            fd.append('refine_mask', refineMask);
            fd.append('sensitivity', 'medium');
            fd.append('output_format', 'auto');

            if (hasDrawnMask) {
                const maskBlob = await new Promise((resolve) => maskCanvas.toBlob(resolve, 'image/png'));
                if (maskBlob) fd.append('mask', maskBlob, 'mask.png');
            }

            const res = await fetch('/api/ai/watermark-remove', { method: 'POST', body: fd });
            const data = await res.json();
            if (!res.ok) {
                showToast(data.detail || 'Không thể xóa logo ảnh này', 'error');
                return;
            }

            finalResultUrl = `${data.result_url}?t=${Date.now()}`;
            finalDownloadUrl = data.download_url;
            finalFilename = data.filename || 'clean_ai.png';
            elapsedMs = data.elapsed_ms || Math.round(performance.now() - tStart);
            modeDesc = (data.mode_used || '').includes('lama')
                ? 'AI LaMa Siêu Nét'
                : ((data.mode_used || '').includes('deblend') ? 'Giải ngược Alpha giữ nền thật' : 'Khôi phục 1:1 FSR');
        }

        showAiWmProgress(true, '✅ Hoàn tất! Đang hiển thị xem trước...', 100);
        aiWmState.resultUrl = finalResultUrl;
        aiWmState.resultFilename = finalFilename;

        await new Promise((resolve) => {
            const pre = new Image();
            pre.onload = resolve;
            pre.onerror = resolve;
            pre.src = aiWmState.resultUrl;
        });

        const cleanImg = document.getElementById('aiWmCleanPreviewImg');
        const beforeImg = document.getElementById('aiWmBeforeImg');
        const afterImg = document.getElementById('aiWmAfterImg');
        const sideBefore = document.getElementById('aiWmSideBeforeImg');
        const sideAfter = document.getElementById('aiWmSideAfterImg');

        if (cleanImg) cleanImg.src = aiWmState.resultUrl;
        if (beforeImg) beforeImg.src = aiWmState.origUrl;
        if (afterImg) afterImg.src = aiWmState.resultUrl;
        if (sideBefore) sideBefore.src = aiWmState.origUrl;
        if (sideAfter) sideAfter.src = aiWmState.resultUrl;

        const peekLbl = document.getElementById('aiWmCleanPeekLabel');
        if (peekLbl) {
            peekLbl.textContent = 'ẢNH ĐÃ XÓA LOGO';
            peekLbl.className = 'absolute top-2 left-2 px-2.5 py-0.5 rounded-md bg-emerald-600/90 text-white text-[10px] font-bold shadow pointer-events-none';
        }

        document.getElementById('aiWmEditorStage')?.classList.add('hidden');
        document.getElementById('aiWmCompareStage')?.classList.remove('hidden');
        setAiWmPreviewMode('clean');
        updateAiWmSplit(50);

        const dlLink = document.getElementById('aiWmDownloadLink');
        if (dlLink) {
            dlLink.href = finalDownloadUrl;
            dlLink.setAttribute('download', aiWmState.resultFilename);
            dlLink.classList.remove('hidden');
        }

        const badge = document.getElementById('aiWmResultBadge');
        if (badge) {
            badge.textContent = `✅ Đã xóa logo (${modeDesc} • ${(elapsedMs / 1000).toFixed(2)}s) — Xem trước bên dưới trước khi tải!`;
        }
        showToast('✨ Đã xóa sạch logo và giữ nguyên độ nét ảnh gốc!', 'success');
    } catch (e) {
        showToast('Lỗi xử lý ảnh: ' + (e.message || 'Không xác định'), 'error');
    } finally {
        setTimeout(() => showAiWmProgress(false), 600);
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = `<i class="fa-solid fa-wand-magic-sparkles"></i><span>Xóa Logo &amp; Xem Trước</span>`;
        }
    }
}

function setAiWmPreviewMode(mode) {
    const views = { clean: 'aiWmCleanView', split: 'aiWmSplitView', side: 'aiWmSideView' };
    const btns = { clean: 'aiWmViewCleanBtn', split: 'aiWmViewSplitBtn', side: 'aiWmViewSideBtn' };
    const activeCls = 'px-2.5 py-1 rounded-lg bg-emerald-600 text-white font-bold shadow transition';
    const idleCls = 'px-2.5 py-1 rounded-lg bg-slate-900 text-slate-300 hover:text-white border border-slate-700 font-semibold transition';

    for (const k of Object.keys(views)) {
        document.getElementById(views[k])?.classList.toggle('hidden', k !== mode);
        const b = document.getElementById(btns[k]);
        if (b) b.className = (k === mode ? activeCls : idleCls);
    }
}

function openAiWmLightbox() {
    if (!aiWmState.resultUrl) return;
    const img = document.getElementById('aiWmLightboxImg');
    if (img) img.src = aiWmState.resultUrl;
    openModal('aiWmLightboxModal');
}

function updateAiWmSplit(val) {
    const pct = Math.max(0, Math.min(100, Number(val)));
    const clip = document.getElementById('aiWmAfterClip');
    const line = document.getElementById('aiWmSplitLine');
    const slider = document.getElementById('aiWmSplitSlider');
    if (clip) clip.style.clipPath = `inset(0 0 0 ${pct}%)`;
    if (line) line.style.left = `${pct}%`;
    if (slider && Number(slider.value) !== pct) slider.value = pct;
}

function backToAiWmEditor() {
    document.getElementById('aiWmCompareStage')?.classList.add('hidden');
    document.getElementById('aiWmEditorStage')?.classList.remove('hidden');
}

async function useCleanedAsInput() {
    if (!aiWmState.resultUrl) return;
    try {
        const res = await fetch(aiWmState.resultUrl);
        const blob = await res.blob();
        const nextFile = new File([blob], aiWmState.resultFilename || 'clean_step.png', { type: blob.type || 'image/png' });
        loadAiWmFile(nextFile);
        showToast('🔄 Đã nạp ảnh vừa xử lý để bạn xóa tiếp vùng khác!', 'info');
    } catch (e) {
        showToast('Không thể nạp lại ảnh kết quả', 'error');
    }
}


