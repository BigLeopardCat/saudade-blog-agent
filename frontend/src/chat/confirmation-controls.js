import {ui} from './locale.js';
/** @param {Record<string, any> & {replaceAsk(previous: object, data: object, note: string): boolean}} approval */
export function bindConfirmationControls(ctx, approval, sendMessage, resizeInput) {
    const { input, askBox, askBtns, askOtherInput, askOtherSend } = ctx.dom;
    const { reportConfirm, reportAskStage, saveAsk, dropAsk, askSettle, askExpire, askRollback, revealAskOther, setAskQuestion, syncAsk } = approval;
    const submitAskOther = () => {
        const ask = ctx.state.pendingAsk;
        if (!ask || !askOtherInput)
            return;
        const text = String(askOtherInput.value || '').trim();
        if (!text)
            return;
        if (ctx.state.isSending || Object.keys(ctx.state.remoteRounds || {}).length) {
            reportConfirm('在卡片里改口时此刻有轮次在跑（本窗发送中/别的窗口回复中）'
                + '——卡片保留，待收尾后再提交');
            return;
        }
        ctx.state.pendingAsk = null;
        reportAskStage('click', { id: String(ask.id || ''), value: 'other' });
        askSettle('这次不算，按你说的来', undefined, 'amend');
        input.value = text;
        resizeInput();
        sendMessage();
    };
    const cancelAsk = async (ask) => {
        if (ask.v2) {
            ctx.state.pendingAsk = null;
            askSettle('取消中…', 'pending', 'cancelling', ask);
            saveAsk(ask);
            sendMessage({
                silent: true,
                approvalDecision: 'reject',
                confirmAsk: ask,
                onDropped: (why) => askRollback(ask, why),
                message: '',
            });
            return;
        }
        const conv = ctx.state.conv;
        const token = localStorage.getItem('tokenKey');
        const request = {};
        const current = () => ctx.state.conv === conv && localStorage.getItem('tokenKey') === token;
        ctx.state.approvalBusy = request;
        ctx.state.pendingAsk = null;
        askSettle('撤销中…', 'pending', 'cancelling', ask);
        saveAsk(ask);
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 12000);
        let failureNote = '未能确认撤销结果，请重试；当前不能视为已取消。';
        try {
            const response = await fetch('/api/chat/confirmation/cancel', {
                method: 'POST', signal: controller.signal,
                headers: { 'Content-Type': 'application/json',
                    'Authorization': 'Bearer ' + token },
                body: JSON.stringify({ conversation_id: conv, token: ask.token }),
            });
            const body = await response.json();
            if (!response.ok || body.cancelled !== true) {
                failureNote = typeof body.detail === 'string' ? body.detail
                    : (typeof body.reply === 'string' ? body.reply : failureNote);
                throw new Error('revocation_unverified');
            }
            if (current()) {
                dropAsk(conv, ask.id);
                if (ctx.state.pendingAsk?.id === ask.id)
                    ctx.state.pendingAsk = null;
                askSettle('已撤销，未执行改动', undefined, 'cancel', ask);
            }
        }
        catch (error) {
            if (current() && askBox.dataset.askToken === ask.token) {
                ctx.state.pendingAsk = ask;
                askBox.dataset.askState = '';
                syncAsk();
                setAskQuestion(ask.q, failureNote);
            }
        }
        finally {
            clearTimeout(timer);
            if (ctx.state.approvalBusy === request)
                ctx.state.approvalBusy = false;
        }
    };
    const handleAskChoice = (value) => {
        const ask = ctx.state.pendingAsk;
        if (!ask || ctx.state.approvalBusy)
            return;
        if (value === 'other') {
            revealAskOther();
            return;
        }
        reportAskStage('click', { id: String(ask.id || ''), value });
        if (ctx.state.isSending || Object.keys(ctx.state.remoteRounds || {}).length) {
            reportConfirm('当前仍有请求在处理，卡片保留，待收尾后再操作');
            return;
        }
        if (value !== 'no' && askBox.dataset.imageDirty === 'true') return;
        if (value === 'no') {
            cancelAsk(ask);
            return;
        }
        ctx.state.pendingAsk = null;
        if (Number.isFinite(ask.expiresAt) && performance.now() >= ask.expiresAt) {
            askExpire();
            return;
        }
        askSettle('确认中…', 'pending');
        if (ask.replay_safe === true || ask.v2)
            saveAsk(ask);
        if (ask.v2) {
            if (value === 'yes_session' && Array.isArray(ask.relaxable_tools) && ask.relaxable_tools.length) {
                ctx.settings?.grantSessionAllow?.(ask.convId ?? ctx.state.conv, ask.relaxable_tools);
            }
            sendMessage({
                silent: true,
                approvalDecision: 'approve',
                confirmAsk: ask,
                onDropped: (why) => askRollback(ask, why),
                message: '',
            });
            return;
        }
        sendMessage({ silent: true, confirmToken: ask.token, convId: ask.convId,
            confirmPick: (value === 'yes' ? '' : String(value)),
            confirmAsk: ask,
            onDropped: (why) => askRollback(ask, why),
            message: '' });
    };
    askBox.addEventListener('image-review-dirty', event => {
        askBox.dataset.imageDirty = event.detail.dirty ? 'true' : 'false';
        syncAsk();
    });
    askBox.addEventListener('image-review-update', async event => {
        const ask = ctx.state.pendingAsk;
        if (!ask || ctx.state.approvalBusy || ctx.state.isSending
            || Object.keys(ctx.state.remoteRounds || {}).length
            || ask.image_review?.job_id !== event.detail.jobId
            || ask.image_review?.version !== event.detail.version) return;
        const {draft, controls, status} = event.detail;
        const conv = ctx.state.conv, login = localStorage.getItem('tokenKey'), request = {};
        approval.invalidate();
        ctx.state.approvalBusy = request;
        controls.forEach(control => {control.disabled = true;});
        askBtns.querySelectorAll('button').forEach(button => {button.disabled = true;});
        ui.text(status, "正在更新预览，尚未调用生图 API…", {});
        try {
            const response = await fetch('/api/chat/confirmation/image-revision', {
                method:'POST', headers:{'Content-Type':'application/json', Authorization:'Bearer ' + login},
                body:JSON.stringify({conversation_id:conv,token:ask.token,draft}),
                signal:AbortSignal.timeout(35000),
            });
            const body = await response.json();
            if (!response.ok || !body.confirmation) throw new Error(body.detail || '未能更新预览，请重试或刷新卡片。');
            if (ctx.state.conv !== conv || localStorage.getItem('tokenKey') !== login) return;
            if (ctx.state.pendingAsk?.token !== ask.token) return;
            if (!approval.replaceAsk(ask, body.confirmation,
                '已由修改后的请求替换，未调用生图 API'))
                throw new Error('修改结果已保存，请刷新卡片后核对。');
        } catch (error) {
            if (ctx.state.conv === conv && ctx.state.pendingAsk?.token === ask.token) {
                ui.text(status, "{0}", {"0": error.message || '未能核对修改结果，请重试或刷新卡片。'});
                controls.forEach(control => {control.disabled = false;});
            }
        } finally {
            if (ctx.state.approvalBusy === request) ctx.state.approvalBusy = false;
            syncAsk();
        }
    });
    askBtns.addEventListener('click', (e) => {
        const btn = e.target && e.target.closest ? e.target.closest('button[data-ask-value]') : null;
        if (!btn)
            return;
        handleAskChoice(btn.getAttribute('data-ask-value'));
    });
    if (askOtherSend)
        askOtherSend.addEventListener('click', () => submitAskOther());
    if (askOtherInput) {
        askOtherInput.addEventListener('keydown', (e) => {
            if (e.key !== 'Enter')
                return;
            if (e.isComposing || e.keyCode === 229)
                return;
            e.preventDefault();
            submitAskOther();
        });
    }
}
