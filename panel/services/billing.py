"""Billing pricing and subscription-package recommendation cluster (extracted from app.py)."""
import json
import logging
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP

from flask import session
from sqlalchemy import func

from panel.core.redis_client import GLOBAL_SERVER_DATA
from panel.extensions import db
from panel.models import (
    Admin,
    ClientOwnership,
    Package,
    PriceTier,
    RenewalEvent,
    ResellerContract,
    ResellerOffer,
    ServiceOwnership,
    SystemConfig,
    Transaction,
    UsageCounterState,
    UsageDaily,
)

logger = logging.getLogger(__name__)


def _tier_assigned_reseller_ids(tier):
    ids = set()
    if getattr(tier, 'reseller_id', None) is not None:
        try:
            ids.add(int(tier.reseller_id))
        except Exception:
            pass
    try:
        raw_ids = json.loads(tier.assigned_reseller_ids or '[]')
    except Exception:
        raw_ids = []
    for rid in raw_ids if isinstance(raw_ids, list) else []:
        try:
            ids.add(int(rid))
        except Exception:
            continue
    return ids


def _active_price_tiers():
    return (PriceTier.query
            .filter_by(is_active=True)
            .order_by(PriceTier.priority.desc(), PriceTier.server_id.is_not(None).desc(), PriceTier.id.desc())
            .all())


def _get_applicable_price_tier(volume_gb, days, reseller_id=None, server_id=None, *, tiers=None):
    """Return the best matching active dynamic pricing tier."""
    volume_gb = float(volume_gb or 0)
    days = float(days or 0)
    try:
        reseller_id = int(reseller_id) if reseller_id not in (None, '', 0, '0') else None
    except Exception:
        reseller_id = None

    best_global = None
    for tier in _active_price_tiers() if tiers is None else tiers:
        assigned_ids = _tier_assigned_reseller_ids(tier)
        scoped = assigned_ids or tier.applies_to_system
        if scoped:
            if not (tier.applies_to_system if reseller_id is None else reseller_id in assigned_ids):
                continue
        elif best_global is not None:
            continue

        if tier.server_id is not None and tier.server_id != server_id:
            continue
        if tier.min_volume_gb is not None and volume_gb < tier.min_volume_gb:
            continue
        if tier.max_volume_gb is not None and volume_gb >= tier.max_volume_gb:
            continue
        if tier.min_days is not None and days < tier.min_days:
            continue
        if tier.max_days is not None and days >= tier.max_days:
            continue
        if scoped:
            return tier
        best_global = tier
    return best_global


def calculate_tariff_price(volume_gb, days, reseller_id=None, server_id=None, user=None, *,
                           include_duration=True, tiers=None):
    """Return wallet cost for a reseller, or the system tariff without one."""
    volume_gb, days = float(volume_gb or 0), float(days or 0)
    reseller = user if user and user.role == 'reseller' else None
    if reseller_id and (not reseller or reseller.id != reseller_id):
        candidate = db.session.get(Admin, reseller_id)
        reseller = candidate if candidate and candidate.role == 'reseller' else None
    tier = _get_applicable_price_tier(volume_gb, days, reseller_id, server_id, tiers=tiers)
    base_gb = int(get_config('cost_per_gb', 0) or 0)
    base_day = int(get_config('cost_per_day', 0) or 0)
    cpg = tier.cost_per_gb if tier and tier.cost_per_gb is not None else base_gb
    cpd = tier.cost_per_day if tier and tier.cost_per_day is not None else base_day
    explicit_cost = False
    if reseller:
        if tier and (tier.reseller_cost_per_gb is not None or tier.reseller_cost_per_day is not None):
            cpg, cpd = tier.reseller_cost_per_gb or 0, tier.reseller_cost_per_day or 0
            explicit_cost = True
        elif tier and reseller.id in _tier_assigned_reseller_ids(tier):
            # Existing reseller-only rules already describe wallet cost.
            cpg, cpd = tier.cost_per_gb or 0, tier.cost_per_day or 0
            explicit_cost = True
        elif reseller.custom_cost_per_gb is not None or reseller.custom_cost_per_day is not None:
            cpg, cpd = reseller.custom_cost_per_gb or 0, reseller.custom_cost_per_day or 0
            explicit_cost = True
        else:
            cpg = calculate_reseller_price(reseller, base_price=cpg, cost_type='gb')
            cpd = calculate_reseller_price(reseller, base_price=cpd, cost_type='day')
    day_cost = days * cpd
    if include_duration and days == 0 and not tier and not explicit_cost:
        day_cost = int(get_config('cost_per_day_unlimited', 0) or 0)
        if reseller:
            day_cost = calculate_reseller_price(reseller, base_price=day_cost, cost_type='day')
    if not reseller:
        day_cost = Decimal(str(days)) * cpd if days else int(day_cost)
        return int(Decimal(str(volume_gb)) * cpg + day_cost), cpg, cpd, tier
    return int(volume_gb * cpg + day_cost), cpg, cpd, tier


def reseller_sub_package_ids(reseller):
    """None inherits publication defaults; an explicit empty selection hides all."""
    try:
        raw = json.loads(reseller.sub_shown_package_ids or '[]')
        if isinstance(raw, dict):
            return {int(value) for value in raw.get('ids', [])}
        return {int(value) for value in raw} if raw else None
    except (TypeError, ValueError):
        return None


def pricing_owner(server_id, client_uuid=None, email=None, *, inbound_id=None):
    """Resolve the service's payer independently of the logged-in operator."""
    if client_uuid:
        service = ServiceOwnership.query.filter_by(
            server_id=server_id, client_uuid=client_uuid, revoked_at=None,
        ).first()
        if service:
            return service.reseller_id
    scope = ClientOwnership.query.join(Admin, Admin.id == ClientOwnership.reseller_id).filter(
        ClientOwnership.server_id == server_id, Admin.role == 'reseller',
    )
    if client_uuid:
        row = scope.filter(ClientOwnership.client_uuid == client_uuid).first()
        if row:
            return row.reseller_id
    if email:
        email_l = email.strip().lower()
        if inbound_id is not None:
            row = scope.filter(ClientOwnership.inbound_id == inbound_id,
                               func.lower(ClientOwnership.client_email) == email_l).first()
            if row:
                service = ServiceOwnership.query.filter_by(
                    server_id=server_id, client_uuid=row.client_uuid, revoked_at=None,
                ).first() if row.client_uuid else None
                return service.reseller_id if service else row.reseller_id
        modern = ServiceOwnership.query.filter(
            ServiceOwnership.server_id == server_id, ServiceOwnership.revoked_at.is_(None),
            func.lower(ServiceOwnership.client_email_snapshot) == email_l,
        ).limit(2).all()
        if len(modern) == 1:
            return modern[0].reseller_id
        if inbound_id is None:
            owners = scope.filter(func.lower(ClientOwnership.client_email) == email_l).with_entities(
                ClientOwnership.reseller_id).distinct().limit(2).all()
            if len(owners) == 1:
                return owners[0][0]
    return None


def renewal_pricing_owner(server_id, email, inbound_id):
    from panel.services.lifecycle import cached_client_uuid

    return pricing_owner(server_id, cached_client_uuid(server_id, email, inbound_id),
                         email, inbound_id=inbound_id)


def creation_reseller_id(actor, selected=None):
    from panel.services.permissions import has_permission
    if selected in (None, '', 0, '0'):
        return actor.id if actor.role == 'reseller' else None
    if actor.role == 'reseller' or not has_permission(actor, 'admins.write'):
        raise PermissionError('You cannot create an account on behalf of a reseller')
    selected_id = int(selected)
    reseller = db.session.get(Admin, selected_id)
    if not reseller or reseller.role != 'reseller' or not reseller.enabled:
        raise ValueError('The selected reseller is unavailable')
    return selected_id


def package_in_catalog(package, reseller_id):
    scope = package.scope or 'global'
    if scope == 'global':
        return True
    if not reseller_id:
        return False
    if scope == 'personal':
        return package.created_by == reseller_id
    try:
        return scope == 'assigned' and reseller_id in json.loads(package.assigned_reseller_ids or '[]')
    except (TypeError, ValueError):
        return False


def package_allowed_in_panel(package, actor, reseller_id, action):
    if not package.enabled or not getattr(package, 'show_on_' + action, True):
        return False
    scope = package.scope or 'global'
    if scope == 'global':
        return True
    role = 'superadmin' if actor.is_superadmin else actor.role
    if role == 'support':
        role = 'reseller' if reseller_id else 'admin'
    if package.panel_roles is None:
        return scope == 'assigned' and role == 'reseller' and package_in_catalog(package, reseller_id)
    if role not in package.panel_roles.get(action, []):
        return False
    if package_in_catalog(package, reseller_id):
        return True
    if scope != 'personal' or reseller_id is not None or role not in ('admin', 'superadmin'):
        return False
    creator = db.session.get(Admin, package.created_by) if package.created_by else None
    return bool(creator and creator.role in ('admin', 'superadmin'))


def catalog_offer(package, reseller_id):
    return db.session.get(ResellerOffer, (reseller_id, package.id)) if reseller_id and package.id else None


def customer_package_price(package, reseller_id=None, offer=None):
    if offer is None:
        offer = catalog_offer(package, reseller_id)
    return offer.selling_price if offer and offer.selling_price is not None else int(package.price or 0)


def customer_package_visible(package, reseller_id=None, channel='subscription', *, offer=None,
                             selection=None):
    if not package.enabled:
        return False
    if not package_in_catalog(package, reseller_id):
        if channel != 'subscription' or reseller_id is not None or package.scope != 'personal':
            return False
        creator = db.session.get(Admin, package.created_by) if package.created_by else None
        return bool(creator and creator.role in ('admin', 'superadmin') and package.show_on_sub)
    if channel != 'subscription' and package.is_trial:
        return False
    if channel == 'purchase':
        return bool(package.show_on_create and (offer is None or offer.published is not False))
    if channel == 'telegram_renew':
        return bool(offer.published if offer and offer.published is not None else package.show_on_renew)
    if offer and offer.published is not None:
        return offer.published
    if reseller_id and package.scope != 'personal' and selection is not None:
        return package.id in selection
    return bool(package.show_on_sub)


def _round_money(amount, step=0):
    if step:
        amount = (amount / step).quantize(Decimal('1'), rounding=ROUND_HALF_UP) * step
    return int(amount)


def package_quote_context(reseller):
    """Load the pricing inputs shared by all package quotes for one reseller."""
    contract = db.session.get(ResellerContract, reseller.id)
    offers = ResellerOffer.query.filter_by(reseller_id=reseller.id).all()
    return contract, {offer.package_id: offer for offer in offers}, _active_price_tiers()


def pricing_quote(reseller, *, package=None, volume_gb=0, days=0, server_id=None,
                  free=False, sale_amount=None, unlimited=False, include_duration=True,
                  package_context=None):
    """Resolve retail, money debit and quota debit once, before a panel write."""
    if package is not None:
        volume_gb, days = package.volume or 0, package.days or 0
        unlimited = volume_gb == 0
    volume_gb = int(volume_gb) if volume_gb == int(volume_gb) else volume_gb
    days = int(days) if days == int(days) else days
    reseller_id = reseller.id if reseller else None
    if package_context is None:
        contract = db.session.get(ResellerContract, reseller_id) if reseller_id else None
        offer = catalog_offer(package, reseller_id) if package else None
        tiers = None
    else:
        contract, offers, tiers = package_context
        offer = offers.get(package.id)
    policy = contract.policy if contract else {}
    mode = policy.get('mode', 'legacy')
    tier = None
    if package:
        reference = int(package.price or 0)
        retail = offer.selling_price if offer and offer.selling_price is not None else reference
    elif not reseller:
        reference, _, _, tier = calculate_tariff_price(
            volume_gb, days, server_id=server_id, include_duration=include_duration)
        retail = reference
    else:
        reference = int(
            Decimal(str(volume_gb)) * get_config('cost_per_gb')
            + (Decimal(str(days)) * get_config('cost_per_day')
               if days else (get_config('cost_per_day_unlimited') if include_duration else 0))
        )
        retail = reference
        if 'retail_gb' in policy or 'retail_day' in policy:
            retail = int(Decimal(str(volume_gb)) * policy.get('retail_gb', 0)
                         + Decimal(str(days)) * policy.get('retail_day', 0))
    quota = 0
    if free:
        amount = 0
    elif not reseller:
        amount = reference
    elif mode == 'quota':
        if unlimited:
            raise ValueError('Unlimited volume cannot be charged to a traffic quota')
        quota = int((Decimal(str(volume_gb)) * 1024).to_integral_value(rounding=ROUND_CEILING))
        amount = 0
    elif offer and offer.wholesale_price is not None:
        amount = offer.wholesale_price
        mode = 'package_override'
    elif package and package.reseller_cost_mode == 'tariff':
        amount, _, _, tier = calculate_tariff_price(
            volume_gb, days, reseller_id, server_id, reseller, tiers=tiers)
        mode = 'tariff'
    elif package and (package.reseller_cost_mode or 'auto') != 'auto':
        amount = calculate_reseller_price(reseller, package=package, server_id=server_id, tiers=tiers)
        mode = package.reseller_cost_mode
    elif mode == 'fixed':
        amount = policy['fixed']
    elif mode == 'percent':
        base = reference
        if policy.get('basis') == 'net_sale':
            if sale_amount is None:
                raise ValueError('An approved customer sale is required for this revenue-share contract')
            base = sale_amount
        amount = _round_money(Decimal(base) * Decimal(str(policy['percent'])) / 100, policy.get('rounding', 0))
    elif mode == 'tier' or not package:
        amount, _, _, tier = calculate_tariff_price(
            volume_gb, days, reseller_id, server_id, reseller, include_duration=include_duration, tiers=tiers)
    else:
        amount = calculate_reseller_price(reseller, package=package, server_id=server_id, tiers=tiers)
    if not 0 <= amount <= 2147483647 or not 0 <= quota <= 2147483647:
        raise ValueError('Price or quota is outside the supported range')
    return {
        'package_id': package.id if package else None, 'package_name': package.name if package else 'Custom',
        'reseller_id': reseller_id, 'server_id': server_id, 'mode': mode,
        'retail': retail, 'reference_price': reference,
        'amount': amount, 'quota_mib': quota, 'volume_gb': volume_gb, 'days': days,
        'contract_version': contract.version if contract else None,
        'tier_id': tier.id if tier else None,
    }


def pricing_quote_revision(quote):
    from hashlib import sha256
    return sha256(json.dumps(quote, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()


def calculate_reseller_price(user, base_price=None, package=None, cost_type=None, server_id=None, *, tiers=None):
    """
    Calculate price for a reseller based on their settings.
    """
    if user.role != 'reseller':
        if package: return package.price
        return base_price if base_price is not None else 0

    # 1. Custom Plan Logic (Day/GB rates)
    if cost_type == 'day':
        if user.custom_cost_per_day is not None:
            return user.custom_cost_per_day
        discount = user.discount_percent or 0
        return int(base_price * (1 - discount / 100)) if base_price else 0
        
    if cost_type == 'gb':
        if user.custom_cost_per_gb is not None:
            return user.custom_cost_per_gb
        discount = user.discount_percent or 0
        return int(base_price * (1 - discount / 100)) if base_price else 0

    # 2. Package Logic
    if package:
        mode = package.reseller_cost_mode or 'auto'
        if mode == 'fixed':
            return int(package.reseller_price or 0)
        if mode == 'percent':
            amount = Decimal(package.price) * (1 - Decimal(str(package.reseller_discount_percent or 0)) / 100)
            step = int(package.reseller_rounding or 0)
            if step:
                amount = (amount / step).quantize(Decimal('1'), rounding=ROUND_HALF_UP) * step
            return int(amount)
        if mode == 'tariff':
            return calculate_tariff_price(package.volume, package.days, user.id, server_id, user, tiers=tiers)[0]
        tier = _get_applicable_price_tier(package.volume, package.days, user.id, server_id, tiers=tiers)
        if tier and (tier.reseller_cost_per_gb is not None or tier.reseller_cost_per_day is not None):
            return int((package.volume or 0) * (tier.reseller_cost_per_gb or 0)
                       + (package.days or 0) * (tier.reseller_cost_per_day or 0))
        if tier and user.id in _tier_assigned_reseller_ids(tier):
            return int((package.volume or 0) * (tier.cost_per_gb or 0)
                       + (package.days or 0) * (tier.cost_per_day or 0))
        if user.custom_cost_per_gb is not None or user.custom_cost_per_day is not None:
            return int((package.volume or 0) * (user.custom_cost_per_gb or 0)
                       + (package.days or 0) * (user.custom_cost_per_day or 0))
        # Preserve the legacy automatic policy; explicit fixed mode also allows zero.
        if package.reseller_price is not None and package.reseller_price > 0:
            return package.reseller_price
            
        # Priority 2: Discount on Standard Price
        discount = user.discount_percent or 0
        return int(package.price * (1 - discount / 100))

    return base_price if base_price is not None else 0

def _build_sub_page_packages(owner, server_id=None) -> list[dict]:
    """Packages to surface on a customer's subscription page, based on the
    account OWNER. Only packages flagged show_on_sub are eligible.

    - Reseller-owned account: global + packages assigned to that reseller +
      the reseller's own packages, each at its customer selling price.
      Legacy empty lists inherit publication defaults. Explicit selections
      (including none) override those defaults.
    - No reseller (system/admin-managed): published global and admin-created
      personal packages, at the standard price.
    """
    try:
        pkgs = Package.query.filter_by(enabled=True).order_by(Package.display_order, Package.id).all()
    except Exception:
        logger.exception("Failed to load subscription-page packages")
        raise

    reseller_id = owner.id if owner and owner.role == 'reseller' else None
    shown_ids = reseller_sub_package_ids(owner) if reseller_id else None
    offers = {row.package_id: row for row in ResellerOffer.query.filter_by(reseller_id=reseller_id)} if reseller_id else {}

    out = []
    for p in pkgs:
        offer = offers.get(p.id)
        if not customer_package_visible(p, reseller_id, offer=offer, selection=shown_ids):
            continue
        price = offer.selling_price if offer and offer.selling_price is not None else p.price
        out.append({
            'id': p.id,
            'name': p.name,
            'days': int(p.days or 0),
            'volume': int(p.volume or 0),
            'price': int(price or 0),
        })
    return out


def _select_subscription_package(packages: list[dict], daily_gb: float,
                                 safety_margin: float) -> tuple[dict | None, dict | None, float]:
    """Pick a best-fit package and an optional peace-of-mind alternative.

    Candidate generation keeps monthly/unlimited-duration offers. Scoring favors
    low excess volume, a duration close to 31 days, and then price. Unlimited
    volume is a fallback only when no finite package can cover the forecast.
    """
    candidates = []
    for package in packages or []:
        try:
            days = int(package.get('days') or 0)
            volume = int(package.get('volume') or 0)
            price = max(0, int(package.get('price') or 0))
        except (TypeError, ValueError):
            continue
        if days not in (0,) and days < 28:
            continue
        horizon_days = days if days > 0 else 31
        required_gb = max(0.0, float(daily_gb)) * horizon_days
        buffered_gb = required_gb * (1.0 + safety_margin)
        candidates.append((package, days, volume, price, required_gb, buffered_gb))

    if not candidates:
        return None, None, 0.0

    # Eligibility follows the user's point forecast. The uncertainty buffer is
    # diagnostic only; using it as a hard threshold silently upsells a 9.4 GB
    # forecast from a 10 GB package to 20 GB.
    # A tiny tolerance prevents elapsed-time floating point noise from turning
    # an exact 10.00 GB forecast into 10.0000001 and incorrectly upselling 20 GB.
    fit_tolerance_gb = 0.01
    finite_fits = [
        item for item in candidates
        if item[2] > 0 and item[2] + fit_tolerance_gb >= item[4]
    ]
    pool = finite_fits or [item for item in candidates if item[2] == 0]

    def _choose(candidate_pool, requirement_index):
        prices = [item[3] for item in candidate_pool]
        lo_price, hi_price = min(prices), max(prices)

        def _score(item):
            _package, days, volume, price, required, buffered = item
            target = required if requirement_index == 4 else buffered
            if volume == 0:
                excess = 1.25  # unlimited is useful, but only after finite fits fail
            else:
                excess = max(0.0, (volume - target) / max(target, 1.0))
            duration_penalty = abs((days if days > 0 else 31) - 31) / 31.0
            price_penalty = ((price - lo_price) / (hi_price - lo_price)) if hi_price > lo_price else 0.0
            return excess + (0.20 * duration_penalty) + (0.04 * price_penalty), price

        return min(candidate_pool, key=_score)

    if pool:
        selected = _choose(pool, 4)
    else:
        # A forecast above the largest finite package must still produce useful
        # guidance. Pick the highest-capacity offer (then the closest duration
        # and lowest price) and let the caller label it as capacity-limited.
        # Previously this branch returned None and silently removed the entire
        # recommendation for the users who consume the most.
        selected = min(
            (item for item in candidates if item[2] > 0),
            key=lambda item: (-item[2], abs((item[1] or 31) - 31), item[3]),
        )

    buffered_fits = [
        item for item in candidates
        if item[2] > 0 and item[2] + fit_tolerance_gb >= item[5]
    ]
    comfort_pool = buffered_fits or [item for item in candidates if item[2] == 0]
    comfort = _choose(comfort_pool, 5) if comfort_pool else None
    if comfort and comfort[0].get('id') == selected[0].get('id'):
        comfort = None

    return selected[0], (comfort[0] if comfort else None), selected[5]


def _live_subscription_usage(server_id: int, sub_id: str) -> dict:
    """Return the newest in-memory panel counter for one subscription.

    This keeps every recommendation consumer (subscription page, templates and
    automations) on the same resilient path instead of requiring each caller to
    remember to supply live data. V3 may repeat one client across inbounds, so
    the highest counter is the canonical observation.
    """
    wanted_sid = int(server_id)
    wanted_sub = str(sub_id or '').strip()
    best = None
    for inbound in GLOBAL_SERVER_DATA.get('inbounds') or []:
        try:
            if int(inbound.get('server_id')) != wanted_sid:
                continue
        except (TypeError, ValueError):
            continue
        for client in inbound.get('clients') or []:
            client_sub = str(client.get('subId') or client.get('id') or '').strip()
            if client_sub != wanted_sub:
                continue
            try:
                total = max(0, int(client.get('up') or 0)) + max(0, int(client.get('down') or 0))
                limit = max(0, int(client.get('totalGB') or 0))
            except (TypeError, ValueError):
                continue
            try:
                expiry = int(client.get('expiryTimestamp') or client.get('expiryTime') or 0)
            except (TypeError, ValueError):
                expiry = 0
            candidate = {
                'total_bytes': total,
                'volume_limit_bytes': limit,
                'expiry_ts_ms': expiry,
                'observed_at': datetime.utcnow(),
            }
            if best is None or total > best['total_bytes']:
                best = candidate
    return best or {}


def _build_subscription_package_recommendation(server_id: int, sub_id: str,
                                               packages: list[dict], *,
                                               terminal: bool = False,
                                               live_usage: dict | None = None) -> dict | None:
    """Dispatch between usage-fit-v5 and the v4 fallback (RFP sections 54-57).

    ``EVE_USAGE_RECOMMENDATION_V5`` (or the ``usage_recommendation_v5`` system setting)
    selects off / shadow / on. Shadow computes v5 beside v4, logs the comparison without
    PII, and still answers with v4, so the model can be validated on production traffic
    before it decides anything. When v5 has nothing to recommend (no usage evidence at all)
    the v4 path answers, which keeps the "zero usage" policy in one place.
    """
    from panel.services.usage_intelligence.recommendation import (
        build_recommendation_v5, recommendation_mode,
    )
    mode = recommendation_mode()
    if mode == 'on':
        try:
            result = build_recommendation_v5(
                server_id, sub_id, packages, live_usage=live_usage, terminal=terminal)
        except Exception as exc:
            from app import app  # deferred: Flask instance lives in app.py
            app.logger.warning('usage-fit-v5 failed; falling back to v4: %s', exc)
            try:
                from panel.services.usage_intelligence.observability import observe
                observe(server_id=server_id, account=sub_id, error=exc)
            except Exception:
                pass
            result = None
        if result is not None:
            return result
        return _build_recommendation_v4(
            server_id, sub_id, packages, terminal=terminal, live_usage=live_usage)

    v4 = _build_recommendation_v4(
        server_id, sub_id, packages, terminal=terminal, live_usage=live_usage)
    if mode == 'shadow':
        _shadow_compare_v5(server_id, sub_id, packages, v4,
                           live_usage=live_usage, terminal=terminal)
    return v4


def _shadow_compare_v5(server_id, sub_id, packages, v4, *, live_usage=None,
                       terminal=False):
    """Log the v4/v5 difference for validation, without PII and without raising."""
    try:
        from app import app  # deferred: Flask instance lives in app.py
        from panel.services.usage_intelligence.recommendation import (
            build_recommendation_v5,
        )
        v5 = build_recommendation_v5(
            server_id, sub_id, packages, live_usage=live_usage, terminal=terminal)
    except Exception as exc:
        try:
            from app import app
            app.logger.warning('usage-fit-v5 shadow evaluation failed: %s', exc)
        except Exception:
            pass
        return None
    try:
        from panel.services.usage_intelligence.shadow import record_shadow_comparison
        record_shadow_comparison(server_id, sub_id, v4, v5)
    except Exception:
        pass
    return v5


def _build_recommendation_v4(server_id: int, sub_id: str,
                             packages: list[dict], *,
                             terminal: bool = False,
                             live_usage: dict | None = None) -> dict | None:
    """Build an explainable, uncertainty-aware 31-day usage recommendation.

    Daily deltas from the last 31 days are the authoritative rate evidence.
    Renewal/reset events are intentionally not used as a divisor because panel
    versions can reset only one counter (or switch the canonical inbound),
    producing a false short cycle. ``live_usage`` only closes the gap after the
    latest collector state; it never replaces already-accounted daily deltas.
    """
    if not packages:
        return None

    now = datetime.utcnow()
    cutoff = now - timedelta(days=31)
    try:
        rows_31d = (UsageDaily.query
                    .filter_by(server_id=int(server_id), sub_id=str(sub_id))
                    .filter(UsageDaily.last_observed_at >= cutoff)
                    .order_by(UsageDaily.usage_date.asc())
                    .all())
        state = UsageCounterState.query.filter_by(server_id=int(server_id), sub_id=str(sub_id)).first()
    except Exception as exc:
        # Recommendation is customer-facing and must survive a delayed/partial
        # rollup migration after an update. Degrade to the live panel counter;
        # the background worker can repair history independently.
        from app import app  # deferred: Flask instance lives in app.py (circular at module level)
        app.logger.warning('Recommendation history unavailable; using live counter: %s', exc)
        rows_31d, state = [], None

    live_usage = live_usage or _live_subscription_usage(server_id, sub_id)
    try:
        live_total = max(0, int(live_usage.get('total_bytes') or 0))
    except (TypeError, ValueError):
        live_total = 0
    live_observed_at = live_usage.get('observed_at')
    if not isinstance(live_observed_at, datetime):
        live_observed_at = now

    def _evidence(candidate_rows):
        total = 0
        samples = 0
        active_rows = []
        for usage_row in candidate_rows:
            delta = (max(0, int(usage_row.upload_bytes or 0))
                     + max(0, int(usage_row.download_bytes or 0)))
            total += delta
            samples += max(0, int(usage_row.sample_count or 0))
            if delta > 0:
                active_rows.append(usage_row)
        return total, samples, active_rows

    full_total, full_samples, full_active = _evidence(rows_31d)

    # Infer a cycle anchor even when the hourly collector first sees an account
    # after it has already consumed traffic. A matching visible package gives us
    # the configured duration; otherwise the 31-day window is the conservative
    # fallback. This is evidence for elapsed time only—the live panel counter is
    # still the source of consumed bytes.
    inferred_live_start = None
    try:
        expiry_ms = int(live_usage.get('expiry_ts_ms') or 0)
        limit_bytes = max(0, int(live_usage.get('volume_limit_bytes') or 0))
        if expiry_ms > 0 and limit_bytes > 0:
            limit_gb = limit_bytes / float(1024 ** 3)
            matching_days = [
                int(package.get('days') or 0)
                for package in packages
                if int(package.get('days') or 0) > 0
                and int(package.get('volume') or 0) > 0
                and abs(float(package.get('volume') or 0) - limit_gb) <= 0.25
            ]
            if matching_days:
                inferred_live_start = (
                    datetime.utcfromtimestamp(expiry_ms / 1000.0)
                    - timedelta(days=min(matching_days, key=lambda days: abs(days - 31)))
                )
    except (TypeError, ValueError, OverflowError, OSError):
        inferred_live_start = None

    # The collector state is the exact overlap boundary between compact daily
    # deltas and the request-time counter. Add only traffic observed since that
    # state. When the counter decreased, a reset occurred after the last sample
    # and the new counter itself is the untracked increment.
    live_increment = 0
    if live_total > 0 and state is not None:
        state_total = max(0, int(state.total_bytes or 0))
        live_increment = (live_total - state_total
                          if live_total >= state_total else live_total)

    if full_total > 0:
        rows = rows_31d
        total_bytes = full_total + max(0, live_increment)
        total_samples, meaningful_rows = full_samples, full_active
        source = 'last_31_days'
    else:
        # Before the first rollup exists there is no overlap boundary. Preserve
        # the conservative live-only fallback instead of hiding a recommendation.
        rows = []
        total_bytes = live_total
        total_samples, meaningful_rows = 0, []
        source = 'live_counter'

    # Any real traffic is enough to calculate a recommendation. Zero usage is
    # the only intentional no-recommendation outcome.
    if total_bytes <= 0:
        return None

    if rows:
        # Daily buckets are calendar evidence. Inclusive span is stable across
        # partial first/last days and naturally includes zero-use days/gaps.
        usage_dates = sorted({row.usage_date for row in rows})
        basis_days = min(31.0, max(1.0, float((usage_dates[-1] - usage_dates[0]).days + 1)))
    else:
        anchor = max(cutoff, inferred_live_start or cutoff)
        end_at = min(live_observed_at or now, now)
        basis_days = min(31.0, max(1.0, (end_at - anchor).total_seconds() / 86400.0))
    average_daily_gb = (total_bytes / float(1024 ** 3)) / basis_days
    if average_daily_gb <= 0:
        return None

    covered_dates = len({row.usage_date for row in rows})
    if live_total > 0:
        covered_dates = max(1, covered_dates)
    if basis_days >= 14 and covered_dates >= 10:
        confidence, safety_margin = 'high', 0.10
    elif basis_days >= 5 and covered_dates >= 4:
        confidence, safety_margin = 'medium', 0.15
    else:
        confidence, safety_margin = 'early', 0.20

    selected, comfort, buffered_requirement = _select_subscription_package(
        packages, average_daily_gb, safety_margin,
    )
    if not selected:
        return None

    projected_31d_gb = average_daily_gb * 31.0
    selected_volume = int(selected.get('volume') or 0)
    capacity_limited = bool(selected_volume > 0 and selected_volume + 0.01 < projected_31d_gb)
    return {
        'model_version': 'usage-fit-v4',
        'package_id': int(selected.get('id')),
        'package_name': str(selected.get('name') or ''),
        'package_volume': int(selected.get('volume') or 0),
        'package_days': int(selected.get('days') or 0),
        'package_price': int(selected.get('price') or 0),
        'comfort_package_id': int(comfort.get('id')) if comfort else None,
        'comfort_package_name': str(comfort.get('name') or '') if comfort else '',
        'comfort_package_volume': int(comfort.get('volume') or 0) if comfort else 0,
        'comfort_package_days': int(comfort.get('days') or 0) if comfort else 0,
        'comfort_package_price': int(comfort.get('price') or 0) if comfort else 0,
        'average_daily_gb': round(average_daily_gb, 2),
        'projected_31d_gb': round(projected_31d_gb, 1),
        'buffered_requirement_gb': round(buffered_requirement, 1),
        'basis_days': round(basis_days, 1),
        'covered_days': covered_dates,
        'confidence': confidence,
        # v5 exposes confidence as {data, behavior_stability}; this label keeps existing
        # templates working during the transition (RFP section 25).
        'confidence_label': confidence,
        'safety_margin_percent': int(round(safety_margin * 100)),
        'source': source,
        'forecast_basis': ('rolling_history' if source == 'last_31_days'
                           else 'live_fallback'),
        'fast_cycle': bool(source == 'live_counter' and terminal and basis_days <= 7),
        'capacity_limited': capacity_limited,
        'capacity_shortfall_gb': round(max(0.0, projected_31d_gb - selected_volume), 1) if capacity_limited else 0,
    }


RECOMMENDATION_TEMPLATE_TOKENS = (
    '{if_recommendation}', '{recommended_package}', '{recommended_volume}',
    '{recommended_days}', '{recommended_price}', '{recommended_daily_usage}',
    '{recommended_31d_usage}', '{if_comfort_recommendation}',
    '{comfort_package}', '{comfort_volume}', '{comfort_days}', '{comfort_price}',
)


def _template_wants_recommendation(template: str | None) -> bool:
    raw = str(template or '')
    return any(token in raw for token in RECOMMENDATION_TEMPLATE_TOKENS)


def _empty_recommendation_template_vars() -> dict:
    return {
        'recommendation': '', 'recommendation_given': False,
        'recommended_package': '', 'recommended_volume': '',
        'recommended_days': '', 'recommended_price': '',
        'recommended_daily_usage': '', 'recommended_31d_usage': '',
        'recommended_package_id': None,
        'comfort_recommendation': '', 'comfort_recommendation_given': False,
        'comfort_package': '', 'comfort_volume': '',
        'comfort_days': '', 'comfort_price': '',
    }


def _recommendation_template_vars(server_id, sub_id: str, email: str = '', *,
                                  terminal: bool = False) -> dict:
    """Return safe template variables backed by the subscription recommender.

    Missing/insufficient usage history is represented by false conditional flags,
    so `{if_recommendation}...{/if_recommendation}` disappears cleanly.
    """
    values = _empty_recommendation_template_vars()
    try:
        sid = int(server_id)
        account_sub_id = str(sub_id or '').strip()
        if not account_sub_id:
            return values

        owner = None
        email_l = str(email or '').strip().lower()
        if email_l:
            reseller_id = pricing_owner(sid, email=email_l)
            owner = db.session.get(Admin, reseller_id) if reseller_id else None

        recommendation = _build_subscription_package_recommendation(
            sid, account_sub_id, _build_sub_page_packages(owner, server_id=sid), terminal=terminal,
        )
        if not recommendation:
            return values

        def _volume(value):
            amount = int(value or 0)
            return 'Unlimited' if amount == 0 else str(amount)

        def _days(value):
            amount = int(value or 0)
            return 'Unlimited' if amount == 0 else str(amount)

        values.update({
            'recommendation': recommendation.get('package_name') or '',
            'recommendation_given': True,
            'recommended_package': recommendation.get('package_name') or '',
            'recommended_volume': _volume(recommendation.get('package_volume')),
            'recommended_days': _days(recommendation.get('package_days')),
            'recommended_price': f"{int(recommendation.get('package_price') or 0):,}",
            'recommended_daily_usage': str(recommendation.get('average_daily_gb') or ''),
            'recommended_31d_usage': str(recommendation.get('projected_31d_gb') or ''),
            'recommended_package_id': recommendation.get('package_id'),
        })
        if recommendation.get('comfort_package_id'):
            values.update({
                'comfort_recommendation': recommendation.get('comfort_package_name') or '',
                'comfort_recommendation_given': True,
                'comfort_package': recommendation.get('comfort_package_name') or '',
                'comfort_volume': _volume(recommendation.get('comfort_package_volume')),
                'comfort_days': _days(recommendation.get('comfort_package_days')),
                'comfort_price': f"{int(recommendation.get('comfort_package_price') or 0):,}",
            })
        return values
    except Exception:
        from app import app  # deferred: Flask instance lives in app.py (circular at module level)
        app.logger.exception('Failed to build package recommendation template variables')
        return values


def get_config(key, default=0):
    conf = db.session.get(SystemConfig, key)
    try:
        return int(conf.value) if conf else default
    except (TypeError, ValueError):
        return default

def log_transaction(user_id, amount, type, desc, server_id=None, card_id=None, sender_card=None, category='usage', client_email=None, package_name=None, volume_gb=None, days=None):
    trans = Transaction(
        admin_id=user_id,
        amount=amount,
        type=type,
        description=desc,
        server_id=server_id,
        card_id=card_id,
        sender_card=sender_card,
        category=category,
        client_email=client_email,
        package_name=package_name,
        volume_gb=volume_gb,
        days=days
    )
    db.session.add(trans)
    return trans

def inject_wallet_credit():
    # Deferred: timezone/calendar/lang helpers live in app.py (circular at module level).
    from app import (
        DEFAULT_APP_TIMEZONE, DEFAULT_APP_CALENDAR,
        _get_app_timezone_name, _get_app_calendar_name, _get_panel_ui_lang,
    )
    wallet_credit = 0
    app_timezone = DEFAULT_APP_TIMEZONE
    app_calendar = DEFAULT_APP_CALENDAR
    panel_lang = 'en'
    admin_id = session.get('admin_id')
    if admin_id:
        user = db.session.get(Admin, admin_id)
        if user:
            wallet_credit = user.credit or 0
    try:
        app_timezone = _get_app_timezone_name()
    except Exception:
        app_timezone = DEFAULT_APP_TIMEZONE

    try:
        app_calendar = _get_app_calendar_name()
    except Exception:
        app_calendar = DEFAULT_APP_CALENDAR

    try:
        panel_lang = _get_panel_ui_lang()
    except Exception:
        panel_lang = 'en'

    return {
        "wallet_credit": wallet_credit,
        "app_timezone": app_timezone,
        "app_calendar": app_calendar,
        "panel_lang": panel_lang,
        "panel_dir": ('rtl' if panel_lang == 'fa' else 'ltr'),
    }
