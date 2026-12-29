"""Atomic payouts for already accrued merchant order lines."""
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import MODEL_BY_TABLE
from ..models.domain import Order, OrderItem
from .audit_trail import add_audit_log
from .financial_calculator import confirmed_order_payment_totals, money, store_payment_status


def _uuid(value) -> UUID:
    try:
        return UUID(str(value))
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, "invalid_partner_settlement_reference") from exc


async def pay_partner(session: AsyncSession, body: dict, actor_id: UUID):
    """Lock orders before their settlements, matching the accrual/reversal path."""
    partner_id = _uuid(body.get("partner_id") or body.get("partnerId"))
    requested = body.get("orders_settled")
    if not isinstance(requested, list) or not requested or len(requested) > 500:
        raise HTTPException(422, "partner_settlement_required")
    ids = {_uuid(value) for value in requested}
    if len(ids) != len(requested):
        raise HTTPException(422, "duplicate_partner_settlement")
    try:
        amount = Decimal(str(body.get("amount")))
        if not amount.is_finite() or amount <= 0 or amount != money(amount):
            raise HTTPException(422, "invalid_money_amount")
    except InvalidOperation as exc:
        raise HTTPException(422, "invalid_money_amount") from exc

    model = MODEL_BY_TABLE["partner_settlements"]
    filters = (model.id.in_(ids), model.deleted_at.is_(None), model.partner_id == partner_id)
    links = (await session.execute(
        select(model.id, model.extra_data["order_id"].astext).where(*filters)
    )).all()
    if len(links) != len(ids):
        raise HTTPException(422, "partner_settlement_mismatch")
    order_ids = {_uuid(key) for _, key in links}
    if len(order_ids) != len(ids):
        raise HTTPException(409, "duplicate_partner_order")
    orders = (await session.execute(
        select(Order).where(Order.id.in_(order_ids), Order.deleted_at.is_(None))
        .order_by(Order.id).with_for_update().execution_options(populate_existing=True)
    )).scalars().all()
    rows = (await session.execute(
        select(model).where(*filters).order_by(model.id).with_for_update()
        .execution_options(populate_existing=True)
    )).scalars().all()
    if len(orders) != len(order_ids) or {row.id: (row.extra_data or {}).get("order_id") for row in rows} != dict(links):
        raise HTTPException(409, "partner_settlement_changed")
    if any(row.status not in {"pending", "unpaid"} for row in rows):
        raise HTTPException(409, "partner_settlement_not_pending")
    if any(not row.amount or row.amount <= 0 for row in rows) or sum(row.amount for row in rows) != amount:
        raise HTTPException(422, "partner_settlement_amount_mismatch")
    paid = await confirmed_order_payment_totals(session, list(order_ids))
    owned = set((await session.execute(
        select(OrderItem.order_id).where(OrderItem.order_id.in_(order_ids), OrderItem.partner_id == partner_id)
    )).scalars())
    currency = str(body.get("currency_code") or "YER").strip().upper()
    for order in orders:
        if (order.id not in owned or order.status not in {"delivered", "completed"}
                or store_payment_status(order.total, paid.get(order.id), order.payment_status) != "paid"):
            raise HTTPException(409, "partner_order_not_payable")
        if (order.currency_code or "YER").upper() != currency:
            raise HTTPException(422, "partner_settlement_currency_mismatch")
    if any(str(row.extra_data.get("currency_code") or "YER").upper() != currency for row in rows):
        raise HTTPException(422, "partner_settlement_currency_mismatch")
    # A legacy paid row for this merchant/order must be reconciled before paying again.
    already_paid = await session.scalar(select(model.id).where(
        model.partner_id == partner_id, model.deleted_at.is_(None),
        model.extra_data["order_id"].astext.in_([str(key) for key in order_ids]),
        model.status.in_(("paid", "completed", "approved", "confirmed")),
    ).limit(1))
    if already_paid:
        raise HTTPException(409, "partner_order_already_paid")

    # Some historical disbursements were stored without marking their accrual paid.
    # Check explicit references first. An unlinked payment of the same amount
    # made since the order needs human reconciliation, never a guessed link.
    prior = MODEL_BY_TABLE["partner_payments"]
    extra = prior.extra_data
    order_refs = [str(key) for key in order_ids]
    settlement_refs = [str(key) for key in ids]
    payment_exists = await session.scalar(select(prior.id).where(
        prior.partner_id == partner_id, prior.deleted_at.is_(None),
        prior.status.in_(("paid", "completed", "approved", "confirmed")),
        or_(
            prior.order_id.in_(order_ids),
            extra["order_id"].astext.in_(order_refs),
            extra["order_ids"].has_any(array(order_refs)),
            extra["orders_settled"].has_any(array(settlement_refs + order_refs)),
            and_(
                prior.order_id.is_(None),
                func.coalesce(extra["order_id"].astext, "") == "",
                func.coalesce(extra["order_ids"].astext, "[]") == "[]",
                func.coalesce(extra["orders_settled"].astext, "[]") == "[]",
                func.upper(func.coalesce(extra["currency_code"].astext, "YER")) == currency,
                prior.created_at >= min(order.created_at for order in orders),
                prior.amount.in_({amount, *(row.amount for row in rows)}),
            ),
        ),
    ).limit(1))
    if payment_exists:
        raise HTTPException(409, "partner_payment_reconciliation_required")

    voucher_id = uuid4()
    method = str(body.get("payment_method") or "cash").strip()
    description = str(body.get("description") or "تسوية مستحقات التاجر")
    beneficiary = str(body.get("partner_name") or "التاجر").strip()
    references = {
        "orders_settled": [str(row.id) for row in rows],
        "order_ids": [str(order.id) for order in orders],
        "order_numbers": [order.order_number for order in orders],
        "payment_method": method, "currency_code": currency, "notes": body.get("notes"),
        "created_by": str(actor_id),
    }
    payment = MODEL_BY_TABLE["partner_payments"](
        partner_id=partner_id, order_id=orders[0].id if len(orders) == 1 else None,
        status="paid", amount=amount,
        extra_data={**references, "partner_name": beneficiary, "description": description,
                    "voucher_id": str(voucher_id)},
    )
    session.add(payment)
    await session.flush()
    number = payment.extra_data["voucher_number"]
    issued = payment.created_at.isoformat()
    payment.extra_data = {**payment.extra_data, "payment_date": issued}
    for row in rows:
        row.status = "paid"
        row.extra_data = {**row.extra_data, "paid_at": issued, "payment_id": str(payment.id),
                          "voucher_id": str(voucher_id), "voucher_number": number}
    # The payment has already consumed a PV number. Persist its voucher with
    # that same number instead of triggering a second document allocation.
    vouchers = MODEL_BY_TABLE["financial_vouchers"].__table__
    await session.execute(vouchers.insert().values(
        id=voucher_id, user_id=actor_id, type="payment", status="paid", amount=amount,
        description=description, extra_data={
            **references, "voucher_type": "payment", "voucher_number": number, "issued_date": issued,
            "beneficiary_name": beneficiary, "reference_type": "partner_payment",
            "reference_id": str(payment.id), "partner_id": str(partner_id),
        },
    ))
    add_audit_log(
        session, user_id=actor_id, action="partner.settlement.paid",
        description=f"تسوية مستحقات التاجر بسند {number}",
        extra_data={"table_name": "partner_payments", "record_id": str(payment.id),
                    "order_ids": references["order_ids"], "partner_id": str(partner_id),
                    "settlement_ids": references["orders_settled"], "voucher_id": str(voucher_id),
                    "voucher_number": number, "amount": str(amount), "currency_code": currency},
    )
    await session.flush()
    return payment
