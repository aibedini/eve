const assert = require('node:assert/strict');
const fs = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');

const script = fs.readFileSync('static/sub-support-chat.js', 'utf8');

function fixture(provider) {
    function element(dataset = {}) {
        const classes = new Set(['hidden']);
        return {
            dataset,
            classList: {
                add: name => classes.add(name),
                remove: name => classes.delete(name),
                toggle: (name, state) => state ? classes.add(name) : classes.delete(name),
                contains: name => classes.has(name),
            },
            addEventListener(name, callback) { this[name] = callback; },
            setAttribute() {},
        };
    }

    const note = element({one: 'یک پاسخ جدید دارید', many: 'پاسخ جدید دارید'});
    const badge = element();
    const unread = element();
    unread.querySelector = selector => selector === 'small' ? note : badge;
    const menu = element({label: 'پاسخ خوانده‌نشده'});
    const button = element();
    const feedback = element();
    const elements = {
        'support-online-chat': button,
        'support-chat-unread': unread,
        'support-menu-unread': menu,
        'support-chat-feedback': feedback,
    };
    const document = {
        getElementById: id => elements[id],
        documentElement: {lang: 'fa'},
        addEventListener() {},
    };
    let closed = 0;
    let refresh;
    const window = {
        ...provider,
        addEventListener() {},
        closeSupportSheet: () => { closed++; },
        setInterval: callback => { refresh = callback; },
    };
    vm.runInNewContext(script, {document, window, Intl, WeakSet});
    return {note, badge, unread, menu, button, feedback, refresh, closed: () => closed};
}

test('Crisp uses the current unread count in both menus and opens the existing chat', async () => {
    let count = 1;
    const commands = [];
    const crisp = {
        get: key => { assert.equal(key, 'chat:unread:count'); return count; },
        push: command => commands.push([...command]),
    };
    const view = fixture({$crisp: crisp});
    assert.equal(view.note.textContent, 'یک پاسخ جدید دارید');
    assert.equal(view.badge.textContent, '۱');
    assert.equal(view.menu.textContent, '۱');
    await view.button.click();
    assert.deepEqual(commands, [['do', 'chat:show'], ['do', 'chat:open']]);
    assert.equal(view.closed(), 1);
    assert.equal(view.unread.classList.contains('hidden'), false);
    count = 0;
    view.refresh();
    assert.equal(view.unread.classList.contains('hidden'), true);
    assert.equal(view.menu.classList.contains('hidden'), true);
});

test('Tawk increments only for unread agent replies and preserves the existing callback', () => {
    let open = false;
    let received = 0;
    const api = {isChatMaximized: () => open, onChatMessageAgent: () => received++};
    const view = fixture({Tawk_API: api});
    api.onChatMessageAgent();
    api.onChatMessageAgent();
    view.refresh();
    assert.equal(received, 2);
    assert.equal(view.badge.textContent, '۲');
    assert.equal(view.note.textContent, 'پاسخ جدید دارید');
    open = true;
    api.onChatMaximized();
    assert.equal(view.menu.classList.contains('hidden'), true);
});

test('an unavailable widget keeps support options open and exposes feedback', async () => {
    const view = fixture({});
    await view.button.click();
    assert.equal(view.closed(), 0);
    assert.equal(view.feedback.classList.contains('hidden'), false);
});
