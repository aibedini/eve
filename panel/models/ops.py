"""Ops/monitoring models: portal, panel API, health, pulse, logs (extracted from app.py)."""
import json
from datetime import datetime, timedelta

from werkzeug.security import check_password_hash, generate_password_hash

from panel.extensions import db
from panel.security import EncryptedText

class ClientPortalUser(db.Model):
    """End-user portal accounts — login with Iranian mobile + password."""
    __tablename__ = 'client_portal_users'
    id = db.Column(db.Integer, primary_key=True)
    mobile = db.Column(db.String(20), unique=True, nullable=False)   # normalised: +989xxxxxxxxx
    password_hash = db.Column(db.String(255), nullable=False)
    must_change_password = db.Column(db.Boolean, default=True)
    enabled = db.Column(db.Boolean, default=True)
    linked_email = db.Column(db.String(255))                         # x-ui client email (optional)
    display_name = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_login = db.Column(db.DateTime)
    failed_attempts = db.Column(db.Integer, default=0)
    locked_until = db.Column(db.DateTime)

    def set_password(self, raw: str):
        self.password_hash = generate_password_hash(raw)

    def check_password(self, raw: str) -> bool:
        return check_password_hash(self.password_hash, raw)

    def is_locked(self) -> bool:
        if self.locked_until and self.locked_until > datetime.utcnow():
            return True
        return False

    def record_failed(self):
        self.failed_attempts = (self.failed_attempts or 0) + 1
        if self.failed_attempts >= 5:
            self.locked_until = datetime.utcnow() + timedelta(minutes=15)

    def reset_failed(self):
        self.failed_attempts = 0
        self.locked_until = None


class ClientOwnership(db.Model):
    __tablename__ = 'client_ownerships'
    id = db.Column(db.Integer, primary_key=True)
    reseller_id = db.Column(db.Integer, db.ForeignKey('admins.id'), nullable=False)
    server_id = db.Column(db.Integer, db.ForeignKey('servers.id'), nullable=False)
    inbound_id = db.Column(db.Integer, nullable=True)
    client_email = db.Column(db.String(100), nullable=False)
    client_uuid = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    price = db.Column(db.Integer, default=0)
    
    reseller = db.relationship('Admin', backref=db.backref('clients', lazy=True))
    server = db.relationship('Server', backref=db.backref('owned_clients', lazy=True))

class PanelAPI(db.Model):
    __tablename__ = 'panel_apis'
    id = db.Column(db.Integer, primary_key=True)
    panel_type = db.Column(db.String(50), unique=True, nullable=False)  # 'sanaei', 'alireza', etc
    display_name = db.Column(db.String(100))
    login_endpoint = db.Column(db.String(100))
    
    # Inbound endpoints
    inbounds_list = db.Column(db.String(200))
    inbounds_get = db.Column(db.String(200))
    inbounds_add = db.Column(db.String(200))
    inbounds_update = db.Column(db.String(200))
    inbounds_delete = db.Column(db.String(200))
    
    # Client endpoints
    client_add = db.Column(db.String(200))
    client_update = db.Column(db.String(200))
    client_delete = db.Column(db.String(200))
    client_reset_traffic = db.Column(db.String(200))
    client_get_traffic = db.Column(db.String(200))
    
    # Server endpoints
    server_status = db.Column(db.String(200))
    server_restart = db.Column(db.String(200))
    server_stop = db.Column(db.String(200))
    
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    def to_dict(self):
        return {
            'id': self.id,
            'panel_type': self.panel_type,
            'display_name': self.display_name,
            'login_endpoint': self.login_endpoint,
            'inbounds_list': self.inbounds_list,
            'inbounds_get': self.inbounds_get,
            'client_add': self.client_add,
            'client_reset_traffic': self.client_reset_traffic
        }

def get_panel_api(panel_type):
    """Return PanelAPI config for given panel_type or None."""
    if not panel_type or panel_type == 'auto':
        return None
    return PanelAPI.query.filter_by(panel_type=panel_type).first()


# ---------------------------------------------------------------------------
# HealthLog model – stores health-check events & auto-heal action logs
# ---------------------------------------------------------------------------
class HealthLog(db.Model):
    __tablename__ = 'health_logs'
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    level = db.Column(db.String(16), default='info')       # info / warning / error / critical
    category = db.Column(db.String(32), default='general')  # db / server / static / disk / general
    message = db.Column(db.Text, nullable=False)
    action_taken = db.Column(db.Text)                       # description of auto-heal action, if any
    details = db.Column(db.Text)                            # extra JSON payload
    resolved = db.Column(db.Boolean, default=False)

    def to_dict(self):
        return {
            'id': self.id,
            'timestamp': self.timestamp.isoformat() + 'Z' if self.timestamp else None,
            'level': self.level,
            'category': self.category,
            'message': self.message,
            'action_taken': self.action_taken,
            'details': self.details,
            'resolved': self.resolved,
        }


# ---------------------------------------------------------------------------
# Eve Pulse models – config health-check runs & per-config probe results
# ---------------------------------------------------------------------------
class PulseRun(db.Model):
    __tablename__ = 'pulse_runs'
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    server_id = db.Column(db.Integer, db.ForeignKey('servers.id'), nullable=True, index=True)
    server_name = db.Column(db.String(100), nullable=True)      # snapshot in case the server is renamed/removed
    scope = db.Column(db.String(16), default='server')          # server / inbound / config
    inbound_label = db.Column(db.String(255), nullable=True)
    profile = db.Column(db.String(16), default='quick')         # quick / full / custom
    vantage = db.Column(db.String(32), default='local')         # 'local' now; remote agents later
    status = db.Column(db.String(16), default='running')        # queued / running / done / failed
    summary_json = db.Column(db.Text, nullable=True)            # counts: healthy/degraded/down
    triggered_by = db.Column(db.String(32), default='cli')
    params_json = db.Column(db.Text, nullable=True)             # queued-run params: inbound_id/limit/sites
    error = db.Column(db.Text, nullable=True)
    results = db.relationship('PulseResultRecord', backref='run',
                              cascade='all, delete-orphan', lazy=True)

    def summary(self):
        try:
            return json.loads(self.summary_json) if self.summary_json else {}
        except Exception:
            return {}

    def params(self):
        try:
            return json.loads(self.params_json) if self.params_json else {}
        except Exception:
            return {}

    def to_dict(self):
        public_params = self.params()
        manual_configs = public_params.pop('manual_configs', None)
        if isinstance(manual_configs, list):
            public_params['manual_config_count'] = len(manual_configs)
        if isinstance(public_params.get('configs'), list):
            public_params['configs'] = [
                {key: value for key, value in entry.items() if key != 'uri'}
                for entry in public_params['configs'] if isinstance(entry, dict)
            ]
        return {
            'id': self.id,
            'created_at': self.created_at.isoformat() + 'Z' if self.created_at else None,
            'finished_at': self.finished_at.isoformat() + 'Z' if self.finished_at else None,
            'server_id': self.server_id,
            'server_name': self.server_name,
            'scope': self.scope,
            'inbound_label': self.inbound_label,
            'profile': self.profile,
            'vantage': self.vantage,
            'status': self.status,
            'summary': self.summary(),
            'triggered_by': self.triggered_by,
            'params': public_params,
            'error': self.error,
            'result_count': len(self.results) if self.results is not None else 0,
        }


class PulseResultRecord(db.Model):
    """One probed config within a PulseRun (named to avoid clashing with
    pulse.ProbeResult when both are imported in the same module)."""
    __tablename__ = 'pulse_results'
    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(db.Integer, db.ForeignKey('pulse_runs.id'), nullable=False, index=True)
    config_label = db.Column(db.String(255), nullable=True)
    uri_scheme = db.Column(db.String(32), nullable=True)
    verdict = db.Column(db.String(16), default='down', index=True)   # healthy / degraded / down
    latency_avg_ms = db.Column(db.Float, nullable=True)
    loss_pct = db.Column(db.Float, nullable=True)
    download_mbps = db.Column(db.Float, nullable=True)
    sites_json = db.Column(db.Text, nullable=True)                   # site-check array
    detail_json = db.Column(db.Text, nullable=True)                  # full ProbeResult.to_dict()
    is_probe = db.Column(db.Boolean, default=False)                  # email contains 'probe'
    error = db.Column(db.Text, nullable=True)

    def to_dict(self):
        try:
            sites = json.loads(self.sites_json) if self.sites_json else []
        except Exception:
            sites = []
        return {
            'id': self.id,
            'run_id': self.run_id,
            'config_label': self.config_label,
            'uri_scheme': self.uri_scheme,
            'verdict': self.verdict,
            'latency_avg_ms': self.latency_avg_ms,
            'loss_pct': self.loss_pct,
            'download_mbps': self.download_mbps,
            'sites': sites,
            'is_probe': bool(self.is_probe),
            'error': self.error,
        }


class PulseSettings(db.Model):
    """Singleton row: scheduled-probe and alert configuration for Eve Pulse."""
    __tablename__ = 'pulse_settings'
    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, default=False)
    interval_minutes = db.Column(db.Integer, default=60)
    server_id = db.Column(db.Integer, nullable=True)         # null = all enabled servers
    inbound_id = db.Column(db.Integer, nullable=True)        # null = whole server(s)
    profile = db.Column(db.String(16), default='quick')      # quick / full
    probe_limit = db.Column(db.Integer, default=10)
    sites_json = db.Column(db.Text, nullable=True)           # [{name,url,expect_substring}]
    alert_on_down = db.Column(db.Boolean, default=True)
    alert_on_degraded = db.Column(db.Boolean, default=False)
    last_run_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    def sites(self):
        try:
            value = json.loads(self.sites_json) if self.sites_json else []
            return value if isinstance(value, list) else []
        except Exception:
            return []

    def to_dict(self):
        return {
            'enabled': bool(self.enabled),
            'interval_minutes': self.interval_minutes or 60,
            'server_id': self.server_id,
            'inbound_id': self.inbound_id,
            'profile': self.profile or 'quick',
            'probe_limit': self.probe_limit or 10,
            'sites': self.sites(),
            'alert_on_down': bool(self.alert_on_down),
            'alert_on_degraded': bool(self.alert_on_degraded),
            'last_run_at': self.last_run_at.isoformat() + 'Z' if self.last_run_at else None,
        }


class PulseTemplate(db.Model):
    """Reusable, ordered Pulse test plan selected explicitly by an admin."""
    __tablename__ = 'pulse_templates'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    targets_json = db.Column(db.Text, nullable=False, default='[]')
    profile = db.Column(db.String(16), default='quick')
    vantage = db.Column(db.String(64), default='local')
    sites_json = db.Column(db.Text, nullable=True)
    download_bytes = db.Column(db.Integer, default=10_000_000)
    upload_bytes = db.Column(db.Integer, default=2_000_000)
    schedule_enabled = db.Column(db.Boolean, default=False)
    interval_minutes = db.Column(db.Integer, default=60)
    last_run_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    def targets(self):
        try:
            value = json.loads(self.targets_json or '[]')
            return value if isinstance(value, list) else []
        except Exception:
            return []

    def sites(self):
        try:
            value = json.loads(self.sites_json or '[]')
            return value if isinstance(value, list) else []
        except Exception:
            return []

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'targets': self.targets(),
            'profile': self.profile or 'quick',
            'vantage': self.vantage or 'local',
            'sites': self.sites(),
            'download_bytes': self.download_bytes or 10_000_000,
            'upload_bytes': self.upload_bytes or 2_000_000,
            'schedule_enabled': bool(self.schedule_enabled),
            'interval_minutes': self.interval_minutes or 60,
            'last_run_at': self.last_run_at.isoformat() + 'Z' if self.last_run_at else None,
        }


def get_pulse_settings(create=True):
    """Return the singleton PulseSettings row (created with defaults if missing)."""
    row = PulseSettings.query.order_by(PulseSettings.id.asc()).first()
    if row is None and create:
        row = PulseSettings()
        db.session.add(row)
        db.session.commit()
    return row


class PulseAgent(db.Model):
    """A remote vantage host running pulse_agent.py outside Iran.

    Agents authenticate to the pull/push API with a random bearer token that
    is shown exactly once at creation time.
    """
    __tablename__ = 'pulse_agents'
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    name = db.Column(db.String(64), unique=True, nullable=False)
    token = db.Column(db.String(64), nullable=False)
    enabled = db.Column(db.Boolean, default=True)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    last_ip = db.Column(db.String(64), nullable=True)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'enabled': bool(self.enabled),
            'created_at': self.created_at.isoformat() + 'Z' if self.created_at else None,
            'last_seen_at': self.last_seen_at.isoformat() + 'Z' if self.last_seen_at else None,
            'last_ip': self.last_ip,
        }


class MonitorMessageLog(db.Model):
    __tablename__ = 'monitor_message_log'
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), nullable=False, index=True)
    server_id = db.Column(db.Integer, nullable=False)
    channel = db.Column(db.String(16), nullable=False)  # 'sms' or 'whatsapp'
    sent_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    sent_by = db.Column(db.Integer)  # admin id


class AuditLog(db.Model):
    """Durable, tamper-evident audit trail for sensitive panel and bot actions.

    Each row carries a hash of its own content plus the previous row's hash
    (prev_hash), so an edit or a deletion breaks the chain and is reported by
    panel.services.audit.verify_chain(). Rows written before the chain existed
    have NULL hashes and are reported as legacy by the verifier.
    """
    __tablename__ = 'audit_logs'
    id = db.Column(db.Integer, primary_key=True)
    actor_type = db.Column(db.String(16), nullable=False, default='system')  # admin | system | customer
    actor_admin_id = db.Column(db.Integer, db.ForeignKey('admins.id'), nullable=True, index=True)
    action = db.Column(db.String(64), nullable=False, index=True)
    target_type = db.Column(db.String(32), nullable=True)
    target_id = db.Column(db.String(64), nullable=True)
    meta_json = db.Column(db.Text, nullable=True)
    request_id = db.Column(db.String(64), nullable=True)
    source_ip = db.Column(db.String(64), nullable=True)
    user_agent = db.Column(db.String(200), nullable=True)
    prev_hash = db.Column(db.String(64), nullable=True)
    entry_hash = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)


class WhatsappBotLog(db.Model):
    """Dedup log for the OpenWA near-depletion bot — one row per send so a
    cooldown window can be enforced per (email, server_id, event)."""
    __tablename__ = 'whatsapp_bot_log'
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), nullable=False, index=True)
    server_id = db.Column(db.Integer, nullable=False)
    event = db.Column(db.String(32), nullable=False, default='depletion')
    sent_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)


class SmsGatewayEvent(db.Model):
    """Privacy-safe gateway evidence, deduplicated by GMweb event identity."""

    __tablename__ = 'sms_gateway_events'
    event_id = db.Column(db.String(196), primary_key=True)
    trace_id = db.Column(db.String(64), nullable=False, index=True)
    message_id = db.Column(db.String(128), nullable=False, index=True)
    eve_notification_id = db.Column(db.String(120), nullable=True, index=True)
    request_id = db.Column(db.String(120), nullable=True, index=True)
    gateway_request_id = db.Column(db.String(120), nullable=True, index=True)
    carrier_status = db.Column(db.String(16), nullable=True)
    evidence = db.Column(db.String(64), nullable=True)
    event_type = db.Column(db.String(64), nullable=False, index=True)
    occurred_at = db.Column(db.DateTime, nullable=False, index=True)
    received_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    attempt = db.Column(db.Integer, nullable=True)
    device_id = db.Column(db.String(64), nullable=True)
    reason_code = db.Column(db.String(64), nullable=True)
    stage = db.Column(db.String(64), nullable=True)
    diagnostics_json = db.Column(db.Text, nullable=True)


class SmsSendLog(db.Model):
    """Human-facing audit trail for the automated, state-based SMS scan. One row
    per processed recipient (sent / failed / skipped) so the operator can see who
    was messaged, for which monitor state, and why a send was or wasn't made.
    Dedup/cooldown itself is enforced separately via WhatsappBotLog."""
    __tablename__ = 'sms_send_log'
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), nullable=False, index=True)
    server_id = db.Column(db.Integer, nullable=False, default=0)
    server_name = db.Column(db.String(255))
    state = db.Column(db.String(32), nullable=False, index=True)  # near_expiry|low_volume|expired|ended
    recipient = db.Column(db.String(32))               # masked mobile (e.g. 0912***4643)
    status = db.Column(db.String(16), nullable=False)  # queued | sent | failed | skipped
    reason = db.Column(db.String(255))                 # failure/skip detail
    job_id = db.Column(db.String(64), index=True)
    request_id = db.Column(db.String(128), index=True)
    eve_notification_id = db.Column(db.String(120), nullable=True, index=True)
    gateway_request_id = db.Column(db.String(120), nullable=True, index=True)
    gateway_provider = db.Column(db.String(24), nullable=False, default='gmweb', index=True)
    gateway_job_id = db.Column(db.String(64))
    status_url = db.Column(db.String(512))
    gateway_state = db.Column(db.String(32))
    stage = db.Column(db.String(64))
    terminal = db.Column(db.Boolean)
    successful = db.Column(db.Boolean)
    carrier_state = db.Column(db.String(16), nullable=True)
    carrier_occurred_at = db.Column(db.String(64), nullable=True)
    carrier_evidence = db.Column(db.String(64), nullable=True)
    gateway_current_at = db.Column(db.String(64))
    gateway_sent_at = db.Column(db.String(64))
    priority = db.Column(db.String(24))
    priority_level = db.Column(db.Integer)
    queue_position = db.Column(db.Integer)
    last_http_status = db.Column(db.Integer)
    submitted_once = db.Column(db.Boolean)
    verification_status = db.Column(db.String(64))
    verification_attempts = db.Column(db.Integer)
    requested_to = db.Column(db.String(32))
    sent_to = db.Column(db.String(32))
    recipient_evidence = db.Column(db.Text)
    conversation_url = db.Column(db.Text)
    segment_count = db.Column(db.Integer)
    message_encoding = db.Column(db.String(16))
    unit_count = db.Column(db.Integer)
    character_count = db.Column(db.Integer)
    message_text = db.Column(db.Text, nullable=True)
    # Lifecycle-generation audit. These are what let an operator answer "was this
    # SMS created before or after the renewal, and did the renewal revoke it?"
    # from the lifecycle evidence.
    service_key = db.Column(db.String(255), nullable=True, index=True)
    lifecycle_generation = db.Column(db.Integer, nullable=True)
    correlation_id = db.Column(db.String(64), nullable=True, index=True)
    idempotency_key = db.Column(db.String(200), nullable=True)
    candidate_observed_at = db.Column(db.DateTime, nullable=True)
    last_lifecycle_change_at = db.Column(db.DateTime, nullable=True)
    lifecycle_event_id = db.Column(db.String(128), nullable=True)
    invalidated_at = db.Column(db.DateTime, nullable=True, index=True)
    invalidation_reason = db.Column(db.String(64), nullable=True)
    # What the gateway itself recorded about a revocation: its terminal outcome
    # (sent | superseded | cancelled), the reason the consumer gave, and when. The
    # gateway keeps a revoked reminder queryable as `superseded` instead of
    # deleting it, so this is what stops the panel showing it as still queued.
    gateway_outcome = db.Column(db.String(24), nullable=True)
    revocation_reason = db.Column(db.String(120), nullable=True)
    revoked_at = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def to_dict(self):
        def _masked_mobile(value):
            digits = ''.join(ch for ch in str(value or '') if ch.isdigit())
            return f'{digits[:4]}***{digits[-3:]}' if len(digits) >= 7 else str(value or '')

        evidence = None
        if self.recipient_evidence:
            try:
                parsed = json.loads(self.recipient_evidence)
                evidence = parsed if isinstance(parsed, dict) else None
            except (TypeError, ValueError):
                pass
        return {
            'id': self.id,
            'email': self.email,
            'server_id': self.server_id,
            'server_name': self.server_name,
            'state': self.state,
            'recipient': self.recipient,
            'status': self.status,
            'reason': self.reason,
            'job_id': self.job_id,
            'request_id': self.request_id,
            'eve_notification_id': self.eve_notification_id,
            'gateway_request_id': self.gateway_request_id,
            'gateway_provider': self.gateway_provider,
            'gateway_job_id': self.gateway_job_id,
            'gateway_state': self.gateway_state,
            'stage': self.stage,
            'terminal': self.terminal,
            'successful': self.successful,
            'carrier_state': self.carrier_state or 'unavailable',
            'carrier_occurred_at': self.carrier_occurred_at,
            'carrier_evidence': self.carrier_evidence,
            'gateway_current_at': self.gateway_current_at,
            'gateway_sent_at': self.gateway_sent_at,
            'priority': self.priority,
            'priority_level': self.priority_level,
            'queue_position': self.queue_position,
            'last_http_status': self.last_http_status,
            'submitted_once': self.submitted_once,
            'verification_status': self.verification_status,
            'verification_attempts': self.verification_attempts,
            'requested_to': _masked_mobile(self.requested_to),
            'sent_to': _masked_mobile(self.sent_to),
            'recipient_evidence': evidence,
            'conversation_url': self.conversation_url,
            'segment_count': self.segment_count,
            'message_encoding': self.message_encoding,
            'unit_count': self.unit_count,
            'character_count': self.character_count,
            'service_key': self.service_key,
            'lifecycle_generation': self.lifecycle_generation,
            'correlation_id': self.correlation_id,
            'idempotency_key': self.idempotency_key,
            'candidate_observed_at': (
                self.candidate_observed_at.isoformat() + 'Z'
                if self.candidate_observed_at else None),
            'last_lifecycle_change_at': (
                self.last_lifecycle_change_at.isoformat() + 'Z'
                if self.last_lifecycle_change_at else None),
            'lifecycle_event_id': self.lifecycle_event_id,
            'invalidated_at': (
                self.invalidated_at.isoformat() + 'Z'
                if self.invalidated_at else None),
            'invalidation_reason': self.invalidation_reason,
            'gateway_outcome': self.gateway_outcome,
            'revocation_reason': self.revocation_reason,
            'revoked_at': self.revoked_at,
            # Stored as naive UTC (datetime.utcnow). Emit an explicit 'Z' so the
            # browser parses it as UTC and can convert to the viewer's timezone
            # (Asia/Tehran) instead of mis-reading it as local time.
            'created_at': (self.created_at.isoformat() + 'Z') if self.created_at else None,
            'updated_at': (self.updated_at.isoformat() + 'Z') if self.updated_at else None,
        }


# ---------------------------------------------------------------------------
# Service lifecycle generation + notification invalidation outbox.
#
# A depletion reminder (near_expiry / low_volume / expired / volume_ended) is a
# claim about the service's CURRENT state. The moment the service is renewed or
# extended that claim is false, even though the message may already sit in the
# SMS gateway's queue. The generation below is the durable, cross-worker
# watermark that makes 'this reminder is stale' decidable: every lifecycle
# change that restores time or quota advances it, and every reminder carries the
# generation it was computed from.
#
# The state lives in the database (not Redis, not process memory) because the
# worker that renews and the worker that scans are usually different processes.
# ---------------------------------------------------------------------------
SERVICE_LIFECYCLE_EVENT_TYPES = ('renewal', 'extension', 'volume_add', 'volume_reset')
SERVICE_INVALIDATION_STATUSES = ('pending', 'sent', 'failed')
# Bounded retry schedule for a failed GMweb invalidation call, in seconds. After
# the last delay the event keeps being retried on the slow lane instead of being
# dropped, because a stale reminder must never be silently abandoned.
SERVICE_INVALIDATION_BACKOFF_SECONDS = (5, 30, 120, 600, 1800, 3600, 10800)


class ServiceLifecycleState(db.Model):
    """Durable per-service notification lifecycle generation.

    ``service_key`` is the canonical ``eve:<serverId>:<clientUuid>`` identity
    (see :mod:`panel.services.lifecycle`). ``generation`` is monotonic: it only
    ever increases, and it increases only after a lifecycle change actually
    succeeded on the panel."""
    __tablename__ = 'service_lifecycle_states'
    __table_args__ = (
        db.UniqueConstraint('service_key', name='uq_service_lifecycle_service_key'),
        db.Index('ix_service_lifecycle_identity', 'server_id', 'client_uuid'),
    )
    id = db.Column(db.Integer, primary_key=True)
    service_key = db.Column(db.String(255), nullable=False, index=True)
    server_id = db.Column(db.Integer, nullable=False, index=True)
    client_uuid = db.Column(db.String(100), nullable=True)
    client_email = db.Column(db.String(255), nullable=True, index=True)
    generation = db.Column(db.Integer, nullable=False, default=0)
    last_lifecycle_change_at = db.Column(db.DateTime, nullable=True, index=True)
    last_renewed_at = db.Column(db.DateTime, nullable=True)
    last_event_type = db.Column(db.String(32), nullable=True)
    last_operation_id = db.Column(db.String(128), nullable=True)
    last_correlation_id = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def to_dict(self):
        return {
            'service_key': self.service_key,
            'server_id': self.server_id,
            'client_uuid': self.client_uuid,
            'generation': int(self.generation or 0),
            'last_lifecycle_change_at': (
                self.last_lifecycle_change_at.isoformat() + 'Z'
                if self.last_lifecycle_change_at else None),
            'last_renewed_at': (
                self.last_renewed_at.isoformat() + 'Z'
                if self.last_renewed_at else None),
            'last_event_type': self.last_event_type,
            'last_correlation_id': self.last_correlation_id,
        }


class ServiceNotificationOutbox(db.Model):
    """Durable invalidation outbox: one row per lifecycle change that must be
    mirrored to the SMS gateway.

    The row is committed together with the generation bump, so a renewal that
    succeeds can never lose its invalidation -- not to a gateway timeout, not to
    a process restart. A background worker retries with bounded backoff and the
    ``attempt_count``/``next_attempt_at`` columns are the resumable cursor."""
    __tablename__ = 'service_notification_outbox'
    __table_args__ = (
        db.UniqueConstraint('event_id', name='uq_service_outbox_event_id'),
        db.Index('ix_service_outbox_due', 'status', 'next_attempt_at'),
    )
    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.String(128), nullable=False)
    service_key = db.Column(db.String(255), nullable=False, index=True)
    server_id = db.Column(db.Integer, nullable=False, default=0, index=True)
    client_uuid = db.Column(db.String(100), nullable=True)
    generation = db.Column(db.Integer, nullable=False, default=0)
    reason = db.Column(db.String(64), nullable=True)
    correlation_id = db.Column(db.String(64), nullable=True)
    invalidate_kinds = db.Column(db.String(255), nullable=False, default='')
    status = db.Column(db.String(16), nullable=False, default='pending', index=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    next_attempt_at = db.Column(db.DateTime, nullable=True, index=True)
    last_attempt_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.String(255), nullable=True)
    last_status_code = db.Column(db.Integer, nullable=True)
    cancelled_pending = db.Column(db.Integer, nullable=True)
    revoked_active = db.Column(db.Integer, nullable=True)
    revoked_inflight = db.Column(db.Integer, nullable=True)
    already_terminal = db.Column(db.Integer, nullable=True)
    response_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def kinds(self) -> list:
        return [k for k in (self.invalidate_kinds or '').split(',') if k]

    def to_dict(self):
        return {
            'event_id': self.event_id,
            'service_key': self.service_key,
            'server_id': self.server_id,
            'generation': int(self.generation or 0),
            'reason': self.reason,
            'correlation_id': self.correlation_id,
            'invalidate_kinds': self.kinds(),
            'status': self.status,
            'attempt_count': int(self.attempt_count or 0),
            'next_attempt_at': (
                self.next_attempt_at.isoformat() + 'Z'
                if self.next_attempt_at else None),
            'last_attempt_at': (
                self.last_attempt_at.isoformat() + 'Z'
                if self.last_attempt_at else None),
            'last_error': self.last_error,
            'last_status_code': self.last_status_code,
            'cancelled_pending': self.cancelled_pending,
            'revoked_active': self.revoked_active,
            'revoked_inflight': self.revoked_inflight,
            'already_terminal': self.already_terminal,
            'created_at': (self.created_at.isoformat() + 'Z') if self.created_at else None,
        }


# ---------------------------------------------------------------------------
# Durable observed-state ledger + depletion notification outbox.
#
# Why: depletion used to be discovered by a 30-minute SMS scan reading whatever
# the shared snapshot happened to hold. A customer whose traffic ran out between
# two scans could sit at '2 GB remaining' on the dashboard while X-UI already
# said 'Volume Ended', and the reminder that should have fired at the transition
# did not exist. Telemetry is the authoritative detector; the scan is the repair
# net. These two tables are the durable hand-off between them.
#
# `ServiceObservedState` is the last state Eve *observed* for a service (not what
# a mutation intended), and `ServiceNotificationEvent` is the outbox row that a
# transition produces. Both are keyed by the canonical `service_key`
# (`eve:<server_id>:<client_uuid>`, see panel/services/lifecycle.py) so there is
# exactly one identity system.
# ---------------------------------------------------------------------------
#: Notification states that are worth a reminder.
DEPLETION_NOTIFICATION_STATES = ('low_volume', 'ended', 'expired', 'near_expiry')
#: Canonical service state -> the SMS notification kind the gateway knows.
SERVICE_STATE_TO_NOTIFICATION_KIND = {
    'volume_low': 'low_volume',
    'volume_ended': 'volume_ended',
    'expired': 'expired',
    'expiring_soon': 'near_expiry',
}
NOTIFICATION_EVENT_STATUSES = (
    'pending', 'retry', 'sent', 'skipped', 'superseded', 'failed_terminal',
    # 'sending' is the delivery lease a worker holds; 'shadowed' is what the
    # pipeline records in shadow mode, where it must be able to explain what it
    # WOULD have sent without sending it.
    'sending', 'shadowed',
    # 'gateway_accepted' is outstanding debt, not delivery: GMweb took the
    # request and returned a request id, but nothing has confirmed delivery yet.
    # It is listed here because every status the pipeline can durably write must
    # be in this vocabulary, or a status filter silently cannot express it.
    'gateway_accepted')
NOTIFICATION_EVENT_SOURCES = ('transition', 'reconciliation')
#: Statuses that mean "this obligation is still owed". ONE definition: the debt
#: route, the doctor probe and the duplicate-suppression gate all ask this, and a
#: fourth restatement is how a status silently drops out of a filter.
OPEN_NOTIFICATION_STATUSES = ('pending', 'retry', 'sending', 'gateway_accepted')
# Bounded retry ladder for a notification the gateway could not take, in seconds.
NOTIFICATION_BACKOFF_SECONDS = (30, 120, 600, 1800, 3600, 10800)


class ServiceObservedState(db.Model):
    """The last authoritative state Eve observed for one service.

    Written only from a *fresh panel read*, never from an intended mutation, so it
    is the fact a transition is computed against. `state_version` increases on
    every material change and is one half of a notification event's deduplication
    key."""
    __tablename__ = 'service_observed_states'
    __table_args__ = (
        db.UniqueConstraint('service_key', name='uq_service_observed_service_key'),
        db.Index('ix_service_observed_identity', 'server_id', 'client_uuid'),
    )
    id = db.Column(db.Integer, primary_key=True)
    service_key = db.Column(db.String(255), nullable=False, index=True)
    server_id = db.Column(db.Integer, nullable=False, index=True)
    client_uuid = db.Column(db.String(100), nullable=True)
    client_email = db.Column(db.String(255), nullable=True, index=True)
    last_state = db.Column(db.String(32), nullable=True)
    last_state_tag = db.Column(db.String(32), nullable=True)
    last_remaining_bytes = db.Column(db.BigInteger, nullable=True)
    last_total_bytes = db.Column(db.BigInteger, nullable=True)
    last_expiry_ms = db.Column(db.BigInteger, nullable=True)
    last_observed_at = db.Column(db.DateTime, nullable=True, index=True)
    state_entered_at = db.Column(db.DateTime, nullable=True)
    state_entered_at_quality = db.Column(db.String(32), nullable=True)
    last_telemetry_updated_at = db.Column(db.DateTime, nullable=True)
    state_version = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def to_dict(self):
        return {
            'service_key': self.service_key,
            'server_id': self.server_id,
            'client_uuid': self.client_uuid,
            'last_state': self.last_state,
            'last_state_tag': self.last_state_tag,
            'last_remaining_bytes': self.last_remaining_bytes,
            'last_total_bytes': self.last_total_bytes,
            'last_expiry_ms': self.last_expiry_ms,
            'last_observed_at': (self.last_observed_at.isoformat() + 'Z'
                                 if self.last_observed_at else None),
            'state_entered_at': (self.state_entered_at.isoformat() + 'Z'
                                 if self.state_entered_at else None),
            'state_entered_at_quality': self.state_entered_at_quality or 'unknown_baseline',
            'state_version': int(self.state_version or 0),
        }


class ServiceNotificationEvent(db.Model):
    """Durable depletion-notification outbox: one row per state transition.

    The fetch pipeline writes it in the same transaction as the observed-state
    update, so a crash between "X-UI says ended" and "the customer was told"
    cannot lose the reminder. Delivery is a separate worker that re-validates the
    lifecycle generation and the live state before it calls the gateway.
    """
    __tablename__ = 'service_notification_events'
    __table_args__ = (
        db.UniqueConstraint('event_id', name='uq_service_notification_event_id'),
        db.Index('ix_service_notification_due', 'status', 'next_attempt_at'),
        db.Index('ix_service_notification_service_generation',
                 'service_key', 'lifecycle_generation'),
        db.Index('ix_service_notification_service_state',
                 'service_key', 'state', 'state_version'),
        db.Index('ix_service_notification_identity', 'server_id', 'client_uuid'),
    )
    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.String(160), nullable=False)
    service_key = db.Column(db.String(255), nullable=False, index=True)
    server_id = db.Column(db.Integer, nullable=False, default=0, index=True)
    client_uuid = db.Column(db.String(100), nullable=True)
    client_email = db.Column(db.String(255), nullable=True)
    state = db.Column(db.String(32), nullable=False)
    previous_state = db.Column(db.String(32), nullable=True)
    notification_kind = db.Column(db.String(32), nullable=False)
    state_version = db.Column(db.Integer, nullable=False, default=0)
    lifecycle_generation = db.Column(db.Integer, nullable=False, default=0)
    observed_at = db.Column(db.DateTime, nullable=True)
    telemetry_updated_at = db.Column(db.DateTime, nullable=True)
    source = db.Column(db.String(24), nullable=False, default='transition')
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    next_attempt_at = db.Column(db.DateTime, nullable=True)
    idempotency_key = db.Column(db.String(160), nullable=True)
    correlation_id = db.Column(db.String(64), nullable=True)
    gateway_request_id = db.Column(db.String(128), nullable=True)
    last_error = db.Column(db.String(255), nullable=True)
    last_status_code = db.Column(db.Integer, nullable=True)
    last_attempt_at = db.Column(db.DateTime, nullable=True)
    #: The delivery lease. Two workers must never send one event, so claiming is an
    #: UPDATE guarded by 'status' (plus FOR UPDATE SKIP LOCKED on PostgreSQL) and
    #: these columns record who holds the row and since when, which is also how a
    #: crashed worker's lease is recognised and returned to the queue.
    claimed_by = db.Column(db.String(64), nullable=True)
    claimed_at = db.Column(db.DateTime, nullable=True)
    superseded_reason = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    sent_at = db.Column(db.DateTime, nullable=True)
    superseded_at = db.Column(db.DateTime, nullable=True)

    @property
    def terminal(self) -> bool:
        return self.status in ('sent', 'skipped', 'superseded', 'failed_terminal')

    def to_dict(self):
        return {
            'event_id': self.event_id,
            'service_key': self.service_key,
            'server_id': self.server_id,
            'state': self.state,
            'previous_state': self.previous_state,
            'notification_kind': self.notification_kind,
            'state_version': int(self.state_version or 0),
            'lifecycle_generation': int(self.lifecycle_generation or 0),
            'source': self.source,
            'status': self.status,
            'attempt_count': int(self.attempt_count or 0),
            'next_attempt_at': (self.next_attempt_at.isoformat() + 'Z'
                                if self.next_attempt_at else None),
            'last_attempt_at': (self.last_attempt_at.isoformat() + 'Z'
                                if self.last_attempt_at else None),
            'idempotency_key': self.idempotency_key,
            'correlation_id': self.correlation_id,
            'gateway_request_id': self.gateway_request_id,
            'last_error': self.last_error,
            'last_status_code': self.last_status_code,
            'superseded_reason': self.superseded_reason,
            'created_at': (self.created_at.isoformat() + 'Z'
                           if self.created_at else None),
            'sent_at': (self.sent_at.isoformat() + 'Z' if self.sent_at else None),
        }


class PendingSms(db.Model):
    """Transactional create/renew SMS that arrived during quiet hours. Parked here
    and flushed once the quiet window ends, so a confirmation is never lost nor
    sent at 3am. The depletion scan re-queues itself naturally, so only the
    one-shot transactional sends need this."""
    __tablename__ = 'pending_sms'
    id = db.Column(db.Integer, primary_key=True)
    recipient = db.Column(db.String(32), nullable=False)   # full mobile to send to
    text = db.Column(db.Text, nullable=False)
    event_name = db.Column(db.String(32), nullable=False)  # 'renew' | 'created'
    email = db.Column(db.String(255))
    server_id = db.Column(db.Integer, default=0)
    server_name = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)


# ---------------------------------------------------------------------------
# BNQO models – bidirectional network-quality monitoring control plane.
# Wire contract: docs/bnqo/EVE_API_CONTRACT.md (Phase 1, normative).
# ---------------------------------------------------------------------------
BNQO_AGENT_ROLES = ('iran', 'outside', 'relay')
BNQO_DIRECTIONS = ('a_to_b', 'b_to_a')
BNQO_CLOCK_QUALITIES = ('good', 'low', 'invalid', 'unknown')

BNQO_DEFAULT_PROFILE = {
    'interval_ms': 200,
    'packet_size': 256,
    'window_sec': 30,
    'icmp_enabled': True,
    'icmp_count': 5,
    'icmp_interval_sec': 30,
    'service_targets': [],
}


class BnqoAgent(db.Model):
    """A host running bnqo-agent, enrolled via a one-time enroll token.

    Authenticates to the agent API with a random bearer token plus an Ed25519
    request signature (contract §1). ``last_seq`` is the idempotency watermark
    for report batches.
    """
    __tablename__ = 'bnqo_agents'
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    name = db.Column(db.String(64), unique=True, nullable=False)
    role = db.Column(db.String(16), nullable=False, default='outside')  # iran / outside / relay
    address = db.Column(db.String(64), nullable=True)
    port = db.Column(db.Integer, nullable=True)
    token = db.Column(db.String(64), nullable=False)
    pubkey = db.Column(db.String(64), nullable=False)                    # base64 raw 32-byte Ed25519
    enabled = db.Column(db.Boolean, default=True)
    version = db.Column(db.String(32), nullable=True)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    last_ip = db.Column(db.String(64), nullable=True)
    config_version = db.Column(db.Integer, default=0)
    last_seq = db.Column(db.Integer, default=0)                          # report idempotency watermark
    host_json = db.Column(db.Text, nullable=True)                        # latest host-metrics snapshot

    def host(self):
        try:
            return json.loads(self.host_json) if self.host_json else {}
        except Exception:
            return {}

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'role': self.role,
            'address': self.address,
            'port': self.port,
            'enabled': bool(self.enabled),
            'version': self.version,
            'created_at': self.created_at.isoformat() + 'Z' if self.created_at else None,
            'last_seen_at': self.last_seen_at.isoformat() + 'Z' if self.last_seen_at else None,
            'last_ip': self.last_ip,
            'config_version': self.config_version or 0,
        }


class BnqoNetworkSample(db.Model):
    """Short-retention passive telemetry, stamped at collection and receipt."""
    __tablename__ = 'bnqo_network_samples'
    __table_args__ = (
        db.Index('ix_bnqo_network_agent_sampled', 'agent_id', 'sampled_at'),
    )
    id = db.Column(db.Integer, primary_key=True)
    agent_id = db.Column(db.Integer, db.ForeignKey('bnqo_agents.id', ondelete='CASCADE'), nullable=False)
    sampled_at = db.Column(db.DateTime, nullable=False, index=True)
    received_at = db.Column(db.DateTime, nullable=False)
    data_json = db.Column(db.Text, nullable=False)


class BnqoEnrollToken(db.Model):
    """One-time agent enrollment token (contract §2.1)."""
    __tablename__ = 'bnqo_enroll_tokens'
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    token = db.Column(db.String(64), unique=True, nullable=False)
    role = db.Column(db.String(16), nullable=False, default='outside')
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)
    used_by_agent_id = db.Column(db.Integer, nullable=True)

    def to_dict(self):
        return {
            'id': self.id,
            'role': self.role,
            'created_at': self.created_at.isoformat() + 'Z' if self.created_at else None,
            'expires_at': self.expires_at.isoformat() + 'Z' if self.expires_at else None,
            'used_at': self.used_at.isoformat() + 'Z' if self.used_at else None,
            'used_by_agent_id': self.used_by_agent_id,
        }


class BnqoLink(db.Model):
    """A monitored path between two agents (A ↔ B). Directions in all
    measurements are from the link's A→B perspective (contract §2.2)."""
    __tablename__ = 'bnqo_links'
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    name = db.Column(db.String(100), nullable=False)
    agent_a_id = db.Column(db.Integer, db.ForeignKey('bnqo_agents.id'), nullable=False)
    agent_b_id = db.Column(db.Integer, db.ForeignKey('bnqo_agents.id'), nullable=False)
    profile_json = db.Column(db.Text, nullable=True)                     # null → server defaults
    status = db.Column(db.String(32), default='unknown')
    status_json = db.Column(db.Text, nullable=True)                      # per-direction detail/evidence
    enabled = db.Column(db.Boolean, default=True)
    last_data_at = db.Column(db.DateTime, nullable=True)

    agent_a = db.relationship('BnqoAgent', foreign_keys=[agent_a_id], lazy=True)
    agent_b = db.relationship('BnqoAgent', foreign_keys=[agent_b_id], lazy=True)

    def profile(self):
        merged = dict(BNQO_DEFAULT_PROFILE)
        try:
            stored = json.loads(self.profile_json) if self.profile_json else {}
        except Exception:
            stored = {}
        if isinstance(stored, dict):
            merged.update(stored)
        return merged

    def status_detail(self):
        try:
            return json.loads(self.status_json) if self.status_json else {}
        except Exception:
            return {}

    def to_dict(self):
        def _agent_brief(agent):
            if agent is None:
                return None
            return {'id': agent.id, 'name': agent.name, 'role': agent.role}
        return {
            'id': self.id,
            'name': self.name,
            'agent_a': _agent_brief(self.agent_a),
            'agent_b': _agent_brief(self.agent_b),
            'enabled': bool(self.enabled),
            'status': self.status or 'unknown',
            'status_detail': self.status_detail(),
            'created_at': self.created_at.isoformat() + 'Z' if self.created_at else None,
            'last_data_at': self.last_data_at.isoformat() + 'Z' if self.last_data_at else None,
        }


class BnqoMeasurement(db.Model):
    """One measurement window per link+direction (contract §2.4).

    ``source`` distinguishes the secure-UDP engine windows ('udp') from ICMP
    summary rows ('icmp'); the status engine needs the split for the
    probe-blocked rule (UDP dead but ICMP alive).
    """
    __tablename__ = 'bnqo_measurements'
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    link_id = db.Column(db.Integer, db.ForeignKey('bnqo_links.id'), nullable=False, index=True)
    direction = db.Column(db.String(8), nullable=False)                  # a_to_b / b_to_a
    source = db.Column(db.String(8), nullable=False, default='udp')      # udp / icmp
    window_start = db.Column(db.DateTime, nullable=False)
    window_end = db.Column(db.DateTime, nullable=False)
    sent = db.Column(db.Integer, default=0)
    received = db.Column(db.Integer, default=0)
    loss_pct = db.Column(db.Float, default=0.0)
    rtt_min_ms = db.Column(db.Float, nullable=True)
    rtt_avg_ms = db.Column(db.Float, nullable=True)
    rtt_p95_ms = db.Column(db.Float, nullable=True)
    rtt_max_ms = db.Column(db.Float, nullable=True)
    owd_ms = db.Column(db.Float, nullable=True)
    clock_quality = db.Column(db.String(16), nullable=True)
    jitter_ms = db.Column(db.Float, nullable=True)
    reordered = db.Column(db.Integer, default=0)
    duplicated = db.Column(db.Integer, default=0)
    corrupted = db.Column(db.Integer, default=0)
    burst_max = db.Column(db.Integer, default=0)

    __table_args__ = (
        db.Index('ix_bnqo_measurements_link_window', 'link_id', 'window_start'),
    )

    def to_dict(self):
        return {
            'id': self.id,
            'link_id': self.link_id,
            'direction': self.direction,
            'source': self.source,
            'window_start': self.window_start.isoformat() + 'Z' if self.window_start else None,
            'window_end': self.window_end.isoformat() + 'Z' if self.window_end else None,
            'sent': self.sent,
            'received': self.received,
            'loss_pct': self.loss_pct,
            'rtt_min_ms': self.rtt_min_ms,
            'rtt_avg_ms': self.rtt_avg_ms,
            'rtt_p95_ms': self.rtt_p95_ms,
            'rtt_max_ms': self.rtt_max_ms,
            'owd_ms': self.owd_ms,
            'clock_quality': self.clock_quality,
            'jitter_ms': self.jitter_ms,
            'reordered': self.reordered,
            'duplicated': self.duplicated,
            'corrupted': self.corrupted,
            'burst_max': self.burst_max,
        }


class BnqoServiceProbe(db.Model):
    """One TCP/TLS/HTTP service-target probe result (contract §2.4)."""
    __tablename__ = 'bnqo_service_probes'
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    link_id = db.Column(db.Integer, db.ForeignKey('bnqo_links.id'), nullable=False, index=True)
    target_name = db.Column(db.String(64), nullable=False)
    ok = db.Column(db.Boolean, default=False)
    tcp_ms = db.Column(db.Float, nullable=True)
    tls_ms = db.Column(db.Float, nullable=True)
    http_status = db.Column(db.Integer, nullable=True)
    error_class = db.Column(db.String(64), nullable=True)
    agent_id = db.Column(db.Integer, db.ForeignKey('bnqo_agents.id', ondelete='SET NULL',
                                                  name='fk_bnqo_service_probe_agent'), nullable=True)
    response_ms = db.Column(db.Float, nullable=True)
    download_mbps = db.Column(db.Float, nullable=True)

    def to_dict(self):
        return {
            'id': self.id,
            'link_id': self.link_id,
            'target_name': self.target_name,
            'ok': bool(self.ok),
            'tcp_ms': self.tcp_ms,
            'tls_ms': self.tls_ms,
            'http_status': self.http_status,
            'error_class': self.error_class,
            'created_at': self.created_at.isoformat() + 'Z' if self.created_at else None,
        }


class BnqoRoute(db.Model):
    """One MTR run for a link+direction; hops in BnqoRouteHop."""
    __tablename__ = 'bnqo_routes'
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    link_id = db.Column(db.Integer, db.ForeignKey('bnqo_links.id'), nullable=False, index=True)
    direction = db.Column(db.String(8), nullable=False)
    route_hash = db.Column(db.String(16), nullable=True, index=True)
    destination_reached = db.Column(db.Boolean, default=False)
    job_id = db.Column(db.String(64), nullable=True)

    hops = db.relationship('BnqoRouteHop', backref='route',
                           cascade='all, delete-orphan', lazy=True,
                           order_by='BnqoRouteHop.hop_number')

    def to_dict(self):
        return {
            'id': self.id,
            'link_id': self.link_id,
            'direction': self.direction,
            'route_hash': self.route_hash,
            'destination_reached': bool(self.destination_reached),
            'job_id': self.job_id,
            'created_at': self.created_at.isoformat() + 'Z' if self.created_at else None,
            'hops': [hop.to_dict() for hop in self.hops],
        }


class BnqoRouteHop(db.Model):
    __tablename__ = 'bnqo_route_hops'
    id = db.Column(db.Integer, primary_key=True)
    route_id = db.Column(db.Integer, db.ForeignKey('bnqo_routes.id'), nullable=False, index=True)
    hop_number = db.Column(db.Integer, nullable=False)
    address = db.Column(db.String(64), nullable=True)
    loss_pct = db.Column(db.Float, nullable=True)
    rtt_avg_ms = db.Column(db.Float, nullable=True)

    def to_dict(self):
        return {
            'hop': self.hop_number,
            'address': self.address,
            'loss_pct': self.loss_pct,
            'rtt_avg_ms': self.rtt_avg_ms,
        }


class BnqoIncident(db.Model):
    """Detection-engine incident with evidence (contract §5, RFP §9)."""
    __tablename__ = 'bnqo_incidents'
    id = db.Column(db.Integer, primary_key=True)
    link_id = db.Column(db.Integer, db.ForeignKey('bnqo_links.id'), nullable=False, index=True)
    direction = db.Column(db.String(8), nullable=True)                   # null = link-level
    kind = db.Column(db.String(48), nullable=False)
    status = db.Column(db.String(16), default='open')                    # open / ack / resolved
    evidence_json = db.Column(db.Text, nullable=True)
    opened_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    resolved_at = db.Column(db.DateTime, nullable=True)

    def evidence(self):
        try:
            return json.loads(self.evidence_json) if self.evidence_json else {}
        except Exception:
            return {}

    def to_dict(self, link_name=None):
        return {
            'id': self.id,
            'link_id': self.link_id,
            'link_name': link_name,
            'direction': self.direction,
            'kind': self.kind,
            'status': self.status or 'open',
            'evidence': self.evidence(),
            'opened_at': self.opened_at.isoformat() + 'Z' if self.opened_at else None,
            'resolved_at': self.resolved_at.isoformat() + 'Z' if self.resolved_at else None,
        }


class BnqoRollup(db.Model):
    """Hourly aggregate of raw measurements past the raw-retention window."""
    __tablename__ = 'bnqo_rollups_hourly'
    id = db.Column(db.Integer, primary_key=True)
    link_id = db.Column(db.Integer, db.ForeignKey('bnqo_links.id'), nullable=False, index=True)
    direction = db.Column(db.String(8), nullable=False)
    hour = db.Column(db.DateTime, nullable=False, index=True)
    samples = db.Column(db.Integer, default=0)
    loss_avg = db.Column(db.Float, nullable=True)
    rtt_p95 = db.Column(db.Float, nullable=True)
    jitter_avg = db.Column(db.Float, nullable=True)

    __table_args__ = (
        db.UniqueConstraint('link_id', 'direction', 'hour', name='uq_bnqo_rollup_link_dir_hour'),
    )

    def to_dict(self):
        return {
            'id': self.id,
            'link_id': self.link_id,
            'direction': self.direction,
            'hour': self.hour.isoformat() + 'Z' if self.hour else None,
            'samples': self.samples,
            'loss_avg': self.loss_avg,
            'rtt_p95': self.rtt_p95,
            'jitter_avg': self.jitter_avg,
        }


class BnqoJob(db.Model):
    """Typed, signed remote job for one agent (contract §2.3, RFP §12)."""
    __tablename__ = 'bnqo_jobs'
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    job_id = db.Column(db.String(40), unique=True, nullable=False)
    agent_id = db.Column(db.Integer, db.ForeignKey('bnqo_agents.id'), nullable=False, index=True)
    type = db.Column(db.String(32), nullable=False)
    params_json = db.Column(db.Text, nullable=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    config_version = db.Column(db.Integer, default=0)
    status = db.Column(db.String(16), default='pending')                 # pending / acked / failed
    error_class = db.Column(db.String(64), nullable=True)
    result_received_at = db.Column(db.DateTime, nullable=True)
    capacity_link_id = db.Column(db.Integer, db.ForeignKey('bnqo_links.id', ondelete='CASCADE',
                                                          name='fk_bnqo_jobs_capacity_link'),
                                 nullable=True, index=True)
    result_json = db.Column(db.Text, nullable=True)

    def params(self):
        try:
            return json.loads(self.params_json) if self.params_json else {}
        except Exception:
            return {}

    def to_dict(self):
        return {
            'id': self.id,
            'job_id': self.job_id,
            'agent_id': self.agent_id,
            'type': self.type,
            'params': self.params(),
            'created_at': self.created_at.isoformat() + 'Z' if self.created_at else None,
            'expires_at': self.expires_at.isoformat() + 'Z' if self.expires_at else None,
            'config_version': self.config_version or 0,
            'status': self.status or 'pending',
            'error_class': self.error_class,
            'result_received_at': self.result_received_at.isoformat() + 'Z' if self.result_received_at else None,
        }


class ServerReachability(db.Model):
    """Reachability of one server from Iran and abroad (panel/services/reachability.py)."""
    __tablename__ = 'server_reachability'
    server_id = db.Column(db.Integer, db.ForeignKey('servers.id', ondelete='CASCADE'), primary_key=True)
    state = db.Column(db.String(20), nullable=True)
    candidate = db.Column(db.String(20), nullable=True)
    candidate_rounds = db.Column(db.Integer, default=0)
    since = db.Column(db.DateTime, nullable=True)
    checked_at = db.Column(db.DateTime, nullable=True)        # last conclusive round
    next_check_at = db.Column(db.DateTime, nullable=True)
    alerted_state = db.Column(db.String(20), nullable=True)
    notice_mode = db.Column(db.String(20), nullable=False, default='auto', server_default='auto')
    evidence_json = db.Column(db.Text, nullable=True)
    first_candidate_at = db.Column(db.DateTime, nullable=True)


class AdminMFASetting(db.Model):
    """Per-admin MFA state: TOTP secret, confirmation and replay watermark."""
    __tablename__ = 'admin_mfa_settings'
    id = db.Column(db.Integer, primary_key=True)
    admin_id = db.Column(db.Integer, db.ForeignKey('admins.id', ondelete='CASCADE'),
                         nullable=False, unique=True, index=True)
    totp_secret = db.Column(EncryptedText('mfa'), nullable=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    confirmed_at = db.Column(db.DateTime, nullable=True)
    last_counter = db.Column(db.Integer, nullable=True)   # last accepted TOTP step
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow,
                           onupdate=datetime.utcnow)


class AdminMFABackupCode(db.Model):
    """Single-use MFA recovery code, stored as a keyed digest only."""
    __tablename__ = 'admin_mfa_backup_codes'
    id = db.Column(db.Integer, primary_key=True)
    admin_id = db.Column(db.Integer, db.ForeignKey('admins.id', ondelete='CASCADE'),
                         nullable=False, index=True)
    code_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    used_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class AdminSession(db.Model):
    """Server-side registry entry backing one browser session.

    The Flask session only carries an opaque token; idle/absolute timeouts,
    MFA state, step-up freshness and revocation are enforced here so a stolen
    cookie can be revoked and privileged roles expire quickly.
    """
    __tablename__ = 'admin_sessions'
    id = db.Column(db.Integer, primary_key=True)
    admin_id = db.Column(db.Integer, db.ForeignKey('admins.id', ondelete='CASCADE'),
                         nullable=False, index=True)
    token_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    ip = db.Column(db.String(64), nullable=True)
    user_agent = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    last_seen_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)          # absolute lifetime
    mfa_verified = db.Column(db.Boolean, nullable=False, default=False)
    step_up_at = db.Column(db.DateTime, nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True, index=True)

    def to_safe_dict(self):
        return {
            'id': self.id,
            'ip': self.ip,
            'user_agent': self.user_agent,
            'created_at': self.created_at.isoformat() + 'Z' if self.created_at else None,
            'last_seen_at': self.last_seen_at.isoformat() + 'Z' if self.last_seen_at else None,
            'expires_at': self.expires_at.isoformat() + 'Z' if self.expires_at else None,
            'mfa_verified': bool(self.mfa_verified),
            'revoked': self.revoked_at is not None,
        }


class AdminWebAuthnCredential(db.Model):
    """A registered passkey (WebAuthn credential) for an admin account."""
    __tablename__ = 'admin_webauthn_credentials'
    id = db.Column(db.Integer, primary_key=True)
    admin_id = db.Column(db.Integer, db.ForeignKey('admins.id', ondelete='CASCADE'),
                         nullable=False, index=True)
    credential_id = db.Column(db.String(255), nullable=False, unique=True, index=True)
    public_key_pem = db.Column(db.Text, nullable=False)
    alg = db.Column(db.Integer, nullable=False, default=-7)   # COSE ES256/RS256
    sign_count = db.Column(db.Integer, nullable=False, default=0)
    aaguid = db.Column(db.String(64), nullable=True)
    name = db.Column(db.String(120), nullable=True)
    transports = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_used_at = db.Column(db.DateTime, nullable=True)

    def to_safe_dict(self):
        return {
            'id': self.id,
            'credential_id': self.credential_id,
            'name': self.name,
            'alg': self.alg,
            'sign_count': self.sign_count,
            'created_at': self.created_at.isoformat() + 'Z' if self.created_at else None,
            'last_used_at': self.last_used_at.isoformat() + 'Z' if self.last_used_at else None,
        }


class AdminPermission(db.Model):
    """Per-admin permission override that wins over the role default."""
    __tablename__ = 'admin_permissions'
    __table_args__ = (
        db.UniqueConstraint('admin_id', 'permission', name='uq_admin_permission'),
    )
    id = db.Column(db.Integer, primary_key=True)
    admin_id = db.Column(db.Integer, db.ForeignKey('admins.id', ondelete='CASCADE'),
                         nullable=False, index=True)
    permission = db.Column(db.String(48), nullable=False, index=True)
    allowed = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def to_dict(self):
        return {
            'permission': self.permission,
            'allowed': bool(self.allowed),
        }


class SmsScanRun(db.Model):
    """Durable, run-centric manifest for SMS automation audits."""
    __tablename__ = 'sms_scan_runs'
    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(db.String(64), nullable=False, unique=True, index=True)
    triggered_by = db.Column(db.String(24), nullable=False, default='manual')
    selected_states = db.Column(db.Text, nullable=True)
    priority_order = db.Column(db.Text, nullable=True)
    snapshot_revision = db.Column(db.String(128), nullable=True)
    started_by_admin_id = db.Column(db.Integer, nullable=True, index=True)
    started_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(24), nullable=False, default='running', index=True)
    scanned_count = db.Column(db.Integer, nullable=False, default=0)
    matched_count = db.Column(db.Integer, nullable=False, default=0)
    eligible_count = db.Column(db.Integer, nullable=False, default=0)
    submitted_count = db.Column(db.Integer, nullable=False, default=0)
    confirmed_count = db.Column(db.Integer, nullable=False, default=0)
    inflight_count = db.Column(db.Integer, nullable=False, default=0)
    deferred_count = db.Column(db.Integer, nullable=False, default=0)
    suppressed_count = db.Column(db.Integer, nullable=False, default=0)
    failed_count = db.Column(db.Integer, nullable=False, default=0)
    cancelled_count = db.Column(db.Integer, nullable=False, default=0)
    audit_gap_count = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def to_dict(self):
        data = {c.name: getattr(self, c.name) for c in self.__table__.columns}
        for key in ('selected_states', 'priority_order'):
            try:
                data[key] = json.loads(data[key]) if data[key] else []
            except (TypeError, ValueError):
                data[key] = []
        for key in ('started_at', 'finished_at', 'created_at', 'updated_at'):
            if data.get(key):
                data[key] = data[key].isoformat() + 'Z'
        return data


class SmsScanDecision(db.Model):
    """Exactly one durable disposition for each matched candidate in a run."""
    __tablename__ = 'sms_scan_decisions'
    __table_args__ = (
        db.UniqueConstraint('run_id', 'service_key', name='uq_sms_decision_run_service'),
        db.Index('ix_sms_decisions_run_created', 'run_id', 'created_at'),
        db.Index('ix_sms_decisions_disposition_reason', 'disposition', 'reason_code'),
    )
    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(db.String(64), nullable=False, index=True)
    service_key = db.Column(db.String(255), nullable=False, index=True)
    server_id = db.Column(db.Integer, nullable=False, default=0, index=True)
    server_name = db.Column(db.String(255), nullable=True)
    client_uuid = db.Column(db.String(100), nullable=True)
    client_email = db.Column(db.String(255), nullable=False, index=True)
    state = db.Column(db.String(32), nullable=False, index=True)
    state_version = db.Column(db.Integer, nullable=True)
    lifecycle_generation = db.Column(db.Integer, nullable=True)
    candidate_observed_at = db.Column(db.DateTime, nullable=True)
    recipient_masked = db.Column(db.String(32), nullable=True)
    disposition = db.Column(db.String(32), nullable=False, index=True)
    reason_code = db.Column(db.String(64), nullable=True, index=True)
    reason_detail_safe = db.Column(db.String(255), nullable=True)
    next_attempt_at = db.Column(db.DateTime, nullable=True)
    notification_event_id = db.Column(db.String(160), nullable=True, index=True)
    sms_send_log_id = db.Column(db.Integer, nullable=True, index=True)
    gateway_request_id = db.Column(db.String(128), nullable=True, index=True)
    gateway_job_id = db.Column(db.String(64), nullable=True, index=True)
    decision_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def to_dict(self):
        data = {c.name: getattr(self, c.name) for c in self.__table__.columns}
        for key in ('candidate_observed_at', 'next_attempt_at', 'decision_at', 'created_at', 'updated_at'):
            if data.get(key):
                data[key] = data[key].isoformat() + 'Z'
        return data
