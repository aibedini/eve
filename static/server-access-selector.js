/*
 * Server/inbound access selector shared by the Users and Subscription Manager pages.
 *
 * The hidden input holds the rules: '*' or [{server_id, inbounds: '*' | [ids]}].
 * Painting only reads it; only the user's toggles write it. An empty inbound list
 * grants no inbound on the server side, so it is painted as nothing selected.
 */
async function fetchJsonWithTimeout(url) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 20000);
    try {
        const response = await fetch(url, { cache: 'no-store', signal: controller.signal });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return await response.json();
    } finally {
        clearTimeout(timer);
    }
}

// Every stored shape (including the legacy server-id lists) to '*' or a list of rules.
function normalizeAccessRules(raw) {
    if (!raw) return [];
    if (raw === '*') return '*';
    if (typeof raw === 'string') {
        const trimmed = raw.trim();
        if (trimmed === '*') return '*';
        try {
            return normalizeAccessRules(JSON.parse(trimmed));
        } catch (e) {
            const ids = trimmed.split(',').map(v => parseInt(v.trim())).filter(v => !isNaN(v));
            return ids.map(id => ({ server_id: id, inbounds: '*' }));
        }
    }

    const merged = new Map();
    (Array.isArray(raw) ? raw : [raw]).forEach(item => {
        let serverId;
        let inbounds = '*';
        if (typeof item === 'number' || (typeof item === 'string' && item.trim() !== '*')) {
            serverId = parseInt(item);
        } else if (item && typeof item === 'object') {
            serverId = parseInt(item.server_id || item.server || item.id);
            const value = item.inbounds;
            if (Array.isArray(value)) {
                inbounds = value.map(v => parseInt(v)).filter(v => !isNaN(v));
            } else if (!(value === undefined || String(value).trim() === '*')) {
                inbounds = isNaN(parseInt(value)) ? [] : [parseInt(value)];
            }
        }
        if (!serverId) return;

        const existing = merged.get(serverId);
        if (existing === '*' || inbounds === '*') merged.set(serverId, '*');
        else merged.set(serverId, new Set([...(existing || []), ...inbounds]));
    });

    return Array.from(merged, ([server_id, inbounds]) => ({
        server_id,
        inbounds: inbounds === '*' ? '*' : Array.from(inbounds)
    }));
}

// Map of server id to '*' or a list of inbound ids.
function accessRuleMap(raw, serverIds) {
    const value = normalizeAccessRules((raw || '').trim());
    return new Map(value === '*'
        ? serverIds.map(id => [id, '*'])
        : value.map(rule => [rule.server_id, rule.inbounds]));
}

// Only the touched server changes (`rule` null clears it); every other saved rule is kept as it was.
function accessAfterToggle(raw, serverIds, serverId, rule) {
    const rules = accessRuleMap(raw, serverIds);
    if (rule === null) rules.delete(serverId);
    else rules.set(serverId, rule);
    if (serverIds.length && serverIds.every(id => rules.get(id) === '*')) return '*';
    return JSON.stringify(Array.from(rules, ([server_id, inbounds]) => ({ server_id, inbounds })));
}

// `inboundExtra(server, inbound)` returns markup placed beside each inbound row.
function createServerAccessSelector({ inputId, listId, selectAllId, counterId, inboundExtra }) {
    const input = document.getElementById(inputId);
    const list = document.getElementById(listId);
    const selectAll = document.getElementById(selectAllId);
    const counter = document.getElementById(counterId);
    let servers = null;     // servers with their inbounds, once loaded on this page
    let request = null;

    const cards = () => Array.from(list.querySelectorAll('.server-accordion'));
    const serverIds = () => servers.map(s => s.id);

    function inboundMarkup(server, inbound) {
        const row = `
            <label class="inbound-item checkbox-label">
                <input type="checkbox" class="inbound-checkbox" value="${eveAttr(inbound.id)}">
                <span class="checkmark"></span>
                <div class="inbound-details">
                    <span class="inbound-name">${eveAttr(inbound.remark || _t('Inbound'))}</span>
                    <span class="protocol-badge">${eveAttr(inbound.protocol)}</span>
                    <span class="port-number">:${eveAttr(inbound.port)}</span>
                </div>
            </label>`;
        return inboundExtra
            ? `<div class="inbound-row-wrap">${row}${inboundExtra(server, inbound)}</div>`
            : row;
    }

    function serverMarkup(server, index) {
        const inbounds = server.inbounds.length
            ? server.inbounds.map(inbound => inboundMarkup(server, inbound)).join('')
            : `<div class="inbound-empty">${_t('No inbounds found')}</div>`;
        return `
            <div class="server-accordion ${index === 0 ? 'open' : ''}" data-server-id="${eveAttr(server.id)}">
                <div class="server-accordion-header">
                    <label class="checkbox-label">
                        <input type="checkbox" class="server-checkbox">
                        <span class="checkmark"></span>
                    </label>
                    <div class="header-content">
                        <div class="server-info-block">
                            <span class="server-name">${eveAttr(server.name)}</span>
                            <span class="server-host">${eveAttr(server.host)}</span>
                        </div>
                        <div style="display: flex; align-items: center;">
                            <span class="status-dot ${server.enabled ? '' : 'disabled'}" title="${server.enabled ? 'Online' : 'Disabled'}"></span>
                            <span class="chevron">▾</span>
                        </div>
                    </div>
                </div>
                <div class="inbound-list">
                    <div class="inbound-list-header">
                        <label class="checkbox-label">
                            <input type="checkbox" class="inbound-select-all">
                            <span class="checkmark"></span>
                        </label>
                        <div class="inbound-header-text">
                            <span>${_t('Select All Inbounds')}</span>
                            <span class="count-pill inbound-counter">0 / 0</span>
                        </div>
                    </div>
                    ${inbounds}
                </div>
            </div>`;
    }

    function render() {
        selectAll.disabled = !servers;
        if (!servers) {
            selectAll.checked = false;
            selectAll.indeterminate = false;
            counter.innerText = '0 / 0';
            list.innerHTML = `<div class="inbound-empty">${_t('Loading servers...')}</div>`;
            return;
        }
        list.innerHTML = servers.map(serverMarkup).join('');
        paint();
    }

    function paint() {
        if (!servers) return;
        const rules = accessRuleMap(input.value, serverIds());
        cards().forEach(card => {
            const rule = rules.get(Number(card.dataset.serverId));
            card.querySelector('.server-checkbox').checked = rule === '*' || !!rule?.length;
            card.querySelectorAll('.inbound-checkbox').forEach(box => {
                box.checked = rule === '*' || !!rule?.includes(Number(box.value));
            });
            updateCard(card);
        });
        updateTotals();
    }

    function updateCard(card) {
        const boxes = card.querySelectorAll('.inbound-checkbox');
        const checked = card.querySelectorAll('.inbound-checkbox:checked').length;
        card.querySelector('.inbound-counter').innerText = `${checked} / ${boxes.length}`;

        const serverBox = card.querySelector('.server-checkbox');
        // A server without inbounds is selected or not by its own checkbox.
        const all = boxes.length ? checked === boxes.length : serverBox.checked;
        [card.querySelector('.inbound-select-all'), serverBox].forEach(box => {
            box.checked = all;
            box.indeterminate = !all && checked > 0;
        });
    }

    function updateTotals() {
        const boxes = cards().map(card => card.querySelector('.server-checkbox'));
        const checked = boxes.filter(box => box.checked).length;
        const all = boxes.length > 0 && checked === boxes.length;
        counter.innerText = `${checked} / ${boxes.length}`;
        selectAll.checked = all;
        selectAll.indeterminate = !all && (checked > 0 || boxes.some(box => box.indeterminate));
    }

    function writeRule(card) {
        const total = card.querySelectorAll('.inbound-checkbox').length;
        const ids = Array.from(card.querySelectorAll('.inbound-checkbox:checked'), box => Number(box.value));
        const selected = total ? ids.length > 0 : card.querySelector('.server-checkbox').checked;
        input.value = accessAfterToggle(
            input.value, serverIds(), Number(card.dataset.serverId),
            selected ? (ids.length === total ? '*' : ids) : null);
        updateCard(card);
        updateTotals();
    }

    function load() {
        request ??= (async () => {
            try {
                const data = await fetchJsonWithTimeout('/api/servers/inbounds');
                if (!data.success) throw new Error(data.error);
                // Re-rendering closes accordions, so only do it when something changed.
                if (JSON.stringify(data.servers) !== JSON.stringify(servers)) {
                    servers = data.servers;
                    render();
                }
            } catch (e) {
                console.error('Error loading servers:', e);
                if (!servers) {
                    list.innerHTML = `
                        <div class="inbound-empty">
                            <p>${_t('Could not load servers')}</p>
                            <button type="button" class="btn btn-secondary selector-retry">${_t('Retry')}</button>
                        </div>`;
                }
            } finally {
                request = null;
            }
        })();
        return request;
    }

    // Call after setting the hidden input: paints it and refreshes the list.
    function show() {
        render();
        return load();
    }

    list.addEventListener('click', event => {
        if (event.target.closest('.selector-retry')) {
            show();
            return;
        }
        const header = event.target.closest('.server-accordion-header');
        if (header && !event.target.closest('.checkbox-label')) {
            header.closest('.server-accordion').classList.toggle('open');
        }
    });

    list.addEventListener('change', event => {
        const card = event.target.closest('.server-accordion');
        if (!card) return;
        if (!event.target.classList.contains('inbound-checkbox')) {
            // The server checkbox and "Select All Inbounds" drive the whole card.
            card.querySelectorAll('.server-checkbox, .inbound-checkbox').forEach(box => {
                box.checked = event.target.checked;
                box.indeterminate = false;
            });
        }
        writeRule(card);
    });

    selectAll.addEventListener('change', () => {
        input.value = selectAll.checked ? '*' : '[]';
        paint();
    });

    return { load, show };
}
