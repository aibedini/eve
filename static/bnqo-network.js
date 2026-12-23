(() => {
    'use strict';
    const root = document.getElementById('bnqo-network');
    if (!root) return;

    const copy = JSON.parse(root.dataset.copy);
    const form = root.querySelector('form');
    const errorBanner = document.getElementById('bnqo-network-error');
    const capacityStatus = document.getElementById('bnqo-capacity-status');
    const locale = document.documentElement.lang || 'en';
    const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 });
    const clock = new Intl.DateTimeFormat(locale, { dateStyle: 'short', timeStyle: 'medium' });
    const chartClock = new Intl.DateTimeFormat(locale, { hour: '2-digit', minute: '2-digit' });
    const fields = ['rx_bps', 'tx_bps'];
    const tcpKeys = ['retransmits', 'failed_connects', 'established_resets', 'established',
        'listen_overflows', 'listen_drops', 'syn_retransmits'];
    const sides = ['a', 'b'];
    const testCards = Array.from(root.querySelectorAll('[data-capacity-direction]'));
    const charts = new Map();
    let refreshRunning = false;
    let nextHistory = 0;
    let runningTest = false;
    let keepStatus = 0;

    const format = (value, units = '') =>
        Number.isFinite(value) ? `${number.format(value)}${units ? ' ' + units : ''}` : copy.unknown;
    const timestamp = (value) => value ? clock.format(new Date(value)) : copy.unknown;
    const mbps = (value) => format(Number.isFinite(value) ? value / 1e6 : null, 'Mbps');

    async function request(url, method = 'GET', body) {
        const headers = { 'X-Requested-With': 'XMLHttpRequest' };
        if (body) headers['Content-Type'] = 'application/json';
        const response = await fetch(url, {
            method, headers, body: body ? JSON.stringify(body) : undefined,
            cache: 'no-store', signal: AbortSignal.timeout(10000),
        });
        const payload = await response.json();
        if (!response.ok) {
            const error = new Error(payload.error?.message || copy.request_error);
            error.code = payload.error?.code;
            throw error;
        }
        return payload;
    }

    function values(list, entries) {
        const nodes = [];
        for (const [label, value] of entries) {
            const term = document.createElement('dt');
            term.textContent = label;
            const description = document.createElement('dd');
            const isolated = document.createElement('bdi');
            isolated.textContent = value;
            description.append(isolated);
            nodes.push(term, description);
        }
        list.replaceChildren(...nodes);
    }

    function renderEnd(side, state) {
        const block = document.getElementById('bnqo-network-' + side);
        const status = block.querySelector('[data-freshness]');
        const rates = block.querySelector('[data-rates]');
        const details = block.querySelector('[data-host]');
        const xray = block.querySelector('[data-xray]');
        const sample = state?.sample;
        if (!sample) {
            status.textContent = copy.empty;
            rates.replaceChildren();
            details.classList.add('hidden');
            xray.classList.add('hidden');
            return;
        }
        status.textContent = `${state.live ? copy.live : copy.stale} · ${copy.until} ${timestamp(sample.sampled_at)}`;
        status.classList.toggle('field-note-warn', !state.live);
        const options = document.getElementById('bnqo-ifaces-' + side);
        const interfaces = Object.keys(sample.interfaces).sort();
        if (options.dataset.names !== interfaces.join(',')) {
            options.dataset.names = interfaces.join(',');
            options.replaceChildren(...interfaces.map((name) => {
                const option = document.createElement('option');
                option.value = name;
                return option;
            }));
        }
        const name = block.dataset.interface;
        const iface = name ? sample.interfaces[name] : null;
        values(rates, iface ? [[`${copy.rx} · ${name}`, mbps(iface.rx_bps)],
            [`${copy.tx} · ${name}`, mbps(iface.tx_bps)]] : [[name ? copy.missing : copy.pick, '']]);
        const host = tcpKeys.map((key) => [copy[key], format(sample.tcp[key])]);
        host.push([copy.cpu, format(sample.busiest_cpu_pct, '%')],
            [copy.steal, format(sample.cpu_steal_pct, '%')],
            [copy.conntrack, `${format(sample.conntrack_count)} / ${format(sample.conntrack_max)}`],
            [copy.received, timestamp(sample.received_at)]);
        if (iface) {
            host.push([copy.interface_errors,
                `${format(iface.rx_errors + iface.rx_drops)} / ${format(iface.tx_errors + iface.tx_drops)}`]);
        }
        block.querySelector('[data-interval]').textContent =
            `${copy.sample_interval} · ${format(sample.interval_ms / 1000, 's')}`;
        values(block.querySelector('[data-tcp]'), host);
        details.classList.remove('hidden');
        xray.classList.toggle('hidden', !sample.xray?.tags.length);
        if (sample.xray?.tags.length) {
            xray.querySelector('[data-xray-time]').textContent = timestamp(sample.xray.sampled_at);
            values(xray.querySelector('[data-xray-values]'), sample.xray.tags.map((tag) => [
                `${tag.side} · ${tag.tag}`,
                `${copy.uplink} ${mbps(tag.uplink_bps)} / ${copy.downlink} ${mbps(tag.downlink_bps)}`,
            ]));
        }
    }

    function renderCapacity(data) {
        const pending = testCards.some((card) =>
            data.capacity[card.dataset.capacityDirection].latest?.status === 'pending');
        for (const card of testCards) {
            const test = data.capacity[card.dataset.capacityDirection];
            const button = card.querySelector('button');
            button.disabled = !data.capacity_ready || runningTest || pending;
            const result = test.result;
            const summary = card.querySelector('[data-test-result]');
            const status = test.latest?.status;
            const statusText = ({ pending: copy.pending, expired: copy.expired, failed: copy.failed })[status];
            const latestResult = result
                ? `${format(result.mbps, 'Mbps')} · ${timestamp(result.sampled_at)}${result.hit_byte_limit ? ' · ' + copy.limit : ''}`
                : copy.no_capacity;
            summary.textContent = statusText ? `${statusText} · ${latestResult}` : latestResult;
            if (test.latest?.error) summary.title = test.latest.error;
            else summary.removeAttribute('title');
            values(card.querySelector('[data-test-details]'), result ? [
                [copy.sent, format(result.bytes / 1048576, 'MiB')],
                [copy.duration, format(result.duration_ms / 1000, 's')],
                [copy.connect, format(result.connect_ms, 'ms')],
                [copy.socket_rtt, format(result.tcp_rtt_us === null ? null : result.tcp_rtt_us / 1000, 'ms')],
                [copy.retransmits, format(result.retransmits)],
            ] : []);
        }
        if (Date.now() >= keepStatus) {
            capacityStatus.textContent = pending ? copy.pending : data.capacity_ready ? '' : copy.ready;
        }
    }

    function points(rows, key, divide = 1, gap = 20000) {
        const data = [];
        let last = 0;
        for (const row of rows) {
            const x = Date.parse(row.t);
            if (last && x - last > gap) data.push({ x: last + 1, y: null });
            data.push({ x, y: Number.isFinite(row[key]) ? row[key] / divide : null });
            last = x;
        }
        return data;
    }

    function showChart(id, datasets, unit, now) {
        const holder = document.getElementById(id);
        if (!holder || !window.Chart) return;
        const hasData = datasets.some((set) => set.data.some((point) => point.y !== null));
        holder.classList.toggle('hidden', !hasData);
        if (!hasData) return;
        const css = getComputedStyle(root);
        const token = (name) => css.getPropertyValue(name).trim();
        const text = token('--text-secondary');
        const border = token('--border-color');
        const range = { min: now - 900000, max: now };
        const styled = datasets.map((set) => ({
            ...set, borderColor: token(set.color), backgroundColor: token(set.color),
            spanGaps: false, pointRadius: 0, borderWidth: 2,
        }));
        if (!charts.has(id)) {
            charts.set(id, new Chart(holder.querySelector('canvas'), {
                type: 'line', data: { datasets: styled }, options: {
                    responsive: true, maintainAspectRatio: false, animation: false, parsing: false,
                    interaction: { intersect: false, mode: 'nearest' },
                    scales: {
                        x: { type: 'linear', ...range, ticks: { color: text, maxTicksLimit: 5,
                            callback: (v) => chartClock.format(new Date(v)) }, grid: { color: border } },
                        y: { beginAtZero: true, ticks: { color: text }, grid: { color: border },
                            title: { display: true, text: unit, color: text } },
                    },
                    plugins: { legend: { labels: { color: text } } },
                },
            }));
            return;
        }
        const chart = charts.get(id);
        chart.data.datasets = styled;
        Object.assign(chart.options.scales.x, range);
        for (const scale of ['x', 'y']) {
            chart.options.scales[scale].ticks.color = text;
            chart.options.scales[scale].grid.color = border;
        }
        chart.options.scales.y.title.color = text;
        chart.options.plugins.legend.labels.color = text;
        chart.update('none');
    }

    function renderProbes(probes) {
        const box = document.getElementById('bnqo-network-probes');
        if (!box) return;
        for (const [name, rows] of Object.entries(probes)) {
            let card = box.querySelector(`[data-probe="${name}"]`);
            if (!card) {
                card = document.createElement('article');
                card.className = 'bnqo-network-end';
                card.dataset.probe = name;
                const title = document.createElement('h5');
                title.textContent = name === 'direct-tcp' ? copy.direct : copy.service;
                const list = document.createElement('dl');
                list.className = 'bnqo-network-values';
                card.append(title, list);
                box.append(card);
            }
            const row = rows[0];
            values(card.querySelector('dl'), row ? [
                [row.live ? copy.live : copy.stale, `${timestamp(row.t)} · ${row.ok ? copy.pass : row.error || copy.unknown}`],
                [name === 'direct-tcp' ? copy.connect : copy.response,
                    format(name === 'direct-tcp' ? row.tcp_ms : row.response_ms, 'ms')],
                ...(row.download_mbps == null ? [] : [[copy.download_rate, format(row.download_mbps, 'Mbps')]]),
            ] : [[copy.no_probe, '']]);
        }
    }

    async function refresh() {
        if (document.hidden || refreshRunning) return;
        refreshRunning = true;
        const history = Date.now() >= nextHistory;
        try {
            const data = await request(root.dataset.url + (history ? '?history=1' : ''));
            errorBanner.classList.add('hidden');
            for (const side of sides) renderEnd(side, data[side]);
            renderCapacity(data);
            renderProbes(data.probes);
            if (history) {
                const now = Date.parse(data.now);
                const datasets = sides.flatMap((side, index) => {
                    const state = data[side];
                    return state ? fields.map((field, direction) => ({
                        label: `${state.name} · ${direction ? copy.tx : copy.rx}`,
                        data: points(state.points, field === 'rx_bps' ? 'rx' : 'tx', 1e6),
                        color: index ? '--warning' : '--primary',
                        borderDash: direction ? [5, 4] : [],
                    })) : [];
                });
                showChart('bnqo-network-history', datasets, 'Mbps', now);
                const service = (data.probes['customer-path'] || []).slice().reverse();
                showChart('bnqo-service-history', [{
                    label: copy.service_chart, data: points(service, 'response_ms', 1, 125000),
                    color: '--primary',
                }], 'ms', now);
                nextHistory = Date.now() + 15000;
            }
        } catch {
            errorBanner.classList.remove('hidden');
            testCards.forEach((card) => { card.querySelector('button').disabled = true; });
        } finally {
            refreshRunning = false;
        }
    }

    form.addEventListener('submit', async (event) => {
        event.preventDefault();
        const values = Object.fromEntries(new FormData(form));
        for (const key of ['direct_port', 'socks5_port', 'sample_bytes']) {
            values[key] = values[key] ? Number(values[key]) : null;
        }
        for (const key of ['address_a', 'address_b', 'interface_a', 'interface_b', 'service_host', 'service_path']) {
            values[key] = values[key].trim();
        }
        const save = form.querySelector('button[type="submit"]');
        const status = document.getElementById('bnqo-save-status');
        status.textContent = copy.saving;
        save.disabled = true;
        try {
            await request(root.dataset.settings, 'PATCH', { network_settings: values });
            window.location.reload();
        } catch (error) {
            status.textContent = error.message || copy.request_error;
            save.disabled = false;
        }
    });

    for (const card of testCards) {
        card.querySelector('button').addEventListener('click', async () => {
            runningTest = true;
            testCards.forEach((item) => { item.querySelector('button').disabled = true; });
            capacityStatus.textContent = copy.pending;
            try {
                await request(root.dataset.capacity, 'POST', { direction: card.dataset.capacityDirection });
                capacityStatus.textContent = copy.queued;
            } catch (error) {
                capacityStatus.textContent = error.code === 'capacity_busy' ? copy.busy
                    : error.code === 'capacity_unavailable' ? copy.ready : copy.request_error;
            } finally {
                keepStatus = Date.now() + 10000;
                runningTest = false;
                refresh();
            }
        });
    }
    document.addEventListener('visibilitychange', refresh);
    refresh();
    window.setInterval(refresh, 5000);
})();
