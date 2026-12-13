"""Royalty idle-client API routes (extracted from app.py)."""
from datetime import datetime

from flask import Blueprint, jsonify, request, session

from panel.extensions import limiter
from panel.routes.common import login_required, superadmin_required
from panel.services import royalty_followup

bp = Blueprint('royalty', __name__)


@bp.route('/api/royalty/idle', methods=['GET'])
@login_required
def royalty_idle_clients():
    """List active accounts with no traffic in the window. Fast via the
    (server_id, sub_id, recorded_at) index; server timing is logged."""
    from app import (  # deferred: app-level helper, avoids circular import
        RoyaltyBaselineError, _compute_royalty_idle, _royalty_parse_filters,
    )
    days, server_filter, reseller_filter = _royalty_parse_filters(request.args)
    try:
        idle = _compute_royalty_idle(session['admin_id'], days, server_filter, reseller_filter)
    except RoyaltyBaselineError:
        return jsonify({'success': False, 'error': 'Usage history not available yet. Try a smaller window.'}), 200
    return jsonify({
        'success': True,
        'days': days,
        'count': len(idle),
        'clients': idle,
        'generated_at': datetime.utcnow().isoformat(),
    })


@bp.get('/api/royalty/follow-up')
@limiter.limit('60 per minute')
@superadmin_required
def follow_up():
    days = request.args.get('days', 7, type=int)
    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '').strip()
    state = request.args.get('state', 'all')
    if days not in (1, 7, 30) or not 1 <= page <= 10000 or len(search) > 120 or state not in ('all', 'time', 'volume'):
        return jsonify(error='invalid_filter'), 400
    response = jsonify(royalty_followup.list_cases(days, page, search, state, datetime.utcnow()))
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@bp.get('/api/royalty/follow-up/<int:log_id>/messages')
@limiter.limit('60 per minute')
@superadmin_required
def follow_up_messages(log_id):
    case = royalty_followup.get_case(log_id)
    if not case:
        return jsonify(error='case_unavailable'), 404
    page = request.args.get('page', 1, type=int)
    if not 1 <= page <= 1000:
        return jsonify(error='invalid_filter'), 400
    response = jsonify(royalty_followup.message_history(case[0], page=page, now=datetime.utcnow()))
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@bp.post('/api/royalty/follow-up/<int:log_id>/sms')
@limiter.limit('12 per minute')
@superadmin_required
def follow_up_sms(log_id):
    case = royalty_followup.get_case(log_id)
    if not case:
        return jsonify(error='case_unavailable'), 404
    result = royalty_followup.queue_sms(case, datetime.utcnow())
    if result in ('queued', 'already_queued'):
        return jsonify(status=result), 202
    return jsonify(error=result), 409
