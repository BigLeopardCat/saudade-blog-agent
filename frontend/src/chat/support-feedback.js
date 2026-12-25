import { createStatusIcon, createStickerBadge } from './status-icons.js';

const SKIP_SELECTORS = '#waifu-chat, #waifu, script, style, noscript, svg, canvas, nav, footer, input[type="password"]';

export function readPageExcerpt(doc = typeof document !== 'undefined' ? document : null, maxChars = 1400) {
    if (!doc || !doc.body) return '';
    try {
        const root = doc.querySelector('main, article, .article-content, .support-center') || doc.body;
        const clone = /** @type {any} */ (root.cloneNode(true));
        if (clone && typeof clone.querySelectorAll === 'function') {
            for (const el of clone.querySelectorAll(SKIP_SELECTORS)) {
                el.remove();
            }
        }
        const raw = String(clone.textContent || '');
        const lines = raw
            .split(/\r?\n/)
            .map((line) => line.replace(/[ \t\f\v]+/g, ' ').trim())
            .filter(Boolean);
        const joined = lines.join('\n');
        return joined.length > maxChars ? joined.slice(0, maxChars) : joined;
    } catch (_) {
        return '';
    }
}

async function postV1(path, body, token) {
    const idem = `fb-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
    const headers = {
        'Content-Type': 'application/json',
        'Idempotency-Key': idem,
    };
    if (token) headers.Authorization = 'Bearer ' + token;
    const resp = await fetch(path, {
        method: 'POST',
        credentials: 'include',
        headers,
        body: JSON.stringify(body),
    });
    const payload = await resp.json().catch(() => null);
    return { ok: resp.ok, status: resp.status, payload };
}

export function mountSupportFeedbackCard(container, cmd, traceCtx = null) {
    if (!container || typeof document === 'undefined') return false;
    if (container.querySelector?.('.chat-support-card')) return true;

    const convId = traceCtx?.convId ?? null;
    const traceId = String(traceCtx?.traceId || '').trim();
    const pagePath = typeof window !== 'undefined' && window.location
        ? `${window.location.pathname || '/'}${window.location.search || ''}`
        : '/';

    const card = document.createElement('div');
    card.className = 'chat-support-card';
    card.setAttribute('role', 'region');
    card.setAttribute('aria-label', '服务满意度评价');

    const title = document.createElement('div');
    title.className = 'chat-support-title';
    title.textContent = '问题已解决？请为泠月喵的服务打分';
    card.appendChild(title);

    if (cmd.subject) {
        const sub = document.createElement('div');
        sub.className = 'chat-support-sub';
        sub.textContent = cmd.case_id ? `工单 #${cmd.case_id} · ${cmd.subject}` : cmd.subject;
        card.appendChild(sub);
    }

    let selectedScore = 5;
    let escalateMode = false;

    const rateSection = document.createElement('div');
    rateSection.className = 'chat-support-section';

    const starRow = document.createElement('div');
    starRow.className = 'chat-support-stars';
    starRow.setAttribute('role', 'radiogroup');
    starRow.setAttribute('aria-label', '五星评分');

    const starButtons = [];
    const scoreHint = document.createElement('span');
    scoreHint.className = 'chat-support-score-hint';
    const labels = ['', '1星 · 很不满意', '2星 · 不太满意', '3星 · 一般', '4星 · 满意', '5星 · 非常满意'];

    const paintStars = (score) => {
        selectedScore = score;
        starButtons.forEach((btn, idx) => {
            const active = idx < score;
            btn.classList.toggle('active', active);
            btn.setAttribute('aria-checked', String(idx + 1 === score));
        });
        scoreHint.textContent = labels[score] || `${score}星`;
    };

    for (let i = 1; i <= 5; i += 1) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'chat-support-star';
        btn.textContent = '★';
        btn.setAttribute('role', 'radio');
        btn.setAttribute('aria-label', `${i}星`);
        btn.addEventListener('click', () => paintStars(i));
        starButtons.push(btn);
        starRow.appendChild(btn);
    }
    starRow.appendChild(scoreHint);
    paintStars(5);
    rateSection.appendChild(starRow);

    const commentInput = document.createElement('input');
    commentInput.type = 'text';
    commentInput.maxLength = 500;
    commentInput.className = 'chat-support-input';
    commentInput.placeholder = '写一句评价或建议给泠月喵（可选）';
    rateSection.appendChild(commentInput);
    card.appendChild(rateSection);

    const escalateSection = document.createElement('div');
    escalateSection.className = 'chat-support-section';
    escalateSection.hidden = true;

    const escalateDesc = document.createElement('textarea');
    escalateDesc.rows = 3;
    escalateDesc.maxLength = 2000;
    escalateDesc.className = 'chat-support-textarea';
    escalateDesc.placeholder = '请具体说明哪里未解决或希望站长协助的诉求（必填，至少 5 个字）…';
    escalateSection.appendChild(escalateDesc);

    const traceInfo = document.createElement('div');
    traceInfo.className = 'chat-support-trace';
    const traceChips = [];
    if (convId != null && convId !== '') traceChips.push(`会话 #${convId}`);
    if (traceId) traceChips.push(`Trace ${traceId}`);
    traceChips.push(`页面 ${pagePath}`);
    traceInfo.textContent = `提交时将自动附带溯源：${traceChips.join(' · ')}`;
    escalateSection.appendChild(traceInfo);
    card.appendChild(escalateSection);

    const statusLine = document.createElement('div');
    statusLine.className = 'chat-support-status';
    card.appendChild(statusLine);

    const actions = document.createElement('div');
    actions.className = 'chat-support-actions';

    const resolveBtn = document.createElement('button');
    resolveBtn.type = 'button';
    resolveBtn.className = 'chat-support-btn primary';
    resolveBtn.textContent = '确认已解决并提交评分';

    const escalateBtn = document.createElement('button');
    escalateBtn.type = 'button';
    escalateBtn.className = 'chat-support-btn';
    escalateBtn.textContent = '未解决 · 转人工工单';

    const backToRateBtn = document.createElement('button');
    backToRateBtn.type = 'button';
    backToRateBtn.className = 'chat-support-btn';
    backToRateBtn.textContent = '返回评分';
    backToRateBtn.hidden = true;

    const setBusy = (busy) => {
        resolveBtn.disabled = busy;
        escalateBtn.disabled = busy;
        backToRateBtn.disabled = busy;
        commentInput.disabled = busy;
        escalateDesc.disabled = busy;
        starButtons.forEach((b) => { b.disabled = busy; });
    };

    const switchMode = (toEscalate) => {
        escalateMode = toEscalate;
        rateSection.hidden = toEscalate;
        escalateSection.hidden = !toEscalate;
        resolveBtn.hidden = toEscalate;
        backToRateBtn.hidden = !toEscalate;
        statusLine.textContent = '';
        if (toEscalate) {
            title.textContent = '转人工工单 · 请填写未解决的诉求';
            escalateBtn.textContent = '提交人工工单';
            escalateBtn.classList.add('primary');
            if (!escalateDesc.value.trim() && commentInput.value.trim()) {
                escalateDesc.value = commentInput.value.trim();
            }
            escalateDesc.focus?.();
        } else {
            title.textContent = '问题已解决？请为泠月喵的服务打分';
            escalateBtn.textContent = '未解决 · 转人工工单';
            escalateBtn.classList.remove('primary');
        }
    };

    backToRateBtn.addEventListener('click', () => switchMode(false));

    resolveBtn.addEventListener('click', async () => {
        const token = typeof localStorage !== 'undefined' ? localStorage.getItem('tokenKey') : null;
        if (!token) {
            statusLine.textContent = '请先登录后再提交解决确认与评分。';
            return;
        }
        setBusy(true);
        statusLine.textContent = '正在提交确认与评分…';
        try {
            const comment = commentInput.value.trim() || null;
            let res;
            if (cmd.case_id) {
                res = await postV1(
                    `/api/v1/me/support/cases/${cmd.case_id}/action`,
                    { action: 'resolve', rating: selectedScore, rating_comment: comment },
                    token,
                );
                if (!res.ok && res.status === 409) {
                    res = await postV1(
                        `/api/v1/me/support/cases/${cmd.case_id}/action`,
                        { action: 'rate', rating: selectedScore, rating_comment: comment },
                        token,
                    );
                }
            } else {
                res = await postV1(
                    '/api/v1/me/support/cases',
                    {
                        kind: 'question',
                        subject: String(cmd.subject || '在线答疑服务').slice(0, 120),
                        body: String(cmd.summary || cmd.subject || '已在对话中完成答疑').slice(0, 4000),
                        resolved: true,
                        rating: selectedScore,
                        rating_comment: comment,
                    },
                    token,
                );
            }
            if (!res.ok) {
                statusLine.textContent = res.payload?.error?.message || '提交失败，请稍后重试。';
                setBusy(false);
                return;
            }
            const stars = '★'.repeat(selectedScore) + '☆'.repeat(5 - selectedScore);
            card.replaceChildren();
            const done = document.createElement('div');
            done.className = 'chat-support-done';
            done.appendChild(createStickerBadge('approved'));
            done.appendChild(createStatusIcon('success'));
            const doneText = document.createElement('span');
            doneText.textContent = `已确认解决 · 感谢你给泠月喵的 ${stars}（${selectedScore}/5）评分！`;
            done.appendChild(doneText);
            card.appendChild(done);
        } catch (_) {
            statusLine.textContent = '网络异常，请稍后再试。';
            setBusy(false);
        }
    });

    escalateBtn.addEventListener('click', async () => {
        if (!escalateMode) {
            switchMode(true);
            return;
        }
        const token = typeof localStorage !== 'undefined' ? localStorage.getItem('tokenKey') : null;
        if (!token) {
            statusLine.textContent = '请先登录后再提交人工工单。';
            return;
        }
        const detail = escalateDesc.value.trim();
        if (detail.length < 5) {
            statusLine.textContent = '请至少填写 5 个字描述你的诉求，以便管理员快速排查。';
            escalateDesc.focus?.();
            return;
        }
        setBusy(true);
        statusLine.textContent = '正在提交人工工单…';
        try {
            const traceLines = [
                '【用户诉求】',
                detail,
                '',
                '【对话溯源信息】',
                convId != null && convId !== '' ? `- 会话 ID：#${convId}` : '- 会话 ID：未知',
                traceId ? `- Trace ID：${traceId}` : '- Trace ID：未捕获',
                `- 所在页面：${pagePath}`,
                cmd.subject ? `- 关联主题：${cmd.subject}` : '',
                cmd.summary ? `- 对话摘要：${cmd.summary}` : '',
            ].filter((line, idx, arr) => line !== '' || (idx > 0 && arr[idx - 1] !== '')).join('\n').slice(0, 3900);

            const subject = String(
                cmd.subject
                    ? `未解决转人工：${cmd.subject}`
                    : `未解决转人工：${detail.split('\n')[0]}`,
            ).slice(0, 120);

            const res = cmd.case_id
                ? await postV1(
                    `/api/v1/me/support/cases/${cmd.case_id}/action`,
                    { action: 'escalate', body: traceLines },
                    token,
                )
                : await postV1(
                    '/api/v1/me/support/cases',
                    {
                        kind: 'ticket',
                        subject,
                        body: traceLines,
                    },
                    token,
                );
            if (!res.ok) {
                statusLine.textContent = res.payload?.error?.message || '提交人工工单失败，请稍后重试。';
                setBusy(false);
                return;
            }
            const cid = res.payload?.data?.id || cmd.case_id;
            card.replaceChildren();
            const done = document.createElement('div');
            done.className = 'chat-support-done';
            done.appendChild(createStickerBadge('replied'));
            done.appendChild(createStatusIcon('success'));
            const doneText = document.createElement('span');
            doneText.textContent = cid
                ? `已转为人工工单 #${cid}（已附带诉求与溯源信息），管理员回复后会通过站内通知提醒你。`
                : '已提交人工工单（已附带诉求与溯源信息），管理员回复后会通过站内通知提醒你。';
            done.appendChild(doneText);
            card.appendChild(done);
        } catch (_) {
            statusLine.textContent = '网络异常，请稍后再试。';
            setBusy(false);
        }
    });

    actions.appendChild(resolveBtn);
    actions.appendChild(escalateBtn);
    actions.appendChild(backToRateBtn);
    card.appendChild(actions);
    container.appendChild(card);
    return true;
}
