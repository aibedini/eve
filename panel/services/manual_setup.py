"""Texts and links of the subscription page's manual configuration box.

Stored as one JSON document in SystemConfig. A missing text falls back to the default;
an empty one is kept and hides its box on the page.
"""
import html
import json
import re

MANUAL_SETUP_KEY = 'subscription_manual_setup'
TEXT_FIELDS = ('guide_fa', 'guide_en', 'warning_fa', 'warning_en')

DEFAULTS = {
    'guide_fa': (
        '<p>این لینک به صورت دستی تنظیمات اکانت را وارد برنامه می‌کند.</p>'
        '<p>کافیست لینک زیر را کپی کنید.</p>'
        '<p>برنامه VPN را باز کنید.</p>'
        '<p>روی + بزنید.</p>'
        '<p>و import from clipboard کنید.</p>'
        '<p>پروفایلی که میاد رو انتخاب کنید و روی دکمه اتصال بزنید.</p>'
    ),
    'guide_en': '',
    'warning_fa': (
        '<p>لینک‌های تنظیمات دستی پایین را <strong>هرگز</strong> در پیام‌رسان‌های داخلی '
        '(روبیکا، بله، سروش، ایتا و …) ارسال نکنید. ارسال لینک اشتراک مشکلی ندارد، '
        'اما تنظیمات دستی نباید در این پیام‌رسان‌ها فرستاده شود.</p>'
    ),
    'warning_en': (
        '<p><strong>Never</strong> share the manual config links below in domestic messengers '
        '(Rubika, Bale, Soroush, Eitaa, …). Sharing the subscription link is fine, but manual '
        'configs must not be sent there.</p>'
    ),
    'buttons': [],
}


def _has_visible_content(value):
    if re.search(r'<(img|hr)\b', value, re.I):
        return True
    return bool(html.unescape(re.sub(r'<[^>]*>', '', value)).strip())


def normalize_content(raw):
    data = raw if isinstance(raw, dict) else {}
    content = {}
    for field in TEXT_FIELDS:
        value = data.get(field)
        if not isinstance(value, str):
            value = DEFAULTS[field]
        content[field] = value if _has_visible_content(value) else ''
    buttons = data.get('buttons')
    content['buttons'] = [item for item in buttons if isinstance(item, dict)] if isinstance(buttons, list) else []
    return content


def parse_content(value):
    try:
        return normalize_content(json.loads(value) if value else None)
    except (TypeError, ValueError):
        return normalize_content(None)


def dump_content(content):
    return json.dumps(normalize_content(content), ensure_ascii=False, separators=(',', ':'))


def load_content():
    from panel.extensions import db
    from panel.models import SystemConfig
    row = db.session.get(SystemConfig, MANUAL_SETUP_KEY)
    return parse_content(row.value if row else None)


def page_content(lang):
    """What the subscription page renders in the given language."""
    content = load_content()
    suffix = 'fa' if lang == 'fa' else 'en'
    return {
        'guide': content['guide_' + suffix],
        'warning': content['warning_' + suffix],
        'buttons': content['buttons'],
    }
