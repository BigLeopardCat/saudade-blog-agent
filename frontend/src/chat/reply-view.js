import {ui} from './locale.js';
import { createStatusIcon } from './status-icons.js';
/** @returns {{text: string, steps: import('./host').ProgressStep[], mutatedTools: string[], typingEl: HTMLDivElement | null, typingTimer: number | null, lastSeq: number, terminal: boolean, traceId: string, errorCode: string, div: HTMLDivElement | null, contentSpan: HTMLElement | null, processBox: HTMLDetailsElement | null, initialized: boolean}} */
export function createReplyState() { return { text: '', steps: [], mutatedTools: [], typingEl: null, typingTimer: null, lastSeq: 0, terminal: false, traceId: '', errorCode: '', div: null, contentSpan: null, processBox: null, initialized: false }; }
export async function receiveReply(resp, { state, ctx, engine, opts, roundId, ownsRound, staleRound, armIdle, onBubble, handleControl, onAccepted = undefined }) {
    const { messages } = ctx.dom;
    const { scrollToBottom, broadcast, makeProcessBox, getCollapsePref, setCollapsePref } = engine;
    let div = state.div, contentSpan = state.contentSpan;
    if (!div || !contentSpan) {
        const h = engine.makeLiveBubble(roundId, true);
        div = h.el;
        contentSpan = h.contentSpan;
        state.div = div;
        state.contentSpan = contentSpan;
        onBubble(div, contentSpan);
        scrollToBottom(messages);
        state.typingEl = document.createElement('div');
        state.typingEl.className = 'chat-typing';
        state.typingEl.setAttribute('aria-hidden', 'true');
        state.typingEl.innerHTML = '<i></i><i></i><i></i>';
        div.insertBefore(state.typingEl, contentSpan);
    }
    const kickTyping = () => {
        if (state.typingTimer)
            clearTimeout(state.typingTimer);
        if (state.typingEl.classList.contains('typing-visible'))
            return;
        state.typingTimer = setTimeout(() => {
            state.typingEl.classList.add('typing-visible');
            scrollToBottom(messages);
        }, 1200);
    };
    kickTyping();
    let processBox = state.processBox || null;
    if (!state.initialized) {
        state.initialized = true;
        const previousProcess = opts.processFrom && opts.processFrom.querySelector('.agent-process');
        state.steps = previousProcess ? [...previousProcess.querySelectorAll('.agent-process-line')]
            .map(window.__waifuWorkProgress.fromLine) : [...(opts.previousProcess || [])];
        processBox = previousProcess || null;
        if (!processBox && state.steps.length) {
            processBox = makeProcessBox(!getCollapsePref());
            for (const step of state.steps) {
                if (step.work)
                    window.__waifuWorkProgress.upsert(processBox, step, line => engine.appendProcessLine(processBox, line));
                else {
                    const line = document.createElement('div');
                    line.className = 'agent-process-line ' + (step.cls || 'step');
                    line.textContent = step.text;
                    processBox.querySelector('.agent-process-body').appendChild(line);
                }
            }
        }
        ctx.state.activeRound.process = state.steps;
        if (processBox) {
            state.processBox = processBox;
            div.insertBefore(processBox, state.typingEl);
            const note = document.createElement('div');
            note.className = 'agent-process-line continuation';
            ui.text(note, "从已保存的进度继续", {});
            processBox.querySelector('.agent-process-body').appendChild(note);
            state.steps.push({ cls: 'continuation', text: note.textContent });
        }
    }
    const ensureProcessBox = () => {
        if (processBox)
            return processBox;
        processBox = makeProcessBox(!getCollapsePref());
        state.processBox = processBox;
        processBox.addEventListener('toggle', () => {
            setCollapsePref(!processBox.open);
        });
        div.insertBefore(processBox, state.typingEl);
        return processBox;
    };
    const refreshCount = () => {
        const cnt = processBox && processBox.querySelector('.agent-process-count');
        if (cnt)
            cnt.textContent = state.steps.length ? `· ${state.steps.length} 步` : '';
    };
    const addStep = (cls, text, phase = null) => {
        const line = document.createElement('div');
        line.className = 'agent-process-line ' + cls + (phase ? ' is-' + phase : '');
        const iconKind = phase === 'error'
            ? 'error'
            : phase === 'done'
                ? 'success'
                : phase === 'running'
                    ? 'pending'
                    : null;
        if (iconKind) {
            line.appendChild(createStatusIcon(iconKind));
            const label = document.createElement('span');
            label.textContent = text;
            line.appendChild(label);
        } else {
            line.textContent = text;
        }
        engine.appendProcessLine(ensureProcessBox(), line);
        state.steps.push({ cls, text });
        refreshCount();
        scrollToBottom(messages, false, true);
        broadcast({ t: 'process', text, cls, roundId });
    };
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let mouthOpen = false;
    let lastMouthFlip = 0;
    const tickMouth = () => {
        const now = performance.now();
        if (now - lastMouthFlip >= 300) {
            lastMouthFlip = now;
            mouthOpen = !mouthOpen;
            window.__mouthOverride = mouthOpen ? 0.8 : 0;
        }
    };
    const protocol = window.__waifuChatProtocol.createStream((ev) => {
        const { type, data, seq } = ev;
        if (!ownsRound())
            throw staleRound();
        if (typeof seq === 'number') {
            if (seq <= state.lastSeq)
                return;
            state.lastSeq = seq;
        }
        kickTyping();
        if (ev.type === 'error') {
            state.terminal = true;
            if (ev.traceId) state.traceId = ev.traceId;
            if (ev.code) state.errorCode = ev.code;
            const err = Object.assign(new Error(ev.data), {
                userText: ev.data,
                ...(ev.traceId ? { traceId: ev.traceId } : {}),
                ...(ev.code ? { errorCode: ev.code } : {}),
            });
            throw err;
        }
        if (ev.type === 'done' || ev.type === 'cancelled') {
            state.terminal = true;
            if (ev.type === 'done' && ev.data?.traceId) state.traceId = ev.data.traceId;
            return;
        }
        if (type !== 'text_reset') onAccepted?.();
        if (ev.type === 'accepted') {
            if (ev.data?.traceId) state.traceId = ev.data.traceId;
            return;
        }
        if (type === 'text_reset') {
            state.text = '';
            contentSpan.textContent = '';
            broadcast({ t: 'text_reset', roundId });
            return;
        }
        if (type === 'progress') {
            if (ev.tool && ev.status !== 'error' && !state.mutatedTools.includes(ev.tool))
                state.mutatedTools.push(ev.tool);
            if (typeof data === 'string') {
                const phase = ev.phase || (ev.status === 'error' ? 'error' : ev.status ? 'done' : null);
                addStep('step', data, phase);
            } else {
                window.__waifuWorkProgress.upsert(ensureProcessBox(), data, line => engine.appendProcessLine(processBox, line));
                const step = state.steps.find(item => item.work?.id === data.work.id);
                if (step)
                    Object.assign(step, { text: data.text, work: data.work });
                else
                    state.steps.push({ cls: 'work', text: data.text, work: data.work });
                broadcast({ t: 'process', cls: 'work', text: data.text, work: data.work, roundId });
                scrollToBottom(messages, false, true);
            }
            return;
        }
        if (handleControl(type, data, div, contentSpan)) {
            scrollToBottom(messages, false, true);
            return;
        }
        state.text += data;
        contentSpan.textContent = state.text;
        tickMouth();
        scrollToBottom(messages, false, !!data);
        broadcast({ t: 'token', text: data, roundId });
    });
    try {
        while (true) {
            const { done, value } = await reader.read();
            if (done)
                break;
            armIdle();
            protocol.feed(decoder.decode(value, { stream: true }));
        }
        protocol.feed(decoder.decode());
        protocol.finish();
    } finally {
        try { reader.releaseLock(); } catch (_) { }
    }
}
export function preservePartialReply(ctx, engine, roundId, state, div) {
    if ((state.text).trim()) {
        const partialItem = ctx.core.migrateItem({
            id: roundId, type: 'agent', text: state.text, time: Date.now(),
            process: state.steps.map(window.__waifuWorkProgress.snapshot),
        });
        ctx.state.items = ctx.core.mergeItems(ctx.state.items, [partialItem]);
        div.dataset.mid = roundId;
        div.dataset.finished = '1';
        delete ctx.state.live[roundId];
        engine.broadcast({ t: 'done', id: partialItem.id, fullText: partialItem.text,
            time: partialItem.time, process: partialItem.process, roundId });
        engine.saveHistory();
    }
    else {
        delete ctx.state.live[roundId];
    }
}
export function renderFailed(applyMsg, span, errMsg, partial, meta = null) {
    if (!span)
        return;
    try {
        span.classList.remove('msg-streaming');
        applyMsg(span, partial || '');
        const note = document.createElement('div');
        note.className = 'chat-msg-err-note';
        note.dataset.errMsg = String(errMsg || '');
        if (meta?.traceId) note.dataset.traceId = String(meta.traceId);
        if (meta?.errorCode) note.dataset.errorCode = String(meta.errorCode);
        note.appendChild(createStatusIcon('error'));
        const errSpan = document.createElement('span');
        errSpan.textContent = errMsg;
        note.appendChild(errSpan);
        span.appendChild(note);
        const traceParts = [];
        if (meta?.convId != null && meta.convId !== '') traceParts.push(`#${meta.convId}`);
        if (meta?.traceId) traceParts.push(`Trace ${meta.traceId}`);
        const needInlineFeedback = !!(meta?.includeInlineFeedback && typeof meta.onFeedback === 'function');
        if (traceParts.length || needInlineFeedback) {
            const metaBar = document.createElement('div');
            metaBar.className = 'chat-msg-err-meta';
            if (traceParts.length) {
                const tag = document.createElement('span');
                tag.className = 'chat-msg-trace-tag';
                tag.textContent = traceParts.join(' · ');
                tag.title = '点击复制溯源标识';
                tag.addEventListener('click', () => {
                    navigator.clipboard?.writeText(traceParts.join(' ')).catch(() => { });
                });
                metaBar.appendChild(tag);
            }
            if (needInlineFeedback) {
                const fbBtn = document.createElement('button');
                fbBtn.type = 'button';
                fbBtn.className = 'chat-feedback-btn chat-err-feedback-inline';
                fbBtn.appendChild(createStatusIcon('flag'));
                const fbLabel = document.createElement('span');
                fbLabel.textContent = '反馈异常';
                fbBtn.appendChild(fbLabel);
                fbBtn.addEventListener('click', () => {
                    meta.onFeedback({
                        source: 'chat_error',
                        convId: meta.convId,
                        turnId: meta.turnId || '',
                        traceId: meta.traceId || '',
                        errorCode: meta.errorCode || '',
                        errorMessage: errMsg || '',
                        userPrompt: meta.userPrompt || '',
                        replyExcerpt: partial || '',
                    });
                });
                metaBar.appendChild(fbBtn);
            }
            span.appendChild(metaBar);
        }
    }
    catch (e2) {
        try {
            applyMsg(span, errMsg);
        }
        catch (e3) { }
    }
}
