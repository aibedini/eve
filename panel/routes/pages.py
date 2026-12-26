"""HTML page-render routes (extracted from app.py)."""
from flask import Blueprint, abort, redirect, render_template, request, session, url_for

from telegram_xray import find_xray_binary

from panel.core.sms_center_copy import sms_center_copy
from panel.extensions import db
from panel.models import (
    FAQ, Admin, BankCard, PulseAgent, PulseRun, PulseTemplate, Server, SubAppConfig,
    SystemConfig, get_pulse_settings,
)
from panel.routes.common import admin_is_superadmin, current_admin, login_required, permission_required
from panel.services import manual_setup, subscription_layout, telegram_workspace
from panel.services.billing import calculate_reseller_price, get_config
from panel.services.payment_duplicate import duplicate_check_enabled
from panel.services.subscription import (
    DEFAULT_SUBSCRIPTION_STATISTICS_TEMPLATE_EN,
    DEFAULT_SUBSCRIPTION_STATISTICS_TEMPLATE_FA,
    SUBSCRIPTION_STATISTICS_ENABLED_KEY,
    SUBSCRIPTION_STATISTICS_TEMPLATE_EN_KEY,
    SUBSCRIPTION_STATISTICS_TEMPLATE_FA_KEY,
    name_subscription_configs,
)

bp = Blueprint('pages', __name__)


@bp.route('/')
@login_required
def dashboard():
    from app import APP_VERSION, get_accessible_servers  # deferred: app-level helper, avoids circular import
    user = db.session.get(Admin, session['admin_id'])
    workspace = session.pop('telegram_workspace_destination', None)
    if workspace:
        destination = telegram_workspace.workspace_destination(user, *workspace)
        if destination:
            return redirect(destination)
    servers = get_accessible_servers(user)
    
    base_cost_day = get_config('cost_per_day', 0)
    base_cost_gb = get_config('cost_per_gb', 0)
    base_cost_day_unlimited = get_config('cost_per_day_unlimited', 0)

    # Calculate user-specific costs
    user_cost_day = calculate_reseller_price(user, base_price=base_cost_day, cost_type='day')
    user_cost_gb = calculate_reseller_price(user, base_price=base_cost_gb, cost_type='gb')
    user_cost_day_unlimited = calculate_reseller_price(user, base_price=base_cost_day_unlimited, cost_type='day')

    # Get active bank cards for payment forms
    bank_cards = BankCard.query.filter_by(is_active=True).all()

    from panel.routes.dashboard import sse_enabled  # deferred: avoids an import cycle

    return render_template('dashboard.html',
                         servers=servers,
                         server_count=len(servers),
                         admin_username=user.username,
                         is_superadmin=(user.role == 'superadmin' or user.is_superadmin),
                         role=user.role,
                         allow_free=(user.role != 'reseller' or bool(getattr(user, 'allow_free_creation', False))),
                         credit=user.credit,
                         base_cost_day=user_cost_day,
                         base_cost_gb=user_cost_gb,
                         base_cost_day_unlimited=user_cost_day_unlimited,
                         bank_cards=bank_cards,
                         payment_duplicate_check_enabled=duplicate_check_enabled(),
                         # Partition key of the browser's dashboard boot cache: another
                         # admin, a role change or an upgrade never reuses a snapshot.
                         dashboard_cache_scope='%s:%s:%s' % (user.id, user.role, APP_VERSION),
                         sse_enabled=sse_enabled())

@bp.get('/telegram-workspace/<section>/<int:index>')
def telegram_workspace_entry(section, index):
    group = telegram_workspace.SECTIONS.get(section)
    if group is None or index >= len(group[2]):
        return '', 404
    admin = current_admin()
    if admin is None:
        session['telegram_workspace_destination'] = [section, index]
        return redirect(url_for('auth.login'))
    destination = telegram_workspace.workspace_destination(admin, section, index)
    return redirect(destination) if destination else ('', 403)


@bp.route('/servers')
@login_required
def servers_page():
    return render_template('servers.html',
                         admin_username=session.get('admin_username'),
                         is_superadmin=session.get('is_superadmin', False),
                         role=session.get('role', 'admin'))


@bp.get('/servers/<int:server_id>/details')
@permission_required('servers.read')
def server_details_page(server_id):
    from app import GLOBAL_SERVER_DATA, get_accessible_servers

    admin = current_admin()
    server = next((item for item in get_accessible_servers(admin, include_disabled=True)
                   if item.id == server_id and (admin_is_superadmin(admin) or not item.hidden)), None)
    if server is None:
        abort(404)
    status = next((item for item in GLOBAL_SERVER_DATA.get('servers_status') or []
                   if str(item.get('server_id')) == str(server_id)), {})
    return render_template('server_details.html', server=server, server_status=status,
                           is_superadmin=admin_is_superadmin(admin), role=session.get('role'),
                           admin_username=admin.username)


@bp.route('/monitor')
@login_required
def monitor_page():
    return render_template('monitor.html',
                         admin_username=session.get('admin_username'),
                         is_superadmin=session.get('is_superadmin', False),
                         role=session.get('role', 'admin'))

@bp.route('/pulse')
@login_required
def pulse_page():
    from app import (
        PULSE_COPY, _get_panel_ui_lang, _pulse_queue_snapshot,
        format_app_datetime, get_accessible_servers,
    )  # deferred: app-level helper, avoids circular import
    user = db.session.get(Admin, session['admin_id'])
    servers = get_accessible_servers(user)
    runs = (PulseRun.query
            .order_by(PulseRun.created_at.desc(), PulseRun.id.desc())
            .limit(25).all())
    queue_runs = _pulse_queue_snapshot()
    history_runs = [run for run in runs if run.status not in ('queued', 'running')]
    agents = PulseAgent.query.order_by(PulseAgent.name.asc()).all()
    templates = PulseTemplate.query.order_by(PulseTemplate.name.asc()).all()
    panel_lang = _get_panel_ui_lang()
    xray_installed = bool(find_xray_binary())
    return render_template('pulse.html',
                         runs=history_runs,
                         queue_runs=queue_runs,
                         servers=servers,
                         settings=get_pulse_settings(),
                         agents=agents,
                         pulse_templates=templates,
                         pulse_copy=PULSE_COPY[panel_lang],
                         xray_installed=xray_installed,
                         format_app_datetime=format_app_datetime,
                         admin_username=session.get('admin_username'),
                         is_superadmin=session.get('is_superadmin', False),
                         role=session.get('role', 'admin'))

@bp.route('/royalty')
@login_required
def royalty_page():
    return render_template('royalty.html',
                         admin_username=session.get('admin_username'),
                         is_superadmin=session.get('is_superadmin', False),
                         role=session.get('role', 'admin'))

@bp.route('/merger')
@login_required
def merger_page():
    from app import _merger_user_is_allowed  # deferred: app-level helper, avoids circular import
    if not _merger_user_is_allowed():
        return redirect(url_for('pages.dashboard'))
    return render_template('merger.html',
                         admin_username=session.get('admin_username'),
                         is_superadmin=session.get('is_superadmin', False),
                         role=session.get('role', 'admin'))

@bp.route('/admins')
@login_required
def admins_page():
    from app import _get_panel_ui_lang  # deferred: app-level helper, avoids circular import
    user = current_admin()
    if not user or user.role == 'reseller':
        return redirect(url_for('pages.dashboard'))
    return render_template('admins.html',
                         admin_username=session.get('admin_username'),
                         is_superadmin=session.get('is_superadmin', False),
                         panel_lang=_get_panel_ui_lang(),
                         role=session.get('role', 'admin'))

@bp.route('/sms-center')
@permission_required('secrets.manage')
def sms_center_page():
    """Operational SMS evidence; configuration remains in Settings."""
    from app import _get_panel_ui_lang  # deferred: app-level helper, avoids circular import
    user = current_admin()
    return render_template(
        'sms_center.html',
        sms_copy=sms_center_copy(_get_panel_ui_lang()),
        admin_username=(user.username if user else session.get('admin_username')),
        is_superadmin=bool(user and (user.role == 'superadmin' or user.is_superadmin)),
        role=(user.role if user else session.get('role', 'admin')),
    )


@bp.route('/settings')
@login_required
def settings_page():
    from app import (
        APP_VERSION,
        DEFAULT_TG_TPL_NEAR_EXPIRY, DEFAULT_TG_TPL_LOW_VOLUME, DEFAULT_TG_TPL_RENEW,
        DEFAULT_WHATSAPP_BOT_TPL_CREATED, DEFAULT_WHATSAPP_BOT_TPL_ENDED,
        DEFAULT_WHATSAPP_BOT_TPL_INFO, DEFAULT_WHATSAPP_BOT_TPL_RENEW,
        DEFAULT_WHATSAPP_TEMPLATE_PRE_EXPIRY, DEFAULT_WHATSAPP_TEMPLATE_RENEW,
        DEFAULT_WHATSAPP_TEMPLATE_WELCOME,
        _get_dashboard_status_thresholds,
        _get_sms_runtime_settings, _get_telegram_depletion_settings,
        _get_whatsapp_runtime_settings,
    )  # deferred: app-level helper, avoids circular import
    user = db.session.get(Admin, session['admin_id'])
    if not user.is_superadmin:
        return redirect(url_for('pages.dashboard'))
    whatsapp_cfg = _get_whatsapp_runtime_settings()
    sms_cfg = _get_sms_runtime_settings()
    telegram_notify_cfg = _get_telegram_depletion_settings()
    return render_template('settings.html',
                         current_user=user,
                         is_superadmin=user.is_superadmin,
                         app_version=APP_VERSION,
                         admin_username=user.username,
                         role=user.role,
                         sms_automation_enabled=sms_cfg.get('enabled', False),
                         sms_provider=sms_cfg.get('provider', 'gmweb'),
                         sms_gmweb_base_url=(sms_cfg.get('providers') or {}).get('gmweb', {}).get('base_url', ''),
                         sms_gmweb_api_key=(sms_cfg.get('providers') or {}).get('gmweb', {}).get('api_key', ''),
                         sms_gmweb_timeout=(sms_cfg.get('providers') or {}).get('gmweb', {}).get('timeout_seconds', 15),
                         sms_custom_base_url=(sms_cfg.get('providers') or {}).get('custom_http', {}).get('base_url', ''),
                         sms_custom_api_key=(sms_cfg.get('providers') or {}).get('custom_http', {}).get('api_key', ''),
                         sms_custom_timeout=(sms_cfg.get('providers') or {}).get('custom_http', {}).get('timeout_seconds', 15),
                         sms_trigger_created=sms_cfg.get('trigger_created', True),
                         sms_trigger_renew=sms_cfg.get('trigger_renew', True),
                         sms_trigger_depletion=sms_cfg.get('trigger_depletion', False),
                         sms_trigger_near_expiry=sms_cfg.get('trigger_near_expiry', False),
                         sms_trigger_low_volume=sms_cfg.get('trigger_low_volume', False),
                         sms_trigger_expired=sms_cfg.get('trigger_expired', False),
                         sms_trigger_ended=sms_cfg.get('trigger_ended', False),
                         sms_depletion_expiry_days=sms_cfg.get('depletion_expiry_days', 3),
                         sms_depletion_volume_gb=sms_cfg.get('depletion_volume_gb', 2.0),
                         # The threshold the transition detector actually uses. Shown
                         # beside the SMS field because the two disagree by default and
                         # the SMS one is ignored while the pipeline delivers.
                         low_volume_state_gb=(
                             _get_dashboard_status_thresholds().get('low_volume_gb')),
                         sms_depletion_cooldown_days=sms_cfg.get('depletion_cooldown_days', 7),
                         sms_cooldown_hours_near_expiry=(sms_cfg.get('cooldown_hours') or {}).get('near_expiry', 24),
                         sms_cooldown_hours_low_volume=(sms_cfg.get('cooldown_hours') or {}).get('low_volume', 24),
                         sms_cooldown_hours_expired=(sms_cfg.get('cooldown_hours') or {}).get('expired', 48),
                         sms_cooldown_hours_ended=(sms_cfg.get('cooldown_hours') or {}).get('ended', 24),
                         sms_expired_max_age_days=sms_cfg.get('expired_max_age_days', 30),
                         sms_ended_max_age_days=sms_cfg.get('ended_max_age_days', 0),
                         sms_min_interval_seconds=sms_cfg.get('min_interval_seconds', 30),
                         sms_daily_limit=sms_cfg.get('daily_limit', 200),
                         sms_hourly_limit=sms_cfg.get('hourly_limit', 0),
                         sms_announcement_daily_limit=sms_cfg.get('announcement_daily_limit', 500),
                         sms_send_pace_seconds=sms_cfg.get('send_pace_seconds', 3.0),
                         sms_quiet_enabled=sms_cfg.get('quiet_enabled', False),
                         sms_quiet_start=sms_cfg.get('quiet_start', 2),
                         sms_quiet_end=sms_cfg.get('quiet_end', 8),
                         sms_skip_unlimited=sms_cfg.get('skip_unlimited', False),
                         sms_trigger_royalty=sms_cfg.get('trigger_royalty', False),
                         sms_royalty_days=sms_cfg.get('royalty_days', 3),
                         sms_royalty_cooldown_days=sms_cfg.get('royalty_cooldown_days', 30),
                         tg_depletion_enabled=telegram_notify_cfg.get('enabled', False),
                         tg_depletion_recommend=telegram_notify_cfg.get('recommend', False),
                         tg_trigger_renew_success=telegram_notify_cfg.get('trigger_renew_success', True),
                         tg_depletion_expiry_days=telegram_notify_cfg.get('expiry_days', 3),
                         tg_depletion_volume_gb=telegram_notify_cfg.get('volume_gb', 2.0),
                         tg_depletion_cooldown_days=telegram_notify_cfg.get('cooldown_days', 7),
                         tg_tpl_renew=telegram_notify_cfg.get('tpl_renew', DEFAULT_TG_TPL_RENEW),
                         tg_tpl_near_expiry=telegram_notify_cfg.get('tpl_near_expiry', DEFAULT_TG_TPL_NEAR_EXPIRY),
                         tg_tpl_low_volume=telegram_notify_cfg.get('tpl_low_volume', DEFAULT_TG_TPL_LOW_VOLUME),
                         whatsapp_deployment_region=whatsapp_cfg.get('deployment_region', 'outside'),
                         whatsapp_enabled=whatsapp_cfg.get('enabled_requested', False),
                         whatsapp_provider=whatsapp_cfg.get('provider', 'baileys'),
                         whatsapp_trigger_renew_success=whatsapp_cfg.get('trigger_renew_success', True),
                         whatsapp_trigger_welcome=whatsapp_cfg.get('trigger_welcome', False),
                         whatsapp_trigger_pre_expiry=whatsapp_cfg.get('trigger_pre_expiry', False),
                         whatsapp_min_interval_seconds=whatsapp_cfg.get('min_interval_seconds', 45),
                         whatsapp_daily_limit=whatsapp_cfg.get('daily_limit', 100),
                         whatsapp_pre_expiry_hours=whatsapp_cfg.get('pre_expiry_hours', 24),
                         whatsapp_retry_count=whatsapp_cfg.get('retry_count', 3),
                         whatsapp_backoff_seconds=whatsapp_cfg.get('backoff_seconds', 30),
                         whatsapp_circuit_breaker=whatsapp_cfg.get('circuit_breaker', True),
                         whatsapp_gateway_url=whatsapp_cfg.get('gateway_url', ''),
                         whatsapp_gateway_api_key=whatsapp_cfg.get('gateway_api_key', ''),
                         whatsapp_gateway_timeout_seconds=whatsapp_cfg.get('gateway_timeout_seconds', 10),
                         whatsapp_session_id=whatsapp_cfg.get('session_id', ''),
                         whatsapp_template_renew=whatsapp_cfg.get('template_renew', DEFAULT_WHATSAPP_TEMPLATE_RENEW),
                         whatsapp_template_welcome=whatsapp_cfg.get('template_welcome', DEFAULT_WHATSAPP_TEMPLATE_WELCOME),
                         whatsapp_template_pre_expiry=whatsapp_cfg.get('template_pre_expiry', DEFAULT_WHATSAPP_TEMPLATE_PRE_EXPIRY),
                         whatsapp_warmup_enabled=whatsapp_cfg.get('warmup_enabled', False),
                         whatsapp_warmup_start_date=whatsapp_cfg.get('warmup_start_date', ''),
                         whatsapp_warmup_start_per_day=whatsapp_cfg.get('warmup_start_per_day', 20),
                         whatsapp_warmup_ramp_days=whatsapp_cfg.get('warmup_ramp_days', 14),
                         whatsapp_pace_enabled=whatsapp_cfg.get('pace_enabled', False),
                         whatsapp_pace_min_gap_seconds=whatsapp_cfg.get('pace_min_gap_seconds', 8),
                         whatsapp_pace_jitter_seconds=whatsapp_cfg.get('pace_jitter_seconds', 5),
                         whatsapp_depletion_enabled=whatsapp_cfg.get('depletion_enabled', False),
                         whatsapp_depletion_expiry_days=whatsapp_cfg.get('depletion_expiry_days', 3),
                         whatsapp_depletion_volume_gb=whatsapp_cfg.get('depletion_volume_gb', 2.0),
                         whatsapp_depletion_cooldown_days=whatsapp_cfg.get('depletion_cooldown_days', 7),
                         whatsapp_bot_tpl_created=whatsapp_cfg.get('bot_tpl_created', DEFAULT_WHATSAPP_BOT_TPL_CREATED),
                         whatsapp_bot_tpl_renew=whatsapp_cfg.get('bot_tpl_renew', DEFAULT_WHATSAPP_BOT_TPL_RENEW),
                         whatsapp_bot_tpl_ended=whatsapp_cfg.get('bot_tpl_ended', DEFAULT_WHATSAPP_BOT_TPL_ENDED),
                         whatsapp_bot_tpl_info=whatsapp_cfg.get('bot_tpl_info', DEFAULT_WHATSAPP_BOT_TPL_INFO))

@bp.route('/my-packages')
@login_required
def reseller_packages_page():
    user = db.session.get(Admin, session['admin_id'])
    if not user or user.role != 'reseller':
        return redirect(url_for('pages.dashboard'))
    return render_template('reseller_packages.html',
                           admin_username=session.get('admin_username'),
                           is_superadmin=False,
                           role='reseller')


@bp.route('/reseller/telegram-bot')
@login_required
def reseller_telegram_bot_page():
    user = db.session.get(Admin, session['admin_id'])
    if not user or user.role != 'reseller':
        return redirect(url_for('pages.dashboard'))
    return render_template('reseller_telegram_bot.html',
                           admin_username=session.get('admin_username'),
                           is_superadmin=False,
                           role='reseller')

@bp.route('/finance')
@login_required
def finance_page():
    user = db.session.get(Admin, session['admin_id'])
    cards = BankCard.query.filter_by(is_active=True).all()
    servers = Server.query.order_by(Server.name).all()
    
    # Always show user column, but for reseller only their own username
    admin_options = []
    is_superadmin_view = (user.role == 'superadmin')
    if is_superadmin_view:
        admin_options = Admin.query.order_by(Admin.username).all()
    else:
        admin_options = [user]
    return render_template('finance.html', 
                           cards=cards, 
                           is_superadmin=(user.role == 'superadmin' or user.is_superadmin),
                           admin_username=user.username,
                           role=user.role,
                           wallet_credit=user.credit,
                           admin_options=admin_options,
                           servers=servers)

@bp.route('/sub-manager')
@permission_required('content.manage')
def sub_manager_page():
    from app import (
        DEFAULT_WHATSAPP_BOT_TPL_CREATED, DEFAULT_WHATSAPP_BOT_TPL_ENDED,
        DEFAULT_WHATSAPP_BOT_TPL_INFO, DEFAULT_WHATSAPP_BOT_TPL_RENEW,
        DEFAULT_WHATSAPP_TEMPLATE_PRE_EXPIRY, DEFAULT_WHATSAPP_TEMPLATE_RENEW,
        DEFAULT_WHATSAPP_TEMPLATE_WELCOME,
        _get_system_configs_batch, _get_whatsapp_runtime_settings,
    )  # deferred: app-level helper, avoids circular import
    user = db.session.get(Admin, session['admin_id'])
    
    _support_cfg = _get_system_configs_batch(['support_telegram', 'support_whatsapp', 'support_sms', 'channel_telegram', 'channel_whatsapp'])
    whatsapp_cfg = _get_whatsapp_runtime_settings()
    statistics_rows = _get_system_configs_batch([
        SUBSCRIPTION_STATISTICS_ENABLED_KEY,
        SUBSCRIPTION_STATISTICS_TEMPLATE_FA_KEY,
        SUBSCRIPTION_STATISTICS_TEMPLATE_EN_KEY,
    ])
    statistics_enabled_raw = statistics_rows.get(SUBSCRIPTION_STATISTICS_ENABLED_KEY)
    statistics_enabled = (
        True if statistics_enabled_raw is None
        else str(statistics_enabled_raw).strip().lower() in {'1', 'true', 'yes', 'on'}
    )
    
    return render_template('sub_manager.html',
                         admin_username=session.get('admin_username'),
                         is_superadmin=session.get('is_superadmin', False),
                         role=session.get('role', 'admin'),
                         support_telegram=_support_cfg.get('support_telegram') or '',
                         support_whatsapp=_support_cfg.get('support_whatsapp') or '',
                         support_sms=_support_cfg.get('support_sms') or '',
                         channel_telegram=_support_cfg.get('channel_telegram') or '',
                         channel_whatsapp=_support_cfg.get('channel_whatsapp') or '',
                         whatsapp_deployment_region=whatsapp_cfg.get('deployment_region', 'outside'),
                         whatsapp_enabled=whatsapp_cfg.get('enabled_requested', False),
                         whatsapp_provider=whatsapp_cfg.get('provider', 'baileys'),
                         whatsapp_trigger_renew_success=whatsapp_cfg.get('trigger_renew_success', True),
                         whatsapp_trigger_welcome=whatsapp_cfg.get('trigger_welcome', False),
                         whatsapp_trigger_pre_expiry=whatsapp_cfg.get('trigger_pre_expiry', False),
                         whatsapp_min_interval_seconds=whatsapp_cfg.get('min_interval_seconds', 45),
                         whatsapp_daily_limit=whatsapp_cfg.get('daily_limit', 100),
                         whatsapp_pre_expiry_hours=whatsapp_cfg.get('pre_expiry_hours', 24),
                         whatsapp_retry_count=whatsapp_cfg.get('retry_count', 3),
                         whatsapp_backoff_seconds=whatsapp_cfg.get('backoff_seconds', 30),
                         whatsapp_circuit_breaker=whatsapp_cfg.get('circuit_breaker', True),
                         whatsapp_gateway_url=whatsapp_cfg.get('gateway_url', ''),
                         whatsapp_gateway_api_key=whatsapp_cfg.get('gateway_api_key', ''),
                         whatsapp_gateway_timeout_seconds=whatsapp_cfg.get('gateway_timeout_seconds', 10),
                         whatsapp_session_id=whatsapp_cfg.get('session_id', ''),
                         whatsapp_template_renew=whatsapp_cfg.get('template_renew', DEFAULT_WHATSAPP_TEMPLATE_RENEW),
                         whatsapp_template_welcome=whatsapp_cfg.get('template_welcome', DEFAULT_WHATSAPP_TEMPLATE_WELCOME),
                         statistics_enabled=statistics_enabled,
                         statistics_template_fa=(
                             statistics_rows.get(SUBSCRIPTION_STATISTICS_TEMPLATE_FA_KEY)
                             or DEFAULT_SUBSCRIPTION_STATISTICS_TEMPLATE_FA
                         ),
                         statistics_template_en=(
                             statistics_rows.get(SUBSCRIPTION_STATISTICS_TEMPLATE_EN_KEY)
                             or DEFAULT_SUBSCRIPTION_STATISTICS_TEMPLATE_EN
                         ),
                         whatsapp_template_pre_expiry=whatsapp_cfg.get('template_pre_expiry', DEFAULT_WHATSAPP_TEMPLATE_PRE_EXPIRY),
                         whatsapp_warmup_enabled=whatsapp_cfg.get('warmup_enabled', False),
                         whatsapp_warmup_start_date=whatsapp_cfg.get('warmup_start_date', ''),
                         whatsapp_warmup_start_per_day=whatsapp_cfg.get('warmup_start_per_day', 20),
                         whatsapp_warmup_ramp_days=whatsapp_cfg.get('warmup_ramp_days', 14),
                         whatsapp_pace_enabled=whatsapp_cfg.get('pace_enabled', False),
                         whatsapp_pace_min_gap_seconds=whatsapp_cfg.get('pace_min_gap_seconds', 8),
                         whatsapp_pace_jitter_seconds=whatsapp_cfg.get('pace_jitter_seconds', 5),
                         whatsapp_depletion_enabled=whatsapp_cfg.get('depletion_enabled', False),
                         whatsapp_depletion_expiry_days=whatsapp_cfg.get('depletion_expiry_days', 3),
                         whatsapp_depletion_volume_gb=whatsapp_cfg.get('depletion_volume_gb', 2.0),
                         whatsapp_depletion_cooldown_days=whatsapp_cfg.get('depletion_cooldown_days', 7),
                         whatsapp_bot_tpl_created=whatsapp_cfg.get('bot_tpl_created', DEFAULT_WHATSAPP_BOT_TPL_CREATED),
                         whatsapp_bot_tpl_renew=whatsapp_cfg.get('bot_tpl_renew', DEFAULT_WHATSAPP_BOT_TPL_RENEW),
                         whatsapp_bot_tpl_ended=whatsapp_cfg.get('bot_tpl_ended', DEFAULT_WHATSAPP_BOT_TPL_ENDED),
                         whatsapp_bot_tpl_info=whatsapp_cfg.get('bot_tpl_info', DEFAULT_WHATSAPP_BOT_TPL_INFO),
                         sub_layout=subscription_layout.load_layout(),
                         sub_layout_required=sorted(subscription_layout.REQUIRED_BLOCKS),
                         manual_setup=manual_setup.load_content(),
                         manual_setup_defaults=manual_setup.DEFAULTS)


def _preview_sample_client(is_fa):
    return {
        'email': 'preview-user',
        'service_state_tag': 'ok',
        'service_state_emoji': '',
        'service_state_label': 'فعاله' if is_fa else 'ACTIVE',
        'is_active': True,
        'last_ip': '203.0.113.24',
        'last_ip_operator': 'MCI',
        'server_name': 'Germany-01',
        'total_used': '18.6 GB',
        'total_limit': '30 GB',
        'percentage_used': 62,
        'expiry_type': 'normal',
        'expiry': '24 روز' if is_fa else '24 days',
        'expiry_ms': 0,
        'server_now_ms': 0,
        'ended_at_text': '',
        'remaining': '11.4 GB',
        'subscription_url': request.url_root.rstrip('/') + '/s/0/preview',
        'configs': [
            'vless://00000000-0000-0000-0000-000000000000@example.com:443?security=tls#preview-1',
            'vless://00000000-0000-0000-0000-000000000000@example.net:8443?security=tls#preview-2',
        ],
    }


@bp.route('/sub-manager/template-preview')
@permission_required('content.manage')
def sub_template_preview():
    """The real subscription page with sample data, for the template editor's live preview."""
    page_lang = 'en' if request.args.get('lang') == 'en' else 'fa'
    is_fa = page_lang == 'fa'
    order = [item for item in (request.args.get('order') or '').split(',') if item]
    hidden = set((request.args.get('hidden') or '').split(','))
    stored = subscription_layout.load_layout()
    template = request.args.get('template')
    if template not in subscription_layout.TEMPLATES:
        template = stored['template']
    blocks = (
        subscription_layout.normalize_blocks(
            [{'id': block, 'visible': block not in hidden} for block in order])
        if order else stored['layouts'][template]
    )
    support = _get_support_preview()
    client = _preview_sample_client(is_fa)
    sample_inbounds = [{'remark': '🇩🇪 Germany', 'protocol': 'vless', 'port': 443},
                       {'remark': '🇳🇱 Netherlands', 'protocol': 'vless', 'port': 8443}]
    return render_template(
        'subscription.html',
        client=client,
        manual_configs=name_subscription_configs(client['configs'], sample_inbounds, client['email']),
        manual_setup=manual_setup.page_content(page_lang),
        apps=[app.to_dict() for app in SubAppConfig.query.filter_by(is_enabled=True).all()],
        faqs=[faq.to_dict() for faq in FAQ.query.filter_by(is_enabled=True).all()],
        support=support,
        channels={'telegram': '', 'whatsapp': ''},
        announcements=[],
        active_online_chat_script='',
        backup_configs=[{
            'title': 'کانفیگ پشتیبان' if is_fa else 'Backup config',
            'description': '',
            'config_url': 'vless://00000000-0000-0000-0000-000000000000@backup.example.com:443#backup',
        }],
        sub_packages=[
            {'id': 1, 'name': 'Bronze', 'days': 30, 'volume': 20, 'price': 150000},
            {'id': 2, 'name': 'Silver', 'days': 30, 'volume': 50, 'price': 290000,
             'is_personalized': True},
            {'id': 3, 'name': 'Gold', 'days': 90, 'volume': 150, 'price': 690000},
        ],
        renewal_recommendation=None,
        page_lang=page_lang,
        server_id=0,
        sub_id='preview',
        sub_layout={'template': template, 'blocks': blocks},
        sub_preview=True,
    )


def _get_support_preview():
    from app import _get_system_configs_batch  # deferred: app-level helper, avoids circular import
    cfg = _get_system_configs_batch(['support_telegram', 'support_whatsapp', 'support_sms'])
    return {
        'telegram': cfg.get('support_telegram') or '',
        'whatsapp': cfg.get('support_whatsapp') or '',
        'sms': cfg.get('support_sms') or '',
    }

@bp.route('/packages')
@permission_required('content.manage')
def packages_page():
    cost_gb = db.session.get(SystemConfig, 'cost_per_gb')
    cost_day = db.session.get(SystemConfig, 'cost_per_day')
    cost_day_unlimited = db.session.get(SystemConfig, 'cost_per_day_unlimited')

    return render_template('packages.html',
                         base_cost_gb=int(cost_gb.value) if cost_gb else 0,
                         base_cost_day=int(cost_day.value) if cost_day else 0,
                         base_cost_day_unlimited=int(cost_day_unlimited.value) if cost_day_unlimited else 0,
                         admin_username=session.get('admin_username'),
                         is_superadmin=session.get('is_superadmin', False),
                         role=session.get('role', 'admin'))

@bp.route('/bank-cards')
@permission_required('content.manage')
def bank_cards_page():
    return render_template('bank_cards.html',
                         admin_username=session.get('admin_username'),
                         is_superadmin=session.get('is_superadmin', False),
                         role=session.get('role', 'admin'))

@bp.route('/custom-subscriptions')
@permission_required('content.manage')
def custom_subscriptions_page():
    return render_template(
        'custom_subscriptions.html',
        admin_username=session.get('admin_username'),
        is_superadmin=session.get('is_superadmin', False),
        role=session.get('role', 'admin'),
    )

@bp.route('/transactions')
@login_required
def transactions_page():
    from app import get_accessible_servers  # deferred: app-level helper, avoids circular import
    user = db.session.get(Admin, session['admin_id'])
    servers = get_accessible_servers(user, include_disabled=True) if user else []
    admin_options = []
    if user and (user.role == 'superadmin' or user.is_superadmin):
        admin_options = Admin.query.order_by(Admin.username.asc()).all()
    return render_template('transactions.html',
                         admin_username=session.get('admin_username'),
                         is_superadmin=session.get('is_superadmin', False),
                         role=session.get('role', 'admin'),
                         servers=servers,
                         admin_options=admin_options)

@bp.route('/receipts')
@login_required
def receipts_page():
    return render_template('receipts.html',
                         admin_username=session.get('admin_username'),
                         is_superadmin=session.get('is_superadmin', False),
                         role=session.get('role', 'admin'),
                         current_admin_id=session.get('admin_id'))

@bp.route('/telegram-operations')
@login_required
def telegram_operations_page():
    from app import APP_VERSION, _telegram_operations_admin  # deferred: app-level helper, avoids circular import
    user = _telegram_operations_admin()
    return render_template(
        'telegram_operations.html', current_user=user,
        is_superadmin=bool(user and user.is_superadmin),
        app_version=APP_VERSION, admin_username=user.username if user else '',
        role=user.role if user else '',
    )

@bp.route('/traffic-check')
@login_required
def traffic_check_page():
    return render_template('traffic_check.html',
                           admin_username=session.get('admin_username'),
                           is_superadmin=session.get('is_superadmin', False),
                           role=session.get('role', 'admin'))
