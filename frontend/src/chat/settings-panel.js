/* Chat sidebar Settings panel: general preferences + server-backed HITL tool approval policy. */
import { ui } from './locale.js';

const SESSION_ALLOW_PREFIX = 'saudade-chat-session-allow:';
const UI_PREF_KEY = 'saudade-chat-ui-prefs';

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
        desc: '常规写入及可放宽清理（如批量删本人通知/私信）自动放行；安全红线仍强制确认。',
    },
];

const GROUP_LABELS = {
    personal: '个人操作',
    admin_ops: '站点管理',
    safety_floor: '安全红线（不可降级）',
};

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
    let returnFocus = null;

    const triggerBtn = panel.querySelector('#conv-settings-btn');
    let drawer = panel.querySelector('#chat-settings-panel');
    if (!drawer) {
        drawer = document.createElement('section');
        drawer.id = 'chat-settings-panel';
        drawer.className = 'chat-settings-panel';
        drawer.hidden = true;
        drawer.setAttribute('role', 'region');
        ui.attr(drawer, 'aria-label', '对话设置', {});
        const header = document.createElement('header');
        const headingWrap = document.createElement('div');
        headingWrap.className = 'chat-settings-head-left';
        const title = document.createElement('strong');
        ui.text(title, '对话设置', {});
        const statusEl = document.createElement('span');
        statusEl.className = 'chat-settings-status';
        statusEl.setAttribute('aria-live', 'polite');
        headingWrap.append(title, statusEl);
        const closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'chat-settings-close';
        closeBtn.textContent = '×';
        ui.attr(closeBtn, 'aria-label', '关闭对话设置', {});
        header.append(headingWrap, closeBtn);
        const body = document.createElement('div');
        body.className = 'chat-settings-body';
        drawer.append(header, body);
        panel.append(drawer);
    }

    const statusEl = drawer.querySelector('.chat-settings-status');
    const closeBtn = drawer.querySelector('.chat-settings-close');
    const bodyEl = drawer.querySelector('.chat-settings-body');

    const setStatus = (text, tone = 'muted') => {
        statusText = text;
        statusTone = tone;
        if (statusEl) {
            statusEl.textContent = text;
            statusEl.dataset.tone = tone;
        }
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

    const persistPreferences = async () => {
        applyUiPrefs(prefs.ui);
        const token = readToken();
        if (!token) {
            setStatus('已保存到本机', 'ok');
            broadcastSettings({ t: 'prefs_sync', prefs });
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
                body: JSON.stringify(prefs),
                signal: AbortSignal.timeout(10000),
            });
            if (!resp.ok) throw new Error('HTTP ' + resp.status);
            const body = await resp.json();
            const data = body?.data || body;
            if (data?.preferences) prefs = data.preferences;
            if (Array.isArray(data?.approval_catalog)) catalog = data.approval_catalog;
            applyUiPrefs(prefs.ui);
            setStatus('已保存', 'ok');
            broadcastSettings({ t: 'prefs_sync', prefs, catalog });
            render();
        }
        catch (_) {
            setStatus('保存失败，请重试', 'error');
        }
        finally {
            saving = false;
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

    const renderToggleRow = (title, desc, checked, onChange) => {
        const row = document.createElement('label');
        row.className = 'chat-settings-toggle';
        const copy = document.createElement('span');
        copy.className = 'chat-settings-toggle-copy';
        const t = document.createElement('span');
        t.className = 'chat-settings-toggle-title';
        t.textContent = title;
        const d = document.createElement('span');
        d.className = 'chat-settings-toggle-desc';
        d.textContent = desc;
        copy.append(t, d);
        const input = document.createElement('input');
        input.type = 'checkbox';
        input.checked = !!checked;
        input.addEventListener('change', () => onChange(input.checked));
        row.append(copy, input);
        return row;
    };

    const render = () => {
        if (!bodyEl) return;
        bodyEl.replaceChildren();
        if (statusEl) {
            statusEl.textContent = statusText;
            statusEl.dataset.tone = statusTone;
        }

        // Section 1: General Preferences (extensible home for future UX preferences)
        const generalSec = document.createElement('section');
        generalSec.className = 'chat-settings-section';
        const generalHead = document.createElement('h4');
        generalHead.textContent = '通用偏好';
        generalSec.append(generalHead);
        generalSec.append(
            renderToggleRow(
                '默认折叠思考与工具步骤',
                '收起助手回复上方的调用明细，界面更清爽',
                prefs.ui.collapse_process,
                (val) => {
                    prefs = { ...prefs, ui: { ...prefs.ui, collapse_process: val } };
                    void persistPreferences();
                },
            ),
            renderToggleRow(
                '显示文章来源引用胶囊',
                '在引用站内文章的回复底部附带可点击直达胶囊',
                prefs.ui.show_citations,
                (val) => {
                    prefs = { ...prefs, ui: { ...prefs.ui, show_citations: val } };
                    void persistPreferences();
                },
            ),
            renderToggleRow(
                '流式回复自动滚动',
                '生成内容时自动跟随滚动到最新一行',
                prefs.ui.auto_scroll,
                (val) => {
                    prefs = { ...prefs, ui: { ...prefs.ui, auto_scroll: val } };
                    void persistPreferences();
                },
            ),
        );
        bodyEl.append(generalSec);

        // Section 2: Tool Approval Policy (authenticated users)
        const permSec = document.createElement('section');
        permSec.className = 'chat-settings-section';
        const permHead = document.createElement('h4');
        permHead.textContent = '工具审批权限';
        permSec.append(permHead);

        if (!readToken()) {
            const note = document.createElement('p');
            note.className = 'chat-settings-empty';
            note.textContent = '登录后可自定义工具确认策略（游客仅开放站内只读工具）。';
            permSec.append(note);
            bodyEl.append(permSec);
            return;
        }

        const presetGrid = document.createElement('div');
        presetGrid.className = 'chat-settings-presets';
        presetGrid.setAttribute('role', 'radiogroup');
        presetGrid.setAttribute('aria-label', '审批档位预设');
        for (const item of PRESET_META) {
            const card = document.createElement('button');
            card.type = 'button';
            card.className = 'chat-settings-preset' + (prefs.approval.preset === item.id ? ' is-active' : '');
            card.setAttribute('role', 'radio');
            card.setAttribute('aria-checked', String(prefs.approval.preset === item.id));
            card.dataset.preset = item.id;
            const title = document.createElement('span');
            title.className = 'chat-settings-preset-title';
            title.textContent = item.title;
            const desc = document.createElement('span');
            desc.className = 'chat-settings-preset-desc';
            desc.textContent = item.desc;
            card.append(title, desc);
            card.addEventListener('click', () => {
                if (prefs.approval.preset === item.id || saving) return;
                prefs = { ...prefs, approval: { ...prefs.approval, preset: item.id } };
                render();
                void persistPreferences();
            });
            presetGrid.append(card);
        }
        permSec.append(presetGrid);

        // Active session temporary grants
        const convId = ctx.state.conv;
        const sessionGrants = readSessionAllow(convId);
        if (sessionGrants.length) {
            const grantBox = document.createElement('div');
            grantBox.className = 'chat-settings-session-grants';
            const grantText = document.createElement('span');
            grantText.textContent = '本会话临时免问：' + sessionGrants.map(labelForTool).join('、');
            const clearBtn = document.createElement('button');
            clearBtn.type = 'button';
            clearBtn.className = 'chat-settings-link-btn';
            clearBtn.textContent = '清空';
            clearBtn.addEventListener('click', () => {
                clearSessionAllow(convId);
                setStatus('已清空本会话临时授权', 'ok');
                render();
            });
            grantBox.append(grantText, clearBtn);
            permSec.append(grantBox);
        }

        // Per-tool fine-grained overrides (collapsible)
        if (catalog.length) {
            const details = document.createElement('details');
            details.className = 'chat-settings-overrides';
            const overrideCount = Object.keys(prefs.approval.overrides || {}).length;
            const summary = document.createElement('summary');
            summary.textContent = overrideCount
                ? `按工具微调（已自定义 ${overrideCount} 项）`
                : '按工具微调（可选）';
            details.append(summary);

            const groups = new Map();
            for (const item of catalog) {
                const key = item.group || 'personal';
                if (!groups.has(key)) groups.set(key, []);
                groups.get(key).push(item);
            }
            for (const [groupKey, items] of groups.entries()) {
                const groupTitle = document.createElement('div');
                groupTitle.className = 'chat-settings-group-title';
                groupTitle.textContent = GROUP_LABELS[groupKey] || groupKey;
                details.append(groupTitle);

                for (const item of items) {
                    const row = document.createElement('div');
                    row.className = 'chat-settings-tool-row' + (item.locked ? ' is-locked' : '');
                    const info = document.createElement('div');
                    info.className = 'chat-settings-tool-info';
                    const nameEl = document.createElement('span');
                    nameEl.className = 'chat-settings-tool-label';
                    nameEl.textContent = item.label;
                    const descEl = document.createElement('span');
                    descEl.className = 'chat-settings-tool-desc';
                    descEl.textContent = item.description;
                    info.append(nameEl, descEl);

                    if (item.locked) {
                        const badge = document.createElement('span');
                        badge.className = 'chat-settings-lock-badge';
                        badge.textContent = '🔒 始终确认';
                        badge.title = '服务端安全红线，不可降级为自动执行';
                        row.append(info, badge);
                    }
                    else {
                        const select = document.createElement('select');
                        select.className = 'chat-settings-select';
                        select.setAttribute('aria-label', `${item.label} 审批策略`);
                        const current = prefs.approval.overrides?.[item.name] || 'default';
                        for (const [val, text] of [
                            ['default', '跟随预设'],
                            ['ask', '总是询问'],
                            ['auto', '自动放行'],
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
                        row.append(info, select);
                    }
                    details.append(row);
                }
            }
            if (overrideCount > 0) {
                const resetBtn = document.createElement('button');
                resetBtn.type = 'button';
                resetBtn.className = 'chat-settings-reset-btn';
                resetBtn.textContent = '恢复全部为跟随预设';
                resetBtn.addEventListener('click', () => {
                    prefs = { ...prefs, approval: { ...prefs.approval, overrides: {} } };
                    render();
                    void persistPreferences();
                });
                details.append(resetBtn);
            }
            permSec.append(details);
        }

        bodyEl.append(permSec);
    };

    const hide = () => {
        drawer.hidden = true;
        triggerBtn?.setAttribute('aria-expanded', 'false');
        returnFocus?.focus({ preventScroll: true });
    };

    const open = (fromEl) => {
        const taskPanel = panel.querySelector('#chat-task-panel');
        if (taskPanel && !taskPanel.hidden) taskPanel.hidden = true;
        returnFocus = fromEl || document.activeElement;
        drawer.hidden = false;
        triggerBtn?.setAttribute('aria-expanded', 'true');
        render();
        void loadPreferences(false);
        closeBtn?.focus({ preventScroll: true });
    };

    const toggle = (fromEl) => {
        if (drawer.hidden) open(fromEl);
        else hide();
    };

    const grantSessionAllow = (convId, tools) => {
        const existing = readSessionAllow(convId);
        const merged = [...new Set([...existing, ...(Array.isArray(tools) ? tools : [])])];
        writeSessionAllow(convId, merged);
        broadcastSettings({ t: 'session_allow_sync', convId, tools: merged });
        if (!drawer.hidden) render();
        return merged;
    };

    const clearSessionAllow = (convId) => {
        writeSessionAllow(convId, []);
        broadcastSettings({ t: 'session_allow_sync', convId, tools: [] });
        if (!drawer.hidden) render();
    };

    const handleBroadcast = (m) => {
        if (!m || m.from === engine?.windowId) return false;
        if (m.t === 'prefs_sync' && m.prefs) {
            prefs = m.prefs;
            if (Array.isArray(m.catalog)) catalog = m.catalog;
            applyUiPrefs(prefs.ui);
            if (!drawer.hidden) render();
            return true;
        }
        if (m.t === 'session_allow_sync' && m.convId != null) {
            writeSessionAllow(m.convId, Array.isArray(m.tools) ? m.tools : []);
            if (!drawer.hidden) render();
            return true;
        }
        return false;
    };

    closeBtn?.addEventListener('click', hide);
    drawer.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            e.stopPropagation();
            hide();
        }
    });
    triggerBtn?.addEventListener('click', () => toggle(triggerBtn));
    window.addEventListener('auth-change', () => {
        loadedForToken = '';
        catalog = [];
        if (!drawer.hidden) void loadPreferences(true);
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
