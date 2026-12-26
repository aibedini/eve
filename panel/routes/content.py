"""Sub-apps, FAQs, announcements, and online-chat scripts API routes (extracted from app.py)."""
import json
import re
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from flask import Blueprint, jsonify, request, session

from panel.extensions import db
from panel.models import (
    Admin, Announcement, AnnouncementDelivery, FAQ, OnlineChatScript, Server, SubAppConfig,
    SystemConfig,
)
from panel.routes.common import permission_required, step_up_required
from panel.services import manual_setup, subscription_layout
from panel.services.subscription import (
    DEFAULT_SUBSCRIPTION_STATISTICS_TEMPLATE_EN,
    DEFAULT_SUBSCRIPTION_STATISTICS_TEMPLATE_FA,
    SUBSCRIPTION_STATISTICS_ENABLED_KEY,
    SUBSCRIPTION_STATISTICS_TEMPLATE_EN_KEY,
    SUBSCRIPTION_STATISTICS_TEMPLATE_FA_KEY,
    validate_subscription_statistics_template,
)


bp = Blueprint('content', __name__)


SUB_APP_BUTTON_PALETTES = {
    'primary', 'blue', 'green', 'cyan', 'amber', 'red', 'purple', 'slate',
}
PHOSPHOR_ICON_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,63}$')


def _normalize_phosphor_icon(value):
    icon = str(value or '').strip().lower()
    if icon.startswith('ph-'):
        icon = icon[3:]
    icon = icon.replace('_', '-').replace(' ', '-')
    icon = re.sub(r'-+', '-', icon).strip('-')
    if not icon:
        return ''
    if not PHOSPHOR_ICON_RE.fullmatch(icon):
        raise ValueError('Icon name must be a Phosphor icon name like download-simple')
    return icon


def _is_safe_sub_app_url(value):
    """Allow web URLs and panel-hosted files, never executable URL schemes."""
    url = str(value or '').strip()
    if not url or any(ord(char) < 32 for char in url):
        return False
    if url.startswith('/'):
        return not url.startswith('//') and '\\' not in url
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme.lower() in {'http', 'https'} and bool(parsed.netloc)


def _normalize_sub_app_buttons(raw_buttons):
    if raw_buttons is None:
        return None
    if not isinstance(raw_buttons, list):
        raise ValueError('Action buttons must be a list')

    normalized = []
    for index, raw_button in enumerate(raw_buttons, start=1):
        if not isinstance(raw_button, dict):
            raise ValueError(f'Button {index} is invalid')
        title = str(raw_button.get('title') or '').strip()
        url = str(raw_button.get('url') or '').strip()
        palette = str(raw_button.get('palette') or 'primary').strip().lower()
        icon = _normalize_phosphor_icon(raw_button.get('icon'))
        if not title:
            raise ValueError(f'Button {index} title is required')
        if len(title) > 100:
            raise ValueError(f'Button {index} title is too long')
        if len(url) > 2000 or not _is_safe_sub_app_url(url):
            raise ValueError(f'Button {index} URL must be a valid HTTP(S) or panel file URL')
        if palette not in SUB_APP_BUTTON_PALETTES:
            raise ValueError(f'Button {index} palette is invalid')
        button = {'title': title, 'url': url, 'palette': palette}
        if icon:
            button['icon'] = icon
        normalized.append(button)
    return normalized


# Allowed HTML tags and attributes for FAQ content (XSS Prevention)
ALLOWED_FAQ_TAGS = [
    'a', 'abbr', 'acronym', 'b', 'blockquote', 'code', 'em', 'i', 'li', 'ol', 'strong', 'ul',
    'p', 'br', 'span', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'img', 'hr'
]


ALLOWED_FAQ_ATTRIBUTES = {
    'a': ['href', 'title', 'target'],
    'abbr': ['title'],
    'acronym': ['title'],
    'img': ['src', 'alt', 'title', 'width', 'height', 'class'],
    'span': ['class', 'style'],
    'div': ['class', 'style'],
    'p': ['class', 'style'],
}


ALLOWED_FAQ_STYLES = ['color', 'background-color', 'font-size', 'text-align', 'direction']


@bp.route('/api/sub-apps', methods=['GET'])
def get_sub_apps():
    from app import app  # deferred: app-level helper, avoids circular import
    apps = SubAppConfig.query.order_by(SubAppConfig.display_order, SubAppConfig.id).all()
    return jsonify([a.to_dict() for a in apps])


@bp.route('/api/sub-apps', methods=['POST'])
@permission_required('content.manage')
def create_sub_app():
    from app import (  # deferred: app-level helper, avoids circular import
        app, sanitize_html,
    )
    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': 'No data provided'}), 400
    
    # Auto-generate app_code if not provided
    app_code = data.get('app_code')
    if not app_code:
        app_code = str(uuid.uuid4())[:8]
        
    if SubAppConfig.query.filter_by(app_code=app_code).first():
        return jsonify({'success': False, 'error': 'App code already exists'}), 400
        
    # Sanitize descriptions to prevent XSS
    desc_fa = sanitize_html(data.get('description_fa', ''))
    desc_en = sanitize_html(data.get('description_en', ''))
    try:
        action_buttons = _normalize_sub_app_buttons(data.get('action_buttons'))
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    new_app = SubAppConfig(
        app_code=app_code,
        name=sanitize_html(data.get('name')),
        os_type=data.get('os_type', 'android'),
        is_enabled=data.get('is_enabled', True),
        title_fa=sanitize_html(data.get('title_fa')),
        description_fa=desc_fa,
        title_en=sanitize_html(data.get('title_en')),
        description_en=desc_en,
        download_link=data.get('download_link'),
        store_link=data.get('store_link'),
        tutorial_link=data.get('tutorial_link'),
        action_buttons=(json.dumps(action_buttons, ensure_ascii=False)
                        if action_buttons is not None else None),
        icon_url=data.get('icon_url'),
        is_recommended=data.get('is_recommended', False)
    )
    
    try:
        db.session.add(new_app)
        db.session.commit()
        return jsonify({'success': True, 'app': new_app.to_dict()})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/sub-apps/<int:app_id>', methods=['PUT'])
@permission_required('content.manage')
def update_sub_app(app_id):
    from app import (  # deferred: app-level helper, avoids circular import
        app, sanitize_html,
    )
    app_config = db.session.get(SubAppConfig, app_id)
    if not app_config:
        return jsonify({'success': False, 'error': 'App not found'}), 404
        
    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': 'No data provided'}), 400
        
    # Check if app_code is being changed and if it conflicts
    new_app_code = data.get('app_code')
    if new_app_code and new_app_code != app_config.app_code:
        if SubAppConfig.query.filter_by(app_code=new_app_code).first():
            return jsonify({'success': False, 'error': 'App code already exists'}), 400
        app_config.app_code = new_app_code
        
    if 'name' in data: app_config.name = sanitize_html(data['name'])
    if 'os_type' in data: app_config.os_type = data['os_type']
    if 'is_enabled' in data: app_config.is_enabled = data['is_enabled']
    if 'title_fa' in data: app_config.title_fa = sanitize_html(data['title_fa'])
    if 'description_fa' in data:
        app_config.description_fa = sanitize_html(data['description_fa'])
    if 'title_en' in data: app_config.title_en = sanitize_html(data['title_en'])
    if 'description_en' in data:
        app_config.description_en = sanitize_html(data['description_en'])
    if 'download_link' in data: app_config.download_link = data['download_link']
    if 'store_link' in data: app_config.store_link = data['store_link']
    if 'tutorial_link' in data: app_config.tutorial_link = data['tutorial_link']
    if 'action_buttons' in data:
        try:
            action_buttons = _normalize_sub_app_buttons(data['action_buttons'])
        except ValueError as exc:
            return jsonify({'success': False, 'error': str(exc)}), 400
        app_config.action_buttons = (
            json.dumps(action_buttons, ensure_ascii=False)
            if action_buttons is not None else None
        )
    if 'icon_url' in data: app_config.icon_url = data['icon_url']
    if 'is_recommended' in data: app_config.is_recommended = data['is_recommended']
    if 'display_order' in data:
        try:
            app_config.display_order = int(data['display_order'])
        except (TypeError, ValueError):
            pass

    try:
        db.session.commit()
        return jsonify({'success': True, 'app': app_config.to_dict()})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/sub-apps/reorder', methods=['POST'])
@permission_required('content.manage')
def reorder_sub_apps():
    """Accept [{id, display_order}, ...] and bulk-update ordering."""
    from app import app  # deferred: app-level helper, avoids circular import
    items = request.get_json() or []
    if not isinstance(items, list):
        return jsonify({'success': False, 'error': 'Expected a list'}), 400
    try:
        for item in items:
            app_id = int(item.get('id') or 0)
            order = int(item.get('display_order') or 0)
            if app_id:
                SubAppConfig.query.filter_by(id=app_id).update({'display_order': order})
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/sub-apps/<int:app_id>', methods=['DELETE'])
@permission_required('content.manage')
def delete_sub_app(app_id):
    from app import app  # deferred: app-level helper, avoids circular import
    app_config = db.session.get(SubAppConfig, app_id)
    if not app_config:
        return jsonify({'success': False, 'error': 'App not found'}), 404
        
    try:
        db.session.delete(app_config)
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/subscription-statistics', methods=['PUT'])
@permission_required('content.manage')
def update_subscription_statistics():
    """Save the configurable, connectable statistics subscription entry."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': 'No data provided'}), 400

    try:
        template_fa = validate_subscription_statistics_template(
            data.get('template_fa', DEFAULT_SUBSCRIPTION_STATISTICS_TEMPLATE_FA)
        )
        template_en = validate_subscription_statistics_template(
            data.get('template_en', DEFAULT_SUBSCRIPTION_STATISTICS_TEMPLATE_EN)
        )
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    enabled_raw = data.get('enabled', True)
    enabled = (
        enabled_raw if isinstance(enabled_raw, bool)
        else str(enabled_raw or '').strip().lower() in {'1', 'true', 'yes', 'on'}
    )
    settings = {
        SUBSCRIPTION_STATISTICS_ENABLED_KEY: 'true' if enabled else 'false',
        SUBSCRIPTION_STATISTICS_TEMPLATE_FA_KEY: template_fa,
        SUBSCRIPTION_STATISTICS_TEMPLATE_EN_KEY: template_en,
    }
    try:
        for key, value in settings.items():
            row = db.session.get(SystemConfig, key)
            if row:
                row.value = value
            else:
                db.session.add(SystemConfig(key=key, value=value))
        db.session.commit()
        return jsonify({'success': True})
    except Exception as exc:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(exc)}), 500


@bp.route('/api/subscription-page-layout', methods=['PUT'])
@permission_required('content.manage')
def update_subscription_page_layout():
    """Save the subscription page template and the block order of every template."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': 'No data provided'}), 400
    if data.get('template') not in subscription_layout.TEMPLATES:
        return jsonify({'success': False, 'error': 'Unknown template'}), 400

    layout = subscription_layout.normalize_layout(data)
    try:
        row = db.session.get(SystemConfig, subscription_layout.LAYOUT_KEY)
        value = subscription_layout.dump_layout(layout)
        if row:
            row.value = value
        else:
            db.session.add(SystemConfig(key=subscription_layout.LAYOUT_KEY, value=value))
        db.session.commit()
        return jsonify({'success': True, 'layout': layout})
    except Exception as exc:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(exc)}), 500


@bp.route('/api/subscription-manual-setup', methods=['PUT'])
@permission_required('content.manage')
def update_subscription_manual_setup():
    """Save the texts and links of the subscription page's manual configuration box."""
    from app import sanitize_html  # deferred: app-level helper, avoids circular import
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': 'No data provided'}), 400
    content = {}
    for field in manual_setup.TEXT_FIELDS:
        value = data.get(field)
        if not isinstance(value, str) or len(value) > 20000:
            return jsonify({'success': False, 'error': f'Invalid text: {field}'}), 400
        content[field] = sanitize_html(
            value,
            tags=ALLOWED_FAQ_TAGS + ['u'],  # the editor has an underline button
            attributes=ALLOWED_FAQ_ATTRIBUTES,
            styles=ALLOWED_FAQ_STYLES,
        )
    try:
        content['buttons'] = _normalize_sub_app_buttons(data.get('buttons')) or []
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    content = manual_setup.normalize_content(content)
    try:
        row = db.session.get(SystemConfig, manual_setup.MANUAL_SETUP_KEY)
        value = manual_setup.dump_content(content)
        if row:
            row.value = value
        else:
            db.session.add(SystemConfig(key=manual_setup.MANUAL_SETUP_KEY, value=value))
        db.session.commit()
        return jsonify({'success': True, 'content': content})
    except Exception as exc:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(exc)}), 500


# FAQ APIs
@bp.route('/api/faqs', methods=['GET'])
@permission_required('content.manage')
def get_faqs():
    from app import app  # deferred: app-level helper, avoids circular import
    faqs = FAQ.query.order_by(FAQ.created_at.desc()).all()
    resp = jsonify([f.to_dict() for f in faqs])
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return resp


@bp.route('/api/faqs', methods=['POST'])
@permission_required('content.manage')
def create_faq():
    from app import (  # deferred: app-level helper, avoids circular import
        app, sanitize_html,
    )
    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': 'No data provided'}), 400
    
    if not data.get('title'):
        return jsonify({'success': False, 'error': 'Title is required'}), 400
        
    # Sanitize HTML content to prevent XSS
    content = sanitize_html(
        data.get('content', ''),
        tags=ALLOWED_FAQ_TAGS,
        attributes=ALLOWED_FAQ_ATTRIBUTES,
        styles=ALLOWED_FAQ_STYLES
    )

    new_faq = FAQ(
        title=sanitize_html(data.get('title')),
        content=content,
        image_url=data.get('image_url'),
        video_url=data.get('video_url'),
        platform=data.get('platform', 'android'),
        is_enabled=data.get('is_enabled', True)
    )
    
    try:
        db.session.add(new_faq)
        db.session.commit()
        return jsonify({'success': True, 'faq': new_faq.to_dict()})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/faqs/<int:faq_id>', methods=['PUT'])
@permission_required('content.manage')
def update_faq(faq_id):
    from app import (  # deferred: app-level helper, avoids circular import
        app, sanitize_html,
    )
    faq = db.session.get(FAQ, faq_id)
    if not faq:
        return jsonify({'success': False, 'error': 'FAQ not found'}), 404
        
    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': 'No data provided'}), 400
        
    if 'title' in data: faq.title = sanitize_html(data['title'])
    if 'content' in data:
        # Sanitize HTML content to prevent XSS
        faq.content = sanitize_html(
            data['content'],
            tags=ALLOWED_FAQ_TAGS,
            attributes=ALLOWED_FAQ_ATTRIBUTES,
            styles=ALLOWED_FAQ_STYLES
        )
    if 'image_url' in data: faq.image_url = data['image_url']
    if 'video_url' in data: faq.video_url = data['video_url']
    if 'platform' in data: faq.platform = data['platform']
    if 'is_enabled' in data: faq.is_enabled = data['is_enabled']
    
    try:
        db.session.commit()
        return jsonify({'success': True, 'faq': faq.to_dict()})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/faqs/<int:faq_id>', methods=['DELETE'])
@permission_required('content.manage')
def delete_faq(faq_id):
    from app import app  # deferred: app-level helper, avoids circular import
    faq = db.session.get(FAQ, faq_id)
    if not faq:
        return jsonify({'success': False, 'error': 'FAQ not found'}), 404
        
    try:
        db.session.delete(faq)
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


# Announcement APIs (Sub Manager)
@bp.route('/api/announcements', methods=['GET'])
@permission_required('content.manage')
def get_announcements():
    from panel.jobs.messaging import _announcement_campaign_eta, _get_sms_runtime_settings
    items = Announcement.query.order_by(Announcement.created_at.desc()).all()

    def totals_by_campaign(aggregate, *criteria):
        return dict(db.session.query(AnnouncementDelivery.announcement_id, aggregate)
                    .filter(*criteria)
                    .group_by(AnnouncementDelivery.announcement_id).all())

    # Deliveries held back by rate/cap limits.
    blocked = totals_by_campaign(
        db.func.count(AnnouncementDelivery.id),
        AnnouncementDelivery.status.in_(('retry', 'skipped')),
        AnnouncementDelivery.last_error.in_(
            ('daily_limit_reached', 'hourly_limit_reached', 'pace_gated',
             'recipient_rate_limited', 'quiet_hours', 'gateway_capacity')),
    )
    remaining_segments = totals_by_campaign(
        db.func.sum(AnnouncementDelivery.segment_count),
        AnnouncementDelivery.status.in_(('pending', 'retry')),
    )
    needs_eta = any(a.channel == 'sms' and a.status != 'draft' for a in items)
    sms_cfg = _get_sms_runtime_settings() if needs_eta else None

    payload = []
    for announcement in items:
        item = announcement.to_dict()
        item['eta'] = _announcement_campaign_eta(
            announcement, int(remaining_segments.get(announcement.id) or 0), sms_cfg)
        item['blocked_count'] = blocked.get(announcement.id, 0)
        payload.append(item)
    resp = jsonify(payload)
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return resp


def _parse_announcement_payload(data: dict) -> tuple[dict | None, str | None]:
    from app import (  # deferred: app-level helper, avoids circular import
        parse_iso_datetime, parse_jalali_date,
    )
    if not data:
        return None, 'No data provided'

    channel = str(data.get('channel') or 'subscription').strip().lower()
    if channel not in ('subscription', 'sms', 'whatsapp', 'telegram'):
        return None, 'Announcement type is invalid'
    message = (data.get('message') or '').strip()
    if not message:
        return None, 'Message is required'
    if channel == 'telegram' and len(message) > 4096:
        return None, 'Telegram messages cannot exceed 4096 characters'
    if channel in ('sms', 'whatsapp') and len(message) > 8000:
        return None, 'Message cannot exceed 8000 characters'

    start_at_iso_raw = (data.get('start_at') or '').strip()
    end_at_iso_raw = (data.get('end_at') or '').strip()
    start_at_jalali_raw = (data.get('start_at_jalali') or '').strip()
    end_at_jalali_raw = (data.get('end_at_jalali') or '').strip()

    start_at = parse_iso_datetime(start_at_iso_raw) if start_at_iso_raw else None
    end_at = parse_iso_datetime(end_at_iso_raw) if end_at_iso_raw else None
    if not start_at and start_at_jalali_raw:
        start_at = parse_jalali_date(start_at_jalali_raw)
    if not end_at and end_at_jalali_raw:
        end_at = parse_jalali_date(end_at_jalali_raw)

    if channel != 'subscription' and (not start_at or not end_at):
        start_at = datetime.utcnow()
        end_at = start_at + timedelta(days=3650)
    if not start_at or not end_at:
        return None, 'Start and End datetime are required'
    if start_at > end_at:
        return None, 'Start datetime must be before End datetime'

    try:
        action_buttons = (_normalize_sub_app_buttons(data.get('action_buttons', [])) or []) if channel == 'subscription' else []
    except ValueError as exc:
        return None, str(exc)
    try:
        button_columns = int(data.get('button_columns', 1))
    except (TypeError, ValueError):
        button_columns = 1
    if button_columns not in (1, 2):
        return None, 'Button grid must have one or two columns'
    delivery_mode = str(data.get('delivery_mode') or 'all').strip().lower()
    if delivery_mode not in ('all', 'daily'):
        return None, 'Delivery mode must be all at once or daily'
    try:
        daily_limit = int(data.get('daily_limit') or 0)
    except (TypeError, ValueError):
        daily_limit = 0
    if channel != 'subscription' and delivery_mode == 'daily' and not 1 <= daily_limit <= 100000:
        return None, 'Daily recipient limit must be between 1 and 100000'

    def _normalize_audience_list(raw, allowed, default, label):
        if raw in (None, ''):
            return list(default), None
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError):
                raw = [part.strip() for part in raw.split(',')]
        values = raw if isinstance(raw, list) else [raw]
        normalized = []
        for value in values:
            value = str(value or '').strip().lower()
            if value in allowed and value not in normalized:
                normalized.append(value)
        if not normalized:
            return None, f'Select at least one {label}'
        return normalized, None

    owner_default = ('system', 'unowned') if channel == 'sms' else ('system', 'reseller', 'unowned')
    audience_owner_types, audience_error = _normalize_audience_list(
        data.get('audience_owner_types'), ('system', 'reseller', 'unowned'),
        owner_default, 'owner type')
    if audience_error:
        return None, audience_error
    audience_statuses, audience_error = _normalize_audience_list(
        data.get('audience_statuses'),
        ('other', 'expired', 'volume_ended', 'expiring_soon', 'volume_low'),
        ('other', 'expired', 'volume_ended', 'expiring_soon', 'volume_low'),
        'service state')
    if audience_error:
        return None, audience_error

    def _parse_int_or_none(val):
        if val is None:
            return None
        try:
            return int(val)
        except Exception:
            try:
                return int(float(str(val).strip()))
            except Exception:
                return None

    raw_targets = data.get('targets')
    all_servers_raw = data.get('all_servers', None)
    server_ids_raw = data.get('server_ids') or []
    if not isinstance(server_ids_raw, list):
        server_ids_raw = []

    normalized_server_ids: list[int] = []
    for sid in server_ids_raw:
        parsed = _parse_int_or_none(sid)
        if parsed is not None:
            normalized_server_ids.append(parsed)
    normalized_server_ids = list(dict.fromkeys(normalized_server_ids))

    def _normalize_targets(raw):
        if raw is None:
            return None
        if raw == '*':
            return '*'
        if isinstance(raw, str):
            trimmed = raw.strip()
            if trimmed == '*':
                return '*'
            if not trimmed:
                return []
            try:
                parsed = json.loads(trimmed)
                return _normalize_targets(parsed)
            except Exception:
                # Back-compat: comma-separated server ids
                ids = []
                for part in trimmed.split(','):
                    parsed_id = _parse_int_or_none(part)
                    if parsed_id is not None:
                        ids.append(parsed_id)
                return [{'server_id': sid, 'inbounds': '*'} for sid in ids]

        entries = raw if isinstance(raw, list) else [raw]
        merged: dict[int, str | set[int]] = {}
        for item in entries:
            server_id = None
            inbounds: str | list[int] = '*'
            if isinstance(item, (int, float, str)):
                server_id = _parse_int_or_none(item)
                inbounds = '*'
            elif isinstance(item, dict):
                server_id = _parse_int_or_none(item.get('server_id') or item.get('server') or item.get('id'))
                raw_inb = item.get('inbounds')
                if raw_inb == '*' or (isinstance(raw_inb, str) and raw_inb.strip() == '*') or raw_inb is None:
                    inbounds = '*'
                elif isinstance(raw_inb, list):
                    inbounds = [v for v in (_parse_int_or_none(x) for x in raw_inb) if v is not None]
                else:
                    one = _parse_int_or_none(raw_inb)
                    inbounds = [] if one is None else [one]

            if not server_id:
                continue

            if server_id not in merged:
                merged[server_id] = '*' if inbounds == '*' else set(inbounds)
            else:
                if merged[server_id] == '*' or inbounds == '*':
                    merged[server_id] = '*'
                else:
                    for v in inbounds:
                        merged[server_id].add(int(v))

        return [
            {'server_id': sid, 'inbounds': '*' if inb == '*' else sorted(list(inb))}
            for sid, inb in merged.items()
        ]

    normalized_targets = _normalize_targets(raw_targets)

    # Back-compat: if targets not provided, derive from all_servers/server_ids
    if normalized_targets is None:
        all_servers = bool(all_servers_raw) if all_servers_raw is not None else True
        if all_servers:
            normalized_targets = '*'
        else:
            normalized_targets = [{'server_id': sid, 'inbounds': '*'} for sid in normalized_server_ids]

    if normalized_targets == '*':
        targets_str = '*'
        all_servers = True
        derived_server_ids: list[int] = []
    else:
        try:
            targets_str = json.dumps(normalized_targets, ensure_ascii=False)
        except Exception:
            targets_str = '[]'
        all_servers = False
        derived_server_ids = []
        for rule in (normalized_targets or []):
            sid = _parse_int_or_none((rule or {}).get('server_id'))
            if sid is not None:
                derived_server_ids.append(sid)
        derived_server_ids = list(dict.fromkeys(derived_server_ids))

    if not all_servers and not derived_server_ids:
        return None, 'Select at least one server (or choose all)'

    payload = {
        'message': message,
        'targets': targets_str,
        'all_servers': all_servers,
        'start_at': start_at,
        'end_at': end_at,
        'server_ids': derived_server_ids,
        'action_buttons': action_buttons,
        'button_columns': button_columns,
        'channel': channel,
        'delivery_mode': delivery_mode,
        'daily_limit': daily_limit if delivery_mode == 'daily' else None,
        'audience_owner_types': audience_owner_types,
        'audience_statuses': audience_statuses,
    }
    return payload, None


@bp.route('/api/announcements', methods=['POST'])
@permission_required('content.manage')
def create_announcement():
    from app import (  # deferred: app-level helper, avoids circular import
        app, sanitize_html,
    )
    data = request.get_json() or {}
    payload, err = _parse_announcement_payload(data)
    if err:
        return jsonify({'success': False, 'error': err}), 400

    user = db.session.get(Admin, session.get('admin_id')) if session.get('admin_id') else None
    created_by = (getattr(user, 'username', None) or session.get('admin_username') or '').strip() or None

    _ANN_TAGS = ['b','strong','i','em','u','br','p','div','span','ul','ol','li',
                 'a','img','video','source']
    _ANN_ATTRS = {'a': ['href','class','target'], 'span': ['style'], 'div': ['style','class'],
                  'img': ['src','alt','style','width','height'],
                  'video': ['src','controls','style','width','height','preload'],
                  'source': ['src','type'], '*': []}
    _ANN_STYLES = ['color','background-color','font-size','text-align','direction',
                   'max-width','width','height','border-radius','padding','margin',
                   'display','text-decoration','font-weight']
    safe_message = (sanitize_html(payload['message'], tags=_ANN_TAGS, attributes=_ANN_ATTRS, styles=_ANN_STYLES)
                    if payload['channel'] == 'subscription' else payload['message'])
    ann = Announcement(
        message=safe_message,
        all_servers=payload['all_servers'],
        targets=payload['targets'],
        start_at=payload['start_at'],
        end_at=payload['end_at'],
        created_by=created_by,
        hide_from_resellers=bool(data.get('hide_from_resellers', False)),
        is_popup=bool(data.get('is_popup', False)),
        button_text=(str(data.get('button_text') or '').strip()[:120] or None),
        action_buttons=json.dumps(payload['action_buttons'], ensure_ascii=False),
        button_columns=payload['button_columns'],
        channel=payload['channel'],
        delivery_mode=payload['delivery_mode'],
        daily_limit=payload['daily_limit'],
        audience_owner_types=json.dumps(payload['audience_owner_types']),
        audience_statuses=json.dumps(payload['audience_statuses']),
        status='published' if payload['channel'] == 'subscription' else 'draft',
    )

    if payload['channel'] != 'subscription':
        from panel.jobs.messaging import _announcement_campaign_estimate
        estimate = _announcement_campaign_estimate(
            payload['channel'], safe_message, payload['targets'],
            payload['audience_owner_types'], payload['audience_statuses'],
            payload['delivery_mode'], payload['daily_limit'])
        ann.recipient_estimate = json.dumps(estimate, ensure_ascii=False)
        ann.recipient_estimated_at = datetime.utcnow()

    if not payload['all_servers']:
        servers = Server.query.filter(Server.id.in_(payload['server_ids'])).all() if payload['server_ids'] else []
        ann.servers = servers

    try:
        db.session.add(ann)
        db.session.commit()
        return jsonify({'success': True, 'announcement': ann.to_dict()})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/announcements/<int:announcement_id>', methods=['PUT'])
@permission_required('content.manage')
def update_announcement(announcement_id):
    from app import (  # deferred: app-level helper, avoids circular import
        app, sanitize_html,
    )
    ann = db.session.get(Announcement, announcement_id)
    if not ann:
        return jsonify({'success': False, 'error': 'Announcement not found'}), 404

    data = request.get_json() or {}
    existing_channel = ann.channel or 'subscription'
    requested_channel = str(data.get('channel') or existing_channel).strip().lower()
    if requested_channel != existing_channel:
        return jsonify({'success': False, 'error': 'Announcement type cannot be changed after creation'}), 409
    if existing_channel != 'subscription' and ann.status == 'cancelled':
        return jsonify({'success': False, 'error': 'Cancelled campaigns cannot be edited'}), 409
    if existing_channel not in ('subscription', 'sms') and ann.status != 'draft':
        return jsonify({'success': False, 'error': 'Only draft campaigns can be edited'}), 409
    data['channel'] = existing_channel
    payload, err = _parse_announcement_payload(data)
    if err:
        return jsonify({'success': False, 'error': err}), 400

    previous_status = ann.status or 'draft'
    if existing_channel == 'sms' and previous_status in ('queued', 'sending'):
        # Stop the worker from claiming another row while targeting is reconciled.
        ann.status = 'paused'
        db.session.commit()

    _ANN_TAGS = ['b','strong','i','em','u','br','p','div','span','ul','ol','li',
                 'a','img','video','source']
    _ANN_ATTRS = {'a': ['href','class','target'], 'span': ['style'], 'div': ['style','class'],
                  'img': ['src','alt','style','width','height'],
                  'video': ['src','controls','style','width','height','preload'],
                  'source': ['src','type'], '*': []}
    _ANN_STYLES = ['color','background-color','font-size','text-align','direction',
                   'max-width','width','height','border-radius','padding','margin',
                   'display','text-decoration','font-weight']
    ann.message = (sanitize_html(payload['message'], tags=_ANN_TAGS, attributes=_ANN_ATTRS, styles=_ANN_STYLES)
                   if payload['channel'] == 'subscription' else payload['message'])
    ann.channel = payload['channel']
    ann.delivery_mode = payload['delivery_mode']
    ann.daily_limit = payload['daily_limit']
    ann.audience_owner_types = json.dumps(payload['audience_owner_types'])
    ann.audience_statuses = json.dumps(payload['audience_statuses'])
    ann.all_servers = payload['all_servers']
    ann.targets = payload['targets']
    ann.start_at = payload['start_at']
    ann.end_at = payload['end_at']
    if 'hide_from_resellers' in data:
        ann.hide_from_resellers = bool(data['hide_from_resellers'])
    if 'is_popup' in data:
        ann.is_popup = bool(data['is_popup'])
    if 'button_text' in data:
        ann.button_text = (str(data.get('button_text') or '').strip()[:120] or None)
    ann.action_buttons = json.dumps(payload['action_buttons'], ensure_ascii=False)
    ann.button_columns = payload['button_columns']

    if payload['channel'] != 'subscription':
        from panel.jobs.messaging import _announcement_campaign_estimate
        estimate = _announcement_campaign_estimate(
            payload['channel'], ann.message, payload['targets'],
            payload['audience_owner_types'], payload['audience_statuses'],
            payload['delivery_mode'], payload['daily_limit'])
        ann.recipient_estimate = json.dumps(estimate, ensure_ascii=False)
        ann.recipient_estimated_at = datetime.utcnow()

    if ann.all_servers:
        ann.servers = []
    else:
        servers = Server.query.filter(Server.id.in_(payload['server_ids'])).all() if payload['server_ids'] else []
        ann.servers = servers

    if existing_channel == 'sms' and previous_status != 'draft':
        from panel.jobs.messaging import _reconcile_announcement_campaign_deliveries
        counts, _ = _reconcile_announcement_campaign_deliveries(ann)
        has_remaining = any(counts.get(value, 0) for value in ('pending', 'retry'))
        if previous_status == 'paused':
            ann.status = 'paused' if has_remaining else 'completed'
        else:
            ann.status = 'queued' if has_remaining else 'completed'
        ann.finished_at = None if has_remaining else (ann.finished_at or datetime.utcnow())

    try:
        db.session.commit()
        return jsonify({'success': True, 'announcement': ann.to_dict()})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/announcements/preview', methods=['POST'])
@permission_required('content.manage')
def preview_announcement_campaign():
    from panel.jobs.messaging import _announcement_campaign_estimate
    data = request.get_json(silent=True) or {}
    channel = str(data.get('channel') or '').strip().lower()
    if channel not in ('sms', 'whatsapp', 'telegram'):
        return jsonify({'success': False, 'error': 'Select an outbound announcement type'}), 400
    try:
        result = _announcement_campaign_estimate(
            channel, data.get('message') or '', data.get('targets') or '*',
            data.get('audience_owner_types'), data.get('audience_statuses'),
            str(data.get('delivery_mode') or 'all'), data.get('daily_limit'))
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    return jsonify({'success': True, **result})


@bp.route('/api/announcements/<int:announcement_id>/<action>', methods=['POST'])
@permission_required('content.manage')
def mutate_announcement_campaign(announcement_id, action):
    from panel.jobs.messaging import _queue_announcement_campaign
    ann = db.session.get(Announcement, announcement_id)
    if not ann or (ann.channel or 'subscription') == 'subscription':
        return jsonify({'success': False, 'error': 'Campaign not found'}), 404
    try:
        if action in ('send', 'resume'):
            _queue_announcement_campaign(ann)
        elif action == 'pause' and ann.status in ('queued', 'sending'):
            ann.status = 'paused'
        elif action == 'cancel' and ann.status not in ('completed', 'cancelled'):
            ann.status = 'cancelled'
            ann.finished_at = datetime.utcnow()
        else:
            raise ValueError('Action is not valid for the current campaign status')
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(exc)}), 409
    return jsonify({'success': True, 'announcement': ann.to_dict()})


@bp.route('/api/announcements/<int:announcement_id>/failures', methods=['GET'])
@permission_required('content.manage')
def announcement_campaign_failures(announcement_id):
    ann = db.session.get(Announcement, announcement_id)
    if not ann or (ann.channel or 'subscription') != 'sms':
        return jsonify({'success': False, 'error': 'SMS campaign not found'}), 404

    try:
        page = max(1, int(request.args.get('page', 1)))
        per_page = max(1, min(200, int(request.args.get('per_page', 100))))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Invalid pagination values'}), 400

    query = AnnouncementDelivery.query.filter(
        AnnouncementDelivery.announcement_id == ann.id,
        AnnouncementDelivery.status.in_(('failed', 'manual_review')),
    )
    total = query.count()
    resendable_total = AnnouncementDelivery.query.filter_by(
        announcement_id=ann.id, status='failed').count()
    rows = query.order_by(
        AnnouncementDelivery.processed_at.desc(),
        AnnouncementDelivery.id.desc(),
    ).offset((page - 1) * per_page).limit(per_page).all()
    failures = []
    for delivery in rows:
        context = delivery.context()
        failures.append({
            'id': delivery.id,
            'recipient': delivery.recipient,
            'email': delivery.email or '',
            'account_name': context.get('account_name') or delivery.email or '',
            'server_id': delivery.server_id,
            'server_name': context.get('server_name') or '',
            'reason': delivery.last_error or 'send_failed',
            'status': delivery.status,
            'can_resend': delivery.status == 'failed',
            'source': delivery.last_error_source or (
                'gmweb' if delivery.gateway_request_id else 'panel'),
            'attempts': int(delivery.attempts or 0),
            'resend_count': int(delivery.resend_count or 0),
            'gateway_request_id': delivery.gateway_request_id,
            'gateway_state': delivery.gateway_state,
            'gateway_stage': delivery.gateway_stage,
            'gateway_priority': delivery.gateway_priority,
            'gateway_priority_level': delivery.gateway_priority_level,
            'gateway_submitted_once': delivery.gateway_submitted_once,
            'gateway_verification_status': delivery.gateway_verification_status,
            'gateway_sent_to': delivery.gateway_sent_to,
            'failed_at': (
                delivery.processed_at.isoformat() + 'Z'
                if delivery.processed_at else None),
        })
    return jsonify({
        'success': True,
        'failures': failures,
        'total': total,
        'resendable_total': resendable_total,
        'page': page,
        'per_page': per_page,
        'has_more': page * per_page < total,
    })


@bp.route('/api/announcements/<int:announcement_id>/blocked', methods=['GET'])
@permission_required('content.manage')
def announcement_campaign_blocked(announcement_id):
    """Return retry/skipped deliveries blocked by daily_limit_reached (or similar caps)."""
    ann = db.session.get(Announcement, announcement_id)
    if not ann or (ann.channel or 'subscription') != 'sms':
        return jsonify({'success': False, 'error': 'SMS campaign not found'}), 404

    rows = AnnouncementDelivery.query.filter(
        AnnouncementDelivery.announcement_id == ann.id,
        AnnouncementDelivery.status.in_(('retry', 'skipped')),
        AnnouncementDelivery.last_error.in_(
            ('daily_limit_reached', 'hourly_limit_reached', 'pace_gated',
             'recipient_rate_limited', 'quiet_hours', 'gateway_capacity')),
    ).order_by(AnnouncementDelivery.id.asc()).limit(500).all()
    blocked = []
    for delivery in rows:
        context = delivery.context()
        blocked.append({
            'id': delivery.id,
            'recipient': delivery.recipient,
            'email': delivery.email or '',
            'account_name': context.get('account_name') or delivery.email or '',
            'server_id': delivery.server_id,
            'server_name': context.get('server_name') or '',
            'reason': delivery.last_error or 'blocked',
            'status': delivery.status,
            'next_attempt_at': (
                delivery.next_attempt_at.isoformat() + 'Z'
                if delivery.next_attempt_at else None),
            'attempts': int(delivery.attempts or 0),
            'resend_count': int(delivery.resend_count or 0),
        })
    return jsonify({
        'success': True,
        'blocked': blocked,
        'total': len(blocked),
    })


@bp.route('/api/announcements/<int:announcement_id>/failures/resend', methods=['POST'])
@permission_required('content.manage')
def resend_announcement_campaign_failures(announcement_id):
    from panel.jobs.messaging import _recount_announcement_campaign

    ann = db.session.get(Announcement, announcement_id)
    if not ann or (ann.channel or 'subscription') != 'sms':
        return jsonify({'success': False, 'error': 'SMS campaign not found'}), 404
    if ann.status == 'cancelled':
        return jsonify({'success': False, 'error': 'Cancelled campaigns cannot be resent'}), 409

    data = request.get_json(silent=True) or {}
    raw_ids = data.get('delivery_ids')
    delivery_ids = None
    if raw_ids is not None:
        if not isinstance(raw_ids, list) or not raw_ids:
            return jsonify({'success': False, 'error': 'Select at least one failed delivery'}), 400
        try:
            delivery_ids = sorted({int(value) for value in raw_ids if int(value) > 0})
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'Invalid delivery selection'}), 400
        if not delivery_ids:
            return jsonify({'success': False, 'error': 'Select at least one failed delivery'}), 400

    query = AnnouncementDelivery.query.filter_by(
        announcement_id=ann.id, status='failed')
    if delivery_ids is not None:
        manual_review_count = AnnouncementDelivery.query.filter(
            AnnouncementDelivery.announcement_id == ann.id,
            AnnouncementDelivery.id.in_(delivery_ids),
            AnnouncementDelivery.status == 'manual_review',
        ).count()
        if manual_review_count:
            return jsonify({
                'success': False,
                'error': 'Unverified deliveries require manual review and cannot be resent',
            }), 409
        query = query.filter(AnnouncementDelivery.id.in_(delivery_ids))
    deliveries = query.all()
    if not deliveries:
        return jsonify({'success': False, 'error': 'No failed deliveries matched'}), 409

    for delivery in deliveries:
        delivery.status = 'retry'
        delivery.attempts = 0
        delivery.resend_count = int(delivery.resend_count or 0) + 1
        delivery.last_error = None
        delivery.last_error_source = None
        delivery.gateway_request_id = None
        delivery.gateway_state = None
        delivery.gateway_stage = None
        delivery.next_attempt_at = None
        delivery.processed_at = None
        delivery.sent_at = None

    _recount_announcement_campaign(ann)
    ann.status = 'queued'
    ann.finished_at = None
    try:
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(exc)}), 500
    return jsonify({
        'success': True,
        'resent_count': len(deliveries),
        'announcement': ann.to_dict(),
    })


@bp.route('/api/announcements/<int:announcement_id>', methods=['DELETE'])
@permission_required('content.manage')
def delete_announcement(announcement_id):
    from app import app  # deferred: app-level helper, avoids circular import
    ann = db.session.get(Announcement, announcement_id)
    if not ann:
        return jsonify({'success': False, 'error': 'Announcement not found'}), 404
    if (ann.channel or 'subscription') != 'subscription' and ann.status in ('queued', 'sending'):
        return jsonify({'success': False, 'error': 'Pause or cancel the campaign before deleting it'}), 409

    try:
        # One statement instead of the ORM cascade, which deletes campaign rows one by one.
        AnnouncementDelivery.query.filter_by(announcement_id=ann.id).delete()
        db.session.delete(ann)
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/announcements/<int:announcement_id>/deliveries/send-now', methods=['POST'])
@permission_required('content.manage')
def send_now_announcement_deliveries(announcement_id):
    """Force-send retry deliveries blocked by daily_limit_reached, bypassing the cap."""
    from app import (  # deferred: app-level helper, avoids circular import
        _get_sms_runtime_settings, _render_text_template, _send_sms_via_gmweb,
        _sms_announcement_segments_used_today, _sms_segment_info, app,
    )
    from panel.jobs.messaging import (
        _gmweb_sms_priority, _recount_announcement_campaign, _sms_log_row,
    )

    ann = db.session.get(Announcement, announcement_id)
    if not ann or (ann.channel or 'subscription') != 'sms':
        return jsonify({'success': False, 'error': 'SMS campaign not found'}), 404
    if ann.status == 'cancelled':
        return jsonify({'success': False, 'error': 'Cancelled campaigns cannot send'}), 409

    data = request.get_json(silent=True) or {}
    raw_ids = data.get('delivery_ids')
    delivery_ids = None
    if raw_ids is not None:
        if not isinstance(raw_ids, list) or not raw_ids:
            return jsonify({'success': False, 'error': 'Select at least one delivery'}), 400
        try:
            delivery_ids = sorted({int(value) for value in raw_ids if int(value) > 0})
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'Invalid delivery selection'}), 400
        if not delivery_ids:
            return jsonify({'success': False, 'error': 'Select at least one delivery'}), 400

    # Find retry/skipped deliveries (daily_limit_reached or similar)
    query = AnnouncementDelivery.query.filter(
        AnnouncementDelivery.announcement_id == ann.id,
        AnnouncementDelivery.status.in_(('retry', 'skipped')),
    )
    if delivery_ids is not None:
        query = query.filter(AnnouncementDelivery.id.in_(delivery_ids))
    deliveries = query.all()
    if not deliveries:
        return jsonify({'success': False, 'error': 'No blocked deliveries matched'}), 409

    sms_cfg = _get_sms_runtime_settings()
    if not sms_cfg.get('base_url') or not sms_cfg.get('api_key'):
        return jsonify({'success': False, 'error': 'The selected SMS gateway is not configured'}), 400

    sent_count = 0
    failed_count = 0
    errors = []
    now = datetime.utcnow()

    for delivery in deliveries:
        context = delivery.context()
        message = _render_text_template(ann.message, context).strip()
        if not message:
            errors.append({'id': delivery.id, 'reason': 'rendered_message_empty'})
            failed_count += 1
            continue

        segment_info = _sms_segment_info(message)
        segments = max(1, int(segment_info.get('sms_segments') or 1))

        # Bypass daily limit check for force-send
        result = _send_sms_via_gmweb(
            delivery.recipient, message, cfg=sms_cfg,
            priority=_gmweb_sms_priority('announcement'),
            idempotency_key=(
                f'announcement-{ann.id}-{delivery.id}'
                f'-r{int(delivery.resend_count or 0)}-force'
            ),
        )

        delivery.resend_count = int(delivery.resend_count or 0) + 1
        delivery.gateway_request_id = (
            str(result.get('request_id'))[:128] if result.get('request_id') else None)
        delivery.gateway_provider = str(result.get('provider') or 'gmweb')[:24]
        delivery.gateway_state = (
            str(result.get('status'))[:32] if result.get('status') else None)
        delivery.gateway_priority = 'announcement'
        delivery.gateway_priority_level = int(result.get('priority_level') or 10)

        if result.get('sent') or (result.get('accepted') and result.get('request_id')):
            delivery.status = 'sent' if result.get('sent') else 'queued'
            delivery.sent_at = now if result.get('sent') else None
            delivery.last_error = None
            delivery.last_error_source = None
            delivery.processed_at = now
            delivery.next_attempt_at = None
            sent_count += 1
        else:
            delivery.status = 'failed'
            delivery.last_error = result.get('reason') or 'send_now_failed'
            delivery.last_error_source = ((result.get('provider') or 'gmweb')
                                          if result.get('status_code') is not None else 'panel')
            delivery.processed_at = now
            delivery.next_attempt_at = None
            failed_count += 1
            errors.append({'id': delivery.id, 'reason': delivery.last_error})

        _sms_log_row(
            f'announcement-{ann.id}', (delivery.email or '').lower(),
            delivery.server_id, context.get('server_name'), 'announcement',
            delivery.recipient,
            'sent' if delivery.status == 'sent' else 'failed',
            delivery.last_error, result,
        )

    _recount_announcement_campaign(ann)
    try:
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(exc)}), 500

    return jsonify({
        'success': True,
        'sent_count': sent_count,
        'failed_count': failed_count,
        'errors': errors[:20],
    })


# Online Chat Scripts APIs (Sub Manager)
def _parse_online_chat_payload(data: dict) -> tuple[dict | None, str | None]:
    if not data:
        return None, 'No data provided'

    name = (data.get('name') or '').strip()
    script_code = (data.get('script_code') or '').strip()

    if not name:
        return None, 'Name is required'
    if not script_code:
        return None, 'Script code is required'
    if len(name) > 120:
        return None, 'Name is too long'
    if len(script_code) > 50000:
        return None, 'Script code is too long'

    return {
        'name': name,
        'script_code': script_code,
    }, None


@bp.route('/api/online-chat-scripts', methods=['GET'])
@permission_required('content.manage')
def get_online_chat_scripts():
    from app import app  # deferred: app-level helper, avoids circular import
    items = OnlineChatScript.query.order_by(OnlineChatScript.created_at.desc()).all()
    return jsonify([item.to_dict() for item in items])


@bp.route('/api/online-chat-scripts', methods=['POST'])
@permission_required('secrets.manage')
@step_up_required('content.scripts')
def create_online_chat_script():
    from app import (  # deferred: app-level helper, avoids circular import
        app, sanitize_html,
    )
    data = request.get_json() or {}
    payload, err = _parse_online_chat_payload(data)
    if err:
        return jsonify({'success': False, 'error': err}), 400

    user = db.session.get(Admin, session.get('admin_id')) if session.get('admin_id') else None
    created_by = (getattr(user, 'username', None) or session.get('admin_username') or '').strip() or None

    item = OnlineChatScript(
        name=sanitize_html(payload['name']),
        script_code=payload['script_code'],
        is_active=False,
        created_by=created_by,
    )

    try:
        db.session.add(item)
        db.session.commit()
        return jsonify({'success': True, 'item': item.to_dict()})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/online-chat-scripts/<int:item_id>', methods=['PUT'])
@permission_required('secrets.manage')
@step_up_required('content.scripts')
def update_online_chat_script(item_id):
    from app import (  # deferred: app-level helper, avoids circular import
        app, sanitize_html,
    )
    item = db.session.get(OnlineChatScript, item_id)
    if not item:
        return jsonify({'success': False, 'error': 'Script not found'}), 404

    data = request.get_json() or {}
    payload, err = _parse_online_chat_payload(data)
    if err:
        return jsonify({'success': False, 'error': err}), 400

    item.name = sanitize_html(payload['name'])
    item.script_code = payload['script_code']

    try:
        db.session.commit()
        return jsonify({'success': True, 'item': item.to_dict()})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/online-chat-scripts/<int:item_id>', methods=['DELETE'])
@permission_required('secrets.manage')
@step_up_required('content.scripts')
def delete_online_chat_script(item_id):
    from app import app  # deferred: app-level helper, avoids circular import
    item = db.session.get(OnlineChatScript, item_id)
    if not item:
        return jsonify({'success': False, 'error': 'Script not found'}), 404

    try:
        db.session.delete(item)
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/online-chat-scripts/<int:item_id>/activate', methods=['POST'])
@permission_required('secrets.manage')
@step_up_required('content.scripts')
def activate_online_chat_script(item_id):
    from app import app  # deferred: app-level helper, avoids circular import
    item = db.session.get(OnlineChatScript, item_id)
    if not item:
        return jsonify({'success': False, 'error': 'Script not found'}), 404

    try:
        OnlineChatScript.query.update({OnlineChatScript.is_active: False})
        item.is_active = True
        db.session.commit()
        return jsonify({'success': True, 'item': item.to_dict()})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/online-chat-scripts/<int:item_id>/deactivate', methods=['POST'])
@permission_required('secrets.manage')
@step_up_required('content.scripts')
def deactivate_online_chat_script(item_id):
    """Turn the active widget off without switching to another one.

    Exactly one script (or none) is active for the whole panel, so clearing this
    row's flag is the complete state change: /activate already clears every other
    row, and nothing else can inherit the flag. There was no counterpart to
    /activate, so an operator who wanted the widget gone from the subscription page
    had to delete the snippet and paste it back later.
    """
    item = db.session.get(OnlineChatScript, item_id)
    if not item:
        return jsonify({'success': False, 'error': 'Script not found'}), 404

    try:
        item.is_active = False
        db.session.commit()
        return jsonify({'success': True, 'item': item.to_dict()})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
