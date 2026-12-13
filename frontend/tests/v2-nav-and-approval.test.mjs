import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createCommandDispatcher } from '../src/chat/commands.js';
import { readPageExcerpt } from '../src/chat/support-feedback.js';
import '../public/live2d-widgets/chat-confirmation-content.js';
import '../public/live2d-widgets/chat-approval.js';

function createFakeDom(origin = 'https://saudade.site') {
  class FakeNode {
    constructor(tagName) {
      this.tagName = String(tagName || 'div').toUpperCase();
      this.children = [];
      this.parentNode = null;
      this.dataset = {};
      this.attributes = {};
      this.textContent = '';
      this._classSet = new Set();
      this._listeners = new Map();
      this.classList = {
        add: (...names) => names.forEach((n) => this._classSet.add(n)),
        remove: (...names) => names.forEach((n) => this._classSet.delete(n)),
        contains: (name) => this._classSet.has(name),
      };
    }

    set className(val) {
      this._classSet = new Set(String(val || '').split(/\s+/).filter(Boolean));
    }

    get className() {
      return [...this._classSet].join(' ');
    }

    get isConnected() {
      let cur = this;
      while (cur.parentNode) cur = cur.parentNode;
      return cur === rootDoc;
    }

    get childElementCount() {
      return this.children.length;
    }

    get lastElementChild() {
      return this.children[this.children.length - 1] || null;
    }

    get previousSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx > 0 ? this.parentNode.children[idx - 1] : null;
    }

    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 && idx < this.parentNode.children.length - 1
        ? this.parentNode.children[idx + 1]
        : null;
    }

    appendChild(child) {
      if (child.parentNode) {
        const oldIdx = child.parentNode.children.indexOf(child);
        if (oldIdx >= 0) child.parentNode.children.splice(oldIdx, 1);
      }
      child.parentNode = this;
      this.children.push(child);
      return child;
    }

    append(...nodes) {
      nodes.forEach((n) => this.appendChild(n));
    }

    insertBefore(child, ref) {
      if (!ref) return this.appendChild(child);
      if (child.parentNode) {
        const oldIdx = child.parentNode.children.indexOf(child);
        if (oldIdx >= 0) child.parentNode.children.splice(oldIdx, 1);
      }
      const idx = this.children.indexOf(ref);
      child.parentNode = this;
      if (idx < 0) this.children.push(child);
      else this.children.splice(idx, 0, child);
      return child;
    }

    replaceChildren(...nodes) {
      this.children.forEach((c) => {
        c.parentNode = null;
      });
      this.children = [];
      this.append(...nodes);
    }

    set innerHTML(html) {
      if (html === '') this.replaceChildren();
      this._innerHTML = html;
    }

    setAttribute(k, v) {
      this.attributes[k] = String(v);
    }

    getAttribute(k) {
      return this.attributes[k] ?? null;
    }

    addEventListener(type, fn) {
      this._listeners.set(type, fn);
    }

    contains(node) {
      if (node === this) return true;
      return this.children.some((c) => c.contains(node));
    }

    _matches(sel) {
      if (sel === '.chat-msg.agent') {
        return this._classSet.has('chat-msg') && this._classSet.has('agent');
      }
      if (sel === '.chat-approval-result') {
        return this._classSet.has('chat-approval-result');
      }
      if (sel === 'button[data-ask-value]') {
        return this.tagName === 'BUTTON' && 'data-ask-value' in this.attributes;
      }
      return this.tagName.toLowerCase() === sel.toLowerCase();
    }

    querySelectorAll(sel) {
      const out = [];
      const walk = (n) => {
        for (const c of n.children) {
          if (c._matches(sel)) out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
    }

    querySelector(sel) {
      return this.querySelectorAll(sel)[0] || null;
    }
  }

  const rootDoc = new FakeNode('document');
  const doc = {
    createElement: (tag) => new FakeNode(tag),
  };
  return { rootDoc, doc, FakeNode, origin };
}

test('commands dispatcher accepts real saudade.site routes, handles /device-console/ full nav, and blocks invalid paths', () => {
  const prevWin = globalThis.window;
  const prevSession = globalThis.sessionStorage;
  const spaCalls = [];
  const store = new Map();
  let hrefValue = 'https://saudade.site/';

  globalThis.window = {
    location: {
      origin: 'https://saudade.site',
      host: 'saudade.site',
      get href() {
        return hrefValue;
      },
      set href(v) {
        hrefValue = v;
      },
    },
    __spaNavigate: (url) => {
      const pathname = new URL(url).pathname;
      if (/^\/device-console\/?$/.test(pathname)) return false;
      spaCalls.push(pathname);
      return true;
    },
  };
  globalThis.sessionStorage = {
    setItem: (k, v) => store.set(k, String(v)),
    getItem: (k) => store.get(k) ?? null,
  };

  try {
    const { applyCmd, execAgentCommands } = createCommandDispatcher({
      browserActions: null,
      roundConvId: 1,
      msg: 'nav',
      processFrom: () => null,
      appearance: {
        markVisitorChoice: () => {},
        applyDarkMode: () => {},
        toggleEffect: () => {},
      },
      navConfirm: null,
    });

    for (const validPath of [
      '/',
      '/about',
      '/talk',
      '/times',
      '/guestbook',
      '/login',
      '/article/42',
      '/category/3',
      '/dashboard/analytics',
    ]) {
      const cmd = { kind: 'navigate', url: validPath };
      assert.equal(applyCmd(cmd, null, false), true, `${validPath} should navigate immediately via SPA`);
    }
    assert.deepEqual(spaCalls, [
      '/',
      '/about',
      '/talk',
      '/times',
      '/guestbook',
      '/login',
      '/article/42',
      '/category/3',
      '/dashboard/analytics',
    ]);

    const iotCmd = { kind: 'navigate', url: '/device-console/' };
    assert.equal(applyCmd(iotCmd, null, false), false, '/device-console/ defers while streaming');
    execAgentCommands([iotCmd], null);
    assert.equal(hrefValue, 'https://saudade.site/device-console/');
    assert.equal(store.get('chat_open'), '1');

    const skipNotes = [];
    const span = {
      insertAdjacentHTML: (_pos, html) => skipNotes.push(html),
    };
    const spaCountBefore = spaCalls.length;
    const hrefBefore = hrefValue;
    for (const badPath of ['/iot', '/admin/dashboard', '/articles', '/archive', 'https://evil.example/about']) {
      assert.equal(applyCmd({ kind: 'navigate', url: badPath }, span, true), true);
    }
    assert.equal(spaCalls.length, spaCountBefore);
    assert.equal(hrefValue, hrefBefore);
    assert.equal(skipNotes.length, 5);
  } finally {
    globalThis.window = prevWin;
    globalThis.sessionStorage = prevSession;
  }
});

test('v2 approval card renders clean Chinese fields and stays anchored before resumed reply', () => {
  const { rootDoc, doc, FakeNode } = createFakeDom();
  const prevWin = globalThis.window;
  const prevDoc = globalThis.document;
  const prevPerf = globalThis.performance;
  const prevLS = globalThis.localStorage;
  const prevAtob = globalThis.atob;
  const prevAddEvt = globalThis.addEventListener;

  const ls = new Map();
  const tokenPayload = Buffer.from(JSON.stringify({ sub: '1' })).toString('base64url');
  ls.set('tokenKey', `hdr.${tokenPayload}.sig`);

  globalThis.document = doc;
  globalThis.window = {
    location: { href: 'https://saudade.site/' },
    __waifuConfirmationContent: globalThis.__waifuConfirmationContent,
  };
  globalThis.performance = { now: () => 1000 };
  globalThis.localStorage = {
    getItem: (k) => ls.get(k) ?? null,
    setItem: (k, v) => ls.set(k, String(v)),
    removeItem: (k) => ls.delete(k),
    [Symbol.iterator]: () => ls.keys(),
  };
  globalThis.atob = (s) => Buffer.from(s, 'base64').toString('binary');
  globalThis.addEventListener = () => {};

  try {
    const messages = new FakeNode('div');
    const askBox = new FakeNode('div');
    const askQuestion = new FakeNode('div');
    const askBtns = new FakeNode('div');
    const askOther = new FakeNode('div');
    const askOtherInput = new FakeNode('input');
    rootDoc.append(messages, askBox);
    askBox.append(askQuestion, askBtns, askOther, askOtherInput);

    const ctx = {
      dom: { messages, askBox, askQuestion, askBtns, askOther, askOtherInput },
      render: { applyMsg: () => {} },
      state: {
        conv: 12331,
        items: [],
        activeRound: { turnId: 'turn-1', taskId: 'r1' },
        pendingAsk: null,
        confirmRound: null,
        isSending: false,
        remoteRounds: {},
        approvalBusy: false,
      },
    };
    const engine = { scrollToBottom: () => {} };
    const approval = globalThis.__waifuApproval(ctx, engine);

    // Turn 1: anchor bubble created with roundId even before any text streams
    const div1 = new FakeNode('div');
    div1.className = 'chat-msg agent chat-approval-anchor';
    div1.dataset.mid = 'r1';
    messages.appendChild(div1);

    const askCard = {
      id: 'v2-c1',
      token: 'hitl-v2',
      v2: true,
      anchor_id: 'r1',
      anchor_turn_id: 'turn-1',
      q: '请确认：公开发布文章',
      opts: [
        { value: 'yes', label: '确认执行' },
        { value: 'no', label: '取消操作' },
      ],
      details: {
        fields: [
          { label: '操作', value: '公开发布文章' },
          { label: '文章编号', value: '#62、#19、#54（共 3 篇）' },
          { label: '影响说明', value: '发布后所有访客均可阅读，并同步检索索引' },
        ],
      },
    };

    assert.equal(approval.receive(askCard, 12331, div1), true);
    approval.syncAsk();

    // Verify clean Chinese labels & zero raw Python call dumps in #chat-ask
    const dts = askQuestion.querySelectorAll('dt').map((n) => n.textContent);
    const dds = askQuestion.querySelectorAll('dd').map((n) => n.textContent);
    assert.deepEqual(dts, ['操作', '文章编号', '影响说明']);
    assert.equal(dds[0], '公开发布文章');
    assert.ok(!dds.join(' ').includes('admin_manage_article('));

    // Turn 2: after confirmation, agent replies in a new bubble AFTER div1
    const div2 = new FakeNode('div');
    div2.className = 'chat-msg agent';
    div2.dataset.mid = 'r2';
    ctx.state.items.push({ id: 'r2', type: 'agent', text: '已公开发布文章！', turn_id: 'turn-1' });
    messages.appendChild(div2);

    approval.askSettle('已确认，结果见后续回复', undefined, 'ok', askCard);

    // Confirmed <details> MUST stay in div1 (BEFORE div2), NOT jump to bottom of div2
    assert.equal(div1.querySelectorAll('.chat-approval-result').length, 1);
    assert.equal(div2.querySelectorAll('.chat-approval-result').length, 0);
    assert.ok(messages.children.indexOf(div1) < messages.children.indexOf(div2));
  } finally {
    globalThis.window = prevWin;
    globalThis.document = prevDoc;
    globalThis.performance = prevPerf;
    globalThis.localStorage = prevLS;
    globalThis.atob = prevAtob;
    globalThis.addEventListener = prevAddEvt;
  }
});

test('v2 commands: /support route allowed, support_feedback defers until bubble finalized, and page excerpt skips chat widget', () => {
  const { doc, FakeNode } = createFakeDom();
  const prevWin = globalThis.window;
  const prevDoc = globalThis.document;
  const navigated = [];
  globalThis.window = {
    location: { origin: 'https://saudade.site', host: 'saudade.site', href: 'https://saudade.site/' },
    __spaNavigate: (url) => { navigated.push(url); return true; },
  };
  globalThis.document = doc;
  try {
    const dispatcher = createCommandDispatcher({
      appearance: { markVisitorChoice() {}, applyDarkMode() {}, toggleEffect() {} },
    });
    const navCmd = { kind: 'navigate', url: '/support' };
    assert.equal(dispatcher.applyCmd(navCmd, null, false), true);
    assert.deepEqual(navigated, ['https://saudade.site/support']);

    const bubble = new FakeNode('span');
    // FakeNode needs classList.toggle for mountSupportFeedbackCard
    const origCreate = doc.createElement.bind(doc);
    doc.createElement = (tag) => {
      const el = origCreate(tag);
      el.classList.toggle = (name, force) => {
        if (force) el._classSet.add(name);
        else el._classSet.delete(name);
      };
      return el;
    };
    const fbCmd = { kind: 'support_feedback', case_id: 9, subject: '额度答疑' };
    assert.equal(dispatcher.applyCmd(fbCmd, bubble, false), false);
    assert.equal(bubble.children.length, 0);
    assert.equal(dispatcher.applyCmd(fbCmd, bubble, true), true);
    assert.equal(bubble.children.length, 1);
    assert.equal(bubble.children[0].className, 'chat-support-card');

    // Verify readPageExcerpt skips #waifu-chat and compacts whitespace
    const fakeDoc = {
      body: {
        cloneNode() {
          return {
            querySelectorAll() { return [{ remove() {} }]; },
            textContent: '  常见问题  \n\n  额度用完怎么办  ',
          };
        },
      },
      querySelector() { return null; },
    };
    assert.equal(readPageExcerpt(fakeDoc), '常见问题\n额度用完怎么办');
  } finally {
    globalThis.window = prevWin;
    globalThis.document = prevDoc;
  }
});
