import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
import assert from 'node:assert/strict';

const source = readFileSync(new URL('../public/live2d-widgets/chat-render.js', import.meta.url), 'utf8');

function createFakeDom(anchors = []) {
  const created = [];
  const makeNode = (tag) => {
    const node = {
      tagName: tag.toUpperCase(),
      className: '',
      textContent: '',
      dataset: {},
      attrs: {},
      children: [],
      parentNode: null,
      setAttribute(k, v) { this.attrs[k] = String(v); },
      getAttribute(k) { return this.attrs[k] ?? null; },
      appendChild(child) {
        child.parentNode = this;
        this.children.push(child);
        return child;
      },
      removeChild(child) {
        this.children = this.children.filter((c) => c !== child);
        child.parentNode = null;
      },
      querySelector(sel) {
        if (sel === '.chat-citations') {
          return this.children.find((c) => c.className === 'chat-citations') || null;
        }
        return null;
      },
      querySelectorAll(sel) {
        if (sel === 'a[href]') return anchors;
        return [];
      },
    };
    created.push(node);
    return node;
  };
  return {
    document: { createElement: makeNode },
    makeContainer: () => makeNode('span'),
    makeAnchor: (href, text) => ({
      href,
      textContent: text,
      getAttribute: (k) => (k === 'href' ? href : null),
      closest: () => null,
    }),
  };
}

function loadRender(dom, hostMarkdown = (t) => `<p>${t}</p>`) {
  const window = {
    location: { origin: 'https://blog.example.com' },
    __chatRenderMarkdown: hostMarkdown,
  };
  const ctx = { core: { COMMAND_RE: /^COMMAND:/ } };
  vm.runInNewContext(source, { window, document: dom.document, console, URL });
  window.__waifuRender(ctx);
  return ctx.render;
}

test('renderAgentContent appends deduplicated internal /article/ citation chips', () => {
  const dom = createFakeDom([
    { href: '/article/129', textContent: 'RAG 检索架构', getAttribute: () => '/article/129', closest: () => null },
    { href: '/article/129#sec-2', textContent: '重复链接', getAttribute: () => '/article/129#sec-2', closest: () => null },
    { href: 'https://blog.example.com/article/130?ref=1', textContent: '写入安全四道防线', getAttribute: () => 'https://blog.example.com/article/130?ref=1', closest: () => null },
    { href: 'https://evil.example.org/article/999', textContent: '外部钓鱼', getAttribute: () => 'https://evil.example.org/article/999', closest: () => null },
    { href: 'javascript:alert(1)', textContent: 'XSS', getAttribute: () => 'javascript:alert(1)', closest: () => null },
    { href: '/about', textContent: '关于我', getAttribute: () => '/about', closest: () => null },
  ]);
  const render = loadRender(dom);
  const el = dom.makeContainer();

  render.renderAgentContent(el, '请看相关文章');
  const bar = el.querySelector('.chat-citations');
  assert.ok(bar, 'citation bar should be rendered');
  const chips = bar.children.filter((c) => c.className === 'chat-citation-chip');
  assert.equal(chips.length, 2);
  assert.equal(chips[0].getAttribute('href'), '/article/129');
  assert.equal(chips[0].textContent, 'RAG 检索架构');
  assert.equal(chips[1].getAttribute('href'), '/article/130');
  assert.equal(chips[1].textContent, '写入安全四道防线');
});

test('citation bar caps at 4 chips and falls back to article id label for bare urls', () => {
  const anchors = [1, 2, 3, 4, 5].map((id) => ({
    href: `/article/${id}`,
    textContent: `/article/${id}`,
    getAttribute: () => `/article/${id}`,
    closest: () => null,
  }));
  const dom = createFakeDom(anchors);
  const render = loadRender(dom);
  const el = dom.makeContainer();

  render.renderAgentContent(el, '多个链接');
  const bar = el.querySelector('.chat-citations');
  const chips = bar.children.filter((c) => c.className === 'chat-citation-chip');
  assert.equal(chips.length, 4);
  assert.equal(chips[0].textContent, '文章 #1');
});

test('no citation bar when reply has no verified /article/ links', () => {
  const dom = createFakeDom([
    { href: '/support', textContent: '反馈中心', getAttribute: () => '/support', closest: () => null },
  ]);
  const render = loadRender(dom);
  const el = dom.makeContainer();

  render.renderAgentContent(el, '普通回答');
  assert.equal(el.querySelector('.chat-citations'), null);
});
