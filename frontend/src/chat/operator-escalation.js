import { createStatusIcon, createStickerBadge } from './status-icons.js';

const POLL_INTERVAL_MS = 12_000;
const SOFT_TTL_MS = 30 * 60 * 1000;

function readAuthHeaders() {
    /** @type {Record<string, string>} */
    const headers = {};
    try {
        const token = typeof localStorage !== 'undefined' ? localStorage.getItem('tokenKey') : null;
        if (token) headers.Authorization = 'Bearer ' + token;
    } catch (_) { /* ignore */ }
    return headers;
}

function classifyResolution(caseData, events) {
    const status = String(caseData?.status || '');
    if (status === 'waiting_staff') {
        return { state: 'pending', note: '' };
    }
    const staffEvents = (Array.isArray(events) ? events : []).filter(
        (ev) => ev && String(ev.sender || '') === 'staff',
    );
    const latest = staffEvents.length ? staffEvents[staffEvents.length - 1] : null;
    const body = String(latest?.body || '').trim();
    if (body.startsWith('批准通过')) {
        return { state: 'approved', note: body };
    }
    if (body.startsWith('已驳回')) {
        return { state: 'rejected', note: body };
    }
    return {
        state: status === 'resolved' ? 'approved' : 'replied',
        note: body || (status === 'resolved' ? '运营已完成处理' : '运营已回复，请查看详情'),
    };
}

/**
 * Render a non-blocking Async Operator Escalation Card inside the chat stream (ADR-0043).
 * Uses inline SVG animations paired with 泠月喵 Q-stickers; polls gently until resolved or TTL.
 */
export function mountOperatorEscalationCard(container, cmd) {
    if (!container || typeof document === 'undefined') return false;
    const caseId = Number(cmd?.case_id || 0);
    const key = caseId > 0 ? String(caseId) : 'pending';
    if (container.querySelector?.(`.chat-escalation-card[data-case-id="${key}"]`)) return true;

    const card = document.createElement('div');
    card.className = 'chat-escalation-card';
    card.dataset.caseId = key;
    card.setAttribute('role', 'status');
    card.setAttribute('aria-live', 'polite');

    const requestedAction = String(cmd?.requested_action || '').trim();
    const initialState = cmd?.degraded_to_manual ? 'degraded' : 'pending';
    const createdAt = Date.now();
    let pollTimer = null;
    let stopped = false;

    const stopPolling = () => {
        stopped = true;
        if (pollTimer !== null) {
            clearInterval(pollTimer);
            pollTimer = null;
        }
    };

    const renderState = (state, staffNote = '') => {
        card.dataset.state = state;
        card.replaceChildren();

        const stickerWrap = document.createElement('div');
        stickerWrap.className = 'chat-escalation-media';
        stickerWrap.appendChild(createStickerBadge(state));

        const bodyWrap = document.createElement('div');
        bodyWrap.className = 'chat-escalation-body';

        const head = document.createElement('div');
        head.className = 'chat-escalation-head';

        const iconKind = state === 'approved' || state === 'replied'
            ? 'success'
            : state === 'rejected'
                ? 'error'
                : state === 'degraded'
                    ? 'degraded'
                    : 'pending';
        head.appendChild(createStatusIcon(iconKind));

        const title = document.createElement('span');
        title.className = 'chat-escalation-title';
        const idTag = caseId > 0 ? ` · #${caseId}` : '';
        if (state === 'approved') {
            title.textContent = `运营已批准通过${idTag}`;
        } else if (state === 'rejected') {
            title.textContent = `运营已驳回申请${idTag}`;
        } else if (state === 'replied') {
            title.textContent = `运营已回复意见${idTag}`;
        } else if (state === 'degraded') {
            title.textContent = `已转为常规工单跟进${idTag}`;
        } else {
            title.textContent = `正在向运营官申请协作${idTag}`;
        }
        head.appendChild(title);
        bodyWrap.appendChild(head);

        if (requestedAction) {
            const reqLine = document.createElement('div');
            reqLine.className = 'chat-escalation-summary';
            reqLine.textContent = requestedAction;
            bodyWrap.appendChild(reqLine);
        }

        const hint = document.createElement('div');
        hint.className = 'chat-escalation-hint';
        if (state === 'approved' || state === 'rejected' || state === 'replied') {
            hint.textContent = staffNote
                ? `${staffNote}（下一轮对话将自动同步给泠月喵）`
                : '批复已同步，下一轮发消息时泠月喵会自动衔接处理。';
        } else if (state === 'degraded') {
            hint.textContent = staffNote
                || '当前已转为常规工单排队处理，你可继续正常对话，完成后将通过站内通知提醒。';
        } else {
            hint.textContent = '对话不会被阻塞，你可以继续聊别的话题；运营批复后卡片会自动刷新。';
        }
        bodyWrap.appendChild(hint);

        const footer = document.createElement('div');
        footer.className = 'chat-escalation-actions';

        if (state === 'pending' && caseId > 0) {
            const refreshBtn = document.createElement('button');
            refreshBtn.type = 'button';
            refreshBtn.className = 'chat-escalation-btn';
            refreshBtn.textContent = '刷新进度';
            refreshBtn.addEventListener('click', () => {
                refreshBtn.disabled = true;
                void checkStatus().finally(() => {
                    if (card.dataset.state === 'pending') refreshBtn.disabled = false;
                });
            });
            footer.appendChild(refreshBtn);
        }

        const link = document.createElement('a');
        link.className = 'chat-escalation-link';
        link.href = '/support';
        link.textContent = '前往帮助与支持查看';
        link.addEventListener('click', (ev) => {
            if (typeof window !== 'undefined' && typeof window.__spaNavigate === 'function') {
                if (window.__spaNavigate('/support')) ev.preventDefault();
            }
        });
        footer.appendChild(link);

        bodyWrap.appendChild(footer);
        card.append(stickerWrap, bodyWrap);
    };

    const checkStatus = async () => {
        if (stopped || caseId <= 0) return;
        if (!card.isConnected) {
            stopPolling();
            return;
        }
        if (Date.now() - createdAt >= SOFT_TTL_MS) {
            stopPolling();
            renderState(
                'degraded',
                '等待已超过 30 分钟，已自动转为常规工单跟进，处理完成后会通过站内通知提醒你。',
            );
            return;
        }
        try {
            const resp = await fetch(`/api/v1/me/support/cases/${caseId}`, {
                method: 'GET',
                credentials: 'include',
                headers: readAuthHeaders(),
            });
            if (!resp.ok) return;
            const payload = await resp.json().catch(() => null);
            const data = payload?.data;
            if (!data?.case) return;
            const resolved = classifyResolution(data.case, data.events?.items);
            if (resolved.state !== 'pending') {
                stopPolling();
                renderState(resolved.state, resolved.note);
                try {
                    window.dispatchEvent(new CustomEvent('saudade-escalation-resolved', {
                        detail: { caseId, state: resolved.state, note: resolved.note },
                    }));
                } catch (_) { /* ignore */ }
            }
        } catch (_) { /* transient network error; retry on next tick */ }
    };

    renderState(initialState);
    container.appendChild(card);

    if (initialState === 'pending' && caseId > 0 && typeof setInterval === 'function') {
        pollTimer = setInterval(() => {
            void checkStatus();
        }, POLL_INTERVAL_MS);
    }
    return true;
}
