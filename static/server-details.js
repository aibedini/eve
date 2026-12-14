(() => {
    'use strict';
    const root = document.getElementById('server-workspace');
    if (!root || root.dataset.serverActive !== 'true') return;
    const serverId = Number(root.dataset.serverId);
    const sections = new Map([...root.querySelectorAll('[data-workspace-section]')].map(section => [section.id, section]));
    const links = [...root.querySelectorAll('.server-workspace-nav a')];
    const live = window.EveServerLiveDetails.create(serverId, root);

    function createBadge(label, className) {
        const badge = document.createElement('span');
        badge.className = className;
        badge.textContent = label;
        return badge;
    }

    function clientDirectory(serverId) {
        const fa = document.documentElement.lang === 'fa';
        const tr = (en, persian) => fa ? persian : en;
        const details = document.createElement('div');
        details.className = 'server-workspace-table server-client-directory';
        const form = document.createElement('form');
        form.className = 'server-client-controls';
        const input = document.createElement('input');
        input.type = 'search';
        input.className = 'form-input';
        input.maxLength = 120;
        input.placeholder = tr('Search accounts', 'جست‌وجوی حساب');
        input.setAttribute('aria-label', input.placeholder);
        const previous = document.createElement('button');
        const next = document.createElement('button');
        for (const [button, label] of [[previous, tr('Previous', 'قبلی')], [next, tr('Next', 'بعدی')]]) {
            button.type = 'button';
            button.textContent = label;
            button.className = 'btn btn-outline';
            button.disabled = true;
        }
        const note = document.createElement('p');
        note.className = 'field-note';
        note.setAttribute('role', 'status');
        const list = document.createElement('ul');
        form.append(input, previous, next);
        details.append(form, note, list);
        let page = 1;
        let timer;
        let request;

        async function load(number) {
            request?.abort();
            const controller = new AbortController();
            request = controller;
            previous.disabled = next.disabled = true;
            note.textContent = tr('Loading accounts…', 'در حال دریافت حساب‌ها…');
            const params = new URLSearchParams({page: number, search: input.value.trim()});
            const timeout = setTimeout(() => controller.abort(), 8000);
            try {
                const response = await fetch(`/api/servers/${serverId}/client-page?${params}`, {
                    cache: 'no-store', signal: controller.signal,
                });
                if (!response.ok) throw new Error('Unavailable');
                const data = await response.json();
                if (request !== controller) return;
                if (data.source === 'unavailable') throw new Error('Unavailable');
                page = number;
                previous.disabled = page <= 1;
                next.disabled = page * 25 >= data.total;
                const source = data.source === 'panel' ? tr('Live panel', 'پنل زنده') : tr('Last Eve snapshot', 'آخرین دادهٔ Eve');
                note.textContent = `${source} · ${tr('Page', 'صفحه')} ${page} · ${new Intl.NumberFormat(fa ? 'fa' : 'en').format(data.total)} ${tr('accounts', 'حساب')}`;
                list.replaceChildren();
                if (!data.items.length) note.textContent += ' · ' + tr('No matching accounts', 'حسابی پیدا نشد');
                for (const account of data.items) {
                    const row = document.createElement('li');
                    const email = document.createElement('bdi');
                    email.textContent = account.email;
                    const meta = document.createElement('span');
                    meta.className = 'server-client-row-meta';
                    const status = account.enabled ? tr('Enabled', 'فعال') : tr('Disabled', 'غیرفعال');
                    const strings = [status];
                    if (account.online === true) strings.push(account.activity_source === 'websocket' ?
                        tr('Online', 'آنلاین') : tr('Online in last snapshot', 'آنلاین در آخرین داده'));
                    else if (account.online === false) strings.push(tr('Offline', 'آفلاین'));
                    if (account.last_online_ms) strings.push(
                        tr('Last seen ', 'آخرین فعالیت ') + new Date(account.last_online_ms).toLocaleString(fa ? 'fa-IR' : 'en'),
                    );
                    if (Number.isFinite(account.upload_bytes) && Number.isFinite(account.download_bytes)) {
                        strings.push(EveServerLiveDetails.bytes(account.upload_bytes + account.download_bytes) +
                            (account.usage_source === 'websocket' ? ' · WS' : account.usage_source === 'rest' ? ' · REST' :
                                tr(' · Last snapshot', ' · آخرین داده')));
                    }
                    meta.textContent = strings.join(' · ');
                    row.append(email, meta);
                    list.append(row);
                }
            } catch {
                if (request === controller) {
                    list.replaceChildren();
                    note.textContent = tr('Client list unavailable', 'فهرست کاربران در دسترس نیست');
                }
            } finally {
                clearTimeout(timeout);
            }
        }
        form.addEventListener('submit', event => {
            event.preventDefault();
            clearTimeout(timer);
            load(1);
        });
        input.addEventListener('input', () => {
            clearTimeout(timer);
            timer = setTimeout(() => load(1), 300);
        });
        previous.addEventListener('click', () => load(page - 1));
        next.addEventListener('click', () => load(page + 1));
        load(1);
        return details;
    }

    function apiDiagnostics(serverId, createBadge) {
        const fa = document.documentElement.lang === 'fa';
        const tr = (en, persian) => fa ? persian : en;
        const details = document.createElement('div');
        details.className = 'server-workspace-table';
        const refresh = document.createElement('button');
        refresh.type = 'button';
        refresh.className = 'btn btn-outline';
        refresh.textContent = tr('Run checks again', 'اجرای دوبارهٔ بررسی');
        const note = document.createElement('p');
        note.className = 'field-note';
        note.setAttribute('role', 'status');
        const list = document.createElement('ul');
        details.append(note, list, refresh);
        let loading = false;
        async function loadReport() {
            if (loading) return;
            loading = true;
            refresh.disabled = true;
            note.textContent = tr('Checking panel…', 'در حال بررسی پنل…');
            const unavailable = tr('Check unavailable. Run checks again to retry.', 'بررسی در دسترس نیست. دوباره اجرا کنید.');
            try {
                const response = await fetch(`/api/servers/${serverId}/api-capabilities`, {
                    cache: 'no-store', signal: AbortSignal.timeout(40000),
                });
                if (!response.ok) throw new Error('Unavailable');
                const report = await response.json();
                const messages = {
                    listed: tr('Declared routes and live read checks', 'مسیرهای اعلام‌شده و نتیجهٔ بررسی زنده'),
                    verified_https_required: tr('Verification requires HTTPS with a valid certificate.', 'بررسی به HTTPS با گواهی معتبر نیاز دارد.'),
                    auth_unavailable: tr('Panel authentication unavailable.', 'احراز هویت پنل در دسترس نیست.'),
                    unavailable: tr('OpenAPI unavailable. Existing REST paths can still be used.', 'OpenAPI در دسترس نیست. مسیرهای فعلی REST قابل استفاده‌اند.'),
                };
                note.textContent = messages[report.state] || unavailable;
                const features = {
                    status: tr('Server status', 'وضعیت سرور'),
                    paged_clients: tr('Paged clients', 'صفحه‌بندی کاربران'),
                    slim_inbounds: tr('Slim inbounds', 'فهرست سبک اینباندها'),
                    traffic_snapshot: tr('Traffic snapshot', 'اسنپ‌شات ترافیک'),
                    node_health: tr('Node health', 'سلامت نودها'),
                    renewal_preview: tr('Renewal preview', 'پیش‌نمایش تمدید'),
                    websocket: 'WebSocket',
                };
                const states = {
                    verified: [tr('Verified', 'تأیید شد'), 'active'],
                    listed: [tr('Declared', 'اعلام شده'), 'info'],
                    unlisted: [tr('Unlisted', 'در سند نیست'), 'warning'],
                    scope_denied: [tr('Access denied', 'دسترسی رد شد'), 'warning'],
                    unavailable: [tr('Unavailable', 'در دسترس نیست'), 'warning'],
                    cookie_required: [tr('Panel password required', 'رمز ورود پنل لازم است'), 'warning'],
                    cookie_login_failed: [tr('Cookie login failed', 'ورود با کوکی ناموفق بود'), 'warning'],
                    no_status: [tr('Connected without status', 'متصل شد، بدون پیام وضعیت'), 'warning'],
                };
                list.replaceChildren();
                for (const [key, label] of Object.entries(features)) {
                    const state = states[report.features?.[key]];
                    if (!state) continue;
                    const row = document.createElement('li');
                    const name = document.createElement('span');
                    name.textContent = label;
                    row.append(name, createBadge(state[0], `badge ${state[1]}`));
                    list.append(row);
                }
                const workers = {
                    streaming: tr('Eve worker is receiving WebSocket data.', 'پردازشگر Eve دادهٔ WebSocket دریافت می‌کند.'),
                    not_configured: tr('Eve worker is disabled for this server.', 'پردازشگر Eve برای این سرور فعال نشده است.'),
                    waiting: tr('Eve worker configured. Waiting for fresh WebSocket status.', 'پردازشگر Eve تنظیم شده و منتظر پیام وضعیت تازه است.'),
                    redis_unavailable: tr('Eve worker status unavailable. Redis could not be read.', 'خواندن وضعیت پردازشگر Eve از Redis ممکن نیست.'),
                };
                if (workers[report.websocket_worker]) note.textContent += ' · ' + workers[report.websocket_worker];
            } catch {
                note.textContent = unavailable;
            } finally {
                loading = false;
                refresh.disabled = false;
            }
        }
        refresh.addEventListener('click', loadReport);
        loadReport();
        return details;
    }

    function selectSection() {
        const requested = location.hash.slice(1);
        const selected = sections.has(requested) ? requested : 'overview';
        for (const [id, section] of sections) section.classList.toggle('hidden', id !== selected);
        for (const link of links) {
            if (link.hash === '#' + selected) link.setAttribute('aria-current', 'page');
            else link.removeAttribute('aria-current');
        }
        live.select(selected);
        const target = document.getElementById('server-workspace-' + (selected === 'clients' ? 'directory' : selected));
        if (target && !target.firstChild) {
            if (selected === 'clients') target.append(clientDirectory(serverId));
            if (selected === 'diagnostics') target.append(apiDiagnostics(serverId, createBadge));
        }
    }

    window.addEventListener('hashchange', selectSection);
    selectSection();
})();
