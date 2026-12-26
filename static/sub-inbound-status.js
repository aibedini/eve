(function () {
    'use strict';

    function start() {
        const section = document.getElementById('sub-inbound-status');
        if (!section) return;
        const grid = document.getElementById('sub-inbound-grid');
        const checked = document.getElementById('sub-inbound-checked');
    const activeCount = document.getElementById('sub-inbound-active-count');
    const disabledCount = document.getElementById('sub-inbound-disabled-count');
    const toggle = document.getElementById('sub-inbound-toggle');
    const body = document.getElementById('sub-inbound-body');
    const arrow = document.getElementById('sub-inbound-arrow');
        const fa = section.dataset.lang === 'fa';
        const labels = fa
      ? { active: 'متصل', disabled: 'عدم اتصال', unknown: 'نامشخص', empty: 'اینباندی برای این اشتراک پیدا نشد.', checked: 'آخرین بررسی: ', activeCount: 'متصل', disabledCount: 'عدم اتصال', ping: 'پینگ' }
      : { active: 'Connected', disabled: 'Disconnected', unknown: 'Unknown', empty: 'No inbounds found for this subscription.', checked: 'Last checked: ', activeCount: 'connected', disabledCount: 'disconnected', ping: 'Ping' };
        let lastItems = [];
        let lastCheckedAt = null;
        let lastRequestAt = 0;
        let refreshing = false;

        function render(items, checkedAt, showPing = false) {
            grid.replaceChildren();
      activeCount.textContent = items.filter((item) => item.state === 'active').length;
      disabledCount.textContent = items.filter((item) => item.state === 'disabled').length;
            const date = checkedAt && new Date(checkedAt);
            const dateText = date && !Number.isNaN(date.getTime())
                ? new Intl.DateTimeFormat(fa ? 'fa-IR' : 'en-US', {
                    dateStyle: 'short', timeStyle: 'short'
                }).format(date)
                : '';
            if (!items.length) {
                const empty = document.createElement('p');
                empty.className = 'field-note';
                empty.textContent = labels.empty;
                grid.append(empty);
            }
            for (const item of items) {
                const card = document.createElement('div');
                card.className = 'sub-inbound-card sub-inbound-card--' + item.state;
                const flag = document.createElement('span');
                flag.className = 'sub-inbound-flag';
                const emoji = String(item.name || '').match(/[\u{1F1E6}-\u{1F1FF}]{2}/u);
                const code = emoji && window.EveFlags && window.EveFlags.codeFromEmoji(emoji[0]);
                if (code && window.EveFlags.flagUrl) {
                    const image = document.createElement('img');
                    image.src = window.EveFlags.flagUrl(code);
                    image.alt = code.toUpperCase();
                    image.loading = 'lazy';
                    flag.append(image);
                } else {
                    flag.textContent = '◎';
                    flag.setAttribute('aria-hidden', 'true');
                }
                const name = document.createElement('strong');
                name.className = 'sub-inbound-name';
                name.textContent = String(item.name || 'Inbound').replace(/[\u{1F1E6}-\u{1F1FF}]{2}/gu, '').trim() || 'Inbound';
                const state = document.createElement('span');
                state.className = 'sub-inbound-state';
                state.textContent = labels[item.state] || labels.unknown;
                card.append(flag, name, state);
        const ping = Number(item.ping_ms);
        if (showPing && item.state === 'active') {
          const pingLabel = document.createElement('span');
          pingLabel.className = 'sub-inbound-time';
          const value = item.ping_ms != null && Number.isFinite(ping) && ping >= 0
            ? `${Math.round(ping)} ms` : (fa ? 'در دسترس نیست' : 'Unavailable');
          pingLabel.textContent = `${labels.ping} TCP: ${value}`;
          pingLabel.title = fa ? 'اندازه‌گیری از پایشگر BNQO' : 'Measured from the BNQO monitor';
          card.append(pingLabel);
                }
                grid.append(card);
            }
            checked.textContent = dateText ? labels.checked + dateText : '';
            if (body.dataset.open === 'true' && body.style.maxHeight !== 'none') {
                body.style.maxHeight = `${body.scrollHeight}px`;
            }
        }

        const reachNotice = document.getElementById('sub-reach-notice');
        function showNotice(notice) {
            if (!reachNotice) return;
            reachNotice.textContent = notice ? notice.text : '';
            reachNotice.classList.toggle('hidden', !notice);
        }

        async function refresh() {
            if (refreshing) return;
            refreshing = true;
            lastRequestAt = Date.now();
            try {
                const response = await fetch(section.dataset.statusUrl, { cache: 'no-store', credentials: 'same-origin' });
                if (!response.ok && response.status !== 503) throw new Error('status unavailable');
                const payload = await response.json();
                showNotice(payload.notice);
                if (!response.ok) throw new Error('status unavailable');
                lastItems = Array.isArray(payload.inbounds) ? payload.inbounds : [];
                lastCheckedAt = payload.checked_at;
                render(lastItems, lastCheckedAt, payload.show_ping === true);
            } catch (_) {
                const unknown = lastItems.length
                    ? lastItems.map((item) => ({ ...item, state: 'unknown', ping_ms: null }))
                    : [{ name: fa ? 'وضعیت سرورها' : 'Server status', state: 'unknown' }];
                render(unknown, lastCheckedAt);
            } finally {
                refreshing = false;
            }
        }

        try {
            lastItems = JSON.parse(section.dataset.inbounds || '[]');
            lastCheckedAt = section.dataset.checkedAt || null;
            render(lastItems, lastCheckedAt);
        } catch (_) {
            lastItems = [];
        }
        window.setInterval(() => {
            if (document.visibilityState === 'visible' && body.dataset.open === 'true') refresh();
        }, 300000);
        if (window.ResizeObserver) {
            new window.ResizeObserver(() => {
                if (body.dataset.open === 'true' && body.style.maxHeight !== 'none') {
                    body.style.maxHeight = `${body.scrollHeight}px`;
                }
            }).observe(body.firstElementChild);
        }
        body.addEventListener('transitionend', (event) => {
            if (event.propertyName === 'max-height' && body.dataset.open === 'true') {
                body.style.maxHeight = 'none';
            }
        });
        toggle.addEventListener('click', () => {
            const open = body.dataset.open !== 'true';
            body.dataset.open = String(open);
            toggle.setAttribute('aria-expanded', String(open));
            if (open) {
                body.style.maxHeight = `${body.scrollHeight}px`;
                if (Date.now() - lastRequestAt >= 300000) refresh();
            } else {
                body.style.maxHeight = `${body.scrollHeight}px`;
                void body.offsetHeight;
                body.style.maxHeight = '0px';
            }
            arrow.classList.toggle('sub-inbound-arrow-open', open);
        });
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
    else start();
}());
