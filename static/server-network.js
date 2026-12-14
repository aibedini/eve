/* System network rates; one small cache read per visible page every five seconds. */
(function () {
    'use strict';
    const text = key => typeof _t === 'function' ? _t(key) : key;
    const samples = new Map();
    let payload = null;
    let receivedAt = 0;
    let timer;
    let controller;
    let stopped = false;
    let suspended = false;

    function formatRate(bytes) {
        if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return '—';
        const mbps = bytes * 8 / 1000000;
        return mbps >= 1000 ? (mbps / 1000).toFixed(2) + ' Gbps' : mbps.toFixed(2) + ' Mbps';
    }

    function createMeter() {
        const box = document.createElement('div');
        box.className = 'server-network';
        box.title = text('System network traffic, including non-VPN traffic');
        for (const [key, label, arrow] of [['upload_bps', 'Upload', '↑'], ['download_bps', 'Download', '↓']]) {
            const metric = document.createElement('div');
            metric.className = 'server-network-metric';
            const name = document.createElement('span');
            name.className = 'server-network-label';
            name.textContent = arrow + ' ' + text(label);
            const value = document.createElement('strong');
            value.dataset.networkRate = key;
            value.dir = 'ltr';
            value.textContent = '—';
            metric.append(name, value);
            box.append(metric);
        }
        const state = document.createElement('span');
        state.className = 'server-network-state';
        state.dataset.networkState = '';
        state.textContent = text('Waiting for network data');
        box.append(state);
        const health = document.createElement('span');
        health.className = 'server-network-state hidden';
        health.dataset.networkHealth = '';
        box.append(health);
        return box;
    }

    function paintMeter(box, row, fresh, state) {
        box.dataset.networkFresh = String(fresh);
        box.querySelectorAll('[data-network-rate]').forEach(node => {
            node.textContent = fresh ? formatRate(row?.[node.dataset.networkRate]) : '—';
        });
        const status = box.querySelector('[data-network-state]');
        status.textContent = state;
        status.title = row?.sampled_at ? new Date(row.sampled_at * 1000).toLocaleString() : '';
    }

    function render() {
        const now = Date.now() / 1000;
        const recent = receivedAt && now - receivedAt <= 15;
        document.querySelectorAll('[data-server-network-id]').forEach(box => {
            if (!box.firstElementChild) box.append(createMeter());
            const row = samples.get(String(box.dataset.serverNetworkId));
            const age = row ? row.age_seconds + now - receivedAt : null;
            const fresh = Boolean(box.dataset.networkDisabled !== 'true' && recent && row?.fresh && age <= 15);
            let state = text('Waiting for network data');
            if (box.dataset.networkDisabled === 'true') state = text('Network monitoring paused');
            else if (fresh) state = text('Live') + ' · ' + Math.max(0, Math.floor(age)) + 's';
            else if (row?.error === 'unsupported') state = text('Network rate unavailable in panel API');
            else if (row?.sampled_at) state = text('Network data is stale');
            else if (row?.error === 'connection' || !recent && receivedAt) state = text('Network connection unavailable');
            if (fresh && row.source) state += row.source === 'websocket' ? ' · WebSocket' : ' · REST';
            paintMeter(box.firstElementChild, row, fresh, state);
            const elapsed = now - receivedAt;
            const enabled = box.dataset.networkDisabled !== 'true';
            const live = enabled && row?.telemetry_age_seconds + elapsed <= 8;
            const health = box.querySelector('[data-network-health]');
            const stats = [];
            const percent = value => live && Number.isFinite(value) ? `${Number(value.toFixed(1))}%` : '—';
            if (live && Number.isFinite(row?.cpu_percent)) stats.push(`CPU ${percent(row.cpu_percent)}`);
            if (live && Number.isFinite(row?.memory_percent)) stats.push(`RAM ${percent(row.memory_percent)}`);
            if (health) {
                health.textContent = stats.join(' · ');
                health.classList.toggle('hidden', !stats.length);
            }
            const workspace = box.closest('.server-workspace');
            if (workspace) {
                const count = enabled && Number.isFinite(row?.online_age_seconds) && row.online_age_seconds + elapsed <= 12
                    ? row.online_count : null;
                workspace.querySelector('[data-workspace-online]').textContent = count ?? '—';
                workspace.querySelector('[data-workspace-pressure]').textContent =
                    `${percent(row?.cpu_percent)} / ${percent(row?.memory_percent)}`;
                const engine = workspace.querySelector('[data-workspace-xray]');
                const current = live && row?.xray_state;
                const value = current || engine.dataset.fallback;
                engine.textContent = value ? `Xray: ${value}${current ? '' : ' · ' + (document.documentElement.lang === 'fa' ? 'آخرین وضعیت' : 'Last known')}` : '';
                engine.classList.toggle('hidden', !value);
                engine.classList.toggle('active', value === 'running' && Boolean(current));
            }

            const card = box.closest('.server-card');
            const online = card?.querySelector('[data-online-base]');
            if (online) {
                const count = enabled && row?.online_age_seconds + elapsed <= 12 ? row?.online_count : null;
                online.textContent = count == null ? online.dataset.onlineBase : text('Online: {count}').replace('{count}', count);
                online.classList.toggle('hidden', !online.textContent);
            }
            const xray = card?.querySelector('[data-xray-base]');
            if (xray) {
                const value = (live && row?.xray_state) || xray.dataset.xrayBase;
                xray.textContent = value ? `Xray: ${value}` : '';
                xray.classList.toggle('hidden', !value);
                xray.classList.toggle('active', value === 'running');
                xray.classList.toggle('inactive', value !== 'running');
            }
        });
        document.querySelectorAll('[data-server-network-total]').forEach(box => {
            if (!box.firstChild) box.append(createMeter());
            const valid = (payload?.servers || []).filter(row => recent && row.fresh && row.age_seconds + now - receivedAt <= 15);
            const total = valid.reduce((acc, row) => ({upload_bps: acc.upload_bps + row.upload_bps,
                download_bps: acc.download_bps + row.download_bps}), {upload_bps: 0, download_bps: 0});
            const expected = payload?.totals?.expected ?? 0;
            const state = receivedAt ? `${text('Live servers')}: ${valid.length}/${expected}` : text('Waiting for network data');
            paintMeter(box.firstChild, total, valid.length > 0, state);
        });
    }

    async function poll() {
        if (document.hidden || stopped || suspended || controller) return;
        clearTimeout(timer);
        let delay = 5000;
        controller = new AbortController();
        const timeout = setTimeout(() => controller?.abort(), 10000);
        try {
            const server = document.getElementById('server-workspace')?.dataset.serverId;
            const path = '/api/servers/network' + (server ? '?server_id=' + encodeURIComponent(server) : '');
            const response = await fetch(path, {cache: 'no-store', signal: controller.signal});
            if (response.status === 401 || response.status === 403 || response.redirected) {
                stopped = true;
                throw new Error('session');
            }
            if (response.status === 429) delay = 60000;
            if (!response.ok) throw new Error('network');
            payload = await response.json();
            samples.clear();
            (payload.servers || []).forEach(row => samples.set(String(row.server_id), row));
            receivedAt = Date.now() / 1000;
        } catch (_) {
            delay = Math.max(delay, 10000);
        } finally {
            clearTimeout(timeout);
            controller = null;
            render();
            if (!stopped && !suspended && !document.hidden) timer = setTimeout(poll, delay);
        }
    }

    document.addEventListener('visibilitychange', () => {
        clearTimeout(timer);
        if (document.hidden) controller?.abort();
        else { render(); poll(); }
    });
    window.addEventListener('pagehide', () => { suspended = true; clearTimeout(timer); controller?.abort(); });
    window.addEventListener('pageshow', () => { suspended = false; render(); poll(); });
    window.EveServerNetwork = {render, formatRate};
    document.addEventListener('DOMContentLoaded', () => { render(); poll(); });
    setInterval(() => { if (!document.hidden) render(); }, 1000);
}());
