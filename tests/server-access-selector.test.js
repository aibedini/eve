const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const read = name => fs.readFileSync(path.resolve(__dirname, '..', name), 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));

// Just enough DOM to run the selector: it parses the markup the selector writes and bubbles events.
const VOID = new Set(['input', 'br', 'img']);

class Element {
    constructor(tag = 'div', attrs = {}) {
        this.attrs = attrs;
        this.tag = tag;
        this.children = [];
        this.parent = null;
        this.listeners = {};
        this.classes = new Set((attrs.class || '').split(/\s+/).filter(Boolean));
        this.value = attrs.value || '';
        this.checked = false;
        this.indeterminate = false;
        this.disabled = false;
        this.style = {};
        this.markup = '';
    }
    get classList() {
        const c = this.classes;
        return {
            add: x => c.add(x), remove: x => c.delete(x), contains: x => c.has(x),
            toggle: x => (c.has(x) ? c.delete(x) : c.add(x)),
        };
    }
    get dataset() {
        return Object.fromEntries(Object.entries(this.attrs)
            .filter(([k]) => k.startsWith('data-'))
            .map(([k, v]) => [k.slice(5).replace(/-(\w)/g, (_, ch) => ch.toUpperCase()), v]));
    }
    get innerHTML() { return this.markup; }
    set innerHTML(html) {
        this.markup = html;
        this.children = [];
        const stack = [this];
        for (const [, close, tag, rawAttrs, selfClosed] of
            html.matchAll(/<(\/?)([a-z][\w-]*)((?:[^>"']|"[^"]*"|'[^']*')*?)(\/?)>/gi)) {
            if (close) { stack.pop(); continue; }
            const attrs = {};
            for (const [, name, value] of rawAttrs.matchAll(/([\w-]+)(?:="([^"]*)")?/g)) attrs[name] = value || '';
            const node = new Element(tag, attrs);
            node.parent = stack[stack.length - 1];
            node.parent.children.push(node);
            if (!selfClosed && !VOID.has(tag)) stack.push(node);
        }
    }
    matches(selector) {
        return selector.split(',').some(part => {
            const [name, state] = part.trim().split(':');
            return this.classes.has(name.slice(1)) && (!state || this.checked);
        });
    }
    querySelectorAll(selector) {
        return this.children.flatMap(c => [...(c.matches(selector) ? [c] : []), ...c.querySelectorAll(selector)]);
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
    closest(selector) { return this.matches(selector) ? this : this.parent?.closest(selector) || null; }
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
    emit(type) {
        for (let node = this; node; node = node.parent) (node.listeners[type] || []).forEach(fn => fn({ target: this }));
    }
    focus() {}
}

function sandboxWith(extra = {}) {
    const elements = new Map();
    const requests = [];
    const byId = id => {
        if (!elements.has(id)) elements.set(id, new Element());
        return elements.get(id);
    };
    const sandbox = {
        console: { error: () => {} }, AbortController,
        setTimeout: () => 0, clearTimeout: () => {},
        document: { getElementById: byId, addEventListener: () => {}, querySelector: () => null },
        fetch: (url, options = {}) => new Promise((resolve, reject) => requests.push({
            url, options,
            reply: body => resolve({ ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) }),
            fail: reject,
        })),
        _t: text => text,
        ...extra,
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(read('static/eve-actions.js'), sandbox);
    vm.runInContext(read('static/server-access-selector.js'), sandbox);
    return { sandbox, byId, requests, run: code => vm.runInContext(code, sandbox) };
}

const inbound = (id, remark = `in-${id}`) => ({ id, remark, protocol: 'vless', port: 400 + id });
const SERVERS = [
    { id: 1, name: 'A', host: 'https://a', enabled: true, inbounds: [inbound(5), inbound(6)] },
    { id: 2, name: 'B', host: 'https://b', enabled: true, inbounds: [inbound(7)] },
    { id: 3, name: 'C', host: 'https://c', enabled: false, inbounds: [] },
];

function page(value, extra) {
    const p = sandboxWith();
    p.sandbox.options = { inputId: 'rules', listId: 'list', selectAllId: 'all', counterId: 'counter', ...extra };
    p.run('var selector = createServerAccessSelector(options)');
    p.rules = p.byId('rules');
    p.rules.value = value;
    p.card = id => p.byId('list').querySelectorAll('.server-accordion').find(c => c.dataset.serverId === String(id));
    p.boxes = id => p.card(id).querySelectorAll('.inbound-checkbox').map(b => b.checked);
    p.serverBox = id => p.card(id).querySelector('.server-checkbox');
    p.click = (box, checked) => { box.checked = checked; box.emit('change'); };
    p.load = async (servers = SERVERS) => {
        p.run('selector.show()');
        p.requests.at(-1).reply({ success: true, servers });
        await flush();
    };
    return p;
}

test('loading and painting never rewrite the stored value', async () => {
    for (const value of ['*', '[1,2]', '1, 2', '[{"server_id":1,"inbounds":[5,99]}]',
        '[{"server_id":2,"inbounds":[]},{"server_id":3,"inbounds":[8]}]', '[]']) {
        const p = page(value);
        await p.load();
        assert.equal(p.rules.value, value);
    }
});

test('paints what the rules grant, including legacy id lists and empty inbound lists', async () => {
    const legacy = page('[1,2]');
    await legacy.load();
    assert.deepEqual(legacy.boxes(1), [true, true]);
    assert.equal(legacy.byId('counter').innerText, '2 / 3');

    const p = page('[{"server_id":1,"inbounds":[5]},{"server_id":2,"inbounds":[]},{"server_id":3,"inbounds":[]}]');
    await p.load();
    assert.deepEqual(p.boxes(1), [true, false]);
    assert.equal(p.serverBox(1).indeterminate, true);
    assert.deepEqual(p.boxes(2), [false]);
    assert.equal(p.serverBox(2).checked, false);
    assert.equal(p.serverBox(3).checked, false);
    assert.equal(p.byId('all').indeterminate, true);
});

test('a toggle changes only its own server and keeps uncached and empty rules', async () => {
    const p = page('[{"server_id":1,"inbounds":[5]},{"server_id":2,"inbounds":[]},{"server_id":3,"inbounds":[8]}]');
    await p.load();

    p.click(p.card(1).querySelectorAll('.inbound-checkbox')[1], true);

    assert.deepEqual(JSON.parse(p.rules.value), [
        { server_id: 1, inbounds: '*' }, { server_id: 2, inbounds: [] }, { server_id: 3, inbounds: [8] }]);

    p.click(p.serverBox(1), false);
    assert.deepEqual(JSON.parse(p.rules.value),
        [{ server_id: 2, inbounds: [] }, { server_id: 3, inbounds: [8] }]);
    assert.deepEqual(p.boxes(1), [false, false]);
});

test('toggling one server of "*" keeps the others, and restoring it gives "*" again', async () => {
    const p = page('*');
    await p.load();

    p.click(p.serverBox(3), false);
    assert.deepEqual(JSON.parse(p.rules.value),
        [{ server_id: 1, inbounds: '*' }, { server_id: 2, inbounds: '*' }]);
    p.click(p.serverBox(3), true);
    assert.equal(p.rules.value, '*');
});

test('select all writes "*" or nothing', async () => {
    const p = page('[{"server_id":1,"inbounds":[5]}]');
    await p.load();

    p.click(p.byId('all'), true);
    assert.equal(p.rules.value, '*');
    assert.equal(p.byId('counter').innerText, '3 / 3');
    p.click(p.byId('all'), false);
    assert.equal(p.rules.value, '[]');
    assert.equal(p.byId('counter').innerText, '0 / 3');
});

test('a late response paints the record that is open now', async () => {
    const p = page('*');
    p.run('selector.show()');
    p.rules.value = '[{"server_id":2,"inbounds":"*"}]';
    p.run('selector.show()');
    assert.equal(p.requests.length, 1);

    p.requests[0].reply({ success: true, servers: SERVERS });
    await flush();

    assert.deepEqual(p.boxes(1), [false, false]);
    assert.deepEqual(p.boxes(2), [true]);
    assert.equal(p.rules.value, '[{"server_id":2,"inbounds":"*"}]');
});

test('a failed load offers a retry, and a later failure keeps the list', async () => {
    const p = page('*');
    p.run('selector.show()');
    assert.match(p.byId('list').innerHTML, /Loading servers/);
    assert.equal(p.byId('all').disabled, true);
    p.requests[0].fail(new Error('aborted'));
    await flush();

    p.byId('list').querySelector('.selector-retry').emit('click');
    assert.equal(p.requests.length, 2);
    p.requests[1].reply({ success: true, servers: SERVERS });
    await flush();
    p.run('selector.show()');
    p.requests[2].fail(new Error('offline'));
    await flush();

    assert.ok(p.card(1));
});

test('server and inbound names are escaped', async () => {
    const attack = '<img src=x data-onerror="alert(1)">';
    const p = page('*');
    await p.load([{ id: 1, name: attack, host: attack, enabled: true, inbounds: [inbound(5, attack)] }]);

    assert.doesNotMatch(p.byId('list').innerHTML, /<img/);
    assert.match(p.byId('list').innerHTML, /&lt;img src=x/);
});

// The Users page script, with the Jinja expressions blanked.
const adminsTemplate = read('templates/admins.html');
const adminsScript = adminsTemplate
    .slice(adminsTemplate.lastIndexOf('<script nonce'), adminsTemplate.lastIndexOf('</script>'))
    .replace(/^<script[^>]*>/, '')
    .replace(/\{\{.*?\}\}/g, 'false');

function adminsPage(stored) {
    const p = sandboxWith({ showToast: () => {}, EveDate: { formatDate: value => value } });
    p.run(adminsScript);
    p.run(`admins = [{id: 4, username: 'r', role: 'reseller', credit: 0, allowed_servers: ${JSON.stringify(stored)}}]`);
    const button = new Element('button');
    p.sandbox.button = button;
    p.save = () => {
        p.run('saveAdmin(button)');
        const request = p.requests.at(-1);
        return { request, button, body: JSON.parse(request.options.body) };
    };
    return p;
}

test('the Users page no longer asks for the client inventory', () => {
    assert.doesNotMatch(adminsTemplate, /\/api\/refresh/);
});

test('an untouched edit leaves the stored access out of the save and locks the button', async () => {
    for (const stored of ['*', [], [1, 2], [{ server_id: 1, inbounds: [] }], '1,2']) {
        const p = adminsPage(stored);
        p.run('editAdmin(4)');
        p.requests[0].reply({ success: true, servers: SERVERS });
        await flush();

        const { request, button, body } = p.save();
        assert.equal(request.url, '/api/admins/4');
        assert.equal('allowed_servers' in body, false);
        assert.equal(button.disabled, true);
        request.fail(new Error('offline'));
        await flush();
        assert.equal(button.disabled, false);
    }
});

test('a toggled edit and a new user send the selection', async () => {
    const p = adminsPage([{ server_id: 1, inbounds: [5] }, { server_id: 3, inbounds: [8] }]);
    p.run('editAdmin(4)');
    p.requests[0].reply({ success: true, servers: SERVERS });
    await flush();
    const box = p.byId('server-list').querySelectorAll('.inbound-checkbox')[1];
    box.checked = true;
    box.emit('change');
    assert.deepEqual(p.save().body.allowed_servers,
        [{ server_id: 1, inbounds: '*' }, { server_id: 3, inbounds: [8] }]);

    p.run('openAddAdminModal()');
    p.byId('admin-username').value = 'new';
    p.byId('admin-password').value = 'Str0ng!pass';
    p.sandbox.document.querySelector = () => Object.assign(new Element(), { querySelector: () => new Element() });
    assert.equal(p.save().body.allowed_servers, '*');
});
