const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const read = name => fs.readFileSync(path.resolve(__dirname, '..', name), 'utf8');
const template = read('templates/sub_manager.html');
const script = template.slice(template.indexOf('// Announcements Logic'), template.indexOf('// Online Chat Scripts Logic'));

const flush = () => new Promise(resolve => setImmediate(resolve));

function element() {
    const classes = new Set();
    return {
        value: '', innerHTML: '', style: {}, checked: false, disabled: false,
        classList: { add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c) },
        querySelector: () => null, querySelectorAll: () => [], appendChild: () => {}, addEventListener: () => {},
    };
}

function page() {
    const elements = new Map();
    const requests = [];
    const toasts = [];
    const byId = id => {
        if (!elements.has(id)) elements.set(id, element());
        return elements.get(id);
    };
    class Quill {
        static import() { return {}; }
        static register() {}
        constructor() { this.root = element(); }
        getModule() { return { addHandler: () => {}, container: element() }; }
        format() {}
        on() {}
        setContents() { this.root.innerHTML = ''; }
    }
    const sandbox = {
        console: { error: () => {} }, AbortController, Intl, Quill,
        setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0,
        document: {
            hidden: false, body: element(), createElement: element, getElementById: byId,
            querySelector: () => null, querySelectorAll: () => [],
        },
        fetch: url => new Promise((resolve, reject) => requests.push({
            url, reply: body => resolve({ ok: true, json: async () => body }), fail: reject,
        })),
        _t: text => text, showToast: message => toasts.push(message), confirm: () => true,
        EveDate: { calendar: 'gregorian', formatInput: value => value || '', format: value => value },
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(read('static/server-access-selector.js'), sandbox);
    vm.runInContext(script, sandbox);
    byId('announcement-modal').classList.add('hidden');
    byId('tab-announcements').classList.add('active');
    return { sandbox, byId, requests, toasts, run: code => vm.runInContext(code, sandbox) };
}

const SAVED = '[{"server_id":1,"inbounds":[5]},{"server_id":2,"inbounds":"*"}]';
const announcement = {
    id: 7, channel: 'subscription', message: 'hi', targets: SAVED, all_servers: false, status: 'draft',
};

test('edit opens at once, keeps the saved targets and shares one targets request', () => {
    const p = page();
    p.run(`announcements = [${JSON.stringify(announcement)}]`);

    p.run('openEditAnnouncementModal(7)');
    p.run('openEditAnnouncementModal(7)');

    assert.equal(p.byId('announcement-modal').classList.contains('hidden'), false);
    assert.equal(p.byId('announcement-targets').value, SAVED);
    assert.match(p.byId('announcement-server-list').innerHTML, /Loading servers/);
    assert.deepEqual(p.requests.map(r => r.url), ['/api/servers/inbounds']);
});

test('polls only for an active campaign on a visible tab with the modal closed, one at a time', async () => {
    const p = page();
    const polls = () => { p.run('ann_pollAnnouncements()'); return p.requests.length; };
    p.run("announcements = [{id: 1, status: 'draft'}]");
    assert.equal(polls(), 0);

    p.run("announcements = [{id: 1, status: 'sending'}]");
    p.sandbox.document.hidden = true;
    assert.equal(polls(), 0);
    p.sandbox.document.hidden = false;
    p.byId('tab-announcements').classList.remove('active');
    assert.equal(polls(), 0);
    p.byId('tab-announcements').classList.add('active');
    p.byId('announcement-modal').classList.remove('hidden');
    assert.equal(polls(), 0);
    p.byId('announcement-modal').classList.add('hidden');

    assert.equal(polls(), 1);
    assert.equal(polls(), 1);
    p.requests[0].fail(new Error('offline'));
    await flush();
    assert.deepEqual(p.toasts, []);
    assert.equal(polls(), 2);
});

test('an explicit load is sent during a poll and the older response does not win', async () => {
    const p = page();
    p.run('loadAnnouncements({background: true})');
    p.run('loadAnnouncements()');
    assert.equal(p.requests.length, 2);

    p.requests[1].reply([]);
    await flush();
    p.requests[0].reply([announcement]);
    await flush();

    assert.equal(p.run('announcements.length'), 0);
});

test('delete is sent once and the card leaves before the reload answers', async () => {
    const p = page();
    p.run(`announcements = [${JSON.stringify(announcement)}]`);
    p.run('loadAnnouncements({background: true})');
    p.run('deleteAnnouncement(7); deleteAnnouncement(7)');
    assert.equal(p.requests.length, 2);
    assert.match(p.byId('announcements-container').innerHTML, /disabled/);

    p.requests[1].reply({ success: true });
    await flush();
    p.requests[0].reply([announcement]);
    await flush();

    assert.equal(p.run('announcements.length'), 0);
});
