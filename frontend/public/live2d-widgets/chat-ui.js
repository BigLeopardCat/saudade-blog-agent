/* Presentation and input feedback; business requests remain in stream/session. */
(function (g) {
  'use strict';
  const ui = g.SaudadeI18n || (() => {
    const t = (key, values = {}) => String(key).replace(/\{(\w+)\}/g, (match, name) => Object.prototype.hasOwnProperty.call(values, name) ? String(values[name]) : match);
    return {t, nodeText: (el, key, values) => {el.textContent = t(key, values); return el;}, computedText: (el, getter) => el.textContent = getter(), text: (el, key, values) => el.textContent = t(key, values), attr: (el, name, key, values) => el.setAttribute(name, t(key, values)), localize: () => {}};
  })();

  const shouldSubmit = e => e.key === 'Enter' && !e.shiftKey && !e.ctrlKey
    && !e.metaKey && !e.altKey && !e.isComposing && e.keyCode !== 229 && !e.repeat;
  const deriveState = ({ isSending, remoteBusy, approvalBusy, hasContent, pausedTask, pausing, resuming,
    canSteer, steeringSubmitting }) => {
    if (isSending && pausing) return { phase: 'pausing', disabled: true, label: '暂停中', status: '正在暂停任务' };
    if (isSending && canSteer && hasContent) return { phase: 'steering', disabled: !!steeringSubmitting,
      label: '补充', status: '补充要求将在下一轮模型调用前生效' };
    if (isSending) return { phase: 'sending', disabled: false, label: '暂停', status: '正在回复，可随时暂停' };
    if (steeringSubmitting) return { phase: 'steering_sync', disabled: true, label: '确认中', status: '正在确认补充要求的接收状态' };
    if (resuming) return { phase: 'resuming', disabled: true, label: '继续中', status: '正在继续任务' };
    if (approvalBusy) return { phase: 'approval', disabled: true, label: '发送', status: '正在处理确认操作，请稍候' };
    if (remoteBusy) return { phase: 'remote', disabled: true, label: '发送', status: '另一窗口正在回复，请稍候' };
    if (pausedTask && !hasContent) return { phase: 'paused', disabled: false, label: '继续任务', status: '' };
    return { phase: 'ready', disabled: !hasContent, label: '发送', status: '' };
  };
  const init = (ctx, engine) => {
    if (!ctx.dom.chatPanel) { setTimeout(() => init(ctx, engine), 500); return; }
    const { chatPanel: panel, input, sendBtn, messages, askBox } = ctx.dom;
    if (panel.dataset.uiReady) return;
    panel.dataset.uiReady = '1';
    const heading = panel.querySelector('.chat-heading'), header = panel.querySelector('.chat-header');
    const scheduled = panel.querySelector('#chat-schedule-chip'), paused = panel.querySelector('#chat-paused-chip');
    const alignHeader = () => {
      if (!header.clientWidth || panel.dataset.windowMode === 'docked') return;
      const style = getComputedStyle(header), gap = parseFloat(style.gap) || 0;
      const width = element => element.hidden ? 0 : element.getBoundingClientRect().width;
      const right = width(scheduled) + width(panel.querySelector('#chat-minimize'))
        + width(panel.querySelector('#chat-close')) + gap * 3 + parseFloat(style.paddingRight);
      const left = width(paused) + 38;
      heading.style.maxWidth = Math.max(0, header.clientWidth - 2 * Math.max(left, right)) + 'px';
      header.style.setProperty('--chat-title-width', heading.getBoundingClientRect().width + 'px');
    };
    const headerObserver = new ResizeObserver(alignHeader);
    [header, heading, scheduled, paused].forEach(element => headerObserver.observe(element));
    const windowUI = initWindow(panel, alignHeader);
    initReaderLayout(panel, windowUI);
    ctx.ui.expandChat = () => windowUI?.setMode('expanded');
    g.__waifuTaskUI?.init(ctx, engine);
    const status = panel.querySelector('#chat-status');
    const empty = panel.querySelector('#chat-empty');
    const imageButton = panel.querySelector('#chat-img-btn');
    const listButton = panel.querySelector('#conv-toggle-btn');
    let composing = false, queued = false, notice = '', noticeUntil = 0, noticeTone = 'info';
    const enhancedMessages = new WeakSet();
    let replyFromComposer = false, focusMoved = false;
    const setAttr = (el, name, value) => {
      if (el && ['aria-label', 'title'].includes(name)) { ui.attr(el, name, value); return; }
      if (el && el.getAttribute(name) !== String(value)) el.setAttribute(name, value);
    };
    const resize = () => {
      input.style.overflowY = 'hidden';
      input.style.height = 'auto';
      const maximum = parseFloat(getComputedStyle(input).maxHeight) || 120;
      const height = Math.min(input.scrollHeight, maximum);
      input.style.height = height + 'px';
      input.style.overflowY = input.scrollHeight > input.clientHeight + 1 ? 'auto' : 'hidden';
    };
    let inputWidth = 0;
    new ResizeObserver(entries => {
      const width = entries[0].contentRect.width;
      if (Math.abs(width - inputWidth) < 1) return;
      inputWidth = width;
      resize();
    }).observe(input);
    const notify = (text, tone = 'info') => {
      notice = text; noticeTone = tone; noticeUntil = Date.now() + 4000;
      refresh();
      setTimeout(refresh, 4100);
    };
    const copyText = content => {
      const clone = content.cloneNode(true);
      clone.querySelectorAll('button, .code-block-head, [aria-hidden="true"]').forEach(el => el.remove());
      clone.querySelectorAll('td, th').forEach(el => el.append('\t'));
      clone.querySelectorAll('br').forEach(el => el.replaceWith('\n'));
      clone.querySelectorAll('p, li, pre, h1, h2, h3, h4, blockquote, tr').forEach(el => el.append('\n'));
      return clone.textContent.trim();
    };
    const copyIcon = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h3"/></svg>';
    const copiedIcon = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="m5 12 4 4L19 6"/></svg>';
    const feedbackIcon = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 15s1-1 4-1 5 2 8 2 4-1 4-1V3s-1 1-4 1-5-2-8-2-4 1-4 1z"/><line x1="4" y1="22" x2="4" y2="15"/></svg>';
    const sendIcon = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M12 19V5m-6 6 6-6 6 6"/></svg>';
    const stopIcon = '<svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>';
    const resumeIcon = '<svg viewBox="0 0 24 24" width="20" height="20" fill="currentColor" aria-hidden="true"><path d="M8 5.5v13l11-6.5z"/></svg>';
    const pauseIcon = '<svg viewBox="0 0 24 24" width="20" height="20" fill="currentColor" aria-hidden="true"><path d="M6 5h4v14H6zm8 0h4v14h-4z"/></svg>';
    const pauseButton = document.createElement('button');
    pauseButton.type = 'button'; pauseButton.className = 'chat-pause-btn';
    pauseButton.hidden = true; pauseButton.innerHTML = stopIcon;
    ui.attr(pauseButton, 'aria-label', "暂停当前任务", {});
    ui.attr(pauseButton, "title", "暂停当前任务", {});
    pauseButton.addEventListener('click', () => ctx.ui.pauseTask?.());
    sendBtn.parentNode.insertBefore(pauseButton, sendBtn);
    const addCopyButtons = () => {
      messages.querySelectorAll('.chat-msg.agent[data-finished="1"]').forEach(message => {
        if (enhancedMessages.has(message)) return;
        const content = message.querySelector('.msg-text');
        if (!content || !content.textContent.trim() || message.querySelector('.chat-copy-reply')) return;
        const button = document.createElement('button');
        button.type = 'button'; button.className = 'chat-copy-reply';
        const resetCopy = () => {
          button.innerHTML = copyIcon;
          ui.attr(button, 'aria-label', "复制这条回复", {}); ui.attr(button, "title", "复制回复", {});
          delete button.dataset.copied;
        };
        resetCopy();
        button.addEventListener('click', async () => {
          button.disabled = true;
          try {
            await navigator.clipboard.writeText(copyText(content));
            button.innerHTML = copiedIcon;
            ui.attr(button, 'aria-label', "已复制回复", {}); ui.attr(button, "title", "已复制", {});
            button.dataset.copied = 'true';
          } catch (_) {
            notify('复制失败，请选中文本复制', 'error');
          } finally {
            button.disabled = false;
            setTimeout(resetCopy, 2000);
          }
        });
        const actionBar = document.createElement('div');
        actionBar.className = 'chat-reply-actions';
        actionBar.appendChild(button);
        const fbBtn = document.createElement('button');
        fbBtn.type = 'button'; fbBtn.className = 'chat-feedback-reply';
        fbBtn.innerHTML = feedbackIcon;
        ui.attr(fbBtn, 'aria-label', "反馈这条回复的问题", {});
        ui.attr(fbBtn, "title", "反馈异常或错误", {});
        fbBtn.addEventListener('click', () => {
          const item = (ctx.state.items || []).find(x => String(x.id) === String(message.dataset.mid));
          const traceId = message.dataset.traceId || item?.trace_id || '';
          ctx.ui.openErrorFeedback?.({
            source: 'chat_reply',
            convId: ctx.state.conv,
            turnId: item?.turn_id || '',
            traceId,
            replyExcerpt: copyText(content).slice(0, 360),
          });
        });
        actionBar.appendChild(fbBtn);
        const itemForTrace = (ctx.state.items || []).find(x => String(x.id) === String(message.dataset.mid));
        const traceId = message.dataset.traceId || itemForTrace?.trace_id || '';
        if (traceId) {
          const traceChip = document.createElement('button');
          traceChip.type = 'button';
          traceChip.className = 'chat-reply-trace-chip';
          traceChip.textContent = 'Trace ' + traceId.slice(0, 8);
          traceChip.title = '点击复制完整 Trace ID: ' + traceId;
          traceChip.addEventListener('click', async () => {
            try {
              await navigator.clipboard.writeText(traceId);
              traceChip.textContent = '已复制';
              setTimeout(() => { if (traceChip.isConnected) traceChip.textContent = 'Trace ' + traceId.slice(0, 8); }, 1400);
            } catch (_) {}
          });
          actionBar.appendChild(traceChip);
        }
        message.appendChild(actionBar);
        enhancedMessages.add(message);
      });
    };
    const ensureErrorFeedbackButtons = () => {
      // Universal invariant: every rendered error note or failed card MUST expose a feedback action.
      messages.querySelectorAll('.chat-msg-err-note, .chat-msg-failed-note').forEach(node => {
        const scope = node.closest('.chat-msg') || node;
        if (scope.querySelector('.chat-feedback-btn')) return;
        const errText = node.dataset?.errMsg || node.textContent?.trim() || '';
        if (node.classList.contains('chat-msg-err-note') && errText === '已停止生成') {
          if (messages.querySelector('.chat-msg-failed-note')) return;
        }
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'chat-feedback-btn chat-err-feedback-inline';
        ui.text(btn, '⚑ 反馈异常', {});
        btn.addEventListener('click', () => {
          const traceId = node.dataset?.traceId
            || scope.dataset?.traceId
            || (scope.querySelector('.chat-msg-trace-tag')?.textContent || '').replace(/^.*Trace\s*/i, '').trim()
            || '';
          const contentEl = scope.querySelector('.msg-text');
          ctx.ui.openErrorFeedback?.({
            source: 'chat_error',
            convId: ctx.state.conv,
            traceId,
            errorCode: node.dataset?.errorCode || '',
            errorMessage: errText.slice(0, 240),
            replyExcerpt: contentEl ? copyText(contentEl).slice(0, 360) : '',
          });
        });
        if (node.classList.contains('chat-msg-err-note') && node.parentNode) {
          let metaBar = node.parentNode.querySelector('.chat-msg-err-meta');
          if (!metaBar) {
            metaBar = document.createElement('div');
            metaBar.className = 'chat-msg-err-meta';
            node.parentNode.appendChild(metaBar);
          }
          metaBar.appendChild(btn);
        } else {
          node.appendChild(btn);
        }
      });
    };
    function refresh() {
      const state = deriveState({ isSending: ctx.state.isSending,
        remoteBusy: Object.keys(ctx.state.remoteRounds || {}).length > 0,
        approvalBusy: ctx.state.approvalBusy,
        pausedTask: ctx.ui.currentPausedTask?.(), pausing: ctx.state.stoppedByUser,
        resuming: ctx.ui.isResumingTask?.(),
        canSteer: ctx.state.steeringReady, steeringSubmitting: ctx.state.steeringSubmitting,
        hasContent: !!input.value.trim() || (ctx.state.pendingImages || []).length > 0 });
      if (sendBtn.disabled !== state.disabled) sendBtn.disabled = state.disabled;
      const action = state.phase === 'sending' ? '暂停任务' : state.phase === 'pausing' ? '正在暂停任务'
        : state.phase === 'paused' ? '继续任务' : state.phase === 'resuming' ? '正在继续任务'
        : state.phase === 'steering' ? '发送补充要求'
        : state.phase === 'steering_sync' ? '正在确认补充要求' : '发送消息';
      setAttr(sendBtn, 'aria-label', action);
      setAttr(sendBtn, 'title', action);
      setAttr(input, 'aria-busy', !!ctx.state.isSending);
      input.disabled = !!ctx.state.isSending && (!ctx.state.steeringReady || !!ctx.state.stoppedByUser);
      pauseButton.hidden = state.phase !== 'steering';
      if (sendBtn.dataset.phase !== state.phase || !sendBtn.querySelector('svg')) {
        sendBtn.innerHTML = state.phase === 'sending' ? stopIcon : state.phase === 'paused' ? resumeIcon
          : state.phase === 'pausing' ? pauseIcon : sendIcon;
        sendBtn.dataset.phase = state.phase;
      }
      imageButton.disabled = !['ready', 'paused'].includes(state.phase);
      const showNotice = Date.now() < noticeUntil;
      const statusText = showNotice ? notice : state.status;
      ui.text(status, statusText);
      setAttr(status, 'data-phase', showNotice ? noticeTone : state.phase);
      setAttr(status, 'data-visible', !!statusText && (showNotice || ['remote', 'approval', 'steering_sync'].includes(state.phase)));
      setAttr(listButton, 'aria-expanded', panel.classList.contains('conv-open'));
      if (empty) {
        if (!messages.contains(empty)) messages.prepend(empty);
        empty.hidden = !!messages.querySelector('.chat-msg') || !!ctx.state.isSending
          || !!(askBox && askBox.classList.contains('active'));
      }
      // Only the short state announcement is live; streamed paragraphs are not repeated.
      setAttr(askBox, 'aria-busy', askBox && (askBox.dataset.askState === 'pending' || !!ctx.state.approvalBusy));
      const heading = askBox && askBox.querySelector('.chat-card-heading');
      if (heading) {
        const titles = { ok: '已确认', unknown: '结果待核实', expired: '已过期', cancel: '已取消',
          amend: '已修改要求', cancelling: '正在撤销', used: '确认卡已使用', dismiss: '卡片已收起' };
        const title = titles[askBox.dataset.result]
          || (askBox.dataset.askState === 'pending' ? '正在确认' : '需要你的确认');
        ui.text(heading, title);
      }
      ctx.ui.refreshTaskStatus?.();
      ui.localize(panel);
      addCopyButtons();
      ensureErrorFeedbackButtons();
    }
    const schedule = () => {
      if (queued) return;
      queued = true;
      requestAnimationFrame(() => { queued = false; refresh(); });
    };
    input.addEventListener('input', () => { resize(); refresh(); });
    input.addEventListener('compositionstart', () => { composing = true; });
    input.addEventListener('compositionend', () => { composing = false; resize(); refresh(); });
    input.addEventListener('keydown', e => {
      if (composing || !shouldSubmit(e)) return;
      e.preventDefault();
      if ((!ctx.state.isSending || sendBtn.dataset.phase === 'steering') && !sendBtn.disabled) sendBtn.click();
    });
    panel.addEventListener('click', e => {
      const starter = e.target.closest('[data-chat-prompt]');
      if (!starter || input.disabled) return;
      if (input.value.trim()) { notify('输入框里已有草稿，请先发送或清空'); return; }
      input.value = starter.dataset.chatPrompt;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.focus({ preventScroll: true });
      const slot = input.value.match(/…{1,2}/);
      if (slot) input.setSelectionRange(slot.index, slot.index + slot[0].length);
    });
    // Returning focus is optional; closing the panel or using the page wins.
    ctx.ui.beginReply = () => {
      noticeUntil = 0;
      replyFromComposer = document.activeElement === input || document.activeElement === sendBtn;
      focusMoved = false;
    };
    const trackFocus = e => {
      if (ctx.state.isSending && !panel.contains(e.target)) focusMoved = true;
    };
    document.addEventListener('focusin', trackFocus);
    document.addEventListener('pointerdown', trackFocus);
    ctx.ui.restoreInputFocus = () => {
      const active = document.activeElement;
      if (replyFromComposer && !focusMoved && panel.classList.contains('active')
          && (active === document.body || active === input || active === sendBtn)) {
        input.focus({ preventScroll: true });
      }
      resize(); refresh();
    };
    ctx.ui.resizeInput = () => { resize(); refresh(); };
    ctx.ui.refreshComposer = refresh;
    const syncLanguage = () => { resize(); refresh(); };
    g.addEventListener('saudade:locale-change', syncLanguage);
    g.addEventListener('storage', event => {
      if (event.key === 'saudade.locale' || event.key === null) syncLanguage();
    });
    ctx.ui.notify = notify;
    const observer = new MutationObserver(schedule);
    observer.observe(messages, { childList: true, subtree: true, attributes: true,
      attributeFilter: ['data-finished', 'data-ask-state', 'data-result', 'class'] });
    observer.observe(sendBtn, { attributes: true, attributeFilter: ['disabled', 'class'] });
    observer.observe(panel, { attributes: true, attributeFilter: ['class'] });
    observer.observe(panel.querySelector('#chat-img-preview'), { childList: true });
    syncLanguage();
  };
  function initReaderLayout(panel, windowUI) {
    if (!windowUI) return;
    const wide = window.matchMedia('(min-width: 1320px)');
    let snapshot = null, lastAutoArticle = '';
    const sync = () => {
      const article = document.documentElement.dataset.readerArticle;
      if (article && wide.matches) {
        if (!snapshot) {
          windowUI.settle();
          snapshot = {parent: panel.parentNode, style: panel.style.cssText,
            mode: windowUI.mode(), geometry: windowUI.snapshot(), active: panel.classList.contains('active'), detached: panel.dataset.detached};
          windowUI.setMode('expanded');
          windowUI.settle();
          panel.dataset.readerDocked = 'true';
          // The mascot is transformed; a viewport dock must live outside that containing block.
          document.body.appendChild(panel);
          Object.assign(panel.style, {position: 'fixed', left: 'var(--reader-edge, 24px)',
            top: 'var(--reader-top, 100px)', right: 'auto', bottom: 'auto',
            width: 'var(--reader-chat-width, clamp(300px, 23vw, 420px))',
            height: 'calc(100dvh - var(--reader-top, 100px) - 20px)',
            maxWidth: 'calc(100vw - 32px)', maxHeight: 'calc(100dvh - 32px)', transform: 'none'});
          panel.classList.add('active');
          const initial = panel.getBoundingClientRect();
          Object.assign(panel.style, {left: initial.left + 'px', top: initial.top + 'px',
            width: initial.width + 'px', height: initial.height + 'px'});
          panel.dataset.detached = 'true';
          windowUI.adoptGeometry();
        }
        if (lastAutoArticle !== article) {
          panel.classList.add('active');
          lastAutoArticle = article;
        }
      } else if (snapshot) {
        const previous = snapshot;
        snapshot = null;
        delete panel.dataset.readerDocked;
        windowUI.setMode(previous.mode);
        previous.parent.appendChild(panel);
        panel.style.cssText = previous.style;
        windowUI.restoreGeometry(previous.geometry);
        if (previous.detached === undefined) delete panel.dataset.detached;
        else panel.dataset.detached = previous.detached;
        panel.classList.toggle('active', previous.active);
      }
      if (!article) lastAutoArticle = '';
    };
    panel.querySelector('#chat-close')?.addEventListener('click', () => {
      if (snapshot) snapshot.active = false;
    });
    window.addEventListener('reader-layout-change', sync);
    wide.addEventListener('change', sync);
    sync();
  }
  // Keep the conversation mounted: minimizing must preserve drafts and live replies.
  function initWindow(panel, onLayoutChange) {
    const minimize = panel.querySelector('#chat-minimize');
    const restore = panel.querySelector('#chat-restore');
    const header = panel.querySelector('.chat-header');
    if (!minimize || !restore || !header) return;
    const home = panel.parentNode;
    let expandedHeight = '', expandedSize = 0, dockStyle = '', drag = null, dragged = false;
    let transitionTimer, windowAnimation;
    const mode = () => panel.dataset.windowMode || 'expanded';
    const cancelTransition = (settle = false) => {
      const pending = panel.dataset.windowTransition;
      clearTimeout(transitionTimer);
      windowAnimation?.cancel();
      windowAnimation = null;
      delete panel.dataset.windowTransition;
      if (settle && pending && mode() === 'expanded') panel.style.height = expandedHeight;
      // Removing the transition must settle layout before its dimensions become a snapshot.
      if (pending) void panel.offsetHeight;
    };
    const fit = () => {
      if (!panel.classList.contains('active') || mode() === 'docked' || panel.dataset.windowTransition) return;
      const rect = panel.getBoundingClientRect();
      const left = Math.max(8, Math.min(rect.left, innerWidth - rect.width - 8));
      const top = Math.max(8, Math.min(rect.top, innerHeight - rect.height - 8));
      // A fitting axis keeps its original bottom/right anchor across route and viewport changes.
      if (Math.abs(left - rect.left) > 0.5) {
        panel.style.left = panel.offsetLeft + left - rect.left + 'px';
        panel.style.right = 'auto';
      }
      if (Math.abs(top - rect.top) > 0.5) {
        panel.style.top = panel.offsetTop + top - rect.top + 'px';
        panel.style.bottom = 'auto';
      }
    };
    const setMode = next => {
      const previous = mode();
      if (next === previous) return;
      const before = panel.getBoundingClientRect();
      const returnFocus = panel.contains(document.activeElement);
      cancelTransition(true);
      if (previous === 'docked') {
        (panel.dataset.readerDocked ? document.body : home).appendChild(panel);
        panel.style.cssText = dockStyle;
      }
      if (previous === 'expanded') {
        expandedHeight = panel.style.height;
        expandedSize = panel.offsetHeight;
        // Anchor the top edge before shrinking a panel originally anchored to its bottom.
        panel.style.top = panel.offsetTop + 'px';
        panel.style.bottom = 'auto';
        panel.style.height = expandedSize + 'px';
        panel.dataset.detached = 'true';
      }
      if (next === 'docked') {
        dockStyle = panel.style.cssText;
        document.body.appendChild(panel);
      }
      // Prepare transition before updating height so collapsing/expanding animates smoothly without a 1-frame snap.
      const animateHeight = next !== 'docked' && previous !== 'docked';
      if (animateHeight) {
        panel.dataset.windowTransition = 'true';
        void panel.offsetHeight;
      }
      if (previous === 'collapsed' && next === 'expanded' && expandedSize > 0) {
        const curTop = panel.getBoundingClientRect().top;
        if (curTop + expandedSize > innerHeight - 8) {
          const clampedTop = Math.max(8, innerHeight - expandedSize - 8);
          panel.style.top = panel.offsetTop + (clampedTop - curTop) + 'px';
          panel.style.bottom = 'auto';
        }
      }
      panel.dataset.windowMode = next;
      const collapsed = next !== 'expanded';
      Array.from(panel.children).forEach(child => {
        if (child !== header && !child.classList.contains('chat-drag-bar-t')) child.inert = collapsed;
      });
      restore.hidden = false;
      ui.attr(restore, 'aria-label', (collapsed ? "展开对话" : "收起为顶部栏"), (collapsed ? {} : {}));
      restore.setAttribute('aria-expanded', String(!collapsed));
      ui.attr(restore, "title", (collapsed ? "单击展开，拖动移动" : "单击收起为顶部栏，拖动移动"), (collapsed ? {} : {}));
      ui.text(restore, (collapsed ? "展开对话" : "收起对话"), (collapsed ? {} : {}));
      minimize.hidden = next === 'docked';
      ui.attr(header, "title", (collapsed ? "单击展开，拖动移动" : ""), (collapsed ? {} : {}));
      panel.style.height = collapsed ? '36px' : expandedSize + 'px';
      if ((next === 'docked' || previous === 'docked')
          && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
        const after = panel.getBoundingClientRect();
        const base = next === 'docked' ? 'translateX(-50%) ' : '';
        windowAnimation = panel.animate([
          { transform: `${base}translate(${before.left - after.left}px, ${before.top - after.top}px) scale(${before.width / after.width}, ${before.height / after.height})`, transformOrigin: 'top left' },
          { transform: base || 'none', transformOrigin: 'top left' },
        ], { duration: 360, easing: 'cubic-bezier(.22, 1, .36, 1)' });
      }
      // CSS transitions only during a state change, never while following a pointer.
      panel.dataset.windowTransition = 'true';
      if (onLayoutChange) requestAnimationFrame(onLayoutChange);
      transitionTimer = setTimeout(() => {
        windowAnimation?.cancel();
        windowAnimation = null;
        delete panel.dataset.windowTransition;
        if (mode() === 'expanded') panel.style.height = expandedHeight;
        fit();
        if (onLayoutChange) onLayoutChange();
      }, 380);
      if (returnFocus) restore.focus({ preventScroll: true });
    };
    minimize.addEventListener('click', () => setMode('docked'));
    restore.addEventListener('click', () => { if (!dragged) setMode(mode() === 'expanded' ? 'collapsed' : 'expanded'); });
    panel.addEventListener('click', e => {
      if (!dragged && !e.target.closest('button') && e.target.closest('.chat-header, .chat-drag-bar-t'))
        setMode(mode() === 'expanded' ? 'collapsed' : 'expanded');
    });
    panel.addEventListener('pointerdown', e => {
      if (mode() === 'docked' || e.button !== 0 || e.target.closest('#chat-minimize, #chat-close, .chat-header-tasks')
          || !e.target.closest('.chat-header, .chat-drag-bar-t')) return;
      e.preventDefault(); e.stopPropagation();
      cancelTransition(true);
      dragged = false;
      panel.dataset.detached = 'true';
      // Capture on the pressed control so a tap still synthesizes its button click.
      const capture = e.target;
      drag = { x: e.clientX, y: e.clientY, left: panel.offsetLeft, top: panel.offsetTop, id: e.pointerId, capture };
      capture.setPointerCapture(e.pointerId);
    });
    panel.addEventListener('pointermove', e => {
      if (!drag || drag.id !== e.pointerId) return;
      const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
      if (Math.hypot(dx, dy) > 5) dragged = true;
      if (!dragged) return;
      panel.style.left = drag.left + dx + 'px';
      panel.style.top = drag.top + dy + 'px';
      panel.style.right = panel.style.bottom = 'auto';
    });
    const endDrag = e => {
      if (!drag || drag.id !== e.pointerId) return;
      if (drag.capture.hasPointerCapture(e.pointerId)) drag.capture.releasePointerCapture(e.pointerId);
      drag = null; fit();
      // The synthesized click after a drag must not reopen the conversation.
      setTimeout(() => { dragged = false; }, 0);
    };
    panel.addEventListener('pointerup', endDrag);
    panel.addEventListener('pointercancel', endDrag);
    window.addEventListener('resize', fit);
    return { setMode, mode, settle: () => cancelTransition(true),
      snapshot: () => ({expandedHeight, expandedSize, dockStyle}),
      adoptGeometry: () => {
        cancelTransition();
        expandedHeight = panel.style.height;
        expandedSize = panel.offsetHeight;
      },
      restoreGeometry: saved => { cancelTransition(); ({expandedHeight, expandedSize, dockStyle} = saved); },
    };
  }
  g.__waifuChatUI = { init, deriveState, shouldSubmit };
})(typeof window !== 'undefined' ? window : globalThis);
