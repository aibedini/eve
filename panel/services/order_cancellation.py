"""Cancel Telegram orders and refund the debit recorded for that exact order."""
from datetime import datetime
from functools import wraps

from panel.core.advisory_lock import resource_lock
from panel.extensions import db
from panel.models import ClientOperation, CustomerTransaction, WalletLedger
from panel.services.wallet import apply_balance_delta


def order_lock(kind, order_id):
    return resource_lock(f'telegram-order:{kind}:{order_id}')


def order_operation(kind, order_id):
    prefix = 'telegram-renew' if kind == 'renewal' else 'telegram-purchase'
    return ClientOperation.query.filter_by(idempotency_key=f'{prefix}:{order_id}').first()


def order_refund_amount(row, kind):
    entry = WalletLedger.query.filter_by(idempotency_key=f'{kind}:{row.id}:refund').first()
    return entry.amount if entry else 0


def refund_order_wallet(row, kind):
    debit = WalletLedger.query.filter_by(
        idempotency_key=f'{kind}:{row.id}:debit', account_type='customer', owner_id=row.customer_id,
    ).first()
    if debit:
        amount = -debit.amount
    elif row.payment_method == 'wallet':
        legacy = CustomerTransaction.query.filter_by(
            customer_id=row.customer_id, request_ref=f'{kind}:{row.id}', type=kind,
        ).filter(CustomerTransaction.amount < 0).limit(2).all()
        amount = -legacy[0].amount if len(legacy) == 1 else 0
    else:
        amount = 0
    if amount <= 0:
        return 0
    applied, reason = apply_balance_delta(
        'customer', row.customer_id, amount, entry_type='refund', reference_type=kind,
        reference_id=row.id, idempotency_key=f'{kind}:{row.id}:refund',
        transaction_row=CustomerTransaction(
            customer_id=row.customer_id, type='refund', amount=amount, request_ref=f'{kind}:{row.id}',
        ),
    )
    if not applied and reason != 'duplicate':
        raise RuntimeError('Could not refund the original wallet debit')
    return amount if applied else 0


def cancel_pending_order(row, kind, *, status='cancelled', admin_id=None):
    with order_lock(kind, row.id) as locked:
        if not locked:
            return False
        db.session.refresh(row)
        if row.status == status:
            return True
        operation = order_operation(kind, row.id)
        cancellable = row.status == 'pending' or (kind == 'purchase' and status == 'cancelled' and row.status == 'approved')
        if not cancellable or (operation and operation.state != 'failed'):
            return False
        claimed = type(row).query.filter_by(id=row.id, status=row.status).update(
            dict(status=status, reviewed_at=datetime.utcnow(), reviewed_by_admin_id=admin_id),
            synchronize_session=False,
        )
        if not claimed:
            db.session.rollback()
            return False
        refund_order_wallet(row, kind)
        db.session.commit()
        return True


def serialize_order_execution(kind):
    def decorate(execute):
        @wraps(execute)
        def guarded(row, *args, **kwargs):
            with order_lock(kind, row.id) as locked:
                if not locked:
                    return False, 'This order is already being processed.'
                db.session.flush()
                db.session.refresh(row)
                if row.status not in ('pending', 'approved'):
                    return False, 'This order is already closed.'
                success, result = execute(row, *args, **kwargs)
                if success:
                    row.status = 'completed'
                    db.session.flush()
                return success, result
        return guarded
    return decorate


def revoke_completed_order(row, kind, actor=None):
    from panel.services.client_reversal import reverse_client_operation

    with order_lock(kind, row.id) as locked:
        if not locked:
            return False, 'This order is already being processed.'
        db.session.refresh(row)
        if row.status == 'revoked':
            return True, None
        if row.status != 'completed':
            return False, 'This order has not been completed.'
        operation = order_operation(kind, row.id)
        if actor is None and operation:
            actor = operation.admin
            if not actor or not actor.enabled:
                return False, 'The order needs manual review.'
        return reverse_client_operation(operation, actor, order=row, kind=kind)
