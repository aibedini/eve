"""Admin, server, and reseller management API routes (extracted from app.py)."""
import io
import json
import time
import re
from datetime import datetime, timedelta

from flask import Blueprint, current_app, jsonify, request, send_file, session
from sqlalchemy import func, or_
from werkzeug.utils import secure_filename

from panel.extensions import db, limiter
from panel.models import (
    Admin, AdminMFASetting, AuditLog, ClientOperation, ClientOwnership,
    PriceTier, PulseRun, RenewalEvent, Server, ServerReachability, SystemConfig, SystemSetting,
    Transaction, UsageCounterState, UsageDaily, UsageHourly, announcement_servers,
)
from panel.routes.common import (
    current_admin, current_permissions, login_required, paginate_query,
    permission_required, step_up_required, superadmin_required, user_management_required,
)
from panel.security import InsecurePanelTransportError, enforce_panel_transport
from panel.services import reachability
from panel.services.client_operations import resolve_client_operation
from panel.services.sessions import SESSION_TOKEN_KEY, revoke_other_sessions

bp = Blueprint('admin', __name__)


def _as_bool(value, default=False) -> bool:
    """Tolerant boolean for JSON payloads: "true"/"1"/true all mean true."""
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _client_operation_payload(operation):
    return {
        'id': operation.id,
        'idempotency_key': operation.idempotency_key,
        'action': operation.action,
        'admin_id': operation.admin_id,
        'server_id': operation.server_id,
        'inbound_id': operation.inbound_id,
        'client_email': operation.client_email,
        'amount': operation.amount,
        'credit_reserved': bool(operation.credit_reserved),
        'state': operation.state,
        'expected': json.loads(operation.expected_json or '{}'),
        'error': operation.error,
        'created_at': operation.created_at.isoformat() if operation.created_at else None,
        'updated_at': operation.updated_at.isoformat() if operation.updated_at else None,
    }


@bp.route('/api/client-operations/reconciliation', methods=['GET'])
@superadmin_required
def list_client_operation_reconciliation():
    rows = ClientOperation.query.filter(
        ClientOperation.state.in_(('panel_applied', 'needs_reconciliation')),
    ).order_by(ClientOperation.created_at.asc()).limit(500).all()
    return jsonify({'success': True, 'operations': [
        _client_operation_payload(row) for row in rows
    ]})


@bp.route('/api/client-operations/<int:operation_id>/resolve', methods=['POST'])
@superadmin_required
def reconcile_client_operation(operation_id):
    data = request.get_json(silent=True) or {}
    if data.get('confirmed') is not True:
        return jsonify({'success': False, 'error': 'Explicit confirmation is required'}), 400
    operation, error = resolve_client_operation(
        operation_id, data.get('resolution'), session['admin_id'],
    )
    if error:
        return jsonify({'success': False, 'error': error}), 409
    return jsonify({'success': True, 'operation': _client_operation_payload(operation)})


@bp.route('/api/audit-log', methods=['GET'])
@permission_required('settings.read')
def list_audit_log():
    """Paginated view of the tamper-evident audit trail.

    Filters: action, actor_admin_id, target_type, since/until (ISO 8601).
    Entries carry their chain hashes so an operator can verify a row outside the
    panel; /api/doctor reports whether the chain still verifies end to end.
    """
    from panel.services import audit as audit_service
    query = AuditLog.query
    action = (request.args.get("action") or "").strip()
    if action:
        query = query.filter(AuditLog.action == action[:64])
    actor_id = request.args.get("actor_admin_id", type=int)
    if actor_id is not None:
        query = query.filter(AuditLog.actor_admin_id == actor_id)
    target_type = (request.args.get("target_type") or "").strip()
    if target_type:
        query = query.filter(AuditLog.target_type == target_type[:32])
    for name, operator in (("since", "ge"), ("until", "le")):
        raw = (request.args.get(name) or "").strip()
        if not raw:
            continue
        try:
            moment = datetime.fromisoformat(raw.replace("Z", ""))
        except ValueError:
            return jsonify({'success': False,
                            'error': 'Invalid %s timestamp' % name}), 400
        column = AuditLog.created_at
        query = query.filter(column >= moment if operator == "ge" else column <= moment)
    rows, meta = paginate_query(query.order_by(AuditLog.id.desc()),
                                default=100, maximum=500)
    return jsonify({'success': True,
                    'entries': [audit_service.row_to_dict(row) for row in rows],
                    **meta})

@bp.route('/api/admins', methods=['GET'])
@permission_required('admins.read')
def get_admins():
    admins = Admin.query.filter(or_(Admin.role.is_(None), Admin.role != 'deleted')).all()
    return jsonify([a.to_dict() for a in admins])

@bp.route('/api/admins', methods=['POST'])
@permission_required('admins.manage')
@step_up_required('admins.manage')
def add_admin():
    from app import (  # deferred: app-level helper, avoids circular import
        app, sanitize_html, serialize_allowed_servers, validate_password_strength,
    )
    data = request.json
    username = data.get('username', '').strip().lower()
    
    if not username:
        return jsonify({"success": False, "error": "Username is required"}), 400
    
    if ' ' in username:
        return jsonify({"success": False, "error": "Username cannot contain spaces"}), 400
        
    # Check for Persian characters
    if any(u'\u0600' <= c <= u'\u06FF' for c in username):
        return jsonify({"success": False, "error": "Persian characters are not allowed"}), 400

    if Admin.query.filter_by(username=username).first():
        return jsonify({"success": False, "error": "Username exists"}), 400
    
    password = data.get('password')
    is_valid, error_msg = validate_password_strength(password)
    if not is_valid:
        return jsonify({"success": False, "error": error_msg}), 400

    def _clean_telegram_username(v: str | None) -> str:
        val = (v or '').strip()
        if not val:
            return ''
        if val.startswith('@'):
            val = val[1:].strip()
        val = re.sub(r'^(https?://)?(t\.me/|telegram\.me/)', '', val, flags=re.IGNORECASE)
        val = val.strip('/').strip()
        val = re.sub(r'[^0-9a-zA-Z_]', '', val)
        return (val or '')[:100]

    def _clean_whatsapp_number(v: str | None) -> str:
        val = (v or '').strip()
        if not val:
            return ''
        val = re.sub(r'^(https?://)?wa\.me/', '', val, flags=re.IGNORECASE)
        val = val.strip('/').strip()
        val = re.sub(r'[^0-9+]', '', val)
        return (val or '')[:64]

    def _clean_url(v: str | None, *, limit: int = 1000) -> str:
        return (v or '').strip()[:limit]

    def _opt_int(v):
        """Parse an optional integer field; '' / None ⇒ None, bad value ⇒ error."""
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return int(v)

    role = (data.get('role') or 'reseller').strip()
    if role not in ('reseller', 'admin', 'superadmin'):
        return jsonify({"success": False, "error": f"Invalid role '{role}'."}), 400

    # Parse numeric fields up front so a bad value gives a clear, field-named
    # message instead of a generic 500 from int() blowing up mid-build.
    try:
        credit = int(data.get('credit') or 0)
        negative_credit_limit = max(0, int(data.get('negative_credit_limit') or 0))
        discount_percent = int(data.get('discount_percent') or 0)
        custom_cost_per_day = _opt_int(data.get('custom_cost_per_day'))
        custom_cost_per_gb = _opt_int(data.get('custom_cost_per_gb'))
    except (TypeError, ValueError):
        return jsonify({"success": False,
                        "error": "Credit, discount and cost fields must be whole numbers."}), 400

    new_admin = Admin(
        username=username,
        role=role,
        is_superadmin=(role == 'superadmin'),
        credit=credit,
        allow_negative_credit=bool(data.get('allow_negative_credit', False)),
        negative_credit_limit=negative_credit_limit,
        allow_free_creation=bool(data.get('allow_free_creation', False)),
        whatsapp_automation_enabled=bool(data.get('whatsapp_automation_enabled', False)),
        allowed_servers=serialize_allowed_servers(data.get('allowed_servers', [])),
        enabled=data.get('enabled', True),
        discount_percent=discount_percent,
        custom_cost_per_day=custom_cost_per_day,
        custom_cost_per_gb=custom_cost_per_gb,
        telegram_id=sanitize_html(data.get('telegram_id')),
        support_telegram=_clean_telegram_username(data.get('support_telegram')),
        support_whatsapp=_clean_whatsapp_number(data.get('support_whatsapp')),
        support_sms=_clean_whatsapp_number(data.get('support_sms')),
        channel_telegram=_clean_url(data.get('channel_telegram')),
        channel_whatsapp=_clean_url(data.get('channel_whatsapp')),
    )
    new_admin.set_password(password)
    try:
        db.session.add(new_admin)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        app.logger.exception('[add_admin] failed to save reseller')
        return jsonify({"success": False,
                        "error": f"Could not save user: {exc}"}), 500
    return jsonify({"success": True})

@bp.route('/api/admins/<int:admin_id>', methods=['PUT'])
@permission_required('admins.write')
@step_up_required('admins.manage')
def update_admin(admin_id):
    from app import (  # deferred: app-level helper, avoids circular import
        _normalize_username, _validate_username, sanitize_html, serialize_allowed_servers,
        validate_password_strength,
    )
    admin = Admin.query.filter_by(id=admin_id).with_for_update().first_or_404()
    if admin.role == 'support':
        return jsonify(success=False, error='Manage support operators in Support team'), 403
    if admin.role == 'deleted':
        return jsonify({'success': False, 'error': 'User has been deleted'}), 410
    data = request.json

    editor = db.session.get(Admin, session.get('admin_id'))
    editor_is_super = bool(editor and (editor.role == 'superadmin' or editor.is_superadmin))
    target_is_super = bool(admin and (admin.role == 'superadmin' or admin.is_superadmin))

    if not editor_is_super and target_is_super:
        return jsonify({"success": False, "error": "Access Denied"}), 403

    def _clean_telegram_username(v: str | None) -> str:
        val = (v or '').strip()
        if not val:
            return ''
        if val.startswith('@'):
            val = val[1:].strip()
        val = re.sub(r'^(https?://)?(t\.me/|telegram\.me/)', '', val, flags=re.IGNORECASE)
        val = val.strip('/').strip()
        val = re.sub(r'[^0-9a-zA-Z_]', '', val)
        return (val or '')[:100]

    def _clean_whatsapp_number(v: str | None) -> str:
        val = (v or '').strip()
        if not val:
            return ''
        val = re.sub(r'^(https?://)?wa\.me/', '', val, flags=re.IGNORECASE)
        val = val.strip('/').strip()
        val = re.sub(r'[^0-9+]', '', val)
        return (val or '')[:64]

    def _clean_url(v: str | None, *, limit: int = 1000) -> str:
        return (v or '').strip()[:limit]

    if 'username' in data:
        new_username = _normalize_username(data.get('username'))
        # Important: if the only difference is casing (e.g. "Salar" -> "salar"),
        # we still want to persist the normalized value so login works.
        if new_username and new_username != (admin.username or ''):
            err = _validate_username(new_username)
            if err:
                return jsonify({"success": False, "error": err}), 400
            existing = Admin.query.filter(
                func.lower(Admin.username) == new_username,
                Admin.id != admin.id
            ).first()
            if existing:
                return jsonify({"success": False, "error": "Username exists"}), 400
            admin.username = new_username

    if data.get('password'):
        is_valid, error_msg = validate_password_strength(data['password'])
        if not is_valid:
            return jsonify({"success": False, "error": error_msg}), 400
        admin.set_password(data['password'])
        # A new password must end every session opened with the old one; the
        # editor keeps their own current session when changing their password.
        keep = session.get(SESSION_TOKEN_KEY) if editor and editor.id == admin.id else None
        revoke_other_sessions(admin.id, keep)
    if data.get('role'):
        new_role = (data.get('role') or '').strip().lower()
        if new_role not in ('reseller', 'admin', 'superadmin'):
            return jsonify(success=False, error='Invalid role'), 400
        if new_role:
            if new_role == 'superadmin' and not editor_is_super:
                return jsonify({"success": False, "error": "Access Denied"}), 403
            admin.role = new_role
            admin.is_superadmin = (new_role == 'superadmin')
    if 'credit' in data: admin.credit = int(data['credit'])
    if 'allow_negative_credit' in data: admin.allow_negative_credit = bool(data['allow_negative_credit'])
    if 'negative_credit_limit' in data: admin.negative_credit_limit = max(0, int(data['negative_credit_limit'] or 0))
    if 'allow_free_creation' in data: admin.allow_free_creation = bool(data['allow_free_creation'])
    if 'whatsapp_automation_enabled' in data: admin.whatsapp_automation_enabled = bool(data['whatsapp_automation_enabled'])
    if 'allowed_servers' in data: admin.allowed_servers = serialize_allowed_servers(data['allowed_servers'])
    if 'enabled' in data: admin.enabled = data['enabled']
    if 'discount_percent' in data: admin.discount_percent = int(data['discount_percent'])
    if 'custom_cost_per_day' in data: 
        admin.custom_cost_per_day = int(data['custom_cost_per_day']) if data['custom_cost_per_day'] is not None else None
    if 'custom_cost_per_gb' in data: 
        admin.custom_cost_per_gb = int(data['custom_cost_per_gb']) if data['custom_cost_per_gb'] is not None else None
    if 'telegram_id' in data: admin.telegram_id = sanitize_html(data['telegram_id'])
    if 'support_telegram' in data: admin.support_telegram = _clean_telegram_username(data.get('support_telegram'))
    if 'support_whatsapp' in data: admin.support_whatsapp = _clean_whatsapp_number(data.get('support_whatsapp'))
    if 'support_sms' in data: admin.support_sms = _clean_whatsapp_number(data.get('support_sms'))
    if 'channel_telegram' in data: admin.channel_telegram = _clean_url(data.get('channel_telegram'))
    if 'channel_whatsapp' in data: admin.channel_whatsapp = _clean_url(data.get('channel_whatsapp'))
    db.session.commit()

    # Keep session consistent if user edited self
    try:
        if editor and int(editor.id) == int(admin.id):
            session['admin_username'] = admin.username
            session['role'] = admin.role
            session['is_superadmin'] = (admin.role == 'superadmin' or admin.is_superadmin)
    except Exception:
        pass
    return jsonify({"success": True})

@bp.route('/api/admins/<int:admin_id>', methods=['DELETE'])
@permission_required('admins.manage')
@step_up_required('admins.manage')
def delete_admin(admin_id):
    from app import ensure_reseller_allowed_for_assignment, invalidate_ownership_cache
    from panel.models import ServiceOwnership

    if admin_id == session['admin_id']:
        return jsonify({"success": False, "error": "Self-delete not allowed"}), 400
    admin = Admin.query.filter_by(id=admin_id).with_for_update().first_or_404()
    editor = current_admin()
    if (admin.is_superadmin or admin.role == 'superadmin') and not (
            editor.is_superadmin or editor.role == 'superadmin'):
        return jsonify({'success': False, 'error': 'Access Denied'}), 403
    if admin.role == 'deleted':
        return jsonify({'success': True})
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': 'Invalid request'}), 400
    raw_target = data.get('reseller_id')
    if isinstance(raw_target, bool) or (raw_target is not None and not isinstance(raw_target, (int, str))):
        return jsonify({'success': False, 'error': 'Invalid reseller'}), 400
    try:
        target_id = int(raw_target or 0)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Invalid reseller'}), 400
    target = None
    if target_id:
        target = Admin.query.filter_by(id=target_id).with_for_update().first()
        if not target or target.id == admin.id or target.role != 'reseller' or not target.enabled:
            return jsonify({'success': False, 'error': 'Invalid reseller'}), 400
    try:
        ownerships = ClientOwnership.query.filter_by(reseller_id=admin.id).all()
        services = ServiceOwnership.query.filter_by(reseller_id=admin.id).all()
        for ownership in ownerships:
            if target:
                ownership.reseller_id = target.id
                ensure_reseller_allowed_for_assignment(target, ownership.server_id, ownership.inbound_id)
            else:
                db.session.delete(ownership)
        for service in services:
            service.reseller_id = target.id if target else None
            if target and service.is_active:
                ensure_reseller_allowed_for_assignment(target, service.server_id, None)
        # Retain the identity for financial/audit foreign keys and prevent ID reuse.
        admin.enabled = False
        admin.role = 'deleted'
        admin.is_superadmin = False
        admin.telegram_id = None
        admin.whatsapp_automation_enabled = False
        revoke_other_sessions(admin.id, None)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Could not delete admin %s', admin_id)
        return jsonify({'success': False, 'error': 'Could not delete user'}), 500
    invalidate_ownership_cache()
    return jsonify({"success": True})


@bp.route('/api/me/permissions', methods=['GET'])
@login_required
def my_permissions():
    """Effective permissions for the signed-in admin (drives UI affordances)."""
    from panel.services.permissions import normalize_role, overrides_for
    admin = current_admin()
    return jsonify({
        'success': True,
        'role': normalize_role(admin),
        'permissions': sorted(current_permissions()),
        'overrides': overrides_for(admin.id),
    })


@bp.route('/api/admins/<int:admin_id>/permissions', methods=['GET'])
@permission_required('admins.manage')
def get_admin_permissions(admin_id):
    from panel.services.permissions import (
        PERMISSIONS, normalize_role, overrides_for, permissions_for,
    )
    target = db.session.get(Admin, admin_id)
    if target is None:
        return jsonify({'success': False, 'error': 'Admin not found'}), 404
    return jsonify({
        'success': True,
        'role': normalize_role(target),
        'permissions': sorted(permissions_for(target)),
        'overrides': overrides_for(target.id),
        'catalog': sorted(PERMISSIONS),
    })


@bp.route('/api/admins/<int:admin_id>/permissions', methods=['PUT'])
@permission_required('admins.manage')
@step_up_required('admins.manage')
def set_admin_permissions(admin_id):
    """Grant or deny individual permissions; a null value clears an override."""
    from app import _log_audit
    from panel.services.permissions import (
        clear_permission, overrides_for, permissions_for, set_permission,
    )
    target = db.session.get(Admin, admin_id)
    if target is None:
        return jsonify({'success': False, 'error': 'Admin not found'}), 404
    data = request.get_json(silent=True) or {}
    changes = data.get('permissions')
    if not isinstance(changes, dict) or not changes:
        return jsonify({'success': False, 'error': 'A non-empty permissions object is required'}), 400
    try:
        for permission, allowed in changes.items():
            if allowed is None:
                clear_permission(target.id, str(permission))
            else:
                set_permission(target.id, str(permission), bool(allowed))
    except ValueError as exc:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(exc)}), 400
    db.session.commit()
    _log_audit(
        'admins.permissions_update', target,
        actor=db.session.get(Admin, session.get('admin_id')),
        meta={'changes': {str(key): (None if value is None else bool(value))
                          for key, value in changes.items()}},
    )
    db.session.commit()
    return jsonify({
        'success': True,
        'permissions': sorted(permissions_for(target)),
        'overrides': overrides_for(target.id),
    })


@bp.route('/api/admins/<int:admin_id>/mfa', methods=['GET'])
@permission_required('admins.manage')
def get_admin_mfa_status(admin_id):
    target = db.session.get(Admin, admin_id)
    if target is None:
        return jsonify({'success': False, 'error': 'Admin not found'}), 404
    setting = AdminMFASetting.query.filter_by(admin_id=admin_id).first()
    return jsonify({
        'success': True,
        'mfa_enabled': bool(setting and setting.enabled),
        'mfa_configured': bool(setting and setting.totp_secret and setting.confirmed_at),
        'confirmed_at': setting.confirmed_at.isoformat() + 'Z' if setting and setting.confirmed_at else None,
    })


@bp.route('/api/admins/<int:admin_id>/mfa/force-disable', methods=['POST'])
@permission_required('admins.manage')
@step_up_required('admins.manage')
def force_disable_admin_mfa(admin_id):
    """Superadmin force-disables 2FA for another user (keeps the secret)."""
    from app import _log_audit
    target = db.session.get(Admin, admin_id)
    if target is None:
        return jsonify({'success': False, 'error': 'Admin not found'}), 404
    editor = current_admin()
    editor_is_super = bool(editor and (editor.role == 'superadmin' or editor.is_superadmin))
    if not editor_is_super:
        return jsonify({'success': False, 'error': 'Only superadmins can force-disable MFA'}), 403
    setting = AdminMFASetting.query.filter_by(admin_id=admin_id).first()
    if not setting or not setting.enabled:
        return jsonify({'success': False, 'error': '2FA is not active for this user'}), 400
    setting.enabled = False
    _log_audit('admins.mfa_force_disabled', target, actor=editor,
               meta={'target_id': admin_id})
    db.session.commit()
    return jsonify({'success': True})


@bp.route('/api/servers/network', methods=['GET'])
@limiter.limit('6000 per hour; 100000 per day')
@login_required
def get_servers_network():
    from flask import current_app
    from app import get_accessible_servers
    from panel.services.server_network import collect_network

    user = db.session.get(Admin, session['admin_id'])
    ids = [server.id for server in get_accessible_servers(user) if not server.hidden]
    server_id = request.args.get('server_id', type=int)
    if 'server_id' in request.args:
        if server_id not in ids:
            return jsonify(error='Server unavailable'), 404
        ids = [server_id]
    db.session.commit()
    response = jsonify(collect_network(ids, current_app._get_current_object()))
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/api/servers', methods=['GET'])
@login_required
def get_servers():
    from app import (  # deferred: app-level helper, avoids circular import
        GLOBAL_SERVER_DATA, get_accessible_servers,
    )
    from panel.adapters.xui import client_api_generation
    user = db.session.get(Admin, session['admin_id'])
    if user.role == 'reseller':
        servers = get_accessible_servers(user)
    else:
        servers = Server.query.all()
    status_map = {}
    for st in (GLOBAL_SERVER_DATA.get('servers_status') or []):
        try:
            sid = int(st.get('server_id', -1))
        except Exception:
            continue
        if sid > 0:
            status_map[sid] = st

    reach = None
    if user.role != 'reseller':
        reach = reachability.admin_payload([s.id for s in servers])

    payload = []
    for s in servers:
        item = s.to_dict()
        if reach is not None:
            item['reachability'] = reach.get(s.id)
        st = status_map.get(int(s.id)) or {}
        item.update({
            'online_count': st.get('online_count'),
            'xui_version': st.get('xui_version'),
            'xray_version': st.get('xray_version'),
            'xray_state': st.get('xray_state'),
            'xray_core': st.get('xray_core'),
            'panel_status_error': st.get('panel_status_error'),
            'panel_status_checked_at': st.get('panel_status_checked_at'),
            'reachable': st.get('reachable'),
            'reachable_error': st.get('reachable_error')
        })
        # Panels are mostly probed by the background process; with no evidence
        # here, its snapshot verdict is better than reporting "not v3".
        if client_api_generation(s) == 'unknown':
            item['supports_v3_clients'] = st.get('client_api_generation') == 'v3'
        payload.append(item)

    # Never cache the server list — edits must show immediately, not a stale
    # browser/proxy copy.
    resp = jsonify(payload)
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    return resp


@bp.route('/api/servers/reachability-settings', methods=['GET'])
@login_required
def get_reachability_settings():
    if db.session.get(Admin, session['admin_id']).role == 'reseller':
        return jsonify({'success': False, 'error': 'Forbidden'}), 403
    enabled = reachability.checks_enabled()
    servers = {}
    if enabled:
        servers = reachability.admin_payload([row.id for row in db.session.query(Server.id)])
    resp = jsonify({'success': True, 'enabled': enabled,
                    'minutes': reachability.check_minutes(), 'servers': servers})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@bp.route('/api/servers/reachability-settings', methods=['PUT'])
@permission_required('servers.write')
def save_reachability_settings():
    from app import _log_audit  # deferred: app-level helper, avoids circular import
    data = request.get_json(silent=True)
    changes = {key: data[key] for key in ('enabled', 'minutes') if key in data} \
        if isinstance(data, dict) else {}
    if (not changes
            or ('enabled' in changes and not isinstance(changes['enabled'], bool))
            or ('minutes' in changes and (type(changes['minutes']) is not int
                                          or changes['minutes'] not in reachability.CHECK_MINUTES))):
        return jsonify({'success': False,
                        'error': 'enabled must be true or false, minutes must be 15, 30 or 60'}), 400

    def store(key, value):
        row = db.session.get(SystemSetting, key)
        if row is None:
            row = SystemSetting(key=key)
            db.session.add(row)
        row.value = value

    if 'enabled' in changes:
        store(reachability.SETTING, 'true' if changes['enabled'] else 'false')
    if 'minutes' in changes:
        store(reachability.INTERVAL_SETTING, str(changes['minutes']))
        # A shorter interval applies now, not after the previously planned check.
        limit = datetime.utcnow() + timedelta(minutes=changes['minutes'])
        ServerReachability.query.filter(ServerReachability.next_check_at > limit).update(
            {'next_check_at': limit}, synchronize_session=False)
    _log_audit('settings.reachability_checks',
               actor=db.session.get(Admin, session.get('admin_id')), meta=changes)
    db.session.commit()
    return jsonify({'success': True, 'enabled': reachability.checks_enabled(),
                    'minutes': reachability.check_minutes()})


@bp.route('/api/servers/inbounds', methods=['GET'])
@login_required
def get_server_inbounds():
    """Server and inbound names for the access/target selector, without any client data."""
    from app import (  # deferred: app-level helper, avoids circular import
        GLOBAL_SERVER_DATA, get_accessible_servers, get_reseller_access_maps,
        is_inbound_accessible, load_snapshot_from_redis,
    )
    try:
        load_snapshot_from_redis()
    except Exception:
        pass

    user = db.session.get(Admin, session['admin_id'])
    servers = get_accessible_servers(user) if user.role == 'reseller' else Server.query.all()
    allowed_map, assignments = get_reseller_access_maps(user)
    inbounds = {server.id: [] for server in servers}
    for row in GLOBAL_SERVER_DATA.get('inbounds') or []:
        server_id = row.get('server_id')
        if server_id in inbounds and is_inbound_accessible(
                server_id, row.get('id'), allowed_map, assignments):
            inbounds[server_id].append(
                {key: row.get(key) for key in ('id', 'remark', 'protocol', 'port')})

    resp = jsonify({'success': True, 'servers': [{
        'id': server.id, 'name': server.name, 'host': server.host,
        'enabled': server.enabled, 'inbounds': inbounds[server.id],
    } for server in servers]})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


def _server_subscription_inbounds(server):
    """Return minimal inbound metadata from the snapshot, with a live fallback."""
    from app import GLOBAL_SERVER_DATA, fetch_inbounds, get_xui_session

    rows = []
    for inbound in GLOBAL_SERVER_DATA.get('inbounds') or []:
        try:
            if int(inbound.get('server_id') or 0) == int(server.id):
                rows.append(inbound)
        except (TypeError, ValueError):
            continue

    if not rows:
        session_obj, login_error = get_xui_session(server)
        if login_error or not session_obj:
            return [], login_error or 'Panel authentication failed'
        rows, fetch_error, _detected_type = fetch_inbounds(
            session_obj,
            server.host,
            server.panel_type,
        )
        if fetch_error:
            return [], fetch_error

    payload = []
    seen = set()
    for inbound in rows or []:
        try:
            inbound_id = int(inbound.get('id'))
        except (TypeError, ValueError):
            continue
        if inbound_id <= 0 or inbound_id in seen:
            continue
        seen.add(inbound_id)
        payload.append({
            'id': inbound_id,
            'remark': str(inbound.get('remark') or '').strip(),
            'protocol': str(inbound.get('protocol') or '').strip(),
            'port': inbound.get('port'),
            'enable': bool(inbound.get('enable', True)),
        })
    return payload, None


@bp.route('/api/servers/<int:server_id>/subscription-order', methods=['GET'])
@permission_required('servers.read')
def get_server_subscription_order(server_id):
    from panel.services.subscription import get_subscription_inbound_order

    server = Server.query.get_or_404(server_id)
    inbounds, error = _server_subscription_inbounds(server)
    if error:
        return jsonify({
            'success': False,
            'error': f'Unable to load server inbounds: {error}',
        }), 502

    saved_order = get_subscription_inbound_order(server)
    inbound_ids = {row['id'] for row in inbounds}
    normalized_order = [value for value in saved_order if value in inbound_ids]
    normalized_order.extend(
        row['id'] for row in inbounds if row['id'] not in normalized_order
    )
    rank = {inbound_id: index for index, inbound_id in enumerate(normalized_order)}
    inbounds.sort(key=lambda row: rank.get(row['id'], len(rank)))
    return jsonify({
        'success': True,
        'server': {'id': server.id, 'name': server.name},
        'inbounds': inbounds,
        'inbound_ids': normalized_order,
    })


@bp.route('/api/servers/<int:server_id>/subscription-order', methods=['PUT'])
@permission_required('servers.write')
def update_server_subscription_order(server_id):
    server = Server.query.get_or_404(server_id)
    data = request.get_json(silent=True) or {}
    raw_order = data.get('inbound_ids')
    if not isinstance(raw_order, list):
        return jsonify({
            'success': False,
            'error': 'inbound_ids must be a list',
        }), 400

    requested = []
    seen = set()
    for value in raw_order:
        try:
            inbound_id = int(value)
        except (TypeError, ValueError):
            return jsonify({
                'success': False,
                'error': 'Every inbound id must be an integer',
            }), 400
        if inbound_id <= 0 or inbound_id in seen:
            continue
        seen.add(inbound_id)
        requested.append(inbound_id)

    inbounds, error = _server_subscription_inbounds(server)
    if error:
        return jsonify({
            'success': False,
            'error': f'Unable to validate server inbounds: {error}',
        }), 502
    known_ids = {row['id'] for row in inbounds}
    unknown_ids = [value for value in requested if value not in known_ids]
    if unknown_ids:
        return jsonify({
            'success': False,
            'error': 'The inbound list changed; reload the sorter and try again',
        }), 409

    normalized_order = [value for value in requested if value in known_ids]
    normalized_order.extend(
        row['id'] for row in inbounds if row['id'] not in normalized_order
    )
    server.subscription_inbound_order = json.dumps(
        normalized_order,
        separators=(',', ':'),
    )
    db.session.commit()
    return jsonify({
        'success': True,
        'inbound_ids': normalized_order,
    })

@bp.route('/api/servers', methods=['POST'])
@permission_required('servers.write')
def add_server():
    from app import (  # deferred: app-level helper, avoids circular import
        encrypt_server_password, sanitize_html,
    )
    data = request.json
    server_password = (data.get('password') or '').strip()
    if not server_password:
        return jsonify({"success": False, "error": "Password is required"}), 400
    _api_token = (data.get('api_token') or '').strip()
    allow_insecure = _as_bool(data.get('allow_insecure'), False)
    # Refuse to store a remote plaintext URL unless THIS server opted in: the
    # panel password is sent over it. The decision is per server, never global.
    host = sanitize_html(data.get('host') or '')
    try:
        enforce_panel_transport(host, allow_insecure=allow_insecure)
    except InsecurePanelTransportError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    server = Server(
        name=sanitize_html(data['name']),
        host=host,
        username=sanitize_html(data['username']),
        password=encrypt_server_password(server_password),
        panel_type=data.get('panel_type', 'auto'),
        sub_path=data.get('sub_path', '/sub/'),
        json_path=data.get('json_path', '/json/'),
        sub_port=data.get('sub_port'),
        api_token=encrypt_server_password(_api_token) if _api_token else None,
        allow_insecure=allow_insecure,
    )
    db.session.add(server)
    db.session.commit()
    if allow_insecure:
        from app import _log_audit
        server_obj = db.session.get(Server, server.id)
        _log_audit('server.allow_insecure', server_obj,
                   actor=db.session.get(Admin, session.get('admin_id')),
                   meta={'old': False, 'new': True, 'host': host, 'created': True})
        db.session.commit()
    return jsonify({"success": True, "id": server.id,
                    "allow_insecure": bool(server.allow_insecure)})

@bp.route('/api/servers/<int:server_id>', methods=['PUT'])
@permission_required('servers.write')
def update_server(server_id):
    from app import (  # deferred: app-level helper, avoids circular import
        _log_audit, encrypt_server_password, sanitize_html,
    )
    from panel.adapters.xui import invalidate_xui_caches
    server = Server.query.get_or_404(server_id)
    data = request.json
    notice_mode = data.get('reachability_notice')
    if 'reachability_notice' in data and notice_mode not in reachability.NOTICE_MODES:
        return jsonify({"success": False, "error": "Invalid subscription page message"}), 400
    old_host = server.host
    old_username = server.username
    old_allow_insecure = bool(server.allow_insecure)
    old_panel_type = server.panel_type
    old_password_hash = server.password
    old_api_token = server.api_token
    server.name = sanitize_html(data.get("name", server.name))
    new_allow_insecure = _as_bool(data.get("allow_insecure"), old_allow_insecure)
    new_host = old_host
    if "host" in data:
        new_host = sanitize_html(data.get("host") or "")
        try:
            enforce_panel_transport(new_host, allow_insecure=new_allow_insecure)
        except InsecurePanelTransportError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
    if new_allow_insecure != old_allow_insecure and not new_allow_insecure:
        # Turning the opt-in off for a plaintext panel would leave a server that
        # can never connect: refuse until the host is https (or loopback).
        try:
            enforce_panel_transport(new_host, allow_insecure=False)
        except InsecurePanelTransportError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
    server.host = new_host
    server.username = sanitize_html(data.get("username", server.username))
    if "password" in data:
        new_password = (data.get("password") or "").strip()
        # Empty means keep the stored password: a plain edit must never clear it.
        if new_password:
            server.password = encrypt_server_password(new_password)
    server.allow_insecure = new_allow_insecure
    server.panel_type = data.get("panel_type", server.panel_type)
    server.sub_path = data.get("sub_path", server.sub_path)
    server.json_path = data.get("json_path", server.json_path)
    server.sub_port = data.get("sub_port", server.sub_port)
    server.enabled = data.get("enabled", server.enabled)
    if "hidden" in data:
        server.hidden = bool(data["hidden"])
    if _as_bool(data.get("clear_api_token"), False):
        # Explicit removal only: an empty token field keeps the saved token.
        server.api_token = None
    elif "api_token" in data:
        _tok = (data.get("api_token") or "").strip()
        if _tok:
            server.api_token = encrypt_server_password(_tok)
    if notice_mode is not None:
        row = db.session.get(ServerReachability, server.id)
        if row is None:
            row = ServerReachability(server_id=server.id)
            db.session.add(row)
        row.notice_mode = notice_mode
    db.session.commit()
    security_fields_changed = (
        old_host != server.host
        or old_username != server.username
        or old_password_hash != server.password
        or (old_api_token or "") != (server.api_token or "")
        or old_allow_insecure != bool(server.allow_insecure)
        or old_panel_type != server.panel_type
    )
    if security_fields_changed:
        # A session/capability cache built under the previous host, credentials
        # or transport policy must never be reused.
        invalidate_xui_caches(server_id=server.id, host=server.host,
                              username=server.username)
    if old_allow_insecure != bool(server.allow_insecure):
        _log_audit(
            "server.allow_insecure", server,
            actor=db.session.get(Admin, session.get("admin_id")),
            meta={"old": old_allow_insecure, "new": bool(server.allow_insecure),
                  "host": server.host},
        )
        db.session.commit()
    return jsonify({"success": True, "allow_insecure": bool(server.allow_insecure)})


@bp.route('/api/servers/<int:server_id>/hidden', methods=['POST'])
@permission_required('servers.write')
def toggle_server_hidden(server_id):
    """Toggle server hidden flag. Hidden servers are skipped in fetching/dashboard but still backed up."""
    from app import GLOBAL_SERVER_DATA  # deferred: app-level helper, avoids circular import
    server = Server.query.get_or_404(server_id)
    server.hidden = not bool(server.hidden)
    db.session.commit()
    if server.hidden:
        # Remove from in-memory cache so it disappears from dashboard immediately
        GLOBAL_SERVER_DATA['inbounds'] = [
            item for item in (GLOBAL_SERVER_DATA.get('inbounds') or [])
            if str(item.get('server_id') or '') != str(server_id)
        ]
        GLOBAL_SERVER_DATA['servers_status'] = [
            item for item in (GLOBAL_SERVER_DATA.get('servers_status') or [])
            if str(item.get('server_id') or '') != str(server_id)
        ]
    return jsonify({"success": True, "hidden": server.hidden})


@bp.route('/api/servers/<int:server_id>', methods=['DELETE'])
@permission_required('servers.write')
def delete_server(server_id):
    from panel.services.xui_recovery import remove_daily_server
    from app import (  # deferred: app-level helper, avoids circular import
        GLOBAL_SERVER_DATA, REFRESH_BACKOFF, XUI_CAPABILITY_CACHE, XUI_SESSION_CACHE, app,
        invalidate_ownership_cache,
    )
    server = Server.query.get_or_404(server_id)

    try:
        db.session.execute(
            announcement_servers.delete().where(announcement_servers.c.server_id == server_id)
        )
        ClientOwnership.query.filter_by(server_id=server_id).delete(synchronize_session=False)
        UsageCounterState.query.filter_by(server_id=server_id).delete(synchronize_session=False)
        UsageHourly.query.filter_by(server_id=server_id).delete(synchronize_session=False)
        UsageDaily.query.filter_by(server_id=server_id).delete(synchronize_session=False)
        RenewalEvent.query.filter_by(server_id=server_id).delete(synchronize_session=False)
        PriceTier.query.filter_by(server_id=server_id).delete(synchronize_session=False)
        ServerReachability.query.filter_by(server_id=server_id).delete(synchronize_session=False)
        Transaction.query.filter_by(server_id=server_id).update(
            {Transaction.server_id: None},
            synchronize_session=False
        )
        ClientOperation.query.filter_by(server_id=server_id).update(
            {ClientOperation.server_id: None},
            synchronize_session=False,
        )
        PulseRun.query.filter_by(server_id=server_id).update(
            {PulseRun.server_id: None},
            synchronize_session=False,
        )

        remove_daily_server(server_id)
        db.session.delete(server)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        app.logger.exception("Failed to delete server %s", server_id)
        return jsonify({
            "success": False,
            "error": "Server could not be deleted. Please check related records and try again.",
            "details": str(exc)
        }), 500

    XUI_SESSION_CACHE.pop(server_id, None)
    XUI_CAPABILITY_CACHE.pop(server_id, None)
    REFRESH_BACKOFF.pop(server_id, None)
    invalidate_ownership_cache()
    GLOBAL_SERVER_DATA['inbounds'] = [
        item for item in (GLOBAL_SERVER_DATA.get('inbounds') or [])
        if str(item.get('server_id') or '') != str(server_id)
    ]
    GLOBAL_SERVER_DATA['servers_status'] = [
        item for item in (GLOBAL_SERVER_DATA.get('servers_status') or [])
        if str(item.get('id') or item.get('server_id') or '') != str(server_id)
    ]
    return jsonify({"success": True})

@bp.route('/api/servers/<int:server_id>/test', methods=['POST'])
@login_required
@permission_required('servers.read')
def test_server_connection(server_id):
    from app import (  # deferred: app-level helper, avoids circular import
        _autoupgrade_http_to_https, fetch_inbounds, get_accessible_servers,
        get_server_api_token, get_xui_session,
    )
    user = db.session.get(Admin, session['admin_id'])
    server = Server.query.get_or_404(server_id)
    if server.id not in {
        item.id for item in get_accessible_servers(user, include_disabled=True)
    }:
        return jsonify({"success": False, "error": "Access denied"}), 403
    # Self-heal the common "http:// stored for an HTTPS-only panel" foot-gun, which
    # otherwise fails with a bare ConnectionError ("Error testing connection").
    _autoupgrade_http_to_https(server)
    session_obj, error = get_xui_session(server)
    if error:
        return jsonify({"success": False, "error": error}), 400
    # Actually read data so a wrong API token / unreachable panel is caught here
    # (Bearer auth sets a header without contacting the panel, so we must probe).
    inbounds, fetch_err, detected_type = fetch_inbounds(session_obj, server.host, server.panel_type)
    if fetch_err:
        return jsonify({"success": False, "error": fetch_err}), 400
    return jsonify({
        "success": True,
        "panel_type": detected_type or server.panel_type,
        "inbound_count": len(inbounds or []),
        "auth": "token" if get_server_api_token(server) else "login",
    })


@bp.route('/api/servers/<int:server_id>/xui-backup', methods=['GET'])
@permission_required('secrets.manage')
def download_server_xui_backup(server_id):
    """Download the X-UI database backup for a single server.

    Used by the bulk-action confirmation modal so the operator can grab a
    safety backup of the panel DB before applying changes.
    """
    from app import (  # deferred: app-level helper, avoids circular import
        _fetch_xui_backup, get_xui_session,
    )
    server = Server.query.get_or_404(server_id)
    session_obj, error = get_xui_session(server)
    if error:
        return jsonify({"success": False, "error": error}), 400

    payload, ext, err = _fetch_xui_backup(session_obj, server)
    if not payload:
        return jsonify({"success": False, "error": err or "Backup failed"}), 502

    safe_name = secure_filename(server.name) or f"server_{server.id}"
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f"xui_{safe_name}_{ts}{ext or '.db'}"
    return send_file(
        io.BytesIO(payload),
        mimetype='application/octet-stream',
        as_attachment=True,
        download_name=filename,
    )


@bp.route('/api/servers/<int:server_id>/client-page')
@limiter.limit('60 per minute')
@superadmin_required
def server_client_page(server_id):
    from panel.services.xui_api_report import read_client_page

    server = db.session.get(Server, server_id)
    if server is None or not server.enabled or server.hidden:
        return jsonify(error='Server unavailable'), 404
    page = request.args.get('page', default=1, type=int)
    search = request.args.get('search', '').strip()
    if not 1 <= page <= 10000 or len(search) > 120:
        return jsonify(error='Invalid page or search'), 400
    result = read_client_page(server, page, search)
    response = jsonify(result or {'source': 'unavailable', 'items': []})
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/api/servers/<int:server_id>/live-details')
@limiter.limit('60 per minute')
@superadmin_required
def server_live_details(server_id):
    from panel.services import server_network, xui_live, xui_live_details, xui_traffic_view

    server = db.session.get(Server, server_id)
    if server is None or not server.enabled or server.hidden:
        return jsonify(error='Server unavailable'), 404
    configured = server_id in xui_live.configured_servers()
    data = xui_live_details.read(server_id) if configured else {}
    worker = xui_live.worker_state(server_id)
    now = time.time()
    titles = {'machine': 25, 'nodes': 90, 'outbounds': 30, 'traffic_deltas': 30,
              'online_by_node': 30, 'active_inbounds': 30, 'notification': 60}
    parts = {
        key: dict(part, source='websocket' if worker == 'streaming'
                  and xui_live_details.recent(part.get('at'), ttl, now) else 'snapshot')
        for key, ttl in titles.items()
        if (part := data.get('parts', {}).get(key))
        and xui_live_details.recent(part.get('at'), xui_live_details.STALE_SECONDS, now)
    }
    if parts.get('machine', {}).get('source') != 'websocket':
        stamp, machine = server_network.cached_machine(server_id)
        if machine and xui_live_details.recent(stamp, 60, time.time()):
            parts['machine'] = {'source': 'rest', 'at': stamp, 'rows': machine}
    incidents = [event for event in data.get('incidents', []) if xui_live_details.recent(event.get('at'), 86400, now)]
    live_rates = data.get('parts', {}).get('rates', {}).get('rows') if worker == 'streaming' else None
    traffic = xui_traffic_view.view(server_id, current_app._get_current_object(), live_rates)
    response = jsonify(parts=parts, incidents=incidents, worker=worker, **traffic)
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/api/servers/<int:server_id>/api-capabilities', methods=['GET'])
@limiter.limit('12 per minute')
@permission_required('servers.read')
def server_api_capabilities(server_id):
    from app import get_accessible_servers
    from panel.services.xui_api_report import inspect_api

    visible = get_accessible_servers(current_admin())
    server = next((row for row in visible if row.id == server_id and not row.hidden), None)
    if server is None:
        return jsonify(error='Server unavailable'), 404
    response = jsonify(inspect_api(server))
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/api/servers/<int:server_id>/panel-info', methods=['GET'])
@login_required
@permission_required('servers.read')
def get_server_panel_info(server_id):
    """Quick fetch: login → status endpoint → return version/state info.
    Does NOT fetch inbounds. Designed to be called right after adding a server."""
    from app import (  # deferred: app-level helper, avoids circular import
        GLOBAL_SERVER_DATA, _normalize_server_status_payload, fetch_server_status,
        get_accessible_servers, get_xui_session, persist_detected_panel_type,
    )
    user = db.session.get(Admin, session['admin_id'])
    server = Server.query.get_or_404(server_id)
    if server.id not in {
        item.id for item in get_accessible_servers(user, include_disabled=True)
    }:
        return jsonify({"success": False, "error": "Access denied"}), 403

    session_obj, login_error = get_xui_session(server)
    if login_error:
        return jsonify({"success": False, "error": login_error}), 400

    status_payload, status_error, detected_type = fetch_server_status(
        session_obj, server.host, server.panel_type
    )

    if detected_type and detected_type != 'auto':
        persist_detected_panel_type(server, detected_type)

    info = {
        "success": True,
        "server_id": server.id,
        "panel_type": server.panel_type or detected_type or "auto",
        "xui_version": None,
        "xray_version": None,
        "xray_state": None,
        "xray_core": None,
        "status_error": status_error,
    }

    if status_payload:
        normalized = _normalize_server_status_payload(status_payload)
        info.update({
            "xui_version": normalized.get("xui_version"),
            "xray_version": normalized.get("xray_version"),
            "xray_state": normalized.get("xray_state"),
            "xray_core": normalized.get("xray_core"),
        })

    # Also update in-memory cache so GET /api/servers reflects this immediately
    existing = GLOBAL_SERVER_DATA.get('servers_status') or []
    updated = False
    for st in existing:
        if isinstance(st, dict) and st.get('server_id') == server.id:
            st.update({k: v for k, v in info.items() if k not in ('success', 'status_error')})
            st['panel_status_checked_at'] = datetime.utcnow().isoformat()
            updated = True
            break
    if not updated:
        entry = {k: v for k, v in info.items() if k not in ('success', 'status_error')}
        entry['panel_status_checked_at'] = datetime.utcnow().isoformat()
        entry['panel_status_error'] = status_error
        GLOBAL_SERVER_DATA.setdefault('servers_status', []).append(entry)

    return jsonify(info)


@bp.route('/api/assign-client', methods=['POST'])
@permission_required('servers.write')
def assign_client():
    from app import (  # deferred: app-level helper, avoids circular import
        ensure_reseller_allowed_for_assignment, invalidate_ownership_cache,
    )
    data = request.json
    server_id = data.get('server_id')
    email = (data.get('email') or '').strip()
    reseller_id = data.get('reseller_id')
    inbound_id = data.get('inbound_id')
    client_uuid = (data.get('client_uuid') or '').strip()

    try:
        server_id = int(server_id)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "server_id required"}), 400

    if not email:
        return jsonify({"success": False, "error": "email required"}), 400

    # Treat reseller_id=0 / null as "unassign to system"
    try:
        reseller_id_int = int(reseller_id) if reseller_id is not None else 0
    except (TypeError, ValueError):
        reseller_id_int = 0

    email_l = email.lower()

    match_filters = [ClientOwnership.server_id == server_id]
    match_key_filters = []
    if client_uuid:
        match_key_filters.append(ClientOwnership.client_uuid == client_uuid)
    if email_l:
        match_key_filters.append(func.lower(ClientOwnership.client_email) == email_l)
    if match_key_filters:
        match_filters.append(or_(*match_key_filters))

    if reseller_id_int <= 0:
        # Unassign: delete any ownership records for this server+email
        try:
            q = ClientOwnership.query
            for f in match_filters:
                q = q.filter(f)
            q.delete(synchronize_session=False)
            db.session.commit()
            return jsonify({"success": True})
        except Exception as e:
            db.session.rollback()
            return jsonify({"success": False, "error": str(e)}), 500

    reseller = db.session.get(Admin, reseller_id_int)
    if not reseller or reseller.role != 'reseller':
        return jsonify({"success": False, "error": "Invalid reseller"}), 400

    try:
        inbound_id_int = int(inbound_id) if inbound_id is not None and str(inbound_id).strip() != '' else None
    except (TypeError, ValueError):
        inbound_id_int = None

    # Reassign: ensure uniqueness by removing previous owners for this server+email
    try:
        q = ClientOwnership.query
        for f in match_filters:
            q = q.filter(f)
        q.delete(synchronize_session=False)

        ownership = ClientOwnership(
            reseller_id=reseller_id_int,
            server_id=server_id,
            inbound_id=inbound_id_int,
            client_email=email,
            client_uuid=client_uuid if client_uuid else None
        )
        db.session.add(ownership)

        # Keep reseller "Allowed Servers" in sync with assignments
        try:
            ensure_reseller_allowed_for_assignment(reseller, server_id, inbound_id_int)
        except Exception:
            pass

        db.session.commit()
        invalidate_ownership_cache()
        return jsonify({"success": True})
    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "error": str(e)}), 500


@bp.route('/api/resellers/<int:reseller_id>/bulk-assign-inbound', methods=['POST'])
@permission_required('servers.write')
def bulk_assign_inbound(reseller_id):
    """Assign all existing clients in a cached inbound to a reseller."""
    from app import (  # deferred: app-level helper, avoids circular import
        GLOBAL_SERVER_DATA, ensure_reseller_allowed_for_assignment, invalidate_ownership_cache,
    )
    data = request.json or {}
    try:
        server_id  = int(data['server_id'])
        inbound_id = int(data['inbound_id'])
    except (KeyError, TypeError, ValueError):
        return jsonify({"success": False, "error": "server_id and inbound_id required"}), 400

    reseller = db.session.get(Admin, reseller_id)
    if not reseller or reseller.role != 'reseller':
        return jsonify({"success": False, "error": "Invalid reseller"}), 400

    # Find the inbound in the in-memory cache
    cached_inbounds = GLOBAL_SERVER_DATA.get('inbounds') or []
    target_inbound = None
    for inb in cached_inbounds:
        try:
            if int(inb.get('server_id', -1)) == server_id and int(inb.get('id', -1)) == inbound_id:
                target_inbound = inb
                break
        except (TypeError, ValueError):
            continue

    if not target_inbound:
        return jsonify({"success": False,
                        "error": "Inbound not in cache — refresh server data first"}), 404

    clients = target_inbound.get('clients') or []

    assigned = 0
    skipped  = 0
    try:
        for client in clients:
            email       = (client.get('email') or '').strip()
            client_uuid = (client.get('id')    or '').strip()
            if not email and not client_uuid:
                skipped += 1
                continue

            # Skip if already owned by this reseller on this inbound
            q = ClientOwnership.query.filter_by(
                reseller_id=reseller_id,
                server_id=server_id,
                inbound_id=inbound_id
            )
            if email:
                q = q.filter(func.lower(ClientOwnership.client_email) == email.lower())
            if q.first():
                skipped += 1
                continue

            # Remove any prior ownership of this client on this server
            del_q = ClientOwnership.query.filter(ClientOwnership.server_id == server_id)
            if email:
                del_q = del_q.filter(func.lower(ClientOwnership.client_email) == email.lower())
            elif client_uuid:
                del_q = del_q.filter(ClientOwnership.client_uuid == client_uuid)
            del_q.delete(synchronize_session=False)

            db.session.add(ClientOwnership(
                reseller_id=reseller_id,
                server_id=server_id,
                inbound_id=inbound_id,
                client_email=email or client_uuid,
                client_uuid=client_uuid or None,
            ))
            assigned += 1

        if assigned > 0:
            try:
                ensure_reseller_allowed_for_assignment(reseller, server_id, inbound_id)
            except Exception:
                pass

        db.session.commit()
        invalidate_ownership_cache()
        return jsonify({"success": True, "assigned": assigned, "skipped": skipped})
    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "error": str(e)}), 500


@bp.route('/admin/config', methods=['POST'])
@permission_required('settings.write')
def update_config():
    data = request.json
    for key, value in data.items():
        config = db.session.get(SystemConfig, key)
        if config:
            config.value = str(value)
        else:
            db.session.add(SystemConfig(key=key, value=str(value)))
    db.session.commit()
    return jsonify({'success': True})
