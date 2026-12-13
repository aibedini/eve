(() => {
    'use strict';
    const get = id => document.getElementById(id);
    const tab = get('royalty-followup-tab');
    if (!tab) return;
    const fa = document.documentElement.lang === 'fa';
    const tr = (en, persian) => fa ? persian : en;
    const locale = fa ? 'fa-IR' : 'en';
    const time = new Intl.DateTimeFormat(locale, {dateStyle: 'medium', timeStyle: 'short', timeZone: 'Asia/Tehran'});
    const number = new Intl.NumberFormat(locale, {maximumFractionDigits: 1});
    const idle = get('royalty-idle-tab');
    const list = get('followup-list');
    const status = get('followup-status');
    const previous = get('followup-previous');
    const next = get('followup-next');
    const states = {
        near_expiry: tr('Renewal due', 'موعد تمدید'),
        expired: tr('Time expired', 'اتمام اعتبار زمانی'),
        low_volume: tr('Low volume', 'حجم رو به اتمام'),
        ended: tr('Volume exhausted', 'اتمام حجم'),
        volume_ended: tr('Volume exhausted', 'اتمام حجم'),
    };
    let page = 1;
    let controller;
    let timer;

    const el = (tag, className, text = '') => {
        const node = document.createElement(tag);
        node.className = className;
        node.textContent = text;
        return node;
    };
    const when = value => value && Number.isFinite(Date.parse(value)) ? time.format(new Date(value)) : '—';
    const volume = value => Number.isFinite(value) && value >= 0 ? number.format(value / 1024 ** 3) + ' GB' : '—';
    const button = (label, className, callback) => {
        const node = el('button', className, label);
        node.type = 'button';
        node.addEventListener('click', callback);
        return node;
    };

    async function load(target = 1) {
        controller?.abort();
        controller = new AbortController();
        const signal = controller.signal;
        previous.disabled = next.disabled = true;
        status.textContent = tr('Loading follow-ups…', 'در حال دریافت موارد پیگیری…');
        const params = new URLSearchParams({
            page: target, days: get('followup-days').value, state: get('followup-state').value,
            search: get('followup-search').value.trim(),
        });
        try {
            const response = await fetch('/api/royalty/follow-up?' + params, {signal, cache: 'no-store'});
            if (!response.ok) throw new Error();
            const data = await response.json();
            if (signal.aborted) return;
            page = data.page;
            if (!data.items.length && page > 1) return load(page - 1);
            get('followup-total').textContent = number.format(data.total);
            get('followup-time').textContent = number.format(data.time_count);
            get('followup-volume').textContent = number.format(data.volume_count);
            status.textContent = data.total ? '' : tr('No accounts need follow-up in this window.', 'حسابی برای پیگیری در این بازه پیدا نشد.');
            previous.disabled = page <= 1;
            next.disabled = page * data.page_size >= data.total;
            list.replaceChildren(...data.items.map(card));
        } catch {
            if (!signal.aborted) {
                status.textContent = list.childElementCount ?
                    tr('Refresh unavailable. Showing the last loaded results.', 'به‌روزرسانی ممکن نیست. نتایج قبلی نمایش داده شده‌اند.') :
                    tr('Could not load follow-ups. Try Refresh.', 'دریافت موارد پیگیری ممکن نیست. دوباره به‌روزرسانی کنید.');
            }
        }
    }

    function card(row) {
        const article = el('article', 'royalty-followup-card');
        const top = el('div', 'royalty-followup-head');
        const account = el('div', '');
        account.append(el('bdi', 'royalty-followup-account', row.email), el('span', 'royalty-muted', row.server));
        top.append(account, el('span', 'badge', states[row.state] || row.state));
        const metrics = el('dl', 'royalty-followup-metrics');
        const cells = [
            [tr('Due or ended at', 'موعد یا زمان اتمام'), when(row.due_at)],
            [tr('Last SMS · Tehran', 'آخرین پیامک · تهران'), when(row.sent_at)],
            [tr('SMS sent', 'پیامک ارسال‌شده'), number.format(row.sms_count)],
            [tr('Remaining / quota', 'مانده / سقف حجم'), volume(row.remaining_bytes) + ' / ' + volume(row.volume_bytes)],
        ];
        for (const [key, value] of cells) {
            const cell = el('div', '');
            cell.append(el('dt', 'royalty-muted', key), el('dd', '', value));
            metrics.append(cell);
        }
        const actions = el('div', 'royalty-followup-actions');
        const feedback = el('p', 'field-note');
        feedback.setAttribute('role', 'status');
        if (row.no_sms) feedback.textContent = row.no_pm ? tr('No PM · SMS blocked', 'عدم پیام · پیامک مسدود') : 'No SMS';
        if (row.queued) {
            feedback.textContent = tr('SMS follow-up queued', 'پیگیری پیامکی در صف است');
            if (row.next_attempt_at) feedback.textContent += ' · ' + when(row.next_attempt_at);
        } else if (row.followup_status && row.followup_status !== 'sent') {
            feedback.textContent = tr('Previous follow-up stopped', 'پیگیری قبلی متوقف شد') +
                (row.followup_reason ? ' · ' + row.followup_reason : '');
        }
        const history = el('details', 'royalty-followup-history');
        history.append(el('summary', '', tr('SMS history', 'تاریخچهٔ پیامک')));
        const messages = el('div', 'royalty-followup-messages');
        history.append(messages);
        history.addEventListener('toggle', () => {
            if (history.open && !messages.childElementCount) loadMessages(row.id, messages);
        });

        const resend = button(tr('Send follow-up SMS', 'ارسال پیامک پیگیری'), 'btn btn-primary', async () => {
            if (!window.confirm(tr('Queue another reminder for ', 'پیامک پیگیری برای این حساب در صف قرار بگیرد؟ ') + row.email)) return;
            resend.disabled = true;
            const success = await action(`/api/royalty/follow-up/${row.id}/sms`, {}, feedback,
                tr('Queued. Eve will recheck the account before sending.', 'در صف قرار گرفت. Eve قبل از ارسال حساب را دوباره بررسی می‌کند.'));
            if (!success) resend.disabled = false;
        });
        resend.disabled = !row.can_queue || row.queued;
        actions.append(resend);
        if (row.inbound_id && row.sms_preference_known) {
            const pref = button(row.no_sms_tag ? tr('Allow SMS', 'اجازهٔ پیامک') : 'No SMS', 'btn btn-outline', async () => {
                pref.disabled = true;
                const path = `/api/client/${row.server_id}/${row.inbound_id}/${encodeURIComponent(row.email)}/edit`;
                const changed = await action(path, {new_email: row.email, sms_opt_out: !row.no_sms_tag}, feedback,
                    tr('SMS preference saved.', 'ترجیح پیامک ذخیره شد.'));
                if (changed) load(page);
                else pref.disabled = false;
            });
            actions.append(pref);
        }
        article.append(top, metrics, actions, feedback, history);
        return article;
    }

    async function action(path, data, feedback, success) {
        const errors = {
            opted_out: tr('SMS is blocked for this account.', 'پیامک برای این حساب مسدود است.'),
            state_changed: tr('Account state changed. Refresh the list.', 'وضعیت حساب تغییر کرده است. فهرست را تازه کنید.'),
            newer_message_exists: tr('A newer SMS exists. Refresh the list.', 'پیامک جدیدتری ثبت شده است. فهرست را تازه کنید.'),
            sms_unavailable: tr('SMS is disabled or the account belongs to a reseller.', 'پیامک خاموش است یا حساب متعلق به نماینده است.'),
            followup_already_processed: tr('This follow-up already reached an outcome. Check its status.', 'این پیگیری قبلاً به نتیجه رسیده است. وضعیتش را بررسی کنید.'),
        };
        try {
            const response = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)});
            const result = await response.json();
            if (!response.ok || result.success === false) {
                feedback.textContent = errors[result.error] || tr('Action unavailable. Check the account and try again.', 'عملیات ممکن نیست. حساب را بررسی و دوباره تلاش کنید.');
                return false;
            }
            feedback.textContent = success;
            return true;
        } catch {
            feedback.textContent = tr('Connection failed. Refresh to check the result.', 'ارتباط قطع شد. برای بررسی نتیجه صفحه را تازه کنید.');
            return false;
        }
    }

    async function loadMessages(id, messages, page = 1) {
        messages.querySelector('button')?.remove();
        try {
            const response = await fetch(`/api/royalty/follow-up/${id}/messages?page=${page}`, {cache: 'no-store'});
            if (!response.ok) throw new Error();
            const data = await response.json();
            for (const item of data.items) {
                const row = el('div', '');
                row.append(el('strong', '', states[item.state] || item.state),
                    el('p', 'royalty-muted', when(item.sent_at) + (item.recipient ? ' · ' + item.recipient : '')),
                    el('p', 'royalty-followup-body', item.text || tr('Original text was not recorded.', 'متن اصلی ثبت نشده است.')));
                messages.append(row);
            }
            if (data.has_more) messages.append(button(tr('Older messages', 'پیام‌های قدیمی‌تر'), 'btn btn-outline',
                () => loadMessages(id, messages, page + 1)));
        } catch {
            messages.append(button(tr('Retry history', 'تلاش دوباره برای تاریخچه'), 'btn btn-outline', () => loadMessages(id, messages, page)));
        }
    }

    function change(active) {
        get('royalty-idle-view').classList.toggle('hidden', active);
        get('royalty-followup-view').classList.toggle('hidden', !active);
        for (const [node, selected] of [[tab, active], [idle, !active]]) {
            node.setAttribute('aria-pressed', selected);
            node.classList.toggle('btn-primary', selected);
            node.classList.toggle('btn-outline', !selected);
        }
        if (active) load();
        else controller?.abort();
    }
    tab.addEventListener('click', () => change(true));
    idle.addEventListener('click', () => change(false));
    for (const id of ['followup-days', 'followup-state']) get(id).addEventListener('change', () => load());
    get('followup-search').addEventListener('input', () => {
        clearTimeout(timer);
        timer = setTimeout(() => load(), 300);
    });
    previous.addEventListener('click', () => load(page - 1));
    next.addEventListener('click', () => load(page + 1));
    window.refreshRoyaltyFollowup = () => load(page);
})();
