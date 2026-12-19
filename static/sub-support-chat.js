(() => {
    'use strict';
    const button = document.getElementById('support-online-chat');
    if (!button) return;

    const unread = document.getElementById('support-chat-unread');
    const note = unread.querySelector('small');
    const countLabel = unread.querySelector('[data-chat-count]');
    const menuCount = document.getElementById('support-menu-unread');
    const feedback = document.getElementById('support-chat-feedback');
    const format = new Intl.NumberFormat(document.documentElement.lang === 'fa' ? 'fa-IR' : 'en');
    const observedTawk = new WeakSet();
    let tawkUnread = 0;

    function renderCount(count) {
        if (!Number.isSafeInteger(count) || count < 0) return;
        const label = format.format(count);
        const message = count === 1 ? note.dataset.one : note.dataset.many;
        if (note.textContent !== message) note.textContent = message;
        if (countLabel.textContent !== label) {
            countLabel.textContent = label;
            menuCount.textContent = label;
            menuCount.setAttribute('aria-label', label + ' ' + menuCount.dataset.label);
        }
        unread.classList.toggle('hidden', count === 0);
        menuCount.classList.toggle('hidden', count === 0);
    }

    function observeTawk(api) {
        if (!api || observedTawk.has(api)) return;
        observedTawk.add(api);
        for (const [name, callback] of [
            ['onChatMessageAgent', () => {
                if (document.hidden || !api.isChatMaximized?.()) tawkUnread++;
                refresh();
            }],
            ['onChatMaximized', () => {
                if (!document.hidden) tawkUnread = 0;
                refresh();
            }],
        ]) {
            const original = api[name];
            api[name] = function (...args) {
                try {
                    if (typeof original === 'function') original.apply(this, args);
                } finally {
                    callback();
                }
            };
        }
    }

    function refresh() {
        if (document.hidden) return;
        try {
            const custom = window.EveSubscriptionChat;
            if (typeof custom?.getUnreadCount === 'function') {
                renderCount(custom.getUnreadCount());
            } else if (typeof window.$crisp?.get === 'function') {
                renderCount(window.$crisp.get('chat:unread:count'));
            } else if (window.Tawk_API) {
                observeTawk(window.Tawk_API);
                if (window.Tawk_API.isChatMaximized?.()) tawkUnread = 0;
                renderCount(tawkUnread);
            }
        } catch {
            // Some SDKs expose their API before the chat session is ready.
        }
    }

    function openChat() {
        if (typeof window.EveSubscriptionChat?.open === 'function') return window.EveSubscriptionChat.open();
        if (typeof window.$crisp?.push === 'function') {
            window.$crisp.push(['do', 'chat:show']);
            window.$crisp.push(['do', 'chat:open']);
        } else if (typeof window.Tawk_API?.maximize === 'function') {
            window.Tawk_API.showWidget?.();
            window.Tawk_API.maximize();
        } else if (typeof window.$chatwoot?.toggle === 'function') {
            window.$chatwoot.toggle('open');
        } else if (typeof window.Goftino?.open === 'function') {
            window.Goftino.open();
        } else if (typeof window.Raychat?.open === 'function') {
            window.Raychat.open();
        } else if (typeof window.raychat_open === 'function') {
            window.raychat_open();
        } else {
            return false;
        }
        return true;
    }

    button.addEventListener('click', async () => {
        feedback.classList.add('hidden');
        try {
            if (await openChat() === false) throw new Error('Chat widget unavailable');
            window.closeSupportSheet();
        } catch {
            feedback.classList.remove('hidden');
        }
        refresh();
    });
    document.addEventListener('visibilitychange', refresh);
    window.addEventListener('load', refresh, {once: true});
    // This reads the loaded SDK in memory. It does not poll a chat endpoint.
    window.setInterval(refresh, 3000);
    refresh();
})();
