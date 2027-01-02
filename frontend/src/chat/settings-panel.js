/* VS Code-style floating, draggable, resizable Settings window for Saudade Chat & Agent policy. */
import { ui } from './locale.js';

const SESSION_ALLOW_PREFIX = 'saudade-chat-session-allow:';
const UI_PREF_KEY = 'saudade-chat-ui-prefs';
const WIN_GEOM_KEY = 'saudade-settings-win';

const PRESET_META = [
    {
        id: 'strict',
        title: '严格',
        desc: '所有写入与修改操作均弹确认卡，最稳妥。',
    },
    {
        id: 'balanced',
        title: '均衡（默认）',
        desc: '常规可逆写入自动执行，删除与高影响操作弹确认卡。',
    },
    {
        id: 'trust',
        title: '高效',
        desc: '常规写入与可放宽清理（如批量删本人通知/私信）自动放行；安全红线仍强制确认。',
    },
];

const GROUP_SECTIONS = [
    { id: 'personal', navLabel: '个人工具权限', title: '个人工具权限' },
    { id: 'admin_ops', navLabel: '站点管理权限', title: '站点管理权限' },
    { id: 'safety_floor', navLabel: '安全红线', title: '安全红线（不可降级）' },
];

const GEAR_ICON = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>';
const MAX_ICON = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="2"/></svg>';
const RESTORE_ICON = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><rect x="4" y="8" width="12" height="12" rx="1.5"/><path d="M8 8V5.5A1.5 1.5 0 0 1 9.5 4H18.5A1.5 1.5 0 0 1 20 5.5v9A1.5 1.5 0 0 1 18.5 16H16"/></svg>';
const RESET_ICON = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/></svg>';
const CLOSE_ICON = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"/></svg>';

function readToken() {
    try {
        return localStorage.getItem('tokenKey') || '';
    }
    catch (_) {
        return '';
    }
}

function readLocalUiPrefs(engine) {
    const defaults = {
        collapse_process: typeof engine?.getCollapsePref === 'function' ? !!engine.getCollapsePref() : false,
        show_citations: true,
        auto_scroll: true,
    };
    try {
        const raw = JSON.parse(localStorage.getItem(UI_PREF_KEY) || 'null');
        if (raw && typeof raw === 'object') {
            return {
                collapse_process: typeof raw.collapse_process === 'boolean' ? raw.collapse_process : defaults.collapse_process,
                show_citations: typeof raw.show_citations === 'boolean' ? raw.show_citations : true,
                auto_scroll: typeof raw.auto_scroll === 'boolean' ? raw.auto_scroll : true,
            };
        }
    }
    catch (_) { }
    return defaults;
}

function writeLocalUiPrefs(prefs, engine) {
    try {
        localStorage.setItem(UI_PREF_KEY, JSON.stringify(prefs));
    }
    catch (_) { }
    if (typeof engine?.setCollapsePref === 'function') {
        try {
            engine.setCollapsePref(!!prefs.collapse_process);
        }
        catch (_) { }
    }
}

function sessionAllowKey(convId) {
    return convId != null && convId !== '' ? SESSION_ALLOW_PREFIX + String(convId) : '';
}

export function readSessionAllow(convId) {
    const key = sessionAllowKey(convId);
    if (!key) return [];
    try {
        const parsed = JSON.parse(sessionStorage.getItem(key) || '[]');
        if (!Array.isArray(parsed)) return [];
        return [...new Set(parsed.filter(item => typeof item === 'string' && item.trim()).map(item => item.trim()))];
    }
    catch (_) {
        return [];
    }
}

function writeSessionAllow(convId, tools) {
    const key = sessionAllowKey(convId);
    if (!key) return;
    const list = [...new Set((tools || []).filter(item => typeof item === 'string' && item.trim()).map(item => item.trim()))];
    try {
        if (list.length) sessionStorage.setItem(key, JSON.stringify(list));
        else sessionStorage.removeItem(key);
    }
    catch (_) { }
}

function isDarkTheme(panel) {
    return Boolean(
        document.querySelector('.frontDark')
        || panel?.classList.contains('washiDark')
        || document.documentElement?.dataset?.sceneDark === 'true'
    );
}

function clampRect(rect) {
    const vw = window.innerWidth || 1280;
    const vh = window.innerHeight || 800;
    const minW = Math.min(520, vw - 24);
    const minH = Math.min(380, vh - 24);
    const maxW = Math.max(minW, vw - 24);
    const maxH = Math.max(minH, vh - 24);
    const w = Math.max(minW, Math.min(maxW, Math.round(rect.w)));
    const h = Math.max(minH, Math.min(maxH, Math.round(rect.h)));
    const left = Math.max(12, Math.min(vw - w - 12, Math.round(rect.left)));
    const top = Math.max(12, Math.min(vh - h - 12, Math.round(rect.top)));
    return { left, top, w, h };
}

function defaultRect() {
    const vw = window.innerWidth || 1280;
    const vh = window.innerHeight || 800;
    const w = Math.min(820, Math.max(520, Math.round(vw * 0.72)));
    const h = Math.min(580, Math.max(400, Math.round(vh * 0.78)));
    return clampRect({
        w,
        h,
        left: Math.round((vw - w) / 2),
        top: Math.round((vh - h) / 2),
    });
}

function loadSavedRect() {
    try {
        const raw = JSON.parse(localStorage.getItem(WIN_GEOM_KEY) || 'null');
        if (raw && Number.isFinite(raw.w) && Number.isFinite(raw.h)
            && Number.isFinite(raw.left) && Number.isFinite(raw.top)) {
            return clampRect(raw);
        }
    }
    catch (_) { }
    return defaultRect();
}

function saveRect(rect) {
    try {
        localStorage.setItem(WIN_GEOM_KEY, JSON.stringify(rect));
    }
    catch (_) { }
}

export function createSettingsPanel(ctx, engine) {
    const panel = ctx.dom.chatPanel;
    if (!panel) return null;

    let prefs = {
        approval: { preset: 'balanced', overrides: {} },
        ui: readLocalUiPrefs(engine),
    };
    let catalog = [];
    let loadedForToken = '';
    let loading = false;
    let saving = false;
    let statusText = '';
    let statusTone = 'muted';
    let searchQuery = '';
    let activeSection = 'common';
    let maximized = false;
    let winRect = loadSavedRect();
    let returnFocus = null;

    const triggerBtn = panel.querySelector('#conv-settings-btn');

    let backdrop = document.getElementById('saudade-settings-backdrop');
    if (backdrop) backdrop.remove();

    backdrop = document.createElement('div');
    backdrop.id = 'saudade-settings-backdrop';
    backdrop.className = 'vsc-settings-backdrop';
    backdrop.hidden = true;

    const win = document.createElement('section');
    win.id = 'chat-settings-panel';
    win.className = 'vsc-settings-window';
    win.setAttribute('role', 'dialog');
    win.setAttribute('aria-modal', 'true');
    ui.attr(win, 'aria-label', '设置', {});

    // Title bar (draggable)
    const titlebar = document.createElement('header');
    titlebar.className = 'vsc-settings-titlebar';
    const titleLeft = document.createElement('div');
    titleLeft.className = 'vsc-settings-title-left';
    titleLeft.innerHTML = GEAR_ICON;
    const titleText = document.createElement('strong');
    ui.text(titleText, '设置', {});
    const statusEl = document.createElement('span');
    statusEl.className = 'vsc-settings-status';
    statusEl.setAttribute('aria-live', 'polite');
    titleLeft.append(titleText, statusEl);

    const winControls = document.createElement('div');
    winControls.className = 'vsc-settings-win-controls';
    const resetSizeBtn = document.createElement('button');
    resetSizeBtn.type = 'button';
    resetSizeBtn.className = 'vsc-win-btn';
    resetSizeBtn.innerHTML = RESET_ICON;
    resetSizeBtn.title = '恢复默认窗口大小与位置';
    resetSizeBtn.setAttribute('aria-label', '恢复默认窗口大小与位置');

    const maxBtn = document.createElement('button');
    maxBtn.type = 'button';
    maxBtn.className = 'vsc-win-btn';
    maxBtn.innerHTML = MAX_ICON;
    maxBtn.title = '最大化窗口';
    maxBtn.setAttribute('aria-label', '最大化窗口');

    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'vsc-win-btn is-close';
    closeBtn.innerHTML = CLOSE_ICON;
    closeBtn.title = '关闭设置';
    closeBtn.setAttribute('aria-label', '关闭设置');

    winControls.append(resetSizeBtn, maxBtn, closeBtn);
    titlebar.append(titleLeft, winControls);

    // Search bar row
    const searchRow = document.createElement('div');
    searchRow.className = 'vsc-settings-search-row';
    const searchWrap = document.createElement('div');
    searchWrap.className = 'vsc-settings-search-wrap';
    const searchInput = document.createElement('input');
    searchInput.type = 'search';
    searchInput.className = 'vsc-settings-search';
    searchInput.placeholder = '搜索设置（例如：审批、通知、折叠、引用、红线…）';
    searchInput.setAttribute('aria-label', '搜索设置');
    searchInput.autocomplete = 'off';
    const matchCountEl = document.createElement('span');
    matchCountEl.className = 'vsc-settings-match-count';
    searchWrap.append(searchInput, matchCountEl);
    searchRow.append(searchWrap);

    // Main two-column split (Left TOC tree + Right settings pane)
    const main = document.createElement('div');
    main.className = 'vsc-settings-main';
    const navEl = document.createElement('nav');
    navEl.className = 'vsc-settings-nav';
    navEl.setAttribute('aria-label', '设置分类');
    const contentEl = document.createElement('div');
    contentEl.className = 'vsc-settings-content';
    main.append(navEl, contentEl);

    win.append(titlebar, searchRow, main);

    // 8-direction resize handles (n, s, e, w, ne, nw, se, sw)
    const resizeDirs = ['n', 's', 'e', 'w', 'ne', 'nw', 'se', 'sw'];
    for (const dir of resizeDirs) {
        const handle = document.createElement('div');
        handle.className = `vsc-resize-handle is-${dir}`;
        handle.dataset.dir = dir;
        handle.setAttribute('aria-hidden', 'true');
        win.append(handle);
    }

    backdrop.append(win);
    document.body.append(backdrop);

    const applyRect = () => {
        if (maximized) {
            win.classList.add('is-maximized');
            win.style.left = '';
            win.style.top = '';
            win.style.width = '';
            win.style.height = '';
            maxBtn.innerHTML = RESTORE_ICON;
            maxBtn.title = '还原窗口大小';
            maxBtn.setAttribute('aria-label', '还原窗口大小');
            return;
        }
        win.classList.remove('is-maximized');
        winRect = clampRect(winRect);
        win.style.left = winRect.left + 'px';
        win.style.top = winRect.top + 'px';
        win.style.width = winRect.w + 'px';
        win.style.height = winRect.h + 'px';
        maxBtn.innerHTML = MAX_ICON;
        maxBtn.title = '最大化窗口';
        maxBtn.setAttribute('aria-label', '最大化窗口');
    };

    const syncTheme = () => {
        const dark = isDarkTheme(panel);
        backdrop.classList.toggle('is-dark', dark);
    };

    // Dragging via title bar
    titlebar.addEventListener('pointerdown', (e) => {
        const target = e.target instanceof Element ? e.target : null;
        if (e.button !== 0 || target?.closest('button') || maximized) return;
        e.preventDefault();
        const startX = e.clientX;
        const startY = e.clientY;
        const orig = { ...winRect };
        win.classList.add('is-dragging');
        const onMove = (ev) => {
            winRect = clampRect({
                ...orig,
                left: orig.left + (ev.clientX - startX),
                top: orig.top + (ev.clientY - startY),
            });
            applyRect();
        };
        const onUp = () => {
            win.classList.remove('is-dragging');
            window.removeEventListener('pointermove', onMove);
            window.removeEventListener('pointerup', onUp);
            window.removeEventListener('pointercancel', onUp);
            window.removeEventListener('blur', onUp);
            saveRect(winRect);
        };
        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onUp);
        window.addEventListener('pointercancel', onUp);
        window.addEventListener('blur', onUp);
    });
    titlebar.addEventListener('dblclick', (e) => {
        const target = e.target instanceof Element ? e.target : null;
        if (target?.closest('button')) return;
        maximized = !maximized;
        applyRect();
    });

    // Edge / corner resizing
    win.addEventListener('pointerdown', (e) => {
        const target = e.target instanceof Element ? e.target : null;
        const handle = target?.closest('.vsc-resize-handle');
        if (!(handle instanceof HTMLElement) || e.button !== 0 || maximized) return;
        e.preventDefault();
        const dir = handle.dataset.dir || 'se';
        const startX = e.clientX;
        const startY = e.clientY;
        const orig = { ...winRect };
        const vw = window.innerWidth || 1280;
        const vh = window.innerHeight || 800;
        const minW = Math.min(520, vw - 24);
        const minH = Math.min(380, vh - 24);
        win.classList.add('is-dragging');
        const onMove = (ev) => {
            const dx = ev.clientX - startX;
            const dy = ev.clientY - startY;
            let { left, top, w, h } = orig;
            if (dir.includes('e')) w = Math.max(minW, Math.min(vw - left - 12, orig.w + dx));
            if (dir.includes('s')) h = Math.max(minH, Math.min(vh - top - 12, orig.h + dy));
            if (dir.includes('w')) {
                const maxDelta = orig.w - minW;
                const clampedDx = Math.max(-(orig.left - 12), Math.min(maxDelta, dx));
                left = orig.left + clampedDx;
                w = orig.w - clampedDx;
            }
            if (dir.includes('n')) {
                const maxDelta = orig.h - minH;
                const clampedDy = Math.max(-(orig.top - 12), Math.min(maxDelta, dy));
                top = orig.top + clampedDy;
                h = orig.h - clampedDy;
            }
            winRect = clampRect({ left, top, w, h });
            applyRect();
        };
        const onUp = () => {
            win.classList.remove('is-dragging');
            window.removeEventListener('pointermove', onMove);
            window.removeEventListener('pointerup', onUp);
            window.removeEventListener('pointercancel', onUp);
            window.removeEventListener('blur', onUp);
            saveRect(winRect);
        };
        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onUp);
        window.addEventListener('pointercancel', onUp);
        window.addEventListener('blur', onUp);
    });

    window.addEventListener('resize', () => {
        if (!backdrop.hidden) applyRect();
    });

    const setStatus = (text, tone = 'muted') => {
        statusText = text;
        statusTone = tone;
        statusEl.textContent = text;
        statusEl.dataset.tone = tone;
    };

    const labelForTool = (name) => {
        const hit = catalog.find(item => item.name === name);
        return hit ? hit.label : name;
    };

    const broadcastSettings = (payload) => {
        try {
            if (typeof engine?.broadcast === 'function') {
                engine.broadcast(Object.assign({}, payload, { from: engine.windowId }));
            }
        }
        catch (_) { }
    };

    const applyUiPrefs = (uiPrefs) => {
        writeLocalUiPrefs(uiPrefs, engine);
        panel.dataset.hideCitations = uiPrefs.show_citations === false ? 'true' : 'false';
    };
    applyUiPrefs(prefs.ui);

    let saveSeq = 0;
    const persistPreferences = async () => {
        applyUiPrefs(prefs.ui);
        const seq = ++saveSeq;
        const snapshot = prefs;
        const token = readToken();
        if (!token) {
            setStatus('已保存到本机', 'ok');
            broadcastSettings({ t: 'prefs_sync', convId: null, prefs: snapshot });
            return;
        }
        saving = true;
        setStatus('保存中…', 'muted');
        try {
            const resp = await fetch('/api/v1/me/chat-preferences', {
                method: 'PUT',
                credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    Authorization: 'Bearer ' + token,
                },
                body: JSON.stringify(snapshot),
                signal: AbortSignal.timeout(10000),
            });
            if (!resp.ok) throw new Error('HTTP ' + resp.status);
            const body = await resp.json();
            if (seq !== saveSeq) return;
            const data = body?.data || body;
            if (data?.preferences) prefs = data.preferences;
            if (Array.isArray(data?.approval_catalog)) catalog = data.approval_catalog;
            applyUiPrefs(prefs.ui);
            setStatus('已同步保存', 'ok');
            broadcastSettings({ t: 'prefs_sync', convId: null, prefs, catalog });
            render();
        }
        catch (_) {
            if (seq !== saveSeq) return;
            setStatus('保存失败，请重试', 'error');
        }
        finally {
            if (seq === saveSeq) saving = false;
        }
    };

    const loadPreferences = async (force = false) => {
        const token = readToken();
        if (!token) {
            loadedForToken = '';
            catalog = [];
            prefs = {
                approval: { preset: 'balanced', overrides: {} },
                ui: readLocalUiPrefs(engine),
            };
            render();
            return;
        }
        if (loading || (!force && loadedForToken === token && catalog.length > 0)) {
            render();
            return;
        }
        loading = true;
        setStatus('加载中…', 'muted');
        try {
            const resp = await fetch('/api/v1/me/chat-preferences', {
                method: 'GET',
                credentials: 'same-origin',
                cache: 'no-store',
                headers: { Authorization: 'Bearer ' + token },
                signal: AbortSignal.timeout(10000),
            });
            if (!resp.ok) throw new Error('HTTP ' + resp.status);
            const body = await resp.json();
            const data = body?.data || body;
            if (data?.preferences) prefs = data.preferences;
            if (Array.isArray(data?.approval_catalog)) catalog = data.approval_catalog;
            loadedForToken = token;
            applyUiPrefs(prefs.ui);
            setStatus('', 'muted');
        }
        catch (_) {
            setStatus('读取云端偏好失败', 'error');
        }
        finally {
            loading = false;
            render();
        }
    };

    const matchesQuery = (...parts) => {
        const q = searchQuery.trim().toLowerCase();
        if (!q) return true;
        return parts.join(' ').toLowerCase().includes(q);
    };

    const makeCheckboxSetting = (category, title, desc, checked, onChange) => {
        const item = document.createElement('div');
        item.className = 'vsc-setting-item';
        const head = document.createElement('div');
        head.className = 'vsc-setting-title';
        const catSpan = document.createElement('span');
        catSpan.className = 'vsc-setting-cat';
        catSpan.textContent = category + ': ';
        const nameSpan = document.createElement('strong');
        nameSpan.textContent = title;
        head.append(catSpan, nameSpan);

        const label = document.createElement('label');
        label.className = 'vsc-setting-check-row';
        const input = document.createElement('input');
        input.type = 'checkbox';
        input.checked = !!checked;
        input.addEventListener('change', () => onChange(input.checked));
        const descEl = document.createElement('span');
        descEl.className = 'vsc-setting-desc';
        descEl.textContent = desc;
        label.append(input, descEl);

        item.append(head, label);
        return item;
    };

    const setActiveNav = (sectionId) => {
        if (!sectionId || activeSection === sectionId) return;
        activeSection = sectionId;
        navEl.querySelectorAll('.vsc-nav-item').forEach(node => {
            if (node instanceof HTMLElement) {
                node.classList.toggle('is-active', node.dataset.section === sectionId);
            }
        });
    };

    let scrollLockUntil = 0;
    const syncActiveNavFromScroll = () => {
        if (Date.now() < scrollLockUntil) return;
        const sections = [...contentEl.querySelectorAll('[data-section-id]')].filter(
            (el) => el instanceof HTMLElement && el.offsetHeight > 0
        );
        if (!sections.length) return;
        const maxScroll = contentEl.scrollHeight - contentEl.clientHeight;
        if (maxScroll > 8 && contentEl.scrollTop >= maxScroll - 16) {
            const last = sections[sections.length - 1];
            if (last instanceof HTMLElement && last.dataset.sectionId) {
                setActiveNav(last.dataset.sectionId);
            }
            return;
        }
        const contentRect = contentEl.getBoundingClientRect();
        let current = sections[0];
        for (const sec of sections) {
            const topRel = sec.getBoundingClientRect().top - contentRect.top;
            if (topRel <= 40) {
                current = sec;
            } else {
                break;
            }
        }
        if (current instanceof HTMLElement && current.dataset.sectionId) {
            setActiveNav(current.dataset.sectionId);
        }
    };
    contentEl.addEventListener('scroll', syncActiveNavFromScroll, { passive: true });

    const render = () => {
        syncTheme();
        statusEl.textContent = statusText;
        statusEl.dataset.tone = statusTone;

        const hasToken = !!readToken();
        const groupsById = new Map();
        for (const item of catalog) {
            const key = item.group || 'personal';
            if (!groupsById.has(key)) groupsById.set(key, []);
            groupsById.get(key).push(item);
        }

        // Build left navigation items
        const navItems = [
            { id: 'common', label: '常用设置' },
            { id: 'permissions', label: '权限与安全' },
        ];
        if (hasToken) {
            for (const g of GROUP_SECTIONS) {
                if ((groupsById.get(g.id) || []).length > 0) {
                    navItems.push({ id: 'group-' + g.id, label: g.navLabel });
                }
            }
        }
        if (!navItems.some(n => n.id === activeSection)) activeSection = 'common';

        navEl.replaceChildren();
        for (const item of navItems) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'vsc-nav-item' + (activeSection === item.id ? ' is-active' : '');
            btn.dataset.section = item.id;
            btn.textContent = item.label;
            btn.addEventListener('click', () => {
                scrollLockUntil = Date.now() + 450;
                activeSection = item.id;
                navEl.querySelectorAll('.vsc-nav-item').forEach(node => {
                    if (node instanceof HTMLElement) {
                        node.classList.toggle('is-active', node.dataset.section === item.id);
                    }
                });
                const target = contentEl.querySelector(`[data-section-id="${item.id}"]`);
                target?.scrollIntoView({ behavior: 'smooth', block: 'start' });
            });
            navEl.append(btn);
        }

        contentEl.replaceChildren();
        let renderedItems = 0;

        // Section 1: 常用设置
        const commonRows = [];
        if (matchesQuery('常用设置', '聊天', '折叠', '思考', '工具步骤', 'collapse_process')) {
            commonRows.push(makeCheckboxSetting(
                '聊天',
                '默认折叠思考与工具步骤',
                '收起助手回复上方的调用过程明细，让正文阅读更清爽。',
                prefs.ui.collapse_process,
                (val) => {
                    prefs = { ...prefs, ui: { ...prefs.ui, collapse_process: val } };
                    void persistPreferences();
                },
            ));
        }
        if (matchesQuery('常用设置', '聊天', '来源', '引用', '胶囊', 'citations')) {
            commonRows.push(makeCheckboxSetting(
                '聊天',
                '显示文章来源引用胶囊',
                '当回复引用站内公开文章时，在气泡底部附带可点击直达胶囊。',
                prefs.ui.show_citations,
                (val) => {
                    prefs = { ...prefs, ui: { ...prefs.ui, show_citations: val } };
                    void persistPreferences();
                },
            ));
        }
        if (matchesQuery('常用设置', '聊天', '自动滚动', '流式', 'auto_scroll')) {
            commonRows.push(makeCheckboxSetting(
                '聊天',
                '流式回复自动滚动到底部',
                '生成内容时自动跟随滚动到最新一行；关闭后需手动滚动查看新内容。',
                prefs.ui.auto_scroll,
                (val) => {
                    prefs = { ...prefs, ui: { ...prefs.ui, auto_scroll: val } };
                    void persistPreferences();
                },
            ));
        }
        if (commonRows.length) {
            const sec = document.createElement('section');
            sec.className = 'vsc-section';
            sec.dataset.sectionId = 'common';
            const h2 = document.createElement('h2');
            h2.textContent = '常用设置';
            sec.append(h2, ...commonRows);
            contentEl.append(sec);
            renderedItems += commonRows.length;
        }

        // Section 2: 权限与安全 (Approval presets + session grants)
        if (matchesQuery('权限与安全', '审批', '档位', '严格', '均衡', '高效', '免问', 'preset', 'trust', 'strict')) {
            const sec = document.createElement('section');
            sec.className = 'vsc-section';
            sec.dataset.sectionId = 'permissions';
            const h2 = document.createElement('h2');
            h2.textContent = '权限与安全';
            sec.append(h2);

            if (!hasToken) {
                const empty = document.createElement('p');
                empty.className = 'vsc-setting-empty';
                empty.textContent = '登录后可自定义 Agent 工具审批档位与单工具授权策略（游客仅开放站内只读工具）。';
                sec.append(empty);
            }
            else {
                const presetBlock = document.createElement('div');
                presetBlock.className = 'vsc-setting-item';
                const pTitle = document.createElement('div');
                pTitle.className = 'vsc-setting-title';
                pTitle.innerHTML = '<span class="vsc-setting-cat">审批: </span><strong>全局执行审批档位</strong>';
                const pDesc = document.createElement('p');
                pDesc.className = 'vsc-setting-desc';
                pDesc.textContent = '控制 Agent 执行站内写入工具前是否弹出确认卡。切换档位不影响 Prompt 缓存命中率，且服务端安全红线始终强制确认。';
                const presetGrid = document.createElement('div');
                presetGrid.className = 'vsc-preset-grid';
                presetGrid.setAttribute('role', 'radiogroup');
                presetGrid.setAttribute('aria-label', '审批档位预设');
                for (const item of PRESET_META) {
                    const card = document.createElement('button');
                    card.type = 'button';
                    card.className = 'vsc-preset-card' + (prefs.approval.preset === item.id ? ' is-active' : '');
                    card.setAttribute('role', 'radio');
                    card.setAttribute('aria-checked', String(prefs.approval.preset === item.id));
                    card.dataset.preset = item.id;
                    const t = document.createElement('span');
                    t.className = 'vsc-preset-title';
                    t.textContent = item.title;
                    const d = document.createElement('span');
                    d.className = 'vsc-preset-desc';
                    d.textContent = item.desc;
                    card.append(t, d);
                    card.addEventListener('click', () => {
                        if (prefs.approval.preset === item.id || saving) return;
                        prefs = { ...prefs, approval: { ...prefs.approval, preset: item.id } };
                        render();
                        void persistPreferences();
                    });
                    presetGrid.append(card);
                }
                presetBlock.append(pTitle, pDesc, presetGrid);
                sec.append(presetBlock);
                renderedItems += 1;

                const convId = ctx.state.conv;
                const sessionGrants = readSessionAllow(convId);
                const grantBlock = document.createElement('div');
                grantBlock.className = 'vsc-setting-item';
                const gTitle = document.createElement('div');
                gTitle.className = 'vsc-setting-title';
                gTitle.innerHTML = '<span class="vsc-setting-cat">会话: </span><strong>本次会话临时免问授权</strong>';
                const gRow = document.createElement('div');
                gRow.className = 'vsc-session-row';
                const gDesc = document.createElement('span');
                gDesc.className = 'vsc-setting-desc';
                gDesc.textContent = sessionGrants.length
                    ? '当前会话已临时放行：' + sessionGrants.map(labelForTool).join('、')
                    : '暂无临时免问工具。在可放宽操作的确认卡上点击「确认且本会话免问」即可按需开启，关闭页面或切换新会话自动失效。';
                gRow.append(gDesc);
                if (sessionGrants.length) {
                    const clearBtn = document.createElement('button');
                    clearBtn.type = 'button';
                    clearBtn.className = 'vsc-accent-btn';
                    clearBtn.textContent = '清空临时授权';
                    clearBtn.addEventListener('click', () => {
                        clearSessionAllow(convId);
                        setStatus('已清空本会话临时授权', 'ok');
                        render();
                    });
                    gRow.append(clearBtn);
                }
                grantBlock.append(gTitle, gRow);
                sec.append(grantBlock);

                const overrideCount = Object.keys(prefs.approval.overrides || {}).length;
                if (overrideCount > 0) {
                    const resetRow = document.createElement('div');
                    resetRow.className = 'vsc-setting-item';
                    const resetWrap = document.createElement('div');
                    resetWrap.className = 'vsc-session-row';
                    const resetDesc = document.createElement('span');
                    resetDesc.className = 'vsc-setting-desc';
                    resetDesc.textContent = `当前已有 ${overrideCount} 项工具级覆写配置。`;
                    const resetBtn = document.createElement('button');
                    resetBtn.type = 'button';
                    resetBtn.className = 'vsc-ghost-btn';
                    resetBtn.textContent = '全部恢复为跟随预设';
                    resetBtn.addEventListener('click', () => {
                        prefs = { ...prefs, approval: { ...prefs.approval, overrides: {} } };
                        render();
                        void persistPreferences();
                    });
                    resetWrap.append(resetDesc, resetBtn);
                    resetRow.append(resetWrap);
                    sec.append(resetRow);
                }
            }
            contentEl.append(sec);
        }

        // Sections 3..5: Per-tool groups
        if (hasToken) {
            for (const g of GROUP_SECTIONS) {
                const rawTools = groupsById.get(g.id) || [];
                const matched = rawTools.filter(item => matchesQuery(g.title, item.name, item.label, item.description));
                if (!matched.length) continue;
                const sec = document.createElement('section');
                sec.className = 'vsc-section';
                sec.dataset.sectionId = 'group-' + g.id;
                const h2 = document.createElement('h2');
                h2.textContent = g.title;
                sec.append(h2);

                for (const item of matched) {
                    const row = document.createElement('div');
                    row.className = 'vsc-setting-item' + (item.locked ? ' is-locked' : '');
                    const head = document.createElement('div');
                    head.className = 'vsc-setting-title';
                    const cat = document.createElement('span');
                    cat.className = 'vsc-setting-cat';
                    cat.textContent = g.navLabel + ': ';
                    const name = document.createElement('strong');
                    name.textContent = item.label;
                    const code = document.createElement('code');
                    code.className = 'vsc-setting-code';
                    code.textContent = item.name;
                    head.append(cat, name, code);

                    const desc = document.createElement('p');
                    desc.className = 'vsc-setting-desc';
                    desc.textContent = item.description;

                    const controlRow = document.createElement('div');
                    controlRow.className = 'vsc-setting-control';
                    if (item.locked) {
                        const badge = document.createElement('span');
                        badge.className = 'vsc-lock-badge';
                        badge.textContent = '🔒 始终确认（服务端安全红线，不可降级）';
                        controlRow.append(badge);
                    }
                    else {
                        const select = document.createElement('select');
                        select.className = 'vsc-select';
                        select.setAttribute('aria-label', `${item.label} 审批策略`);
                        const current = prefs.approval.overrides?.[item.name] || 'default';
                        for (const [val, text] of [
                            ['default', '跟随全局预设'],
                            ['ask', '总是询问（弹确认卡）'],
                            ['auto', '自动放行（免确认）'],
                        ]) {
                            const opt = document.createElement('option');
                            opt.value = val;
                            opt.textContent = text;
                            if (val === current) opt.selected = true;
                            select.append(opt);
                        }
                        select.addEventListener('change', () => {
                            const nextOverrides = { ...(prefs.approval.overrides || {}) };
                            if (select.value === 'default') delete nextOverrides[item.name];
                            else nextOverrides[item.name] = select.value;
                            prefs = { ...prefs, approval: { ...prefs.approval, overrides: nextOverrides } };
                            void persistPreferences();
                        });
                        controlRow.append(select);
                    }
                    row.append(head, desc, controlRow);
                    sec.append(row);
                    renderedItems += 1;
                }
                contentEl.append(sec);
            }
        }

        if (searchQuery.trim()) {
            matchCountEl.textContent = `${renderedItems} 项匹配`;
        }
        else {
            matchCountEl.textContent = '';
        }
        if (renderedItems === 0) {
            const empty = document.createElement('p');
            empty.className = 'vsc-setting-empty';
            empty.textContent = `未找到包含「${searchQuery.trim()}」的设置项。`;
            contentEl.append(empty);
        }
    };

    const hide = () => {
        backdrop.hidden = true;
        triggerBtn?.setAttribute('aria-expanded', 'false');
        returnFocus?.focus({ preventScroll: true });
    };

    const open = (fromEl) => {
        const taskPanel = panel.querySelector('#chat-task-panel');
        if (taskPanel && !taskPanel.hidden) taskPanel.hidden = true;
        returnFocus = fromEl || document.activeElement;
        syncTheme();
        applyRect();
        backdrop.hidden = false;
        triggerBtn?.setAttribute('aria-expanded', 'true');
        render();
        void loadPreferences(false);
        searchInput.focus({ preventScroll: true });
    };

    const toggle = (fromEl) => {
        if (backdrop.hidden) open(fromEl);
        else hide();
    };

    const grantSessionAllow = (convId, tools) => {
        const existing = readSessionAllow(convId);
        const merged = [...new Set([...existing, ...(Array.isArray(tools) ? tools : [])])];
        writeSessionAllow(convId, merged);
        broadcastSettings({ t: 'session_allow_sync', convId, tools: merged });
        if (!backdrop.hidden) render();
        return merged;
    };

    const clearSessionAllow = (convId) => {
        writeSessionAllow(convId, []);
        broadcastSettings({ t: 'session_allow_sync', convId, tools: [] });
        if (!backdrop.hidden) render();
    };

    const handleBroadcast = (m) => {
        if (!m || m.from === engine?.windowId) return false;
        if (m.t === 'prefs_sync' && m.prefs) {
            prefs = m.prefs;
            if (Array.isArray(m.catalog)) catalog = m.catalog;
            applyUiPrefs(prefs.ui);
            if (!backdrop.hidden) render();
            return true;
        }
        if (m.t === 'session_allow_sync' && m.convId != null) {
            writeSessionAllow(m.convId, Array.isArray(m.tools) ? m.tools : []);
            if (!backdrop.hidden) render();
            return true;
        }
        return false;
    };

    searchInput.addEventListener('input', () => {
        searchQuery = searchInput.value;
        render();
    });
    resetSizeBtn.addEventListener('click', () => {
        maximized = false;
        winRect = defaultRect();
        saveRect(winRect);
        applyRect();
    });
    maxBtn.addEventListener('click', () => {
        maximized = !maximized;
        applyRect();
    });
    closeBtn.addEventListener('click', hide);
    backdrop.addEventListener('mousedown', (e) => {
        if (e.target === backdrop) hide();
    });
    backdrop.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            e.stopPropagation();
            hide();
        }
    });
    triggerBtn?.addEventListener('click', () => toggle(triggerBtn));
    window.addEventListener('darkmode-change', syncTheme);
    window.addEventListener('auth-change', () => {
        loadedForToken = '';
        catalog = [];
        if (!backdrop.hidden) void loadPreferences(true);
    });

    const api = {
        open,
        hide,
        toggle,
        getPreferences: () => prefs,
        getSessionAllow: (convId = ctx.state.conv) => readSessionAllow(convId),
        grantSessionAllow,
        clearSessionAllow,
        handleBroadcast,
    };
    ctx.settings = api;
    ctx.state.settingsBroadcast = handleBroadcast;
    return api;
}
