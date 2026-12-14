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

    function element(tag, className, value) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (value != null) node.textContent = value;
        return node;
    }

    function sampleLabel(sample) {
        if (!sample || !Number.isFinite(sample.at) || sample.at <= 0) return '';
        const source = {websocket: 'WebSocket', rest: 'REST'}[sample.source];
        const stale = sample.stale ? tr('Last known', 'آخرین دادهٔ موجود') : '';
        return [stale, source, clock.format(sample.at * 1000)].filter(Boolean).join(' · ');
    }

    function ratePair(row, average = false) {
        const pair = element('dl', 'server-traffic-rates');
        const rates = average ? [row?.avg_up_bps, row?.avg_down_bps] : [row?.up_bps, row?.down_bps];
        const labels = [tr('Upload', 'ارسال'), tr('Download', 'دریافت')];
        rates.forEach((value, i) => {
            const rate = element('div');
            rate.append(element('dt', '', labels[i]), element('dd', '', speed(value)));
            rate.lastChild.dir = 'ltr';
            pair.append(rate);
        });
        return pair;
    }

    function disclosure(key, label, content) {
        const details = element('details', 'server-traffic-disclosure');
        details.dataset.trafficDisclosure = key;
        details.append(element('summary', '', label), content);
        return details;
    }

    function rankedRoutes(sample) {
        return [...(sample?.rows || [])].sort((a, b) => (b.share ?? -1) - (a.share ?? -1));
    }

    function routeRow(row) {
        const item = element('li', 'server-traffic-route');
        const title = element('div', 'server-traffic-line');
        title.append(element('bdi', '', row.label || row.tag));
        if (Number.isFinite(row.share)) {
            const share = element('span', 'server-traffic-share-value', display(row.share, '%'));
            share.setAttribute('aria-label', tr('Traffic share ', 'سهم ترافیک ') + share.textContent);
            title.append(share);
        }
        item.append(title);
        if (Number.isFinite(row.share)) {
            const bar = element('progress', 'server-traffic-bar');
            bar.max = 100;
            bar.value = row.share;
            bar.setAttribute('aria-hidden', 'true');
            item.append(bar);
        }
        const measurements = element('div', 'server-traffic-route-measurements');
        const current = element('div');
        current.append(element('span', 'field-note', tr('Measured speed', 'سرعت ثبت‌شده')), ratePair(row));
        measurements.append(current);
        if ([row.avg_up_bps, row.avg_down_bps].some(Number.isFinite)) {
            const average = element('div', 'server-traffic-average');
            const window = row.avg_seconds ? ' · ' + display(row.avg_seconds, tr(' s', ' ثانیه')) : '';
            average.append(element('span', '', tr('Average', 'میانگین') + window), ratePair(row, true));
            measurements.append(average);
        }
        item.append(measurements);
        return item;
    }

    function routeList(rows) {
        const list = element('ul', 'server-traffic-list');
        list.append(...rows.map(routeRow));
        return list;
    }

    function directionCard(kind, sample, pending) {
        const inbound = kind === 'inbound';
        const card = element('section', 'server-traffic-card server-traffic-' + kind);
        const header = element('header', 'server-traffic-card-head');
        header.append(element('h4', '', inbound ? tr('Inbounds', 'ورودی‌ها') : tr('Outbounds', 'خروجی‌ها')));
        card.append(header);
        if (!sample) {
            card.append(element('p', 'server-traffic-empty', pending ?
                tr('Collecting samples to calculate speed…', 'در حال جمع‌آوری نمونه برای محاسبهٔ سرعت…') :
                tr('Speed measurements unavailable', 'اندازه‌گیری سرعت در دسترس نیست')));
            return card;
        }
        const total = element('div', 'server-traffic-total');
        const totalHead = element('div', 'server-traffic-line');
        totalHead.append(element('strong', '', sample.stale ?
            tr('Last measured speed', 'آخرین سرعت ثبت‌شده') : tr('Current speed', 'سرعت فعلی')));
        totalHead.append(element('span', 'field-note', sampleLabel(sample)));
        total.append(totalHead, ratePair(sample));
        if ([sample.avg_up_bps, sample.avg_down_bps].some(Number.isFinite)) {
            const average = element('div', 'server-traffic-average');
            const window = sample.avg_seconds ? ' · ' + display(sample.avg_seconds, tr(' s', ' ثانیه')) : '';
            average.append(element('span', '', tr('Average', 'میانگین') + window), ratePair(sample, true));
            total.append(average);
        }
        const busiest = rankedRoutes(sample)[0];
        if (busiest?.share > 0) {
            const leader = element('div', 'server-traffic-average server-traffic-leader');
            const name = element('strong');
            name.append(element('bdi', '', busiest.label || busiest.tag), ' · ', display(busiest.share, '%'));
            leader.append(element('span', '', tr('Busiest route', 'پرترافیک‌ترین مسیر')), name);
            total.append(leader);
        }
        card.append(total);
        return card;
    }

    function routeCard(kind, sample) {
        const inbound = kind === 'inbound';
        const card = element('section', 'server-traffic-card server-traffic-' + kind);
        const header = element('header', 'server-traffic-card-head');
        header.append(element('h4', '', inbound ? tr('Inbound routes', 'مسیرهای ورودی') : tr('Outbound routes', 'مسیرهای خروجی')));
        header.append(element('p', 'field-note', inbound ?
            tr('Where users connect to the server', 'محل اتصال کاربران به سرور') :
            tr('Where Xray sends the traffic', 'مسیرهایی که Xray ترافیک را از آن‌ها عبور می‌دهد')));
        card.append(header);
        const rows = rankedRoutes(sample);
        if (!rows.length) {
            card.append(element('p', 'server-traffic-empty', tr('No measured routes', 'مسیری اندازه‌گیری نشده است')));
            return card;
        }
        const ranking = element('div', 'server-traffic-line server-traffic-ranking');
        ranking.append(element('h5', '', tr('Routes by traffic share', 'مسیرها بر اساس سهم ترافیک')));
        ranking.append(element('span', 'field-note', tr('Within this group', 'در همین گروه')));
        card.append(ranking, routeList(rows.slice(0, 3)));
        if (rows.length > 3) {
            card.append(disclosure(kind, tr('More routes', 'مسیرهای بیشتر') + ' (' + display(rows.length - 3) + ')',
                routeList(rows.slice(3))));
        }
        if (sample.total > rows.length) {
            card.append(element('p', 'field-note server-traffic-limit',
                (fa ? 'مسیرهای نمایش‌داده‌شده' : 'Routes shown') + ' · ' + display(rows.length) + ' / ' + display(sample.total)));
        }
        return card;
    }

    function balancerSection(data) {
        const section = element('section', 'server-traffic-balancers');
        const heading = element('header', 'server-traffic-card-head');
        const title = element('div', 'server-traffic-line');
        const count = data.balancers?.length;
        title.append(element('h4', '', tr('Xray balancers', 'بالانسرهای Xray') + (count ? ' (' + display(count) + ')' : '')));
        const stamp = sampleLabel({source: 'rest', at: data.balancer_at,
            stale: Date.now() - data.balancer_at * 1000 > 120000});
        if (stamp) title.append(element('span', 'field-note', stamp));
        heading.append(title, element('p', 'field-note',
            tr('Balancers choose from outbound members. Member speeds are measured across the server.',
                'بالانسر از بین خروجی‌های عضو مسیر را انتخاب می‌کند. سرعت هر عضو در کل سرور اندازه‌گیری می‌شود.')));
        section.append(heading);
        if (!data.balancers?.length) {
            const label = Array.isArray(data.balancers) ? tr('No balancers configured', 'بالانسری تعریف نشده است') :
                tr('Balancer configuration unavailable', 'تنظیمات بالانسر در دسترس نیست');
            section.append(element('p', 'server-traffic-empty', label));
            return section;
        }
        const outbound = data.traffic?.outbound;
        const rates = new Map((outbound?.rows || []).map(row => [row.tag, row]));
        if (outbound?.stale) {
            section.append(element('p', 'field-note server-traffic-limit', tr('Member speeds show the last known outbound sample.',
                'سرعت اعضا از آخرین نمونهٔ موجود خروجی‌ها نمایش داده می‌شود.')));
        }
        const grid = element('div', 'server-traffic-grid');
        const strategyLabels = new Map([
            ['leastPing', tr('Lowest latency', 'کمترین تأخیر')],
            ['leastLoad', tr('Lowest load', 'کمترین بار')],
            ['random', tr('Random', 'انتخاب تصادفی')],
            ['roundRobin', tr('Round robin', 'انتخاب نوبتی')],
        ]);
        for (const balancer of data.balancers) {
            const card = element('article', 'server-traffic-card server-traffic-balancer');
            const head = element('div', 'server-traffic-line');
            const name = element('h5');
            name.append(element('bdi', '', balancer.tag));
            head.append(name, element('span', 'server-traffic-state', balancer.available ?
                tr('Runtime reported', 'وضعیت اجرا دریافت شد') : tr('Runtime unavailable', 'وضعیت اجرا در دسترس نیست')));
            card.append(head);
            const config = element('dl', 'server-traffic-config');
            const strategyName = strategyLabels.get(balancer.strategy);
            const fields = [
                [tr('Strategy', 'روش انتخاب'), strategyName ? strategyName + ' (' + balancer.strategy + ')' : balancer.strategy],
                [tr('Forced route', 'مسیر اجباری'), balancer.override],
                [tr('Preferred routes', 'مسیرهای ترجیحی'), balancer.preferred?.join(', ')],
            ];
            if (!balancer.members?.length) fields.push([tr('Member selectors', 'الگوهای انتخاب اعضا'), balancer.selectors?.join(', ')]);
            for (const [label, value] of fields) {
                if (!value) continue;
                const field = element('div');
                const valueCell = element('dd');
                valueCell.append(element('bdi', '', value));
                field.append(element('dt', '', label), valueCell);
                config.append(field);
            }
            if (config.childElementCount) card.append(config);
            card.append(element('h6', '', tr('Outbound members', 'خروجی‌های عضو')));
            if (!balancer.members?.length) {
                card.append(element('p', 'field-note', tr('Member list unavailable', 'فهرست اعضا در دسترس نیست')));
            } else {
                const list = element('ul', 'server-traffic-list');
                for (const tag of balancer.members) {
                    const row = element('li', 'server-traffic-member');
                    row.append(element('bdi', '', tag), ratePair(rates.get(tag)));
                    list.append(row);
                }
                card.append(list);
            }
            grid.append(card);
        }
        section.append(grid);
        return section;
    }

    function create(serverId, root) {
        const sections = new Map([...root.querySelectorAll('[data-workspace-live]')]
            .map(node => [node.dataset.workspaceLive, node]));
        const statuses = [...root.querySelectorAll('[data-workspace-live-status]')];
        let selected;
        let latest;
        let timer;
        let controller;

        let group = 'overview';
        function section(label, part, rows, content = group === selected ? sections.get(group) : null) {
            if (!content || !rows.length) return;
            const card = document.createElement('section');
            card.className = 'server-workspace-table';
            const header = document.createElement('header');
            header.className = 'server-workspace-table-header';
            const heading = document.createElement('h4');
            heading.textContent = label;
            const caption = document.createElement('p');
            caption.className = 'field-note';
            if (part) {
                const source = {websocket: 'WebSocket', rest: 'REST', snapshot: tr('Last known', 'آخرین داده')}[part.source];
                if (source && Number.isFinite(part.at)) caption.textContent = source + ' · ' + clock.format(part.at * 1000);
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
            header.append(heading);
            if (caption.textContent) header.append(caption);
            card.append(header, list);
            content.append(card);
        }

        function renderTraffic(content, data, parts) {
            const open = new Set([...content.querySelectorAll('details[open]')].map(node => node.dataset.trafficDisclosure));
            const focused = content.contains(document.activeElement) ?
                document.activeElement.closest('details')?.dataset.trafficDisclosure : null;
            const summary = element('div', 'server-traffic-grid server-traffic-summary');
            const routes = element('div', 'server-traffic-grid');
            for (const kind of ['inbound', 'outbound']) {
                const sample = data.traffic?.[kind];
                summary.append(directionCard(kind, sample, data.pending));
                if (sample) routes.append(routeCard(kind, sample));
            }
            const panels = [summary];
            if (routes.childElementCount) panels.push(routes);
            panels.push(balancerSection(data));
            const counters = element('div', 'server-traffic-grid');
            const rawRows = part => (part?.rows || []).map(row => [
                [row.kind, row.tag].filter(Boolean).join(' · '), '↑ ' + bytes(row.up) + ' / ↓ ' + bytes(row.down),
            ]);
            section(tr('Bytes in the last sample', 'حجم در آخرین نمونه'), parts.traffic_deltas, rawRows(parts.traffic_deltas), counters);
            section(tr('Cumulative outbound counters', 'حجم تجمعی خروجی‌ها'), parts.outbounds, rawRows(parts.outbounds), counters);
            if (counters.childElementCount) panels.push(disclosure('counters', tr('Advanced counters', 'شمارنده‌های پیشرفته'), counters));
            content.replaceChildren(...panels);
            for (const details of content.querySelectorAll('details')) {
                const key = details.dataset.trafficDisclosure;
                details.open = open.has(key);
                if (focused === key) details.firstElementChild.focus({preventScroll: true});
            }
        }

        function render(data) {
            const content = sections.get(selected);
            if (!content) return;
            group = 'overview';
            const p = data.parts || {};
            const labels = {
                streaming: tr('Receiving WebSocket data', 'در حال دریافت دادهٔ WebSocket'),
                waiting: tr('Waiting for WebSocket · REST / last known data', 'در انتظار WebSocket · دادهٔ REST یا آخرین داده'),
                not_configured: tr('WebSocket worker is off · REST', 'پردازشگر WebSocket خاموش است · REST'),
                redis_unavailable: tr('Live data cache unavailable · REST if available', 'کش دادهٔ زنده در دسترس نیست · REST در صورت دسترسی'),
            };
            let status = labels[data.worker] || '';
            if (selected === 'traffic') {
                renderTraffic(content, data, p);
                statuses.forEach(node => { node.textContent = status; });
                return;
            }
            content.replaceChildren();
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

            group = 'nodes';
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
            group = 'overview';
            const incidents = data.incidents || [];
            if (data.worker === 'streaming' && incidents[0] && incidents[0].state !== 'running') {
                status += ' · ' + tr('Xray incident active', 'اختلال Xray فعال است');
            }
            section(tr('Xray incidents · last 24 h', 'رخدادهای Xray · ۲۴ ساعت اخیر'), null,
                incidents.map(row => [row.state === 'running' ? tr('Recovered', 'بازیابی شد') : tr('Service interruption', 'قطعی سرویس'),
                    clock.format(row.at * 1000) + (row.error ? ' · ' + row.error : '')]));
            const note = p.notification?.rows;
            if (note?.title || note?.message) {
                section(tr('Latest panel notification', 'آخرین اعلان پنل'), p.notification, [[note.title, note.message]]);
            }
            if (!content.childElementCount) status += ' · ' + tr('No recent detail samples', 'نمونهٔ جزئیات تازه موجود نیست');
            statuses.forEach(node => { node.textContent = status; });
        }

        async function refresh() {
            if (!sections.has(selected) || document.hidden || controller) return;
            controller = new AbortController();
            const timeout = setTimeout(() => controller.abort(), 5000);
            try {
                const response = await fetch(`/api/servers/${serverId}/live-details`, {
                    cache: 'no-store', signal: controller.signal,
                });
                if (!response.ok) throw new Error('Unavailable');
                latest = await response.json();
                render(latest);
            } catch {
                if (sections.has(selected) && !document.hidden) statuses.forEach(node => {
                    node.textContent = latest ? tr('Update unavailable · showing last known details', 'به‌روزرسانی ممکن نیست · نمایش آخرین جزئیات') :
                        tr('Detail samples are unavailable. Retrying…', 'نمونهٔ جزئیات در دسترس نیست. تلاش دوباره…');
                });
            } finally {
                clearTimeout(timeout);
                controller = null;
            }
        }
        function select(section) {
            selected = section;
            clearInterval(timer);
            if (!sections.has(section)) {
                controller?.abort();
                return;
            }
            if (latest) render(latest);
            else statuses.forEach(node => { node.textContent = tr('Loading details…', 'در حال دریافت جزئیات…'); });
            refresh();
            timer = setInterval(refresh, 10000);
        }

        document.addEventListener('visibilitychange', () => {
            if (document.hidden) controller?.abort();
            else refresh();
        });
        return {select};
    }

    window.EveServerLiveDetails = {create, bytes};
})();
