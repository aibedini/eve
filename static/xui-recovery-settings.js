(() => {
    'use strict';
    const get = id => document.getElementById(id);
    const pane = get('tab-xui-recovery');
    if (!pane) return;
    const fa = document.documentElement.lang === 'fa';
    const tr = (en, persian) => fa ? persian : en;
    const root = get('xui-recovery-rules');
    const feedback = get('xui-recovery-feedback');
    const add = get('xui-recovery-add');
    const save = get('xui-recovery-save');
    const endpoint = '/api/settings/xui-recovery';
    let servers = [];
    let loaded = false;
    let loading = false;
    let dirty = false;
    const metrics = {
        cpu_percent: ['CPU ≥ %', 90],
        memory_percent: [tr('RAM ≥ %', 'رم ≥ ٪'), 90],
        network_kbps: [tr('Network ≤ kbps', 'شبکه ≤ کیلوبیت‌برثانیه'), 20],
        xray_down: [tr('Xray stopped', 'Xray متوقف'), 1],
    };

    function el(tag, cls, text) {
        const node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text) node.textContent = text;
        return node;
    }

    function field(parent, label, name, value, options, min, max) {
        const wrap = el('label', 'royalty-field');
        wrap.append(el('span', '', label));
        const control = el(options ? 'select' : 'input', options ? 'form-select' : 'form-input');
        control.name = name;
        if (options) {
            for (const [id, text] of options) {
                const option = el('option', '', text);
                option.value = id;
                control.append(option);
            }
        } else {
            control.type = min == null ? 'text' : 'number';
            if (min != null) {
                control.min = min;
                control.max = max;
                control.step = name === 'value' ? 'any' : '1';
            }
        }
        control.value = value;
        wrap.append(control);
        parent.append(wrap);
        return wrap;
    }

    function button(label, callback) {
        const node = el('button', 'btn btn-outline', label);
        node.type = 'button';
        node.addEventListener('click', callback);
        return node;
    }

    function condition(parent, data) {
        const row = el('div', 'xui-recovery-condition');
        const metric = field(row, tr('Metric', 'متریک'), 'metric', data.metric,
            Object.entries(metrics).map(([key, value]) => [key, value[0]])).lastChild;
        const value = field(row, tr('Threshold', 'آستانه'), 'value', data.value, null, 0, 1000000);
        function updateMetric() {
            value.classList.toggle('hidden', metric.value === 'xray_down');
            value.lastChild.value = metrics[metric.value][1];
        }
        metric.addEventListener('change', updateMetric);
        value.classList.toggle('hidden', metric.value === 'xray_down');
        row.append(button(tr('Remove condition', 'حذف شرط'), () => {
            if (parent.childElementCount > 1) {
                row.remove();
                dirty = true;
            }
        }));
        parent.append(row);
    }

    function rule(data, state = {}) {
        const box = el('fieldset', 'xui-recovery-rule');
        box.append(el('legend', '', tr('Recovery rule', 'قاعدهٔ بازیابی')));
        const grid = el('div', 'xui-recovery-grid');
        const choices = servers.map(server => [server.id, server.name]);
        if (data.server_id && !servers.some(server => server.id === data.server_id)) {
            choices.push([data.server_id, '#' + data.server_id]);
        }
        field(grid, tr('Server', 'سرور'), 'server_id', data.server_id, choices);
        field(grid, tr('Mode', 'حالت'), 'mode', data.mode, [
            ['off', tr('Off', 'خاموش')], ['observe', tr('Observe only', 'فقط آزمایشی')],
            ['restart', tr('Restart X-UI panel', 'ری‌استارت پنل X-UI')],
        ]);
        field(grid, tr('Match', 'ترکیب شرط‌ها'), 'join', data.join, [
            ['all', tr('All conditions (AND)', 'همهٔ شرط‌ها (و)')],
            ['any', tr('Any condition (OR)', 'هر کدام از شرط‌ها (یا)')],
        ]);
        field(grid, tr('Sustained seconds', 'مدت پایدار به ثانیه'), 'duration', data.duration, null, 30, 3600);
        field(grid, tr('Cooldown seconds', 'فاصلهٔ اقدام‌ها به ثانیه'), 'cooldown', data.cooldown, null, 900, 86400);
        const notify = field(grid, tr('Telegram destination', 'مقصد تلگرام'), 'notify', data.notify, [
            ['none', tr('No Telegram message', 'بدون پیام تلگرام')],
            ['backup', tr('Backup chat and bot', 'چت و بات بکاپ')],
            ['admins', tr('Administrators via central bot', 'مدیران با بات مرکزی')],
            ['custom', tr('Custom chat via central bot', 'چت دلخواه با بات مرکزی')],
        ]).lastChild;
        const chat = field(grid, tr('Telegram chat ID', 'شناسهٔ چت تلگرام'), 'chat_id', data.chat_id);
        const sync = () => chat.classList.toggle('hidden', notify.value !== 'custom');
        notify.addEventListener('change', sync);
        sync();
        const checks = el('div', 'xui-recovery-conditions');
        data.conditions.forEach(item => condition(checks, item));
        const actions = el('div', 'xui-recovery-actions');
        actions.append(button(tr('Add condition', 'افزودن شرط'), () => {
            if (checks.childElementCount >= 4) return;
            const used = new Set([...checks.querySelectorAll('[name="metric"]')].map(item => item.value));
            const key = Object.keys(metrics).find(item => !used.has(item));
            if (key) {
                condition(checks, {metric: key, value: metrics[key][1]});
                dirty = true;
            }
        }), button(tr('Remove rule', 'حذف قاعده'), () => {
            box.remove();
            dirty = true;
        }));
        const status = el('p', 'field-note');
        const human = {
            monitoring: tr('Monitoring', 'در حال پایش'), holding: tr('Condition held', 'شرط برقرار است'),
            cooldown: tr('Action cooldown', 'فاصلهٔ بین اقدام‌ها'), no_data: tr('No fresh data', 'دادهٔ تازه نیست'),
            insufficient_metrics: tr('Missing metrics', 'متریک کافی نیست'),
            server_ineligible: tr('Server unavailable or TLS not verified', 'سرور در دسترس نیست یا TLS تأیید نشده'),
            acknowledged: tr('Restart accepted', 'درخواست ری‌استارت پذیرفته شد'),
            observation_only: tr('Observed only', 'فقط آزمایشی'), unconfirmed: tr('Restart unconfirmed', 'ری‌استارت تأیید نشده'),
            sent: tr('Telegram sent', 'تلگرام ارسال شد'), failed: tr('Telegram delivery failed', 'ارسال تلگرام ناموفق'),
        };
        const labels = [state.state, state.result, state.telegram].filter(Boolean).map(key => human[key] || key);
        if (state.source) labels.push(state.source === 'websocket' ? 'WebSocket' : 'REST');
        if (state.attempted_at) labels.push(new Date(state.attempted_at * 1000).toLocaleString(fa ? 'fa-IR' : 'en'));
        const values = Object.entries(state.values || {}).filter(([, value]) => Number.isFinite(value))
            .map(([key, value]) => metrics[key][0] + ' ' + value);
        status.textContent = [...labels, ...values].join(' · ');
        box.append(grid, checks, actions, status);
        root.append(box);
    }

    function render(data) {
        servers = data.servers || [];
        root.replaceChildren();
        for (const entry of data.rules || []) rule(entry, data.states?.[entry.server_id]);
        add.disabled = !servers.length;
        save.disabled = false;
        dirty = false;
        loaded = true;
        renderHistory(data.history || []);
    }

    const historyList = get('xui-recovery-events');
    const historyStatus = get('xui-recovery-history-status');
    const dailyList = get('xui-daily-servers');
    const dailyStatus = get('xui-daily-status');
    const dailySave = get('xui-daily-save');
    const dailyEndpoint = endpoint + '/daily';
    const dailyDate = new Intl.DateTimeFormat(fa ? 'fa-IR' : 'en', {
        timeZone: 'Europe/Berlin', dateStyle: 'medium', timeStyle: 'short',
    });
    const dailyTime = new Intl.DateTimeFormat(fa ? 'fa-IR' : 'en', {
        timeZone: 'Europe/Berlin', hour: '2-digit', minute: '2-digit',
    });
    const onlineNumber = new Intl.NumberFormat(fa ? 'fa-IR' : 'en');
    let dailyLoading = false;

    async function loadDaily(ids) {
        if (dailyLoading) return;
        dailyLoading = true;
        dailySave.disabled = true;
        const saving = Array.isArray(ids);
        dailyStatus.textContent = saving ? tr('Saving…', 'در حال ذخیره…') : tr('Loading…', 'در حال دریافت…');
        try {
            const response = await fetch(dailyEndpoint, saving ? {
                method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(ids),
            } : {cache: 'no-store'});
            if (!response.ok) throw new Error();
            const data = await response.json();
            const cards = data.servers.map(server => {
                const card = el('fieldset', 'xui-recovery-rule');
                card.append(el('legend', '', server.name));
                const label = el('label', 'checkbox-label');
                const checkbox = el('input');
                checkbox.type = 'checkbox';
                checkbox.value = server.id;
                checkbox.checked = server.enabled;
                checkbox.disabled = !server.eligible;
                label.append(checkbox, el('span', 'checkmark'),
                    el('span', '', tr('Enable daily restart', 'فعال‌کردن ری‌استارت روزانه')));
                card.append(label);
                const min = server.minimum;
                const current = server.latest;
                if (current) {
                    card.append(el('p', 'field-note', tr('Last sample ', 'آخرین نمونه ') +
                        onlineNumber.format(current[1]) + ' · ' + dailyDate.format(current[0] * 1000) +
                        ' · ' + (current[2] === 'websocket' ? 'WebSocket' : 'REST')));
                }
                card.append(el('p', 'field-note', min ? tr('24-hour minimum ', 'کمترین آنلاین در ۲۴ ساعت ') +
                    onlineNumber.format(min[1]) + ' · ' + dailyDate.format(min[0] * 1000) :
                    tr('No recent online samples.', 'نمونهٔ تازه از تعداد آنلاین موجود نیست.')));
                const at = server.suggested_at;
                const window = at ? dailyTime.formatRange(at * 1000, (at + 1800) * 1000) : '';
                card.append(el('p', 'field-note', at ? tr('Quiet window ', 'بازهٔ خلوت ') + window +
                    ' · ' + tr('Typical online ', 'تعداد معمول آنلاین ') + onlineNumber.format(server.typical_online) :
                    tr('Learning the quiet window ', 'در حال محاسبهٔ بازهٔ خلوت ') +
                    ' · ' + onlineNumber.format(server.windows) + '/' + onlineNumber.format(48)));
                if (!server.eligible) {
                    card.append(el('p', 'field-note', tr('Restart requires a supported panel with verified HTTPS.',
                        'ری‌استارت به پنل پشتیبانی‌شده با HTTPS معتبر نیاز دارد.')));
                }
                if (server.last_run?.attempted_at) {
                    card.append(el('p', 'field-note', tr('Last restart request ', 'آخرین درخواست ری‌استارت ') +
                        dailyDate.format(server.last_run.attempted_at * 1000) + ' · ' + server.last_run.result));
                }
                return card;
            });
            dailyList.replaceChildren(...cards);
            dailyStatus.textContent = saving ? tr('Daily restart settings saved.', 'تنظیمات ری‌استارت روزانه ذخیره شد.') :
                data.servers.length ? '' : tr('No monitored servers.', 'سروری برای پایش موجود نیست.');
        } catch {
            dailyStatus.textContent = saving ? tr('Could not save daily restart settings.', 'ذخیرهٔ تنظیمات ری‌استارت روزانه ممکن نیست.') :
                tr('Could not load daily restart settings.', 'دریافت تنظیمات ری‌استارت روزانه ممکن نیست.');
        } finally {
            dailyLoading = false;
            dailySave.disabled = !dailyList.querySelector('input:enabled');
        }
    }
    get('xui-daily-refresh').addEventListener('click', () => loadDaily());
    dailySave.addEventListener('click', () => {
        const ids = [...dailyList.querySelectorAll('input:checked:enabled')].map(input => Number(input.value));
        loadDaily(ids);
    });

    function renderHistory(events) {
        const labels = {
            daily_restart: tr('Daily restart', 'ری‌استارت روزانه'),
            condition_matched: tr('Condition matched', 'شرط برقرار شد'),
            cooldown: tr('Action deferred by cooldown', 'اقدام به‌دلیل فاصلهٔ مجاز انجام نشد'),
            action: tr('Action result', 'نتیجهٔ اقدام'),
        };
        const results = {
            observation_only: tr('Observation only', 'فقط مشاهده'),
            observe: tr('Observe only', 'فقط مشاهده'),
            restart: tr('Restart mode', 'حالت ری‌استارت'),
            acknowledged: tr('Restart accepted', 'درخواست ری‌استارت پذیرفته شد'),
            unconfirmed: tr('Restart unconfirmed', 'ری‌استارت تأیید نشد'),
            sent: tr('Telegram sent', 'اعلان تلگرام ارسال شد'),
            failed: tr('Telegram delivery failed', 'ارسال اعلان تلگرام ناموفق بود'),
            not_configured: tr('Telegram destination unavailable', 'مقصد تلگرام در دسترس نیست'),
        };
        historyList.replaceChildren();
        historyStatus.textContent = events.length ? '' : tr('No recovery events recorded yet.', 'هنوز رخدادی ثبت نشده است.');
        for (const event of events) {
            const row = el('li', 'xui-recovery-event');
            const header = el('div', 'xui-recovery-event-head');
            header.append(el('strong', '', event.server_name || (event.server_id ? '#' + event.server_id : 'X-UI')));
            if (event.at) {
                const time = el('time', 'text-secondary', new Date(event.at).toLocaleString(fa ? 'fa-IR' : 'en'));
                time.dateTime = event.at;
                header.append(time);
            }
            row.append(header);
            if (!event.kind) {
                row.append(el('p', 'xui-recovery-event-message', event.message));
            } else {
                const details = [labels[event.kind], results[event.result] || event.result,
                    Number.isInteger(event.online) ? tr('Online ', 'آنلاین ') + onlineNumber.format(event.online) : '',
                    event.telegram && event.telegram !== 'disabled' ? results[event.telegram] || event.telegram : '',
                    event.source === 'websocket' ? 'WebSocket' : event.source === 'rest' ? 'REST' : '',
                    event.kind !== 'action' ? results[event.mode] : '', event.join?.toUpperCase(),
                    event.duration ? event.duration + ' s' : ''].filter(Boolean);
                row.append(el('p', 'field-note', details.join(' · ')));
                const checks = el('ul', 'xui-recovery-event-checks');
                for (const check of event.checks || []) {
                    const label = metrics[check.metric]?.[0] || check.metric;
                    const status = check.value == null ? tr('No data', 'بدون داده') :
                        check.matched ? tr('Matched', 'برقرار') : tr('Condition unmet', 'برقرار نیست');
                    const value = new Intl.NumberFormat(fa ? 'fa-IR' : 'en', {maximumFractionDigits: 2});
                    const actual = Number.isFinite(check.value) ? value.format(check.value) : '–';
                    const threshold = value.format(check.threshold);
                    const marker = event.newly_matched?.includes(check.metric) ? tr(' · New match', ' · تازه برقرار شد') : '';
                    checks.append(el('li', '', label + ' · ' + tr('Measured ', 'اندازه‌گیری ') + actual +
                        ' · ' + tr('Threshold ', 'آستانه ') + threshold + ' · ' + status + marker));
                }
                row.append(checks);
            }
            historyList.append(row);
        }
    }

    async function load() {
        if (loading) return;
        if (dirty && !window.confirm(tr('Discard unsaved edits?', 'ویرایش‌های ذخیره‌نشده کنار گذاشته شوند؟'))) return;
        loading = true;
        loadDaily();
        try {
            const res = await fetch(endpoint, {cache: 'no-store'});
            if (!res.ok) throw new Error();
            const data = await res.json();
            render(data);
            feedback.textContent = data.rules.length ? '' : tr('No recovery rules yet.', 'هنوز قاعده‌ای تعریف نشده است.');
        } catch {
            feedback.textContent = tr('Could not load recovery settings.', 'دریافت تنظیمات بازیابی ممکن نیست.');
        } finally {
            loading = false;
        }
    }

    const observer = new MutationObserver(() => {
        if (pane.classList.contains('active') && !loaded) load();
    });
    observer.observe(pane, {attributes: true, attributeFilter: ['class']});
    if (pane.classList.contains('active')) load();
    get('xui-recovery-history-refresh').addEventListener('click', async event => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
            const res = await fetch(endpoint + '/history', {cache: 'no-store'});
            if (!res.ok) throw new Error();
            renderHistory((await res.json()).history);
        } catch {
            historyStatus.textContent = tr('Could not load recovery history.', 'دریافت تاریخچه ممکن نیست.');
        } finally {
            button.disabled = false;
        }
    });
    root.addEventListener('input', () => { dirty = true; });
    get('xui-recovery-refresh').addEventListener('click', load);
    add.addEventListener('click', () => {
        const used = new Set([...root.querySelectorAll('[name="server_id"]')].map(item => Number(item.value)));
        const server = servers.find(item => !used.has(item.id));
        if (server) {
            rule({server_id: server.id, mode: 'observe', join: 'all', duration: 120, cooldown: 1800,
                notify: 'none', chat_id: '', conditions: [{metric: 'memory_percent', value: 90}]});
            dirty = true;
        }
    });
    save.addEventListener('click', async () => {
        const config = [...root.querySelectorAll('fieldset')].map(box => {
            const get = name => box.querySelector(`[name="${name}"]`).value;
            return {server_id: Number(get('server_id')), mode: get('mode'), join: get('join'), duration: Number(get('duration')),
                cooldown: Number(get('cooldown')), notify: get('notify'), chat_id: get('chat_id'),
                conditions: [...box.querySelectorAll('.xui-recovery-condition')].map(row => ({
                    metric: row.querySelector('[name="metric"]').value, value: Number(row.querySelector('[name="value"]').value),
                }))};
        });
        if (config.some(entry => entry.mode === 'restart') &&
            !window.confirm(tr('Enable automatic X-UI restart on the selected servers?', 'ری‌استارت خودکار X-UI برای سرورهای انتخاب‌شده فعال شود؟'))) return;
        save.disabled = true;
        try {
            const res = await fetch(endpoint, {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(config)});
            const data = await res.json();
            if (!res.ok) {
                feedback.textContent = data.error === 'network_requires_confirmation' ?
                    tr('For restart, combine low network with another condition using AND. Idle traffic alone is ambiguous.',
                        'برای ری‌استارت، افت شبکه را با یک شرط دیگر و ترکیب «و» قرار دهید.') :
                    tr('Could not save. Check thresholds, durations and destination.', 'ذخیره نشد. آستانه‌ها، مدت و مقصد را بررسی کنید.');
                return;
            }
            render(data);
            feedback.textContent = tr('Recovery rules saved.', 'قواعد بازیابی ذخیره شدند.');
        } catch {
            feedback.textContent = tr('Could not save recovery rules.', 'ذخیرهٔ قواعد بازیابی ممکن نیست.');
        } finally {
            save.disabled = false;
        }
    });
})();
