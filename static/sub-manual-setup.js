/*
 * Sub Manager -> Manual setup: the guide and warning texts and the tutorial links of the
 * subscription page's manual configuration box. Built on the first visit to the tab. The
 * link rows are the page script's shared action-button editor.
 */
(function () {
    'use strict';

    var dataEl = document.getElementById('sub-manual-data');
    if (!dataEl) return;
    var data = JSON.parse(dataEl.textContent);
    var _t = window._t || function (text) { return text; };

    var BUTTONS_ID = 'manual-setup-buttons';
    var editors = null;
    var saveBtn = document.getElementById('sub-manual-save');

    function createEditor(host) {
        var wrap = host.parentNode;
        var quill = new window.Quill(host, {
            theme: 'snow',
            bounds: wrap,
            modules: {
                toolbar: [
                    ['bold', 'italic', 'underline'],
                    [{ color: [] }],
                    ['link'],
                    [{ list: 'ordered' }, { list: 'bullet' }],
                    [{ align: [] }, { direction: 'rtl' }],
                    ['clean']
                ]
            }
        });
        quill.root.dir = /_fa$/.test(host.dataset.field) ? 'rtl' : 'ltr';
        quill.root.style.textAlign = 'start';
        return quill;
    }

    function fill(content) {
        Object.keys(editors).forEach(function (field) {
            if (content[field]) editors[field].clipboard.dangerouslyPasteHTML(content[field]);
            else editors[field].setText('');
        });
        window.setActionButtons(BUTTONS_ID, content.buttons);
    }

    // "example.com" typed without a scheme would open as a page under the panel's own address.
    function completeLinks(root) {
        root.querySelectorAll('a[href]').forEach(function (link) {
            var href = link.getAttribute('href');
            if (!/^([a-z][a-z0-9+.-]*:|[/#])/i.test(href)) link.setAttribute('href', 'https://' + href);
        });
    }

    function build() {
        // The subscription page has no Quill stylesheet, so formats must be inline styles.
        ['align', 'direction'].forEach(function (name) {
            window.Quill.register(window.Quill.import('attributors/style/' + name), true);
        });
        editors = {};
        document.querySelectorAll('#tab-manual_setup [data-field]').forEach(function (host) {
            editors[host.dataset.field] = createEditor(host);
        });
        fill(data.content);
    }

    document.getElementById('sub-manual-reset').addEventListener('click', function () {
        fill(data.defaults);
        window.showToast(_t('The default texts are filled in. Press Save to apply them.'), 'info');
    });

    saveBtn.addEventListener('click', async function () {
        saveBtn.disabled = true;
        try {
            var payload = { buttons: window.collectActionButtons(BUTTONS_ID) };
            Object.keys(editors).forEach(function (field) {
                completeLinks(editors[field].root);
                payload[field] = editors[field].root.innerHTML;
            });
            var response = await fetch('/api/subscription-manual-setup', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });
            var result = await response.json();
            if (!response.ok || !result.success) throw new Error(result.error || ('HTTP ' + response.status));
            fill(result.content);
            window.showToast(_t('Manual setup saved'));
        } catch (error) {
            window.showToast(error.message || _t('Could not save the manual setup'), 'error');
        } finally {
            saveBtn.disabled = false;
        }
    });

    window.EveManualSetup = {
        show: function () {
            if (!editors) build();
        }
    };
})();
