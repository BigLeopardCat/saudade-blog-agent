import {ui} from './locale.js';
import {createUserDelivery} from './user-delivery.js';
import { createCompletionInbox, completionTurnId } from './completion-inbox.js';
import { createReplyState, receiveReply, preservePartialReply, renderFailed as renderFailedReply } from './reply-view.js';
import { createAppearance } from './appearance.js';
import { bindPanelGeometry } from './panel-geometry.js';
import { bindToolbar } from './toolbar.js';
import { createAttachments } from './attachments.js';
import { createRecovery } from './recovery.js';
import { createCommandDispatcher } from './commands.js';
import { readPageExcerpt } from './support-feedback.js';
import { bindConfirmationControls } from './confirmation-controls.js';
import { createSettingsPanel } from './settings-panel.js';
(function (g) {
    'use strict';
    g.__waifuStream = function (ctx, engine) {
        if (!ctx || !engine || !ctx.core || !ctx.render) {
            console.error('[chat-stream] 缺少 ctx/engine——chat-core/chat-render/chat-engine 未加载或加载顺序错误');
            return null;
        }
        const readWeather = () => {
            try {
                return g.__agentCurrentWeather?.() || null;
            }
            catch (_) {
                return null;
            }
        };
        const __chatCore = ctx.core;
        const { applyMsg, renderAgentContent } = ctx.render;
        const renderFailed = (span,errMsg,partial,meta) => renderFailedReply(applyMsg,span,errMsg,partial,meta);
        const resetMouth = () => {
            try {
                if (window.__setMouthOpen)
                    window.__setMouthOpen(0);
                window.__mouthOverride = -1;
            }
            catch (e) { }
        };
        const { messages, input, sendBtn, navConfirm, navQuestion, chatPanel, askBox, askQuestion, askBtns, askOther, askOtherInput, askOtherSend } = ctx.dom;
        const scrollToBottom = engine.scrollToBottom;
        const broadcast = engine.broadcast;
        const approval = g.__waifuApproval(ctx, engine);
        if (typeof approval?.handleBroadcast === 'function') {
            ctx.state.approvalBroadcast = approval.handleBroadcast;
        }
        const { reportConfirm, reportAskStage, saveAsk, dropAsk, askSettle, askExpire, askRollback, askUnknown, hideAsk, revealAskOther, setAskQuestion, syncAsk, restoreAsk } = approval;
        const pullHistory = engine.pullHistory;
        const saveHistory = engine.saveHistory;
        const appendMsg = engine.appendMsg;
        const makeProcessBox = engine.makeProcessBox;
        const getCollapsePref = engine.getCollapsePref;
        const setCollapsePref = engine.setCollapsePref;
        const init = () => {
            if (!chatPanel) {
                setTimeout(init, 500);
                return;
            }
            const delivery = createUserDelivery(ctx, engine);
            const steering = g.__waifuSteering ? g.__waifuSteering(ctx, engine) : null;
            const appearance = createAppearance(ctx);
            const { markVisitorChoice, applyDarkMode, toggleEffect } = appearance;
            const recovery = createRecovery(ctx, engine, {
                sendMessage: (...args) => sendMessage(...args), renderFailed, resetMouth, restoreAsk,
                renderPreviews: () => renderPreviews(), resizeInput: () => resizeInput(),
            });
            const { lastUserTurn, pausedTask, resumeStoppedTask, attachRetryActions, persistFailedRound, clearFailedRound, retainStoppedTurn, clearStoppedMarker, attachHistoryFailedRetry, pauseTask } = recovery;
            const sendMessage = async (opts) => {
                opts = opts || {};
                const silent = !!opts.silent;
                const msg = silent ? (opts.message || '') : input.value.trim();
                const imgs = silent ? [] : (ctx.state.pendingImages || []);
                const hasApproval = opts.approvalDecision === 'approve' || opts.approvalDecision === 'reject';
                if ((!msg && !imgs.length && !opts.resumeTask && !opts.confirmToken && !hasApproval && !opts.imageEvent && !opts.taskEvent) || ctx.state.isSending
                    || ctx.state.steeringSubmitting || Object.keys(ctx.state.remoteRounds || {}).length) {
                    if (silent && typeof opts.onDropped === 'function')
                        opts.onDropped('此刻有轮次在跑');
                    return;
                }
                if (ctx.state.approvalBusy)
                    return;
                if (!silent && ctx.state.pendingAsk)
                    hideAsk();
                if (!silent)
                    clearStoppedMarker();
                if (!(await engine.ensureConversation())) {
                    if (silent && typeof opts.onDropped === 'function')
                        opts.onDropped('新会话没建成');
                    const it = __chatCore.migrateItem({ type: 'agent', text: '创建新会话失败，请稍后重试', time: Date.now() });
                    ctx.state.items.push(it);
                    appendMsg(it);
                    scrollToBottom(messages, true);
                    return;
                }
                if (ctx.state.isSending || Object.keys(ctx.state.remoteRounds || {}).length) {
                    if (silent && typeof opts.onDropped === 'function')
                        opts.onDropped('建会话期间被别的轮次抢占');
                    return;
                }
                if (opts.taskEvent && opts.completionConversation !== ctx.state.conv) return false;
                const roundConvId = ctx.state.conv;
                const resumedAsk = opts.resumeTask && ctx.state.pendingAsk
                    && ctx.state.pendingAsk.task_id === opts.resumeTask ? ctx.state.pendingAsk : null;
                if (silent && (opts.confirmToken || hasApproval || resumedAsk)) {
                    ctx.state.confirmRound = { ask: opts.confirmAsk || resumedAsk, failed: '',
                        continuation: !!resumedAsk, decision: opts.approvalDecision || 'approve' };
                    reportAskStage('sent', { id: String((opts.confirmAsk || {}).id || ''),
                        conv: roundConvId });
                }
                if (ctx.state.pendingNavUrl) {
                    navConfirm.classList.remove('active');
                    ctx.state.pendingNavUrl = '';
                }
                const token = localStorage.getItem('tokenKey');
                if (!token) {
                    const notice = '请先登录后再与助手对话。';
                    const it = __chatCore.migrateItem({ type: 'agent', text: notice, time: Date.now() });
                    ctx.state.items.push(it);
                    appendMsg(it);
                    saveHistory();
                    return;
                }
                const thumbs = imgs.length ? await makeThumbs(imgs) : [];
                if (ctx.state.isSending || Object.keys(ctx.state.remoteRounds || {}).length)
                    return;
                const roundId = opts.taskEvent ? await completionTurnId('task', opts.taskEvent.run_id, opts.taskEvent.version) : opts.imageEvent ? await g.__waifuImageJobs.turnId(opts.imageEvent) : __chatCore.genId();
                const userItemId = silent ? null : __chatCore.genId();
                const sentAt = Date.now();
                ctx.state.activeRound = { roundId, userItemId, msg, convId: roundConvId, silent,
                    invalidation: {
                        confirmationAttempted: !!opts.confirmToken
                            || opts.approvalDecision === 'approve'
                            || opts.resumeInvalidation?.confirmationAttempted === true,
                        articleIdsToRefresh: [...new Set((opts.confirmAsk?.article_ids_to_refresh
                                || opts.resumeInvalidation?.articleIdsToRefresh || [])
                                .filter(id => Number.isSafeInteger(id) && id > 0))],
                        mutatedTools: [...new Set((opts.resumeInvalidation?.mutatedTools || []).filter(t => typeof t === 'string' && t))],
                    },
                    taskId: opts.resumeTask || (opts.confirmAsk || {}).task_id || roundId,
                    turnId: (opts.imageEvent || opts.taskEvent) ? roundId : silent
                        ? (opts.resumeTurn || opts.confirmAsk?.anchor_turn_id || lastUserTurn()) : roundId,
                    resumeTask: opts.resumeTask || (opts.confirmAsk || {}).task_id,
                    resumeText: opts.resumeText || (silent ? ([...ctx.state.items].reverse()
                        .find(x => x.type === 'user') || {}).text : '') };
                const roundState = ctx.state.activeRound;
                approval.invalidate();
                const ownsRound = () => ctx.state.activeRound === roundState
                    && ctx.state.conv === roundConvId && localStorage.getItem('tokenKey') === token;
                const staleRound = () => Object.assign(new Error('请求已不属于当前会话'), { staleRound: true });
                steering?.begin();
                if (ctx.ui.beginReply)
                    ctx.ui.beginReply();
                if (!silent) {
                    input.value = '';
                    resizeInput();
                    ctx.state.pendingImages = [];
                    renderPreviews();
                    const userItem = __chatCore.migrateItem({
                        id: userItemId, type: 'user', text: msg, time: sentAt, turn_id: roundId, delivery: 'pending',
                        ...(imgs.length ? { images: imgs, thumbs } : {}),
                    });
                    ctx.state.items.push(userItem);
                    appendMsg(userItem);
                    scrollToBottom(messages, true);
                    saveHistory();
                }
                broadcast({ t: 'sending', roundId, from: engine.windowId });
                try {
                    localStorage.setItem('saudade-chat-busy', JSON.stringify({ roundId,
                        convId: roundConvId, owner: engine.tabId, ts: Date.now() }));
                }
                catch (e) { }
                if (!silent) {
                    broadcast({
                        t: 'user', id: userItemId, text: msg, time: sentAt, turn_id: roundId, from: engine.windowId,
                        ...(imgs.length ? { images: imgs, thumbs } : {}),
                        hasImg: imgs.length ? 1 : 0,
                    });
                }
                ctx.state.isSending = true;
                ctx.state.stoppedByUser = false;
                ctx.state.stoppedTurn = false;
                sendBtn.disabled = false;
                ui.attr(sendBtn, "title", "停止生成", {});
                sendBtn.innerHTML = "<span class=\"chat-stop-icon\" aria-hidden=\"true\"></span><span><span data-ui-text=\"停止\">停止</span></span>";
                sendBtn.classList.add('stop-mode');
                input.disabled = true;
                const reply = createReplyState();
                let completed = false;
                let programCmds = [];
                let roundHasApproval = false;
                const { applyCmd, execAgentCommands } = createCommandDispatcher({
                    browserActions, roundConvId, msg, processFrom: () => div, appearance, navConfirm,
                });
                /** @type {HTMLDivElement | null} */
                let div = null;
                /** @type {HTMLElement | null} */
                let contentSpan = null;
                let idleTimer = null, totalTimer = null, requestController = null;
                try {
                    const ctrl = new AbortController();
                    requestController = ctrl;
                    ctx.state.streamCtrl = ctrl;
                    idleTimer = setTimeout(() => { ctx.state.timedOut = true; ctrl.abort(); }, 60000);
                    const armIdle = () => {
                        clearTimeout(idleTimer);
                        idleTimer = setTimeout(() => { ctx.state.timedOut = true; ctrl.abort(); }, 60000);
                    };
                    totalTimer = setTimeout(() => { ctx.state.timedOut = true; ctrl.abort(); }, 300000);
                    const useRunResume = hasApproval && opts.confirmAsk?.run_id && opts.confirmAsk?.proposal_id;
                    const useRunCreate = !hasApproval;
                    let resp;
                    if (useRunCreate || useRunResume) {
                        const createUrl = useRunResume
                            ? '/api/v1/chat/runs/' + encodeURIComponent(opts.confirmAsk.run_id) + '/resume'
                            : '/api/v1/chat/runs';
                        const sessionAllow = !useRunResume
                            ? (ctx.settings?.getSessionAllow?.(roundConvId) || [])
                            : [];
                        const createPayload = useRunResume
                            ? {
                                proposal_id: opts.confirmAsk.proposal_id,
                                decision: opts.approvalDecision,
                                ...(opts.approvalFeedback ? { feedback: opts.approvalFeedback } : {}),
                            }
                            : {
                                conversation_id: roundConvId,
                                client_turn_id: roundId,
                                message: msg,
                                page_context: {
                                    url: window.location.pathname + window.location.search,
                                    title: document.title,
                                    page_excerpt: readPageExcerpt(document),
                                    weather: readWeather(),
                                    effects: (window.__effectStateList || ''),
                                    dark_mode: (window.__darkMode ? 'on' : 'off'),
                                },
                                ...(imgs.length ? { images: imgs } : {}),
                                ...(sessionAllow.length ? { session_allow: sessionAllow } : {}),
                            };
                        const createResp = await fetch(createUrl, {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token },
                            body: JSON.stringify(createPayload),
                            signal: ctrl.signal,
                        });
                        if (!ownsRound())
                            throw staleRound();
                        if (!createResp.ok) {
                            resp = createResp;
                        }
                        else {
                            const createdBody = await createResp.json();
                            const runObj = createdBody?.run || createdBody?.data?.run || createdBody?.data || createdBody;
                            const runId = String(runObj?.run_id || '');
                            if (!runId)
                                throw new Error('服务未返回有效的对话任务编号，请稍后重试');
                            roundState.runId = runId;
                            delivery.read(roundState.turnId);
                            const openRunStream = (afterSeq) => fetch(
                                '/api/v1/chat/runs/' + encodeURIComponent(runId) + '/events?after=' + afterSeq,
                                {
                                    method: 'GET',
                                    headers: {
                                        'Authorization': 'Bearer ' + token,
                                        ...(afterSeq > 0 ? { 'Last-Event-ID': String(afterSeq) } : {}),
                                    },
                                    signal: ctrl.signal,
                                },
                            );
                            resp = await openRunStream(0);
                            roundState.openRunStream = openRunStream;
                        }
                    }
                    else {
                        const staleErr = new Error('该确认卡片已过期，请重新发起操作');
                        staleErr.userText = staleErr.message;
                        throw staleErr;
                    }
                    if (!ownsRound())
                        throw staleRound();
                    if ((opts.imageEvent || opts.taskEvent) && [204, 409, 401, 403].includes(resp.status)) {
                        reply.typingEl?.remove();
                        div?.remove();
                        delete ctx.state.live[roundId];
                        if (resp.status === 204) {
                            completed = true;
                            return true;
                        }
                        return resp.status === 409 ? false : { status: 'forbidden' };
                    }
                    if (!resp.ok) {
                        if (resp.status >= 500)
                            void ctx.ui.checkService?.();
                        const text = await resp.text();
                        let d = null;
                        try {
                            d = JSON.parse(text);
                        }
                        catch (e) { }
                        const errObj = d && typeof d.error === 'object' ? d.error : null;
                        const errCode = (typeof d?.error === 'string' ? d.error : errObj?.code) || '';
                        const errText = errObj?.message || (typeof d?.error === 'string' ? d.error : '') || d?.detail || '';
                        if (resp.status === 404 && errCode === 'conversation_not_found') {
                            if (!silent) {
                                ctx.state.pendingImages = imgs;
                                renderPreviews();
                                input.value = msg;
                                resizeInput();
                                const uEl = messages.querySelector('[data-mtype="user"][data-mid="' + userItemId + '"]');
                                if (uEl && uEl.parentNode)
                                    uEl.parentNode.removeChild(uEl);
                                ctx.state.items = ctx.state.items.filter(i => i.id !== userItemId);
                                saveHistory();
                            }
                            engine.handleConvGone(roundConvId);
                            const goneErr = new Error('会话已不存在');
                            goneErr.skipFailedPersist = true;
                            throw goneErr;
                        }
                        if (useRunResume && resp.status === 409) {
                            // Already resolved in another tab or expired: settle stale card locally,
                            // never broadcast an error bubble to tabs that already succeeded.
                            ctx.state.confirmRound = null;
                            if (ctx.state.pendingAsk?.id === opts.confirmAsk?.id) ctx.state.pendingAsk = null;
                            askSettle('此操作已在其他窗口处理完成，请查看后续结果。', 'settled', 'closed', opts.confirmAsk, { broadcast: false });
                            reply.typingEl?.remove();
                            div?.remove();
                            delete ctx.state.live[roundId];
                            setTimeout(pullHistory, 0);
                            return false;
                        }
                        if (useRunResume && resp.status === 429) {
                            // Rate-limited before execution: roll card back cleanly without polluting sibling tabs.
                            ctx.state.confirmRound = null;
                            reply.typingEl?.remove();
                            div?.remove();
                            delete ctx.state.live[roundId];
                            opts.onDropped?.('请求过于频繁，请稍后再点一次');
                            return false;
                        }
                        if (resp.status === 409 && errCode === 'confirm_already_used') {
                            ctx.state.confirmRound = null;
                            askSettle('这张卡片已经用过一次了（同一张只兑现一次），这次没有重复执行', undefined, 'used', opts.confirmAsk, { broadcast: false });
                            const usedErr = new Error('这张确认卡片已经用过一次了，这次没有重复执行');
                            usedErr.userText = '这张确认卡片已经用过一次了（同一张只兑现一次），这次没有重复执行。';
                            throw usedErr;
                        }
                        if (resp.status >= 500)
                            throw new Error('服务暂时繁忙（' + resp.status + '），请稍后再试');
                        throw new Error(errText || ('服务响应异常（' + resp.status + '），请稍后再试'));
                    }
                    if (!resp.body)
                        throw new Error('浏览器不支持流式响应');
                    const ctype = String(resp.headers.get('content-type') || '');
                    if (ctype.indexOf('text/event-stream') < 0) {
                        const raw = await resp.text();
                        let d = null;
                        try {
                            d = JSON.parse(raw);
                        }
                        catch (e) { }
                        const said = d && (d.error || d.reply);
                        const ctErr = new Error(said ? String(said) : '服务没有返回流式响应，这一轮没有生成回复，请稍后再试');
                        ctErr.userText = ctErr.message;
                        throw ctErr;
                    }
                    const runReplyArgs = { state: reply, ctx, engine, opts, roundId, ownsRound, staleRound, armIdle,
                        onAccepted: () => delivery.read(roundState.turnId),
                        onBubble(element, content) { div = element; contentSpan = content; },
                        handleControl(type, data, div, contentSpan) {
                            if (type === 'task_input') {
                                steering?.receive(data, roundId);
                                if (data.phase === 'paused' && data.task_id === ctx.state.activeRound?.taskId)
                                    ctx.state.activeRound.agentPaused = true;
                                return true;
                            }
                            if (type === 'confirmation') {
                                const cr = ctx.state.confirmRound;
                                if (cr && cr.continuation && cr.ask.id === data.id)
                                    ctx.state.confirmRound = null;
                                if (!approval.receive(data, roundConvId, div))
                                    return true;
                                reportAskStage('frame', { id: String(data.id || ''), opts: data.opts.length,
                                    exp: data.exp ? 'yes' : 'no', q: data.q.slice(0, 40) });
                                syncAsk();
                                return true;
                            }
                            if (type === 'approval_request') {
                                roundHasApproval = true;
                                reply.terminal = true;
                                if (div && !div.dataset.mid)
                                    div.dataset.mid = roundId;
                                const items = Array.isArray(data.items) ? data.items : [];
                                const fields = [];
                                items.forEach((item, idx) => {
                                    const rowFields = Array.isArray(item?.fields)
                                        ? item.fields.filter(f => f && typeof f.label === 'string' && f.label && typeof f.value === 'string')
                                        : [];
                                    if (rowFields.length) {
                                        if (items.length > 1) {
                                            fields.push({
                                                label: `操作 ${idx + 1}`,
                                                value: String(item.summary || rowFields[0].value),
                                            });
                                        }
                                        for (const f of rowFields) {
                                            if (items.length > 1 && f.label === '操作')
                                                continue;
                                            fields.push({ label: f.label.slice(0, 80), value: f.value });
                                        }
                                    }
                                    else {
                                        fields.push({
                                            label: items.length > 1 ? `操作 ${idx + 1}` : '操作',
                                            value: String(item?.summary || item?.tool || ('操作 ' + (idx + 1))),
                                        });
                                    }
                                });
                                const relaxableTools = Array.isArray(data.relaxable_tools)
                                    ? data.relaxable_tools.filter(t => typeof t === 'string' && t)
                                    : [];
                                const allRelaxable = Boolean(data.all_relaxable && relaxableTools.length);
                                const askCard = {
                                    id: 'v2-' + (data.proposal_id || items[0]?.call_id || roundId),
                                    token: data.proposal_id || ('hitl-v2-' + roundId),
                                    v2: true,
                                    run_id: roundState.runId || '',
                                    proposal_id: data.proposal_id || '',
                                    tools: Array.isArray(data.tools) ? data.tools : [],
                                    relaxable_tools: relaxableTools,
                                    anchor_id: div?.dataset.mid || roundId,
                                    anchor_turn_id: roundState.turnId,
                                    q: data.title || '以下高风险操作需要你确认后才执行：',
                                    opts: [
                                        { value: 'yes', label: '确认执行' },
                                        ...(allRelaxable ? [{ value: 'yes_session', label: '确认且本会话免问' }] : []),
                                        { value: 'no', label: '取消操作' },
                                    ],
                                    details: { fields },
                                };
                                if (approval.receive(askCard, roundConvId, div)) {
                                    syncAsk();
                                }
                                return true;
                            }
                            if (type === 'client_action') {
                                const cmd = data.action === 'navigate'
                                    ? { kind: 'navigate', url: data.path }
                                    : data.action === 'theme'
                                    ? { kind: 'darkmode', mode: data.mode === 'toggle'
                                        ? (window.__darkMode ? 'off' : 'on')
                                        : (data.mode === 'dark' ? 'on' : 'off') }
                                    : data.action === 'effect'
                                    ? { kind: 'effect', effect: data.effect, action: data.effect === 'off' ? 'off' : 'on' }
                                    : data.action === 'scroll'
                                    ? { kind: 'scroll', position: data.position || 'top' }
                                    : data.action === 'support_feedback'
                                    ? {
                                        kind: 'support_feedback',
                                        case_id: data.case_id || null,
                                        subject: data.subject || '',
                                        summary: data.summary || '',
                                    }
                                    : data.action === 'operator_escalation'
                                    ? {
                                        kind: 'operator_escalation',
                                        case_id: data.case_id || null,
                                        category: data.category || '',
                                        requested_action: data.requested_action || '',
                                        status: data.status || 'pending',
                                        degraded_to_manual: Boolean(data.degraded_to_manual),
                                        expires_at: data.expires_at || '',
                                    }
                                    : data.action === 'fishing'
                                    ? {
                                        kind: 'fishing',
                                        op: data.op || 'open',
                                        bait_updated: Boolean(data.bait_updated),
                                    }
                                    : data.action === 'tour'
                                    ? {
                                        kind: 'tour',
                                        tour_id: data.tour_id || 'auto',
                                    }
                                    : null;
                                if (cmd) {
                                    programCmds.push(cmd);
                                    applyCmd(cmd, contentSpan, false);
                                }
                                return true;
                            }
                            if (type === 'command') {
                                programCmds.push(data);
                                applyCmd(data, contentSpan, false);
                                return true;
                            }
                            return false;
                        },
                    };
                    let streamResp = resp;
                    for (let attempt = 0; attempt < 3; attempt++) {
                        try {
                            await receiveReply(streamResp, runReplyArgs);
                            break;
                        }
                        catch (streamErr) {
                            const canResume = !!roundState.openRunStream
                                && !reply.terminal
                                && !ctx.state.stoppedByUser
                                && !ctx.state.timedOut
                                && !streamErr?.staleRound
                                && !streamErr?.userText
                                && attempt < 2;
                            if (!canResume)
                                throw streamErr;
                            await new Promise(r => setTimeout(r, 800));
                            if (!ownsRound())
                                throw staleRound();
                            streamResp = await roundState.openRunStream(reply.lastSeq || 0);
                            if (!streamResp.ok || !streamResp.body)
                                throw streamErr;
                        }
                    }
                    completed = true;
                    ctx.ui.markServiceReady?.();
                    clearTimeout(idleTimer);
                    clearTimeout(totalTimer);
                    if (reply.typingTimer)
                        clearTimeout(reply.typingTimer);
                    if (reply.typingEl)
                        reply.typingEl.remove();
                    resetMouth();
                    contentSpan.classList.remove('msg-streaming');
                    const fullText = reply.text;
                    renderAgentContent(contentSpan, fullText);
                    scrollToBottom(messages);
                    setTimeout(() => scrollToBottom(messages), 150);
                    if (fullText.trim()) {
                        const finalItem = __chatCore.migrateItem({
                            id: roundId, type: 'agent', text: fullText, time: Date.now(),
                            process: reply.steps.map(window.__waifuWorkProgress.snapshot), turn_id: roundState.turnId,
                            ...(reply.traceId ? { trace_id: reply.traceId } : {}),
                        });
                        ctx.state.items = __chatCore.mergeItems(ctx.state.items, [finalItem]);
                        div.dataset.mid = finalItem.id;
                        div.dataset.finished = '1';
                        if (reply.traceId)
                            div.dataset.traceId = reply.traceId;
                        delete ctx.state.live[roundId];
                        broadcast({ t: 'done', id: finalItem.id, fullText, time: finalItem.time,
                            process: reply.steps.map(window.__waifuWorkProgress.snapshot), turn_id: roundState.turnId, roundId });
                        saveHistory();
                        clearFailedRound(roundState.turnId);
                    }
                    else if (programCmds.some(command => command.task_id)) {
                        div.dataset.clientAction = 'pending';
                        delete ctx.state.live[roundId];
                    }
                    else if (roundHasApproval && div) {
                        div.dataset.mid = div.dataset.mid || roundId;
                        div.dataset.finished = '1';
                        div.dataset.approvalAnchor = '1';
                        div.classList.add('chat-approval-anchor');
                        delete ctx.state.live[roundId];
                        broadcast({ t: 'done', id: roundId, fullText: '', time: Date.now(), process: [], roundId });
                    }
                    else {
                        console.warn('[agent-chat] 空回复，跳过历史保存');
                        delete ctx.state.live[roundId];
                        if (div.parentNode)
                            div.parentNode.removeChild(div);
                        broadcast({ t: 'done', id: roundId, fullText: '', time: Date.now(), process: [], roundId });
                    }
                    execAgentCommands(programCmds, contentSpan);
                }
                catch (e) {
                    if (e?.staleRound || !ownsRound())
                        return false;
                    if ((opts.imageEvent || opts.taskEvent) && !reply.text) {
                        reply.typingEl?.remove();
                        div?.remove();
                        delete ctx.state.live[roundId];
                        return false;
                    }
                    if (e && e.skipFailedPersist) {
                        if (reply.typingTimer)
                            clearTimeout(reply.typingTimer);
                        if (reply.typingEl)
                            reply.typingEl.remove();
                        clearTimeout(idleTimer);
                        clearTimeout(totalTimer);
                        if (ctx.state.confirmRound)
                            ctx.state.confirmRound.failed = '会话已删除';
                        return;
                    }
                    if (reply.typingTimer)
                        clearTimeout(reply.typingTimer);
                    if (reply.typingEl)
                        reply.typingEl.remove();
                    clearTimeout(idleTimer);
                    clearTimeout(totalTimer);
                    resetMouth();
                    if (!contentSpan) {
                        try {
                            const h = engine.makeLiveBubble(roundId, false);
                            div = h.el;
                            contentSpan = h.contentSpan;
                        }
                        catch (e2) { }
                    }
                    if (e && e.name === 'AbortError') {
                        if (ctx.state.confirmRound) {
                            ctx.state.confirmRound.failed =
                                ctx.state.stoppedByUser ? '你停止了本轮' : '本轮超时/连接中断';
                        }
                        if (ctx.state.stoppedByUser) {
                            ctx.state.stoppedTurn = true;
                        }
                        else {
                            const errMsg = '长时间未收到回复，请稍后重试';
                            const failMeta = {
                                convId: roundState.convId ?? ctx.state.conv,
                                turnId: roundState.turnId || '',
                                traceId: reply.traceId || '',
                                errorCode: 'TimeoutError',
                                errMsg,
                                userPrompt: msg || '',
                                partial: reply.text,
                                includeInlineFeedback: !!silent,
                                onFeedback: ctx.ui.openErrorFeedback,
                            };
                            if (failMeta.traceId && div) div.dataset.traceId = failMeta.traceId;
                            renderFailed(contentSpan, errMsg, reply.text, failMeta);
                            if (!silent) broadcast({ t: 'error', msg: errMsg, roundId, silent: false });
                            preservePartialReply(ctx, engine, roundId, reply, div);
                            try {
                                execAgentCommands(programCmds, null);
                            }
                            catch (e2) { }
                            if (!silent) {
                                attachRetryActions(contentSpan, div, msg, roundState.turnId, failMeta);
                                persistFailedRound(msg, errMsg, 'failed', failMeta);
                            }
                        }
                    }
                    else {
                        const errMsg = (e && e.userText)
                            || ('网络错误: ' + (e && e.message ? e.message : '未知错误'));
                        const failMeta = {
                            convId: roundState.convId ?? ctx.state.conv,
                            turnId: roundState.turnId || '',
                            traceId: (e && e.traceId) || reply.traceId || '',
                            errorCode: (e && e.errorCode) || (e && e.name && e.name !== 'Error' ? e.name : ''),
                            errMsg,
                            userPrompt: msg || '',
                            partial: reply.text,
                            includeInlineFeedback: !!silent,
                            onFeedback: ctx.ui.openErrorFeedback,
                        };
                        if (failMeta.traceId && div) div.dataset.traceId = failMeta.traceId;
                        if (ctx.state.confirmRound) {
                            ctx.state.confirmRound.failed = '本轮以网络错误收尾';
                        }
                        renderFailed(contentSpan, errMsg, reply.text, failMeta);
                        if (!silent) broadcast({ t: 'error', msg: errMsg, roundId, silent: false });
                        preservePartialReply(ctx, engine, roundId, reply, div);
                        try {
                            execAgentCommands(programCmds, null);
                        }
                        catch (e2) { }
                        if (!silent) {
                            attachRetryActions(contentSpan, div, msg, roundState.turnId, failMeta);
                            persistFailedRound(msg, errMsg, 'failed', failMeta);
                        }
                    }
                }
                finally {
                    clearTimeout(idleTimer);
                    clearTimeout(totalTimer);
                    clearTimeout(reply.typingTimer);
                    if (ctx.state.activeRound === roundState) {
                        const sameView = ownsRound();
                        if (sameView) delivery.unknown(roundState.turnId);
                        ctx.state.isSending = false;
                        ctx.state.streamCtrl = null;
                        steering?.end();
                        sendBtn.disabled = Object.keys(ctx.state.remoteRounds || {}).length > 0;
                        ui.attr(sendBtn, "title", "发送", {});
                        sendBtn.innerHTML = '发送';
                        sendBtn.classList.remove('stop-mode');
                        input.disabled = false;
                        if (ctx.ui.restoreInputFocus)
                            ctx.ui.restoreInputFocus();
                        broadcast({ t: 'idle', roundId, from: engine.windowId });
                        try {
                            localStorage.removeItem('saudade-chat-busy');
                        }
                        catch (e) { }
                        if (!sameView) {
                            ctx.state.confirmRound = null;
                            ctx.state.pendingAsk = null;
                            ctx.state.approvalBusy = false;
                            askBox.classList.remove('active');
                        }
                        else if (ctx.state.confirmRound) {
                            const cr = ctx.state.confirmRound;
                            ctx.state.confirmRound = null;
                            if (cr.failed)
                                askUnknown(cr.failed, cr.ask);
                            else {
                                if (ctx.state.pendingAsk && cr.ask && ctx.state.pendingAsk.id === cr.ask.id)
                                    ctx.state.pendingAsk = null;
                                if (cr.decision === 'reject')
                                    askSettle('已取消，未执行改动', undefined, 'cancel', cr.ask);
                                else
                                    askSettle('已确认，结果见后续回复', undefined, 'ok', cr.ask);
                                if (ctx.state.pendingAsk)
                                    saveAsk(ctx.state.pendingAsk);
                            }
                        }
                        if (ctx.state.pendingPull) {
                            ctx.state.pendingPull = false;
                            setTimeout(pullHistory, 0);
                        }
                        engine.notifyListDirty();
                        setTimeout(() => {
                            if (!ctx.state.pendingAsk)
                                return;
                            if (!ctx.state.isSending)
                                syncAsk();
                        }, 0);
                        try {
                            const detail = {
                                ...roundState.invalidation,
                                mutatedTools: [...new Set([
                                    ...(roundState.invalidation.mutatedTools || []),
                                    ...(reply.mutatedTools || []),
                                ])],
                            };
                            window.dispatchEvent(new CustomEvent('agent-turn-done', { detail }));
                        }
                        catch (e) { }
                    }
                    else {
                        requestController?.abort();
                        reply.typingEl?.remove();
                        delete ctx.state.live[roundId];
                    }
                }
                if (ownsRound() && ctx.state.stoppedTurn) {
                    ctx.state.stoppedTurn = false;
                    retainStoppedTurn(ctx.state.live[roundId], roundId, msg, silent);
                    setTimeout(pullHistory, 0);
                }
                if (ownsRound() && ctx.state.activeRound?.agentPaused) {
                    persistFailedRound(msg, '任务已挂起', 'stopped');
                    engine.refreshView();
                    ctx.ui.refreshComposer?.();
                }
                if (ownsRound())
                    void ctx.ui.reloadTasks?.();
                return ownsRound() && completed && !ctx.state.stoppedByUser;
            };
            g.__waifuImageJobs?.init(ctx, sendMessage, engine);
            createCompletionInbox(ctx, sendMessage, engine).start();
            const browserActions = g.__waifuBrowserActions
                ? g.__waifuBrowserActions(ctx, engine, sendMessage, settings => {
                    for (const [name, mode] of Object.entries(settings)) {
                        if (name === 'dark_mode') {
                            markVisitorChoice(mode === 'on');
                            applyDarkMode(mode === 'on', true);
                        }
                        else {
                            const start = { sakura: 'startSakura', rain: 'startRain', snow: 'startSnow' }[name];
                            if (mode === 'on' && typeof g[start] !== 'function')
                                throw new Error('显示特效尚未就绪');
                            toggleEffect(name, mode);
                        }
                    }
                }) : null;
            bindToolbar(ctx, engine);
            bindPanelGeometry(chatPanel);
            createSettingsPanel(ctx, engine);
            sendBtn.addEventListener('click', () => {
                if (ctx.state.isSending) {
                    if (ctx.state.steeringReady && input.value.trim() && !ctx.state.stoppedByUser)
                        void steering?.submit();
                    else
                        pauseTask();
                    return;
                }
                if (!input.value.trim() && !(ctx.state.pendingImages || []).length && pausedTask()) {
                    void resumeStoppedTask(pausedTask());
                    return;
                }
                sendMessage();
            });
            const resizeInput = () => {
                if (ctx.ui.resizeInput)
                    ctx.ui.resizeInput();
            };
            const { renderPreviews, makeThumbs } = createAttachments(ctx);
            document.getElementById('nav-yes').addEventListener('click', () => {
                if (ctx.state.pendingNavUrl) {
                    navConfirm.classList.remove('active');
                    const url = ctx.state.pendingNavUrl;
                    ctx.state.pendingNavUrl = '';
                    if (!(window.__spaNavigate && window.__spaNavigate(url))) {
                        sessionStorage.setItem('chat_open', '1');
                        sessionStorage.setItem('chat_nav_slide', '1');
                        window.location.href = url;
                    }
                }
            });
            document.getElementById('nav-no').addEventListener('click', () => {
                navConfirm.classList.remove('active');
                ctx.state.pendingNavUrl = '';
            });
            if (messages && !messages.dataset.spaNavBound) {
                messages.dataset.spaNavBound = '1';
                messages.addEventListener('click', (e) => {
                    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey)
                        return;
                    const a = e.target && e.target.closest && e.target.closest('a[href]');
                    if (!a || !messages.contains(a))
                        return;
                    if (a.closest?.('.chat-msg.agent')) {
                        try {
                            const parsed = new URL(a.href, window.location.href);
                            if (parsed.host === window.location.host) {
                                sessionStorage.setItem('saudade_last_agent_nav', JSON.stringify({
                                    to: parsed.pathname + parsed.search,
                                    from: (window.location.pathname || '') + (window.location.search || ''),
                                    at: Date.now(),
                                    conversationId: ctx.state.conv ? String(ctx.state.conv) : '',
                                    traceId: a.closest('.chat-msg')?.dataset?.traceId || '',
                                    source: 'agent_link',
                                }));
                            }
                        } catch {}
                    }
                    if (!window.__spaNavigate)
                        return;
                    if (window.__spaNavigate(a.href))
                        e.preventDefault();
                });
            }
            bindConfirmationControls(ctx, approval, sendMessage, resizeInput);
            if (typeof engine.setConvUI === 'function') {
                engine.setConvUI({ onAskResync: () => { restoreAsk(); syncAsk(); },
                    onFailedResync: () => { attachHistoryFailedRetry(); steering?.restore(); } });
            }
            document.getElementById('chat-close').addEventListener('click', () => {
                chatPanel.classList.remove('active');
            });
            if (!g.__saudadeChatPromptBound) {
                g.__saudadeChatPromptBound = true;
                window.addEventListener('saudade-chat-prompt', (ev) => {
                    const detail = /** @type {any} */ (ev)?.detail || {};
                    chatPanel.classList.add('active');
                    if (chatPanel.dataset.windowMode === 'collapsed' || chatPanel.dataset.windowMode === 'docked') {
                        if (ctx.ui.expandChat) ctx.ui.expandChat();
                        else chatPanel.dataset.windowMode = 'expanded';
                    }
                    const text = String(detail.message || '').trim();
                    if (text) {
                        input.value = text;
                        resizeInput();
                        if (detail.autoSend && !ctx.state.isSending) {
                            void sendMessage();
                        } else {
                            input.focus();
                        }
                    } else {
                        input.focus();
                    }
                });
            }
        };
        return { init };
    };
})(typeof window !== 'undefined' ? window : globalThis);
