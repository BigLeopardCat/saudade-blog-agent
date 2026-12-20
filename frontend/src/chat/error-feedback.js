import { ui } from './locale.js';

function newIdempotencyKey() {
    try {
        if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
            return 'chat-fb-' + crypto.randomUUID();
        }
    }
    catch (_) { }
    return 'chat-fb-' + Date.now() + '-' + Math.random().toString(36).slice(2, 10);
}

function buildTracePayload(meta, note) {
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
    return lines.join('\n').slice(0, 3800);
}

export function createErrorFeedback(ctx) {
    const panel = ctx.dom?.chatPanel;
    let overlay = null;

    const closeModal = () => {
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
        ui.text(desc, '已自动填入以下溯源标识，直接点击「一键提交」即可上报给站长排查。', {});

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
        ui.attr(textarea, 'placeholder', '补充说明发生了什么（选填，例如：回答内容不对 / 一直报错 / 找不到工具…）', {});

        const status = document.createElement('div');
        status.className = 'chat-feedback-status';
        status.setAttribute('role', 'status');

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
        ui.text(submitBtn, '一键提交反馈', {});

        submitBtn.addEventListener('click', async () => {
            submitBtn.disabled = true;
            cancelBtn.disabled = true;
            ui.text(submitBtn, '提交中…', {});
            status.textContent = '';
            const payload = buildTracePayload(meta, textarea.value);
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

            const token = (() => {
                try { return localStorage.getItem('tokenKey') || ''; }
                catch (_) { return ''; }
            })();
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
                            'Idempotency-Key': newIdempotencyKey(),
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
                status.classList.add('is-ok');
                status.textContent = ticketId != null
                    ? `已上报反馈并创建溯源工单 #${ticketId}，感谢协助排查！`
                    : '已上报诊断日志，感谢协助排查！';
                ui.text(submitBtn, '已提交', {});
                cancelBtn.disabled = false;
                ui.text(cancelBtn, '关闭', {});
                setTimeout(() => { if (overlay) closeModal(); }, 1600);
            }
            else {
                status.classList.add('is-err');
                status.textContent = '上报失败，请稍后重试或复制溯源 ID 前往帮助与支持页提交。';
                submitBtn.disabled = false;
                cancelBtn.disabled = false;
                ui.text(submitBtn, '重试提交', {});
            }
        });

        foot.append(cancelBtn, submitBtn);
        card.append(head, desc, metaBox, textarea, status, foot);
        overlay.appendChild(card);
        overlay.addEventListener('click', (e) => {
            if (e.target === overlay) closeModal();
        });
        panel.appendChild(overlay);
        textarea.focus();
    };

    return { openErrorFeedback, closeModal };
}
