const SVG_NS = 'http://www.w3.org/2000/svg';

function svgEl(tag, attrs = {}) {
    const el = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
        el.setAttribute(k, String(v));
    }
    return el;
}

/**
 * Create a lightweight inline animated SVG status icon (zero external requests,
 * inherits light/dark theme colors, respects `prefers-reduced-motion`).
 * @param {'pending' | 'success' | 'error' | 'degraded' | 'flag'} kind
 */
export function createStatusIcon(kind = 'pending') {
    const wrap = document.createElement('span');
    wrap.className = `chat-status-icon is-${kind}`;
    wrap.setAttribute('aria-hidden', 'true');

    const svg = svgEl('svg', {
        viewBox: '0 0 20 20',
        width: '16',
        height: '16',
        fill: 'none',
        class: 'chat-status-svg',
    });

    if (kind === 'pending') {
        svg.appendChild(svgEl('circle', {
            cx: '10', cy: '10', r: '7.5',
            stroke: 'currentColor', 'stroke-width': '1.8', opacity: '0.24',
            class: 'chat-svg-pulse',
        }));
        svg.appendChild(svgEl('path', {
            d: 'M10 2.5A7.5 7.5 0 0 1 17.5 10',
            stroke: 'currentColor', 'stroke-width': '2', 'stroke-linecap': 'round',
            class: 'chat-svg-orbit',
        }));
        svg.appendChild(svgEl('circle', {
            cx: '10', cy: '10', r: '2.2',
            fill: 'currentColor',
            class: 'chat-svg-core',
        }));
    } else if (kind === 'success') {
        svg.appendChild(svgEl('circle', {
            cx: '10', cy: '10', r: '8',
            stroke: 'currentColor', 'stroke-width': '1.6', opacity: '0.26',
        }));
        svg.appendChild(svgEl('path', {
            d: 'M6 10.3l2.7 2.7L14.3 7.4',
            stroke: 'currentColor', 'stroke-width': '2',
            'stroke-linecap': 'round', 'stroke-linejoin': 'round',
            class: 'chat-svg-check',
        }));
    } else if (kind === 'error') {
        svg.appendChild(svgEl('circle', {
            cx: '10', cy: '10', r: '8',
            stroke: 'currentColor', 'stroke-width': '1.6', opacity: '0.28',
        }));
        svg.appendChild(svgEl('path', {
            d: 'M7 7l6 6M13 7l-6 6',
            stroke: 'currentColor', 'stroke-width': '2', 'stroke-linecap': 'round',
            class: 'chat-svg-cross',
        }));
    } else if (kind === 'flag') {
        svg.appendChild(svgEl('path', {
            d: 'M5 3.5v13M5 4.5h9l-2 3.2 2 3.3H5',
            stroke: 'currentColor', 'stroke-width': '1.7',
            'stroke-linecap': 'round', 'stroke-linejoin': 'round',
        }));
    } else {
        // degraded / info
        svg.appendChild(svgEl('circle', {
            cx: '10', cy: '10', r: '7.8',
            stroke: 'currentColor', 'stroke-width': '1.6', opacity: '0.35',
        }));
        svg.appendChild(svgEl('path', {
            d: 'M10 6.2v4.3l2.8 1.6',
            stroke: 'currentColor', 'stroke-width': '1.8',
            'stroke-linecap': 'round', 'stroke-linejoin': 'round',
        }));
    }

    wrap.appendChild(svg);
    return wrap;
}

const STICKER_MAP = {
    pending: '/stickers/v2/sikao-cardigan.webp',
    approved: '/stickers/v2/biye-cardigan.webp',
    replied: '/stickers/v2/shoudao-cardigan.webp',
    rejected: '/stickers/v2/weiqu-hoodie.webp',
    degraded: '/stickers/v2/hecha-hoodie.webp',
};

/**
 * Create a floating 泠月喵 Q-chibi sticker badge for status cards.
 * Gracefully hides itself if offline or image fails to load.
 * @param {'pending' | 'approved' | 'replied' | 'rejected' | 'degraded'} state
 */
export function createStickerBadge(state = 'pending') {
    const img = document.createElement('img');
    img.className = `chat-sticker-badge is-${state}`;
    img.src = STICKER_MAP[state] || STICKER_MAP.pending;
    img.alt = '';
    img.setAttribute('aria-hidden', 'true');
    img.loading = 'lazy';
    img.decoding = 'async';
    img.addEventListener('error', () => {
        img.style.display = 'none';
    });
    return img;
}
