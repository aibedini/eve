(() => {
    'use strict';
    const fa = document.documentElement.lang === 'fa';
    const tr = (en, persian) => fa ? persian : en;
    const locale = fa ? 'fa-IR' : 'en';
    const number = new Intl.NumberFormat(locale, {maximumFractionDigits: 1});
    const clock = new Intl.DateTimeFormat(locale, {dateStyle: 'medium', timeStyle: 'short'});
    const display = (value, unit = '') => Number.isFinite(value) ? number.format(value) + unit : '—';
    const bytes = value => {
        if (!Number.isFinite(value) || value < 0) return '—';
        const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB', 'EB'];
        const power = Math.min(units.length - 1, Math.max(0, Math.floor(Math.log(Math.max(1, value)) / Math.log(1024))));
        return display(value / 1024 ** power, ' ' + units[power]);
    };
    const speed = value => Number.isFinite(value) ?
        (value >= 1000000 ? display(value / 1000000, ' Mbps') : display(value / 1000, ' kbps')) : '—';

    function create(serverId) {
        const details = document.createElement('details');
        details.className = 'server-api-diagnostics server-live-details';
        const title = document.createElement('summary');
        title.textContent = tr('Live server details', 'جزئیات زندهٔ سرور');
        const status = document.createElement('p');
        status.className = 'field-note';
        status.setAttribute('role', 'status');
        const content = document.createElement('div');
        details.append(title, status, content);
        let timer;
        let controller;

        function section(label, part, rows) {
            if (!rows.length) return;
            const heading = document.createElement('h3');
            heading.textContent = label;
            const caption = document.createElement('p');
            caption.className = 'field-note';
            if (part) {
                const source = {websocket: 'WebSocket', rest: 'REST', snapshot: tr('Last known', 'آخرین داده')}[part.source];
                caption.textContent = source + ' · ' + clock.format(part.at * 1000);
            }
            const list = document.createElement('ul');
            for (const [name, value] of rows) {
                const row = document.createElement('li');
                const key = document.createElement('bdi');
                key.textContent = name;
                const data = document.createElement('span');
                data.textContent = value;
                row.append(key, data);
                list.append(row);
            }
            content.append(heading);
            if (part) content.append(caption);
            content.append(list);
        }

        function render(data) {
            content.replaceChildren();
            const p = data.parts || {};
            const labels = {
                streaming: tr('Receiving WebSocket data', 'در حال دریافت دادهٔ WebSocket'),
                waiting: tr('Waiting for WebSocket · REST / last known data', 'در انتظار WebSocket · دادهٔ REST یا آخرین داده'),
                not_configured: tr('WebSocket worker is off · REST', 'پردازشگر WebSocket خاموش است · REST'),
                redis_unavailable: tr('Live data cache unavailable · REST if available', 'کش دادهٔ زنده در دسترس نیست · REST در صورت دسترسی'),
            };
            status.textContent = labels[data.worker] || '';
            const machine = p.machine?.rows;
            if (machine) {
                const fields = [
                    [tr('Disk', 'دیسک'), display(machine.disk_percent, '%')],
                    ['Swap', display(machine.swap_percent, '%')],
                    [tr('TCP / UDP connections', 'اتصال‌های TCP / UDP'), [machine.tcp, machine.udp].map(x => display(x)).join(' / ')],
                    [tr('Uptime', 'زمان کارکرد'), Number.isFinite(machine.uptime) ? display(machine.uptime / 3600, tr(' h', ' ساعت')) : '—'],
                    [tr('Load average', 'میانگین بار'), (machine.load || []).map(x => display(x)).join(' / ') || '—'],
                ];
                if (machine.xray_error) fields.push([tr('Xray error', 'خطای Xray'), machine.xray_error]);
                section(tr('Machine health', 'سلامت ماشین'), p.machine, fields);
            }
            const traffic = rows => (rows || []).map(row => [
                row.kind + ' · ' + row.tag, '↑ ' + bytes(row.up) + ' / ↓ ' + bytes(row.down),
            ]);
            section(tr('Traffic in the last sample', 'ترافیک در آخرین نمونه'), p.traffic_deltas, traffic(p.traffic_deltas?.rows));
            section(tr('Outbound counters', 'شمارندهٔ خروجی‌ها'), p.outbounds, traffic(p.outbounds?.rows));
            for (const kind of ['inbound', 'outbound']) {
                const sample = data.traffic?.[kind];
                const title = kind === 'inbound' ? tr('Inbound live / average', 'سرعت زنده و میانگین اینباند') :
                    tr('Outbound live / average', 'سرعت زنده و میانگین اوتباند');
                if (!sample) {
                    section(title, null, [[tr('Counters', 'شمارنده‌ها'), data.pending ?
                        tr('Collecting samples', 'در حال نمونه‌برداری') :
                        tr('Comparable samples unavailable', 'نمونهٔ قابل مقایسه در دسترس نیست')]]);
                    continue;
                }
                const rows = (sample.rows || []).map(row => [
                    row.label,
                    [tr('Live ', 'زنده ') + speed(row.up_bps) + ' ↑ / ' + speed(row.down_bps) + ' ↓',
                     tr('Average ', 'میانگین ') + speed(row.avg_up_bps) + ' ↑ / ' + speed(row.avg_down_bps) + ' ↓' +
                     (row.avg_seconds ? ' (' + display(row.avg_seconds, ' s') + ')' : ''),
                     tr('Share ', 'سهم ') + display(row.share, '%')].join('\n'),
                ]);
                rows.unshift([tr('Total · measured routes', 'جمع مسیرهای اندازه‌گیری‌شده'),
                    [tr('Live ', 'زنده ') + speed(sample.up_bps) + ' ↑ / ' + speed(sample.down_bps) + ' ↓',
                     tr('Average ', 'میانگین ') + speed(sample.avg_up_bps) + ' ↑ / ' + speed(sample.avg_down_bps) + ' ↓'].join('\n')]);
                section(title,
                    {source: sample.stale ? 'snapshot' : sample.source, at: sample.at}, rows);
            }
            if (Array.isArray(data.balancers)) {
                const outboundRates = new Map((data.traffic?.outbound?.rows || []).map(row => [row.tag, row]));
                const memberRates = tags => (tags || []).slice(0, 10).map(tag => {
                    const rate = outboundRates.get(tag);
                    return rate ? tag + ' · ' + speed(rate.up_bps) + ' ↑ / ' + speed(rate.down_bps) + ' ↓' : tag;
                });
                const rows = data.balancers.map(row => [
                    row.tag,
                    [row.strategy, row.members?.length ? tr('Outbound members (server-wide)', 'خروجی‌های عضو (در کل سرور)') : '',
                     ...memberRates(row.members),
                     row.override ? tr('Override ', 'مسیر اجباری ') + row.override : '',
                     row.preferred?.length ? tr('Preferred ', 'مسیر ترجیحی ') + row.preferred.join(', ') : '',
                     row.available ? '' : tr('Runtime status unavailable', 'وضعیت هسته در دسترس نیست')].filter(Boolean).join('\n'),
                ]);
                section(tr('Xray routing balancers', 'بالانسرهای مسیریابی Xray'),
                    {source: Date.now() - data.balancer_at * 1000 > 120000 ? 'snapshot' : 'rest', at: data.balancer_at},
                    rows.length ? rows : [[tr('Configured balancers', 'بالانسرهای تعریف‌شده'), '0']]);
            }
            const nodes = p.nodes?.rows || [];
            const names = new Map(nodes.map(row => [row.id, row.name || row.id]));
            section(tr('Node health', 'سلامت نودها'), p.nodes, nodes.map(row => [
                row.name || row.id, [row.state, row.xray, display(row.latency_ms, ' ms'),
                    tr('Heartbeat ', 'آخرین heartbeat ') + display(row.heartbeat_ms, ' ms'),
                    tr('Online ', 'آنلاین ') + display(row.online), 'CPU ' + display(row.cpu, '%'),
                    'RAM ' + display(row.ram, '%')].filter(Boolean).join(' · '),
            ]));
            section(tr('Online clients by node', 'کاربران آنلاین به تفکیک نود'), p.online_by_node,
                (p.online_by_node?.rows || []).map(row => [names.get(row.node) || row.node, display(row.online)]));
            section(tr('Active inbounds', 'اینباندهای دارای فعالیت'), p.active_inbounds,
                (p.active_inbounds?.rows || []).map(row => [names.get(row.node) || row.node, row.tags.join(', ')]));
            const incidents = data.incidents || [];
            if (data.worker === 'streaming' && incidents[0] && incidents[0].state !== 'running') {
                status.textContent += ' · ' + tr('Xray incident active', 'اختلال Xray فعال است');
            }
            section(tr('Xray incidents · last 24 h', 'رخدادهای Xray · ۲۴ ساعت اخیر'), null,
                incidents.map(row => [row.state === 'running' ? tr('Recovered', 'بازیابی شد') : tr('Service interruption', 'قطعی سرویس'),
                    clock.format(row.at * 1000) + (row.error ? ' · ' + row.error : '')]));
            const note = p.notification?.rows;
            if (note?.title || note?.message) {
                section(tr('Latest panel notification', 'آخرین اعلان پنل'), p.notification, [[note.title, note.message]]);
            }
            if (!content.childElementCount) status.textContent += ' · ' + tr('No recent detail samples', 'نمونهٔ جزئیات تازه موجود نیست');
        }

        async function refresh() {
            if (!details.open || document.hidden || !details.isConnected || controller) return;
            controller = new AbortController();
            const timeout = setTimeout(() => controller.abort(), 5000);
            try {
                const response = await fetch(`/api/servers/${serverId}/live-details`, {
                    cache: 'no-store', signal: controller.signal,
                });
                if (!response.ok) throw new Error('Unavailable');
                render(await response.json());
            } catch {
                status.textContent = tr('Update unavailable · showing last known details', 'به‌روزرسانی ممکن نیست · نمایش آخرین جزئیات');
            } finally {
                clearTimeout(timeout);
                controller = null;
            }
        }
        details.addEventListener('toggle', () => {
            clearInterval(timer);
            if (!details.open) {
                controller?.abort();
                return;
            }
            status.textContent = tr('Loading details…', 'در حال دریافت جزئیات…');
            refresh();
            timer = setInterval(() => {
                if (!details.isConnected) clearInterval(timer);
                else refresh();
            }, 10000);
        });
        return details;
    }

    window.EveServerLiveDetails = {create, bytes};
})();
