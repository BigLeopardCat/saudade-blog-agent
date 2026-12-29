import { ui } from './locale.js';

const MAX_SCREENSHOTS = 3;
const MAX_UPLOAD_BYTES = 2.6 * 1024 * 1024;
const MAX_DIM = 1600;

function newIdempotencyKey() {
    try {
        if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
            return 'chat-fb-' + crypto.randomUUID();
        }
    }
    catch (_) { }
    return 'chat-fb-' + Date.now() + '-' + Math.random().toString(36).slice(2, 10);
}

function readToken() {
    try { return localStorage.getItem('tokenKey') || ''; }
    catch (_) { return ''; }
}

async function compressScreenshot(file) {
    if (!file || !(file.type || '').startsWith('image/')) {
        throw new Error('请选择 PNG / JPG / WebP 截图文件');
    }
    if (file.size <= 900 * 1024 && file.type !== 'image/bmp') {
        return file;
    }
    const bitmap = await new Promise((resolve, reject) => {
        const img = new Image();
        const url = URL.createObjectURL(file);
        img.onload = () => { URL.revokeObjectURL(url); resolve(img); };
        img.onerror = () => { URL.revokeObjectURL(url); reject(new Error('无法读取截图图片')); };
        img.src = url;
    });
    const ratio = Math.min(1, MAX_DIM / Math.max(bitmap.width || 1, bitmap.height || 1));
    const w = Math.max(1, Math.round((bitmap.width || 1) * ratio));
    const h = Math.max(1, Math.round((bitmap.height || 1) * ratio));
    const canvas = document.createElement('canvas');
    canvas.width = w;
    canvas.height = h;
    const ctx2d = canvas.getContext('2d');
    if (!ctx2d) return file;
    ctx2d.drawImage(bitmap, 0, 0, w, h);
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/webp', 0.84))
        || await new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', 0.86));
    if (!blob || blob.size > MAX_UPLOAD_BYTES) {
        if (file.size <= MAX_UPLOAD_BYTES) return file;
        throw new Error('单张截图压缩后仍超过 2.6MB，请裁小后再上传');
    }
    const ext = blob.type === 'image/webp' ? 'webp' : 'jpg';
    return new File([blob], `screenshot.${ext}`, { type: blob.type });
}

async function uploadScreenshots(items, token) {
    const urls = [];
    for (const item of items) {
        const form = new FormData();
        form.append('file', item.file, item.file.name || 'screenshot.png');
        const res = await fetch('/api/v1/me/support/attachments', {
            method: 'POST',
            headers: { 'Authorization': 'Bearer ' + token },
            body: form,
        });
        if (!res.ok) {
            const j = await res.json().catch(() => null);
            throw new Error(j?.error?.message || `截图上传失败（HTTP ${res.status}）`);
        }
        const j = await res.json().catch(() => null);
        const url = j?.data?.url || j?.url || '';
        if (!url) throw new Error('截图上传未返回地址');
        urls.push(url);
    }
    return urls;
}

function buildTracePayload(meta, note, screenshots = []) {
    const convId = meta.convId != null && meta.convId !== '' ? String(meta.convId) : '';
    const traceId = String(meta.traceId || '').trim();
    const turnId = String(meta.turnId || '').trim();
    const errorCode = String(meta.errorCode || '').trim();
    const errorMessage = String(meta.errorMessage || '').trim();
    const userPrompt = String(meta.userPrompt || '').trim().slice(0, 240);
    const replyExcerpt = String(meta.replyExcerpt || '').trim().slice(0, 360);
    const pagePath = (typeof location !== 'undefined' ? (location.pathname + location.search) : '') || '/';
    return {
        source: meta.source || 'chat_error',
        conversation_id: convId ? (Number.isFinite(Number(convId)) ? Number(convId) : convId) : null,
        trace_id: traceId || null,
        turn_id: turnId || null,
        error_code: errorCode || null,
        error_message: errorMessage || null,
        page_path: pagePath,
        user_prompt: userPrompt || null,
        reply_excerpt: replyExcerpt || null,
        user_note: String(note || '').trim().slice(0, 500) || null,
        screenshots: screenshots.length ? screenshots : null,
        reported_at: new Date().toISOString(),
    };
}

function buildTicketBody(payload) {
    const lines = [
        '【对话异常自动溯源反馈】',
        `- 来源：${payload.source === 'chat_reply' ? 'AI 回复反馈' : '对话报错卡片'}`,
        `- 对话 ID：${payload.conversation_id != null ? '#' + payload.conversation_id : '（未创建会话）'}`,
        `- Trace ID：${payload.trace_id || '（无）'}`,
    ];
    if (payload.turn_id) lines.push(`- 轮次 ID：${payload.turn_id}`);
    if (payload.error_code || payload.error_message) {
        lines.push(`- 异常信息：${[payload.error_code, payload.error_message].filter(Boolean).join(' / ')}`);
    }
    lines.push(`- 所在页面：${payload.page_path}`);
    lines.push(`- 上报时间：${payload.reported_at}`);
    if (payload.user_prompt) lines.push(`\n【触发提问】\n${payload.user_prompt}`);
    if (payload.reply_excerpt) lines.push(`\n【回复片段】\n${payload.reply_excerpt}`);
    if (payload.user_note) lines.push(`\n【补充说明】\n${payload.user_note}`);
    if (Array.isArray(payload.screenshots) && payload.screenshots.length) {
        lines.push('\n【附带截图】');
        payload.screenshots.forEach((url, idx) => {
            lines.push(`![截图 ${idx + 1}](${url})`);
        });
    }
    return lines.join('\n').slice(0, 3800);
}

export function createErrorFeedback(ctx) {
    const panel = ctx.dom?.chatPanel;
    let overlay = null;
    let pendingShots = [];

    const clearShots = () => {
        pendingShots.forEach((item) => {
            try { URL.revokeObjectURL(item.previewUrl); }
            catch (_) { }
        });
        pendingShots = [];
    };

    const closeModal = () => {
        clearShots();
        if (overlay && overlay.parentNode) {
            overlay.parentNode.removeChild(overlay);
        }
        overlay = null;
    };

    const openErrorFeedback = (rawMeta = {}) => {
        if (!panel) return;
        closeModal();
        const meta = {
            convId: rawMeta.convId ?? ctx.state?.conv ?? null,
            traceId: rawMeta.traceId || '',
            turnId: rawMeta.turnId || '',
            errorCode: rawMeta.errorCode || '',
            errorMessage: rawMeta.errorMessage || '',
            userPrompt: rawMeta.userPrompt || '',
            replyExcerpt: rawMeta.replyExcerpt || '',
            source: rawMeta.source || 'chat_error',
        };
        const hasLogin = Boolean(readToken());

        overlay = document.createElement('div');
        overlay.className = 'chat-feedback-backdrop';
        overlay.setAttribute('role', 'dialog');
        overlay.setAttribute('aria-modal', 'true');
        overlay.setAttribute('aria-label', ui.t('反馈对话异常'));

        const card = document.createElement('div');
        card.className = 'chat-feedback-card';

        const head = document.createElement('div');
        head.className = 'chat-feedback-head';
        const title = document.createElement('strong');
        ui.text(title, meta.source === 'chat_reply' ? '反馈这条回复的问题' : '上报对话异常', {});
        const closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'chat-feedback-close';
        closeBtn.textContent = '×';
        ui.attr(closeBtn, 'aria-label', '关闭反馈窗口', {});
        closeBtn.addEventListener('click', closeModal);
        head.append(title, closeBtn);

        const desc = document.createElement('p');
        desc.className = 'chat-feedback-desc';
        ui.text(desc, '已自动填入以下溯源标识，直接点击「提交反馈」即可上报给站长排查。', {});

        const metaBox = document.createElement('div');
        metaBox.className = 'chat-feedback-meta';
        const chips = [];
        if (meta.convId != null && meta.convId !== '') chips.push(`会话 #${meta.convId}`);
        if (meta.traceId) chips.push(`Trace ${meta.traceId}`);
        if (meta.errorCode) chips.push(meta.errorCode);
        if (!chips.length) chips.push('当前会话（未分配 ID）');
        chips.forEach((label) => {
            const chip = document.createElement('span');
            chip.className = 'chat-feedback-chip';
            chip.textContent = label;
            metaBox.appendChild(chip);
        });

        const copyMetaBtn = document.createElement('button');
        copyMetaBtn.type = 'button';
        copyMetaBtn.className = 'chat-feedback-copy';
        ui.text(copyMetaBtn, '复制溯源 ID', {});
        copyMetaBtn.addEventListener('click', async () => {
            const summary = [
                meta.convId != null && meta.convId !== '' ? `conv=#${meta.convId}` : '',
                meta.traceId ? `trace=${meta.traceId}` : '',
                meta.turnId ? `turn=${meta.turnId}` : '',
            ].filter(Boolean).join(' ');
            try {
                await navigator.clipboard.writeText(summary || location.pathname);
                ui.text(copyMetaBtn, '已复制', {});
                setTimeout(() => { if (copyMetaBtn.isConnected) ui.text(copyMetaBtn, '复制溯源 ID', {}); }, 1600);
            }
            catch (_) { }
        });
        metaBox.appendChild(copyMetaBtn);

        const textarea = document.createElement('textarea');
        textarea.className = 'chat-feedback-note';
        textarea.rows = 3;
        textarea.maxLength = 500;
        ui.attr(textarea, 'placeholder', '补充说明发生了什么（选填，支持 Ctrl+V 直接粘贴截图…）', {});

        const shotSection = document.createElement('div');
        shotSection.className = 'chat-feedback-shots';
        const shotBar = document.createElement('div');
        shotBar.className = 'chat-feedback-shot-bar';

        const fileInput = document.createElement('input');
        fileInput.type = 'file';
        fileInput.accept = 'image/png,image/jpeg,image/webp,image/gif';
        fileInput.multiple = true;
        fileInput.hidden = true;

        const addShotBtn = document.createElement('button');
        addShotBtn.type = 'button';
        addShotBtn.className = 'chat-feedback-add-shot';
        addShotBtn.disabled = !hasLogin;
        ui.text(addShotBtn, hasLogin ? '＋ 上传截图（0/3）' : '登录后可上传截图', {});
        addShotBtn.addEventListener('click', () => {
            if (!hasLogin || pendingShots.length >= MAX_SCREENSHOTS) return;
            fileInput.value = '';
            fileInput.click();
        });

        const shotHint = document.createElement('span');
        shotHint.className = 'chat-feedback-shot-hint';
        ui.text(shotHint, hasLogin ? '支持选图或 Ctrl+V 粘贴，最多 3 张' : '游客仍可提交文字与溯源 ID', {});
        shotBar.append(addShotBtn, shotHint, fileInput);

        const thumbs = document.createElement('div');
        thumbs.className = 'chat-feedback-thumbs';
        shotSection.append(shotBar, thumbs);

        const status = document.createElement('div');
        status.className = 'chat-feedback-status';
        status.setAttribute('role', 'status');

        const renderThumbs = () => {
            thumbs.replaceChildren();
            if (hasLogin) {
                ui.text(addShotBtn, `＋ 上传截图（${pendingShots.length}/${MAX_SCREENSHOTS}）`, {});
                addShotBtn.disabled = pendingShots.length >= MAX_SCREENSHOTS;
            }
            pendingShots.forEach((item, idx) => {
                const wrap = document.createElement('div');
                wrap.className = 'chat-feedback-thumb';
                const img = document.createElement('img');
                img.src = item.previewUrl;
                img.alt = `截图 ${idx + 1}`;
                const del = document.createElement('button');
                del.type = 'button';
                del.className = 'chat-feedback-thumb-del';
                del.textContent = '×';
                ui.attr(del, 'aria-label', '移除截图', {});
                del.addEventListener('click', () => {
                    try { URL.revokeObjectURL(item.previewUrl); }
                    catch (_) { }
                    pendingShots.splice(idx, 1);
                    renderThumbs();
                });
                wrap.append(img, del);
                thumbs.appendChild(wrap);
            });
        };

        const appendFiles = async (fileList) => {
            if (!hasLogin) {
                status.className = 'chat-feedback-status is-err';
                status.textContent = '请先登录后再上传截图。';
                return;
            }
            const files = Array.from(fileList || []).filter((f) => f && (f.type || '').startsWith('image/'));
            if (!files.length) return;
            status.className = 'chat-feedback-status';
            status.textContent = '';
            for (const f of files) {
                if (pendingShots.length >= MAX_SCREENSHOTS) {
                    status.className = 'chat-feedback-status is-err';
                    status.textContent = `最多上传 ${MAX_SCREENSHOTS} 张截图。`;
                    break;
                }
                try {
                    const ready = await compressScreenshot(f);
                    pendingShots.push({ file: ready, previewUrl: URL.createObjectURL(ready) });
                }
                catch (err) {
                    status.className = 'chat-feedback-status is-err';
                    status.textContent = err?.message || '截图处理失败，请重试。';
                }
            }
            renderThumbs();
        };

        fileInput.addEventListener('change', () => { void appendFiles(fileInput.files); });
        card.addEventListener('paste', (e) => {
            const items = e.clipboardData?.items;
            if (!items) return;
            const pastedImages = [];
            for (const it of items) {
                if (it.kind === 'file' && (it.type || '').startsWith('image/')) {
                    const file = it.getAsFile();
                    if (file) pastedImages.push(file);
                }
            }
            if (pastedImages.length) {
                e.preventDefault();
                void appendFiles(pastedImages);
            }
        });

        const foot = document.createElement('div');
        foot.className = 'chat-feedback-foot';
        const cancelBtn = document.createElement('button');
        cancelBtn.type = 'button';
        cancelBtn.className = 'chat-retry-btn';
        ui.text(cancelBtn, '取消', {});
        cancelBtn.addEventListener('click', closeModal);

        const submitBtn = document.createElement('button');
        submitBtn.type = 'button';
        submitBtn.className = 'chat-retry-btn chat-feedback-submit';
        ui.text(submitBtn, '提交反馈', {});

        const ticketIdemKey = newIdempotencyKey();
        const modalOverlay = overlay;
        submitBtn.addEventListener('click', async () => {
            submitBtn.disabled = true;
            cancelBtn.disabled = true;
            addShotBtn.disabled = true;
            ui.text(submitBtn, '提交中…', {});
            status.className = 'chat-feedback-status';
            status.textContent = '';

            const token = readToken();
            let uploadedUrls = [];
            if (pendingShots.length && token) {
                const needUpload = pendingShots.filter((s) => !s.uploadedUrl);
                if (needUpload.length) {
                    status.textContent = `正在上传 ${needUpload.length} 张截图…`;
                    try {
                        const freshUrls = await uploadScreenshots(needUpload, token);
                        needUpload.forEach((s, idx) => { s.uploadedUrl = freshUrls[idx]; });
                    }
                    catch (err) {
                        status.className = 'chat-feedback-status is-err';
                        status.textContent = err?.message || '截图上传失败，请重试。';
                        submitBtn.disabled = false;
                        cancelBtn.disabled = false;
                        renderThumbs();
                        ui.text(submitBtn, '重新提交', {});
                        return;
                    }
                }
                uploadedUrls = pendingShots.map((s) => s.uploadedUrl).filter(Boolean);
            }

            const payload = buildTracePayload(meta, textarea.value, uploadedUrls);
            const summaryMsg = [
                meta.source === 'chat_reply' ? 'chat_reply_feedback' : 'chat_error_feedback',
                payload.conversation_id != null ? `conv=#${payload.conversation_id}` : '',
                payload.trace_id ? `trace=${payload.trace_id}` : '',
                payload.error_code || '',
            ].filter(Boolean).join(' ');

            let monitorOk = false;
            let ticketId = null;
            try {
                const res = await fetch('/api/monitor/log', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        type: 'agent_feedback',
                        message: summaryMsg,
                        stack: JSON.stringify(payload),
                        url: typeof location !== 'undefined' ? location.href : '/',
                    }),
                });
                monitorOk = res.ok;
            }
            catch (_) { }

            if (token) {
                try {
                    const subj = payload.conversation_id != null
                        ? `对话异常反馈（#${payload.conversation_id}）`
                        : '对话异常反馈';
                    const ticketRes = await fetch('/api/v1/me/support/cases', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            'Authorization': 'Bearer ' + token,
                            'Idempotency-Key': ticketIdemKey,
                        },
                        body: JSON.stringify({
                            kind: 'ticket',
                            category: 'agent_feedback',
                            subject: subj.slice(0, 60),
                            body: buildTicketBody(payload),
                        }),
                    });
                    if (ticketRes.ok) {
                        const j = await ticketRes.json().catch(() => null);
                        ticketId = j?.data?.id ?? j?.id ?? null;
                    }
                }
                catch (_) { }
            }

            if (monitorOk || ticketId != null) {
                status.className = 'chat-feedback-status is-ok';
                status.textContent = ticketId != null
                    ? `已上报反馈并创建溯源工单 #${ticketId}，感谢协助排查！`
                    : '已上报诊断日志，感谢协助排查！';
                ui.text(submitBtn, '已提交', {});
                cancelBtn.disabled = false;
                ui.text(cancelBtn, '关闭', {});
                setTimeout(() => { if (overlay === modalOverlay) closeModal(); }, 1600);
            }
            else {
                status.className = 'chat-feedback-status is-err';
                status.textContent = '上报失败，请稍后重试或复制溯源 ID 前往帮助与支持页提交。';
                submitBtn.disabled = false;
                cancelBtn.disabled = false;
                renderThumbs();
                ui.text(submitBtn, '重试提交', {});
            }
        });

        foot.append(cancelBtn, submitBtn);
        card.append(head, desc, metaBox, textarea, shotSection, status, foot);
        overlay.appendChild(card);
        overlay.addEventListener('click', (e) => {
            if (e.target === overlay) closeModal();
        });
        panel.appendChild(overlay);
        textarea.focus();
    };

    return { openErrorFeedback, closeModal };
}
