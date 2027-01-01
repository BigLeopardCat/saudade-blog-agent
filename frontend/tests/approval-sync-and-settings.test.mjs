import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const approvalSource = fs.readFileSync(
  path.resolve(__dirname, '../public/live2d-widgets/chat-approval.js'),
  'utf8',
);

function makeElement(tag = 'div') {
  const classes = new Set();
  const children = [];
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    tagName: tag.toUpperCase(),
    dataset: {},
    style: {},
    value: '',
    disabled: false,
    hidden: false,
    children,
    parentNode: null,
    textContent: '',
    get innerHTML() { return ''; },
    set innerHTML(_v) { children.length = 0; },
    get childElementCount() { return children.length; },
    get lastElementChild() { return children[children.length - 1] || null; },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 ? this.parentNode.children[idx + 1] || null : null;
    },
    get previousSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx > 0 ? this.parentNode.children[idx - 1] || null : null;
    },
    classList: {
      add: (...c) => c.forEach(x => classes.add(x)),
      remove: (...c) => c.forEach(x => classes.delete(x)),
      contains: (c) => classes.has(c),
    },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: (k) => attrs.get(k) ?? null,
    appendChild(child) {
      if (child.parentNode) {
        const i = child.parentNode.children.indexOf(child);
        if (i >= 0) child.parentNode.children.splice(i, 1);
      }
      child.parentNode = this;
      children.push(child);
      return child;
    },
    append(...nodes) {
      nodes.forEach(n => this.appendChild(n));
    },
    insertBefore(child, ref) {
      if (child.parentNode) {
        const i = child.parentNode.children.indexOf(child);
        if (i >= 0) child.parentNode.children.splice(i, 1);
      }
      child.parentNode = this;
      const idx = ref ? children.indexOf(ref) : -1;
      if (idx >= 0) children.splice(idx, 0, child);
      else children.push(child);
      return child;
    },
    replaceChildren(...nodes) {
      children.forEach(c => { c.parentNode = null; });
      children.length = 0;
      nodes.forEach(n => this.appendChild(n));
    },
    contains(node) {
      return children.includes(node);
    },
    querySelector(sel) {
      return this.querySelectorAll(sel)[0] || null;
    },
    querySelectorAll(sel) {
      const out = [];
      const walk = (node) => {
        for (const c of node.children || []) {
          if (sel === 'button[data-ask-value]' && c.tagName === 'BUTTON' && c.getAttribute('data-ask-value')) out.push(c);
          else if (sel === '.chat-msg.agent' && c.classList.contains('chat-msg') && c.classList.contains('agent')) out.push(c);
          else if (sel === '.chat-approval-result' && c.classList.contains('chat-approval-result')) out.push(c);
          else if (sel === 'summary' && c.tagName === 'SUMMARY') out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
  };
  return el;
}

function makeTabHarness(windowId, sharedStorage, fetchLog) {
  const winListeners = new Map();
  const broadcasted = [];
  const token = 'eyJhbGciOiJIUzI1NiJ9.' + Buffer.from(JSON.stringify({ sub: '1' })).toString('base64url') + '.sig';
  sharedStorage.set('tokenKey', token);
  const localStorage = {
    getItem: (k) => sharedStorage.has(k) ? sharedStorage.get(k) : null,
    setItem: (k, v) => sharedStorage.set(k, String(v)),
    removeItem: (k) => sharedStorage.delete(k),
  };
  const messages = makeElement('div');
  const askBox = makeElement('div');
  const askQuestion = makeElement('div');
  const askBtns = makeElement('div');
  const ctx = {
    dom: { messages, askBox, askQuestion, askBtns, askOther: null, askOtherInput: null },
    render: { applyMsg: () => {} },
    state: { conv: 12336, items: [], isSending: false, confirmRound: null, approvalBusy: false, pendingAsk: null, remoteRounds: {} },
  };
  const engine = {
    windowId,
    scrollToBottom: () => {},
    broadcast: (msg) => broadcasted.push(msg),
  };
  const sandbox = {
    localStorage,
    atob: (s) => Buffer.from(s, 'base64').toString('binary'),
    performance: { now: () => Date.now() },
    AbortSignal: { timeout: () => undefined },
    location: { href: 'https://saudade.site/' },
    document: { createElement: (tag) => makeElement(tag) },
    setTimeout,
    clearTimeout,
    fetch: async (url) => {
      fetchLog.push({ windowId, url: String(url) });
      return { ok: true, json: async () => ({ status: 'interrupted' }) };
    },
    addEventListener: (type, fn) => {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.runInNewContext(approvalSource, sandbox);
  const approval = sandbox.__waifuApproval(ctx, engine);
  return { ctx, askBox, approval, broadcasted, winListeners };
}

test('multi-tab v2 approval sync broadcasts show/busy/settle without legacy v1 ping-pong', async () => {
  const sharedStorage = new Map();
  const fetchLog = [];
  const tabA = makeTabHarness('tabA', sharedStorage, fetchLog);
  const tabB = makeTabHarness('tabB', sharedStorage, fetchLog);

  const askCard = {
    id: 'v2-prop_abc',
    token: 'prop_abc',
    v2: true,
    run_id: 'run_12345',
    proposal_id: 'prop_abc',
    q: '确认删除 48 条通知？',
    opts: [
      { value: 'yes', label: '确认执行' },
      { value: 'yes_session', label: '确认且本会话免问' },
      { value: 'no', label: '取消操作' },
    ],
  };

  // Tab A receives and shows the confirmation card -> broadcasts ask_show.
  assert.equal(tabA.approval.receive(askCard, 12336, null), true);
  tabA.approval.syncAsk();
  assert.equal(tabA.askBox.classList.contains('active'), true);
  const showMsg = tabA.broadcasted.find(m => m.t === 'ask_show');
  assert.ok(showMsg, 'Tab A should broadcast ask_show');

  // Tab B applies ask_show -> shows the same card without writing back or hitting legacy API.
  tabB.approval.handleBroadcast(showMsg);
  assert.equal(tabB.askBox.classList.contains('active'), true);
  assert.equal(tabB.ctx.state.pendingAsk?.id, 'v2-prop_abc');
  assert.equal(fetchLog.length, 0);

  // Tab A clicks confirm -> marks pending & broadcasts ask_busy -> Tab B locks card immediately.
  tabA.approval.askSettle('确认中…', 'pending', undefined, tabA.ctx.state.pendingAsk);
  const busyMsg = tabA.broadcasted.find(m => m.t === 'ask_busy');
  assert.ok(busyMsg, 'Tab A should broadcast ask_busy');
  tabB.approval.handleBroadcast(busyMsg);
  assert.equal(tabB.ctx.state.pendingAsk, null);
  assert.equal(tabB.askBox.dataset.askState, 'pending');

  // Tab A finishes and settles -> broadcasts ask_settle -> Tab B closes card immediately.
  tabA.approval.askSettle('已确认，结果见后续回复', 'settled', 'ok', askCard);
  const settleMsg = tabA.broadcasted.find(m => m.t === 'ask_settle');
  assert.ok(settleMsg, 'Tab A should broadcast ask_settle');
  tabB.approval.handleBroadcast(settleMsg);
  assert.equal(tabB.askBox.classList.contains('active'), false);

  // Subsequent storage event on Tab B must NOT call retired legacy /api/chat/task/confirmation!
  for (const fn of tabB.winListeners.get('storage') || []) {
    fn({ key: 'saudade-chat-approvals:1:12336' });
  }
  await new Promise(r => setTimeout(r, 20));
  assert.equal(
    fetchLog.filter(item => item.url.includes('/api/chat/task/confirmation')).length,
    0,
    'v2 conversation must never fall back to legacy /api/chat/task/confirmation',
  );
});
