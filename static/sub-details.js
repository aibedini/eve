(() => {
    'use strict';
    const byId = id => document.getElementById(id);
    const root = byId('sub-details');
    if (!root) return;
    const fa = root.dataset.lang === 'fa';
    const locale = fa ? 'fa-IR' : 'en';
    const number = new Intl.NumberFormat(locale, {maximumFractionDigits: 2});
    const date = new Intl.DateTimeFormat(locale, {dateStyle: 'medium'});
    const clock = new Intl.DateTimeFormat(locale, {hour: '2-digit', minute: '2-digit'});
    const refresh = byId('sub-live-refresh');
    const freshness = byId('sub-live-freshness');
    const cycleDetails = byId('sub-cycle-history');
    const cycleStatus = byId('sub-cycle-state');
    const formats = byId('sub-format-links');
    let summaryTimer;
    let summaryRunning = false;
    let cycleRunning = false;

    function bytes(value) {
        const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB', 'EB'];
        let unit = 0;
        while (value >= 1024 && unit < units.length - 1) {
            value /= 1024;
            unit++;
        }
        return number.format(value) + ' ' + units[unit];
    }

    async function read(kind, force = false) {
        const url = new URL(root.dataset.url, location.href);
        if (kind) url.searchParams.set('kind', kind);
        if (force) url.searchParams.set('refresh', '1');
        const response = await fetch(url, {
            cache: 'no-store',
            headers: {'Accept': 'application/json', 'X-Eve-Subscription': root.dataset.ticket},
            signal: AbortSignal.timeout(6000),
        });
        if (!response.ok) throw new Error('Subscription details unavailable');
        return response.json();
    }

    function showFormats(items) {
        let count = 0;
        formats.querySelectorAll('[data-sub-format]').forEach(row => {
            const url = items?.[row.dataset.subFormat];
            row.querySelector('input').value = url || '';
            row.classList.toggle('hidden', !url);
            if (url) count++;
        });
        formats.classList.toggle('hidden', count === 0);
    }

    function renderSummary(data) {
        const usage = data.usage;
        if (usage) {
            const unlimited = fa ? 'نامحدود' : 'Unlimited';
            byId('sub-live-used').textContent = bytes(usage.used);
            byId('sub-live-quota').textContent = usage.quota ? bytes(usage.quota) : unlimited;
            byId('sub-live-remaining').textContent = usage.quota ? bytes(Math.max(0, usage.quota - usage.used)) : unlimited;
            byId('sub-live-progress').value = usage.quota ? Math.min(100, usage.used * 100 / usage.quota) : 0;
            if (Number.isInteger(usage.expiry)) {
                const expiry = byId('sub-expiry-text');
                expiry.dataset.liveExpiry = 'true';
                if (usage.expiry < 0) {
                    expiry.textContent = fa ? 'از اولین اتصال' : 'Starts on first connection';
                } else {
                    expiry.textContent = usage.expiry ? date.format(usage.expiry * 1000) : unlimited;
                }
            }
            const stale = data.stale || Date.now() - data.usage_at * 1000 > 75000;
            freshness.textContent = (stale ? (fa ? 'آخرین دادهٔ ثبت‌شده' : 'Last known data') :
                (fa ? 'به‌روزشده' : 'Updated')) + ' · ' + clock.format(data.usage_at * 1000);
            showFormats(usage.formats);
        } else {
            freshness.textContent = fa ? 'آخرین دادهٔ Eve' : 'Last known Eve data';
        }

        const deviceRow = byId('sub-device-slots');
        const devices = data.devices;
        if (devices) {
            const stale = Date.now() - data.devices_at * 1000 > 75000;
            const limited = fa ? `${number.format(devices.registered)} از ${number.format(devices.limit)} استفاده شده` :
                `${number.format(devices.registered)} of ${number.format(devices.limit)} used`;
            const label = devices.active ? limited : (fa ? 'بدون محدودیت دستگاه' : 'No device limit');
            byId('sub-device-count').textContent = label + (stale ? (fa ? ' · آخرین وضعیت' : ' · Last known') : '');
        }
        deviceRow.classList.toggle('hidden', !devices);
    }

    async function loadSummary(attempt = 0, force = false) {
        clearTimeout(summaryTimer);
        if (document.hidden || summaryRunning) return;
        summaryRunning = true;
        refresh.disabled = true;
        let delay = 60000;
        try {
            const data = await read(null, force);
            if (data.pending && attempt < 5) delay = 2000;
            else renderSummary(data);
        } catch {
            freshness.textContent = fa ? 'به‌روزرسانی ممکن نیست · آخرین دادهٔ ثبت‌شده' : 'Update unavailable · Last known data';
        } finally {
            summaryRunning = false;
            refresh.disabled = false;
            summaryTimer = setTimeout(() => loadSummary(delay === 2000 ? attempt + 1 : 0), delay);
        }
    }

    async function loadCycles(attempt = 0) {
        if (!cycleDetails.open || cycleRunning || document.hidden) return;
        cycleRunning = true;
        cycleStatus.textContent = fa ? 'در حال دریافت دوره‌ها…' : 'Loading cycles…';
        try {
            const data = await read('history');
            if (data.pending && attempt < 5) {
                setTimeout(() => loadCycles(attempt + 1), 2000);
                return;
            }
            if (!data.history) throw new Error('No history');
            const list = byId('sub-cycle-list');
            list.replaceChildren();
            const reasons = fa ? {renew: 'تمدید', reset: 'ریست', earlier: 'دوره‌های قدیمی‌تر'} :
                {renew: 'Renewal', reset: 'Reset', earlier: 'Earlier cycles'};
            function add(label, value) {
                const row = document.createElement('li');
                const title = document.createElement('span');
                title.textContent = label;
                const amount = document.createElement('strong');
                amount.textContent = bytes(value);
                row.append(title, amount);
                list.append(row);
            }
            add(fa ? 'دورهٔ جاری' : 'Current cycle', data.history.current);
            for (const period of data.history.periods) {
                add(`${reasons[period.reason]} · ${date.format(period.at)}`, period.used);
            }
            cycleStatus.textContent = data.stale || Date.now() - data.history_at * 1000 > 315000 ?
                (fa ? 'آخرین دوره‌های ثبت‌شده' : 'Last known cycles') : '';
        } catch {
            cycleStatus.textContent = fa ? 'دوره‌های پنل فعلاً در دسترس نیست. تاریخچهٔ Eve در پایین صفحه است.' :
                'Panel cycles are unavailable. Eve history is shown below.';
        } finally {
            cycleRunning = false;
        }
    }

    refresh.addEventListener('click', () => loadSummary(0, true));
    cycleDetails?.addEventListener('toggle', () => loadCycles());
    formats.addEventListener('click', event => {
        const row = event.target.closest('[data-sub-format]');
        if (!row) return;
        const field = row.querySelector('input');
        if (!field.value) return;
        if (event.target.closest('[data-format-copy]')) window.copyLink(field.id);
        if (event.target.closest('[data-format-qr]')) window.showQrCode(field.value);
    });
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) clearTimeout(summaryTimer);
        else {
            loadSummary();
            if (!byId('sub-cycle-list')?.children.length) loadCycles();
        }
    });
    loadSummary();
})();
