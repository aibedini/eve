"""Permission-filtered entries into Eve's operator tools from private bot chats."""

from urllib.parse import urlsplit

from panel.models import Admin, CYCLE_BOUNDARY_EVENT_TYPES, RenewalEvent, UsageDaily
from panel.services.permissions import normalize_role, permissions_for
from panel.services.support import profile_for


# Each URL opens the existing Eve page and uses its normal authentication.
SECTIONS = {
    'support': ('پشتیبانی', 'Support', (
        ('صف عملیات تلگرام', 'Telegram operations', '/telegram-operations', 'telegram.read', None),
        ('میز کار پشتیبان', 'Support desk', '/support', None, 'support'),
        ('درآمد من', 'My earnings', '/support/earnings', None, 'support'),
        ('تیم پشتیبانی', 'Support team', '/support/team', None, 'reseller'),
    )),
    'services': ('مشتریان و فروش', 'Customers and sales', (
        ('مشتریان و سرویس‌ها', 'Customers and services', '/', 'clients.read', None),
        ('بسته‌های فروشنده', 'Reseller packages', '/my-packages', None, 'reseller'),
        ('بسته‌ها', 'Packages', '/packages', 'content.manage', None),
        ('مدیریت سابسکریپشن', 'Subscription manager', '/sub-manager', 'content.manage', None),
        ('سابسکریپشن سفارشی', 'Custom subscriptions', '/custom-subscriptions', 'content.manage', None),
        ('ترکیب سابسکریپشن', 'Merge subscriptions', '/merger', None, 'superadmin'),
        ('وفاداری و پیگیری', 'Royalty and follow-up', '/royalty', None, 'superadmin'),
    )),
    'finance': ('امور مالی', 'Finance', (
        ('داشبورد مالی', 'Finance dashboard', '/finance', 'finance.read', None),
        ('تراکنش‌ها', 'Transactions', '/transactions', 'finance.read', None),
        ('رسیدها', 'Receipts', '/receipts', 'finance.read', None),
        ('کارت‌های بانکی', 'Bank cards', '/bank-cards', 'content.manage', None),
    )),
    'infra': ('سرورها و ترافیک', 'Servers and traffic', (
        ('سرورها، سلامت و ترافیک مسیرها', 'Servers, health and route traffic', '/servers', 'servers.read', None),
        ('مانیتورینگ', 'Monitor', '/monitor', 'servers.read', None),
        ('بررسی ترافیک', 'Traffic check', '/traffic-check', 'servers.read', None),
        ('Pulse', 'Pulse', '/pulse', 'servers.read', None),
        ('لینک‌های BNQO', 'BNQO links', '/pulse/links', None, 'superadmin'),
    )),
    'settings': ('تنظیمات و امنیت', 'Settings and security', (
        ('تنظیمات بات فروشنده', 'Reseller bot settings', '/reseller/telegram-bot', None, 'reseller'),
        ('تنظیمات تلگرام و اعلان‌ها', 'Telegram and notifications', '/settings#tab-telegram', 'settings.read', None),
        ('بکاپ و بازیابی', 'Backup and restore', '/settings#tab-backups', None, 'superadmin'),
        ('بکاپ تلگرام و قواعد بازیابی X-UI', 'Telegram backup and X-UI recovery', '/settings#tab-xui-recovery', None, 'superadmin'),
        ('تاریخچهٔ سلامت', 'Health logs', '/settings#tab-health_logs', 'settings.read', None),
        ('نشست‌ها و MFA', 'Sessions and MFA', '/settings#tab-session', 'settings.read', None),
        ('TLS', 'TLS', '/settings#tab-ssl', None, 'superadmin'),
        ('ادمین‌ها و مجوزها', 'Admins and permissions', '/admins', 'admins.read', None),
        ('مرکز پیامک و تنظیمات سرویس‌ها', 'SMS Center and provider settings', '/sms-center', 'secrets.manage', None),
    )),
}


def operator_for(user_id, bot):
    admin = Admin.query.filter_by(telegram_id=str(user_id), enabled=True).limit(2).all()
    if len(admin) != 1:
        return None
    admin = admin[0]
    owner_id = bot.owner_admin_id
    if not owner_id or owner_id == admin.id:
        return admin
    profile = profile_for(admin)
    return admin if profile and profile.owner_id == owner_id else None


def available_sections(admin):
    if not admin or not admin.enabled:
        return {}
    role = normalize_role(admin)
    permissions = permissions_for(admin)
    result = {}
    for key, (fa, en, entries) in SECTIONS.items():
        links = [
            (label_fa, label_en, path, index)
            for index, (label_fa, label_en, path, permission, required_role) in enumerate(entries)
            if (required_role is None or role == required_role)
            and (permission is None or permission in permissions)
        ]
        if links:
            result[key] = (fa, en, links)
    return result


def workspace_destination(admin, section, index):
    group = available_sections(admin).get(section)
    if group:
        return next((path for _, _, path, allowed_index in group[2] if allowed_index == index), None)
    return None


def workspace_base_url(value):
    try:
        parsed = urlsplit(str(value or '').strip())
        if (parsed.scheme == 'https' and parsed.hostname and not parsed.username
                and not parsed.password and not parsed.query and not parsed.fragment):
            return parsed.geturl().rstrip('/')
    except ValueError:
        pass
    return ''


def usage_totals(server_id, sub_id, period):
    monthly = period == 'month'
    limit = 6 if monthly else 14
    rows = (UsageDaily.query.filter_by(server_id=server_id, sub_id=sub_id)
            .order_by(UsageDaily.usage_date.desc()).limit(31 * (limit + 1) if monthly else limit))
    totals = {}
    for row in rows:
        key = row.usage_date.strftime('%Y-%m') if monthly else row.usage_date.isoformat()
        if key not in totals and len(totals) == limit:
            break
        totals[key] = totals.get(key, 0) + int(row.upload_bytes or 0) + int(row.download_bytes or 0)
    return totals


def renewal_history(server_id, sub_id):
    return (RenewalEvent.query.filter_by(server_id=server_id, sub_id=sub_id, verified=True)
            .filter(RenewalEvent.event_type.in_(CYCLE_BOUNDARY_EVENT_TYPES))
            .order_by(RenewalEvent.renewed_at.desc(), RenewalEvent.id.desc()).limit(8).all())
