from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException
from sqlalchemy import func, literal_column, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import MODEL_BY_TABLE
from ..models.domain import Order, Product, ProductVariant
from ..repositories.resources import serialize_record


MONEY_SCALE = Decimal("0.01")


def money(value: Any) -> Decimal:
    try:
        amount = Decimal(str(value if value is not None else "0"))
    except Exception:
        raise HTTPException(status_code=400, detail="invalid_money_amount")
    if amount < 0:
        raise HTTPException(status_code=400, detail="negative_money_amount")
    return amount.quantize(MONEY_SCALE, rounding=ROUND_HALF_UP)


def money_or_zero(value: Any) -> Decimal:
    try:
        return money(value)
    except HTTPException:
        return Decimal("0.00")


def loyalty_points(value: Any) -> int:
    """Parse a customer loyalty balance or redemption request as whole points."""

    try:
        parsed = Decimal(str(value if value is not None else "0"))
    except Exception:
        raise HTTPException(status_code=400, detail="invalid_loyalty_points")
    if (
        not parsed.is_finite()
        or parsed < 0
        or parsed != parsed.to_integral_value(rounding=ROUND_FLOOR)
    ):
        raise HTTPException(status_code=400, detail="invalid_loyalty_points")
    return int(parsed)


LOCAL_PAYMENT_SUCCESS_STATUSES = ("confirmed", "approved", "paid", "completed")
LOYALTY_EARNING_ORDER_STATUSES = frozenset({"delivered", "completed"})


def _safe_local_product_url(value: Any) -> str | None:
    """Return only absolute HTTPS links without embedded credentials."""

    candidate = str(value or "").strip()
    if not candidate:
        return None
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return None
    return candidate


def _local_request_image_url(request_id: str, value: Any) -> str | None:
    """Turn a private file reference into the authenticated attachment route."""

    candidate = str(value or "").strip()
    if not candidate:
        return None
    if candidate.lower().startswith("file:"):
        asset_id = candidate.split(":", 1)[1].strip()
        try:
            uuid.UUID(asset_id)
        except (TypeError, ValueError):
            return None
        return f"/api/shopping/local/requests/{request_id}/attachments/{asset_id}"
    if candidate.startswith(("/uploads/", "/api/uploads/", "https://")):
        return candidate
    return None


@dataclass(frozen=True)
class LoyaltyProgramSettings:
    is_active: bool = True
    points_per_currency: int = 1000
    point_value_yer: int = 100
    min_redeem_points: int = 5
    max_redeem_percentage: int = 50


# Tier thresholds are part of the customer-facing loyalty contract.  The
# database stores the editable tier fields in ``extra_data`` when the
# compatibility schema is used, so the API must derive the active tier from
# the current point total instead of trusting a stale user row.
DEFAULT_LOYALTY_TIERS: tuple[dict[str, Any], ...] = (
    {
        "name": "برونزي",
        "name_en": "Bronze",
        "min_points": 0,
        "discount_percentage": 0,
        "benefits": ["ترحيب في برنامج الولاء", "إشعارات العروض الحصرية"],
        "color": "#CD7F32",
    },
    {
        "name": "فضي",
        "name_en": "Silver",
        "min_points": 500,
        "discount_percentage": 5,
        "benefits": ["خصم 5% على جميع المشتريات", "أولوية في إشعارات العروض"],
        "color": "#C0C0C0",
    },
    {
        "name": "ذهبي",
        "name_en": "Gold",
        "min_points": 2000,
        "discount_percentage": 10,
        "benefits": ["خصم 10% على جميع المشتريات", "شحن مجاني للطلبات المؤهلة"],
        "color": "#D4AF37",
    },
    {
        "name": "بلاتيني",
        "name_en": "Platinum",
        "min_points": 5000,
        "discount_percentage": 15,
        "benefits": ["خصم 15% عند الشراء", "دعم أسرع وهدايا موسمية"],
        "color": "#E5E4E2",
    },
)


def _loyalty_integer(value: Any, fallback: int = 0) -> int:
    try:
        return max(0, int(Decimal(str(value))))
    except (ArithmeticError, TypeError, ValueError):
        return fallback


def _loyalty_benefits(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if value is None:
        return []
    return [item.strip() for item in str(value).replace("،", ",").split(",") if item.strip()]


def normalize_loyalty_tier(row: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize a stored tier row for point-based selection."""

    name = str(row.get("name") or row.get("title") or "").strip()
    if not name:
        return None
    minimum = row.get("min_points", row.get("minPoints", row.get("amount", 0)))
    return {
        "id": str(row.get("id") or ""),
        "name": name,
        "name_en": str(row.get("name_en") or row.get("nameEn") or "").strip(),
        "min_points": _loyalty_integer(minimum),
        "discount_percentage": row.get("discount_percentage", row.get("discountPercentage", 0)) or 0,
        "benefits": _loyalty_benefits(row.get("benefits")),
        "color": str(row.get("color") or "").strip(),
    }


def loyalty_tier_for_points(
    tiers: list[dict[str, Any]],
    total_points: int,
) -> dict[str, Any]:
    """Return the highest eligible tier for the supplied point total."""

    eligible = [
        tier
        for tier in tiers
        if _loyalty_integer(tier.get("min_points")) <= max(0, total_points)
    ]
    if not eligible:
        return dict(DEFAULT_LOYALTY_TIERS[0])
    return max(eligible, key=lambda tier: _loyalty_integer(tier.get("min_points")))


def loyalty_next_tier_min_points(
    tiers: list[dict[str, Any]],
    total_points: int,
) -> int | None:
    """Return the next threshold, or ``None`` after the final tier."""

    upcoming = [
        _loyalty_integer(tier.get("min_points"))
        for tier in tiers
        if _loyalty_integer(tier.get("min_points")) > max(0, total_points)
    ]
    return min(upcoming) if upcoming else None


async def loyalty_tier_catalog(session: AsyncSession) -> list[dict[str, Any]]:
    """Load active tiers and fall back to the published default thresholds."""

    model = MODEL_BY_TABLE["loyalty_tiers"]
    result = await session.execute(
        select(model)
        .where(
            model.deleted_at.is_(None),
            model.is_active.is_(True),
            func.lower(model.status).in_(("active", "published", "enabled")),
        )
        .order_by(model.sort_order.asc(), model.created_at.asc())
        .limit(500)
    )
    tiers = [
        normalized
        for row in result.scalars()
        if (normalized := normalize_loyalty_tier(serialize_record(row))) is not None
    ]
    return sorted(tiers, key=lambda tier: _loyalty_integer(tier.get("min_points"))) or [
        dict(tier) for tier in DEFAULT_LOYALTY_TIERS
    ]


def _positive_whole_number(value: Any, fallback: int) -> int:
    try:
        parsed = int(Decimal(str(value)))
    except Exception:
        return fallback
    return parsed if parsed > 0 else fallback


async def loyalty_program_settings(session: AsyncSession) -> LoyaltyProgramSettings:
    """Load the published loyalty policy while retaining safe defaults."""

    model = MODEL_BY_TABLE["loyalty_settings"]
    row = (
        await session.execute(
            select(model)
            .where(model.deleted_at.is_(None), model.name == "default")
            .order_by(model.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return LoyaltyProgramSettings()

    data = dict(getattr(row, "extra_data", {}) or {})
    status = str(getattr(row, "status", "active") or "active").strip().lower()
    stored_active = data.get(
        "is_active",
        data.get("loyalty_active", getattr(row, "is_active", True)),
    )
    if isinstance(stored_active, str):
        active = stored_active.strip().lower() not in {"false", "0", "off", "inactive"}
    else:
        active = bool(stored_active)
    return LoyaltyProgramSettings(
        is_active=active and status in {"active", "enabled", "published"},
        points_per_currency=_positive_whole_number(
            data.get("points_per_currency", data.get("pointsPerCurrency")),
            1000,
        ),
        point_value_yer=_positive_whole_number(
            data.get("point_value_yer", data.get("pointValueYer")),
            100,
        ),
        min_redeem_points=_positive_whole_number(
            data.get("min_redeem_points", data.get("minRedeemPoints")),
            5,
        ),
        max_redeem_percentage=_positive_whole_number(
            data.get("max_redeem_percentage", data.get("maxRedeemPercentage")),
            50,
        ),
    )


async def award_loyalty_points_for_fulfilled_order(
    session: AsyncSession,
    order: Order,
) -> int:
    """Credit an eligible fulfilled order exactly once and return its points."""

    if str(order.status or "").strip().lower() not in LOYALTY_EARNING_ORDER_STATUSES:
        return 0
    settings = await loyalty_program_settings(session)
    if not settings.is_active:
        return 0

    transactions_model = MODEL_BY_TABLE["points_transactions"]
    existing = await session.execute(
        select(transactions_model.id)
        .where(
            transactions_model.order_id == order.id,
            transactions_model.deleted_at.is_(None),
            transactions_model.type == "earned",
        )
        .limit(1)
    )
    if existing.scalar_one_or_none() is not None:
        return 0

    subtotal = money_or_zero(order.subtotal)
    discount = money_or_zero(order.discount_total)
    eligible_amount = max(Decimal("0.00"), subtotal - discount)
    points = int(
        (eligible_amount / Decimal(settings.points_per_currency)).to_integral_value(
            rounding=ROUND_FLOOR,
        )
    )
    if points <= 0:
        return 0

    loyalty_model = MODEL_BY_TABLE["user_loyalty"]
    loyalty = (
        await session.execute(
            select(loyalty_model)
            .where(loyalty_model.user_id == order.user_id)
            .with_for_update()
            .limit(1)
        )
    ).scalar_one_or_none()
    if loyalty is None:
        loyalty = loyalty_model(
            user_id=order.user_id,
            status="active",
            balance=Decimal("0.00"),
            extra_data={},
        )
        session.add(loyalty)
        await session.flush()

    loyalty.balance = money_or_zero(loyalty.balance) + Decimal(points)
    session.add(
        transactions_model(
            user_id=order.user_id,
            order_id=order.id,
            type="earned",
            amount=Decimal(points),
            description=f"نقاط مكتسبة من الطلب {order.order_number}",
            extra_data={
                "points_per_currency": settings.points_per_currency,
                "eligible_amount": str(eligible_amount),
            },
        )
    )
    return points


async def reconcile_loyalty_for_user(
    session: AsyncSession,
    user_id: uuid.UUID,
) -> int:
    """Backfill missing points for previously fulfilled customer orders."""

    orders = (
        await session.execute(
            select(Order)
            .where(
                Order.user_id == user_id,
                Order.deleted_at.is_(None),
                Order.status.in_(tuple(LOYALTY_EARNING_ORDER_STATUSES)),
            )
            .order_by(Order.created_at)
            .with_for_update()
        )
    ).scalars()
    awarded = 0
    for order in orders:
        awarded += await award_loyalty_points_for_fulfilled_order(session, order)
    return awarded


def local_request_total(payload: dict[str, Any]) -> Decimal:
    """Return the customer-facing total for a local-shopping request."""

    for field in ("final_price", "estimated_price", "amount", "total"):
        value = money_or_zero(payload.get(field))
        if value > 0:
            return value
    return Decimal("0.00")


def store_payment_status(total: Any, paid: Any, existing_status: Any = None) -> str:
    """Use the store ledger, never a receipt's review state or a merchant subtotal."""
    status = str(existing_status or "").lower()
    if status in {"refunded", "partial_refund", "partially_refunded"}:
        return status
    total, paid = money(total), money(paid)
    if total > 0 and paid >= total:
        return "paid"
    if paid > 0:
        return "partial"
    return "rejected" if status == "rejected" else "pending"


def derive_local_payment_status(total: Any, paid: Any, existing_status: Any = None) -> str:
    """Map the confirmed local-payment ledger to the status shown to customers."""

    normalized_total = money_or_zero(total)
    normalized_paid = money_or_zero(paid)
    legacy_status = str(existing_status or "").strip().lower()
    if legacy_status in {"refunded", "partial_refund", "partially_refunded"}:
        return legacy_status
    # Some local payments are confirmed by an administrator and persisted on
    # the request itself without an order_payments ledger row. Preserve that
    # explicit source of truth so the list and detail views cannot disagree.
    if legacy_status in {"paid", "payment_approved", "approved", "completed"}:
        return "paid"
    if normalized_total > 0 and normalized_paid >= normalized_total:
        return "paid"
    if normalized_paid > 0:
        return "partial"
    if legacy_status in {"pending", "under_review", "manual_review"}:
        return "pending"
    return "unpaid"


async def serialize_local_shopping_requests(
    session: AsyncSession,
    requests: list[Any],
) -> list[dict[str, Any]]:
    """Serialize local requests with one stable customer-facing data contract."""

    payloads = [serialize_record(request) for request in requests]
    if not requests:
        return payloads

    for request, payload in zip(requests, payloads):
        request_id = str(request.id)
        raw_images = payload.get("image_urls")
        image_values = raw_images if isinstance(raw_images, list) else []
        normalized_images = [
            normalized
            for normalized in (_local_request_image_url(request_id, value) for value in image_values)
            if normalized
        ]
        payload["image_urls"] = normalized_images
        payload.setdefault("order_number", f"LS-{request_id[:8].upper()}")

        raw_items = payload.get("items")
        items = raw_items if isinstance(raw_items, list) else []
        if not items:
            items = [{}]
        request_description = payload.get("product_description") or payload.get("description") or "منتج التسوق المحلي"
        payload.setdefault("product_description", request_description)
        request_url = payload.get("product_url") or payload.get("url")
        normalized_items: list[dict[str, Any]] = []
        for index, raw_item in enumerate(items):
            item = dict(raw_item) if isinstance(raw_item, dict) else {}
            item_images = item.get("image_urls") if isinstance(item.get("image_urls"), list) else []
            item_image = item.get("product_image_url") or item.get("image_url") or (item_images[0] if item_images else None)
            item["product_name"] = (
                item.get("product_name")
                or item.get("product_description")
                or item.get("description")
                or request_description
            )
            item["product_image_url"] = _local_request_image_url(request_id, item_image) or (normalized_images[0] if normalized_images else None)
            raw_product_url = item.get("product_url") or item.get("url") or request_url
            safe_product_url = _safe_local_product_url(raw_product_url)
            if safe_product_url:
                item["product_url"] = safe_product_url
                item["product_url_is_safe"] = True
            else:
                item.pop("product_url", None)
                item["product_url_is_safe"] = False
                if raw_product_url:
                    item["unsafe_product_url"] = True
            item.setdefault("id", f"{request_id}-{index + 1}")
            item.setdefault("quantity", payload.get("quantity") or 1)
            normalized_items.append(item)
        payload["items"] = normalized_items
        request_raw_url = _safe_local_product_url(request_url)
        if request_raw_url:
            payload["product_url"] = request_raw_url
            payload["product_url_is_safe"] = True
        elif request_url:
            payload.pop("product_url", None)
            payload["product_url_is_safe"] = False

    request_ids = [str(request.id) for request in requests]
    payment_model = MODEL_BY_TABLE["order_payments"]
    # Inline the JSON key so PostgreSQL sees the same expression in SELECT,
    # WHERE, and GROUP BY. asyncpg otherwise binds each JSON accessor key
    # independently, which makes PostgreSQL reject the grouped query.
    local_request_id = payment_model.extra_data.op("->>")(literal_column("'local_request_id'"))
    result = await session.execute(
        select(
            local_request_id,
            func.coalesce(func.sum(payment_model.amount), 0),
        )
        .where(
            payment_model.deleted_at.is_(None),
            local_request_id.in_(request_ids),
            func.lower(payment_model.status).in_(LOCAL_PAYMENT_SUCCESS_STATUSES),
        )
        .group_by(local_request_id)
    )
    paid_by_request = {
        str(request_id): money_or_zero(amount)
        for request_id, amount in result.all()
        if request_id
    }

    for request, payload in zip(requests, payloads):
        total = local_request_total(payload)
        ledger_paid = paid_by_request.get(str(request.id), Decimal("0.00"))
        paid = max(ledger_paid, money_or_zero(payload.get("paid_amount")))
        payload["paid_amount"] = format(paid, "f")
        payload["remaining_balance"] = format(max(total - paid, Decimal("0.00")), "f")
        payload["payment_status"] = derive_local_payment_status(
            total,
            paid,
            payload.get("payment_status"),
        )
    return payloads


def request_hash(body: Any) -> str:
    payload = dict(body) if isinstance(body, dict) else {"body": body}
    payload.pop("idempotencyKey", None)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def advisory_xact_lock(session: AsyncSession, scope: str) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:scope)::bigint)"),
        {"scope": scope},
    )


@dataclass(frozen=True)
class CheckoutFinancials:
    subtotal: Decimal
    product_discount: Decimal
    coupon_discount: Decimal
    loyalty_discount: Decimal
    shipping_total: Decimal
    total: Decimal
    coupon_id: str | None
    shipping_source: str
    breakdown: dict[str, Any]
    membership_discount: Decimal = Decimal("0.00")

    @property
    def discount_total(self) -> Decimal:
        return money(self.product_discount + self.coupon_discount + self.loyalty_discount + self.membership_discount)


def unit_price(product: Product, variant: ProductVariant | None = None) -> Decimal:
    if variant is not None and variant.price is not None:
        return money(variant.price)
    return money(product.price)


def line_total(unit: Decimal, quantity: int) -> Decimal:
    if quantity <= 0:
        raise HTTPException(status_code=400, detail="invalid_quantity")
    return money(unit * Decimal(quantity))


async def _coupon_discount(
    session: AsyncSession,
    *,
    code: str | None,
    subtotal: Decimal,
    user_id: uuid.UUID,
    coupon_lines: list[tuple[Product, int, Decimal]] | None = None,
) -> tuple[Decimal, str | None, dict[str, Any]]:
    if not code:
        return Decimal("0.00"), None, {"source": "none"}
    coupon_model = MODEL_BY_TABLE["coupons"]
    usage_model = MODEL_BY_TABLE["coupon_usage"]
    result = await session.execute(
        select(coupon_model)
        .where(
            func.upper(coupon_model.code) == code.upper().strip(),
            coupon_model.is_active.is_(True),
            coupon_model.deleted_at.is_(None),
        )
        .with_for_update()
        .limit(1)
    )
    coupon = result.scalar_one_or_none()
    if coupon is None:
        raise HTTPException(status_code=404, detail="coupon_invalid")
    if coupon.expires_at and coupon.expires_at <= datetime.now(timezone.utc):
        raise HTTPException(status_code=404, detail="coupon_expired")
    extra = dict(coupon.extra_data or {})
    if extra.get("exclusive_user_id") and str(extra["exclusive_user_id"]) != str(user_id):
        raise HTTPException(status_code=409, detail="coupon_audience_not_eligible")
    valid_from_text = extra.get("valid_from")
    if valid_from_text:
        try:
            valid_from = datetime.fromisoformat(str(valid_from_text).replace("Z", "+00:00"))
            if valid_from.tzinfo is None:
                valid_from = valid_from.replace(tzinfo=timezone.utc)
            if valid_from.astimezone(timezone.utc) > datetime.now(timezone.utc):
                raise HTTPException(status_code=409, detail="coupon_not_started")
        except ValueError as error:
            raise HTTPException(status_code=409, detail="coupon_not_started") from error
    partner_id = str(extra.get("partner_id") or "").strip()
    scope = str(extra.get("scope") or "all").lower().strip()
    product_ids = {str(item) for item in extra.get("product_ids") or []}
    category_ids = {str(item) for item in extra.get("category_ids") or []}
    eligible_subtotal = subtotal
    if partner_id or scope in {"products", "categories"}:
        eligible_subtotal = Decimal("0.00")
        for product, quantity, unit in coupon_lines or []:
            if partner_id and str(product.partner_id or "") != partner_id:
                continue
            if scope == "products" and str(product.id) not in product_ids:
                continue
            if scope == "categories" and str(product.category_id or "") not in category_ids:
                continue
            eligible_subtotal += line_total(unit, quantity)
        eligible_subtotal = money(eligible_subtotal)
        if eligible_subtotal <= 0:
            raise HTTPException(status_code=409, detail="coupon_not_applicable")
    minimum_order = money_or_zero(extra.get("minimum_order_amount"))
    if minimum_order > 0 and eligible_subtotal < minimum_order:
        raise HTTPException(status_code=409, detail="coupon_minimum_not_met")
    usage_limit = int(extra.get("usage_limit") or extra.get("max_uses") or 0)
    if usage_limit > 0:
        used = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(usage_model)
                    .where(
                        usage_model.deleted_at.is_(None),
                        usage_model.extra_data["coupon_id"].astext == str(coupon.id),
                    )
                )
            ).scalar_one()
        )
        if used >= usage_limit:
            raise HTTPException(status_code=409, detail="coupon_usage_limit")
    per_user_limit = int(extra.get("per_user_limit") or 0)
    if per_user_limit > 0:
        user_used = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(usage_model)
                    .where(
                        usage_model.deleted_at.is_(None),
                        usage_model.user_id == user_id,
                        usage_model.extra_data["coupon_id"].astext == str(coupon.id),
                    )
                )
            ).scalar_one()
        )
        if user_used >= per_user_limit:
            raise HTTPException(status_code=409, detail="coupon_user_usage_limit")
    audience = str(extra.get("audience") or "all").lower().strip()
    if audience == "new_customers":
        prior_orders = int(
            (
                await session.execute(
                    select(func.count()).select_from(Order).where(
                        Order.user_id == user_id,
                        Order.deleted_at.is_(None),
                    )
                )
            ).scalar_one()
        )
        if prior_orders > 0:
            raise HTTPException(status_code=409, detail="coupon_audience_not_eligible")
    elif audience == "loyalty_members":
        loyalty_model = MODEL_BY_TABLE["user_loyalty"]
        loyalty = (
            await session.execute(
                select(loyalty_model).where(
                    loyalty_model.user_id == user_id,
                    loyalty_model.deleted_at.is_(None),
                ).limit(1)
            )
        ).scalar_one_or_none()
        if loyalty is None:
            raise HTTPException(status_code=409, detail="coupon_audience_not_eligible")
    discount_type = str(
        extra.get("discount_type")
        or extra.get("discountType")
        or extra.get("type")
        or "fixed"
    ).lower().strip()
    raw_value = extra.get("discount_value")
    if raw_value is None:
        raw_value = extra.get("discountValue")
    if raw_value is None:
        raw_value = coupon.amount
    # Compatibility records created before the normalized extra_data contract
    # may contain a zero placeholder while the real value is in amount.
    if discount_type != "free_shipping" and money_or_zero(raw_value) <= 0:
        raw_value = coupon.amount
    if discount_type in {"percentage", "percent"}:
        percentage = min(money(raw_value or 0), Decimal("100.00"))
        discount = money(eligible_subtotal * percentage / Decimal("100"))
    elif discount_type == "free_shipping":
        discount = Decimal("0.00")
    else:
        discount = min(money(raw_value or 0), eligible_subtotal)
    return discount, str(coupon.id), {
        "source": "coupon",
        "code": coupon.code,
        "coupon_id": str(coupon.id),
        "discount_type": discount_type,
        "discount_value": str(raw_value or 0),
        "eligible_subtotal": str(eligible_subtotal),
        "minimum_order_amount": str(minimum_order),
        "free_shipping": discount_type == "free_shipping",
    }


async def _loyalty_discount(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    requested_points: Any,
    eligible_amount: Decimal,
) -> tuple[Decimal, dict[str, Any]]:
    points = loyalty_points(requested_points)
    if points <= 0:
        return Decimal("0.00"), {"source": "none"}
    settings = await loyalty_program_settings(session)
    if not settings.is_active:
        raise HTTPException(status_code=409, detail="loyalty_program_inactive")
    loyalty_model = MODEL_BY_TABLE["user_loyalty"]
    result = await session.execute(
        select(loyalty_model).where(loyalty_model.user_id == user_id).with_for_update().limit(1)
    )
    loyalty = result.scalar_one_or_none()
    balance = int(money_or_zero(loyalty.balance if loyalty is not None else 0))
    if balance < points:
        raise HTTPException(status_code=409, detail="insufficient_loyalty_points")
    max_percentage = min(max(settings.max_redeem_percentage, 0), 100)
    max_discount = eligible_amount * Decimal(max_percentage) / Decimal("100")
    max_points_by_order = int(
        (max_discount / Decimal(settings.point_value_yer)).to_integral_value(
            rounding=ROUND_FLOOR,
        )
    )
    if points < settings.min_redeem_points:
        raise HTTPException(status_code=409, detail="loyalty_minimum_points")
    if points > max_points_by_order:
        raise HTTPException(status_code=409, detail="loyalty_points_exceed_order_limit")
    discount = min(
        Decimal(points) * Decimal(settings.point_value_yer),
        eligible_amount,
    )
    return money(discount), {
        "source": "user_loyalty",
        "points": str(points),
        "point_value_yer": settings.point_value_yer,
        "max_redeem_percentage": max_percentage,
        "balance_before": str(balance),
    }


async def _membership_discount(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    merchandise_total: Decimal,
    remaining_amount: Decimal,
) -> tuple[Decimal, dict[str, Any]]:
    settings = await loyalty_program_settings(session)
    if not settings.is_active:
        return Decimal("0.00"), {"source": "none"}
    loyalty_model = MODEL_BY_TABLE["user_loyalty"]
    loyalty = (
        await session.execute(
            select(loyalty_model).where(loyalty_model.user_id == user_id).with_for_update().limit(1)
        )
    ).scalar_one_or_none()
    balance = int(money_or_zero(loyalty.balance if loyalty is not None else 0))
    transactions_model = MODEL_BY_TABLE["points_transactions"]
    transactions = (
        await session.execute(
            select(transactions_model)
            .where(transactions_model.user_id == user_id, transactions_model.deleted_at.is_(None))
            .order_by(transactions_model.created_at.desc())
            .limit(100)
        )
    ).scalars()
    credited_types = {"earned", "opening_balance", "adjustment", "refund_reversal"}
    credited_points = sum(
        (max(Decimal("0"), Decimal(str(item.amount or 0)))
         for item in transactions if str(item.type or "").strip().lower() in credited_types),
        Decimal("0"),
    )
    total_points = max(balance, int(credited_points))
    tier = loyalty_tier_for_points(await loyalty_tier_catalog(session), total_points)
    percentage = min(money_or_zero(tier.get("discount_percentage")), Decimal("100.00"))
    discount = min(money(merchandise_total * percentage / Decimal("100")), remaining_amount)
    return money(discount), {
        "source": "loyalty_tier",
        "tier_id": tier.get("id") or None,
        "tier_name": tier["name"],
        "discount_percentage": str(percentage),
        "total_points": total_points,
        "eligible_subtotal": str(merchandise_total),
    }


async def _shipping_configuration(session: AsyncSession) -> dict[str, Any]:
    settings_model = MODEL_BY_TABLE.get("site_settings")
    if settings_model is None:
        return {}
    result = await session.execute(
        select(settings_model)
        .where(settings_model.name == "shipping_config", settings_model.deleted_at.is_(None))
        .limit(1)
    )
    row = result.scalar_one_or_none()
    extra = dict(getattr(row, "extra_data", {}) or {}) if row is not None else {}
    value = extra.get("setting_value")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            value = None
    return {**extra, **value} if isinstance(value, dict) else extra


def _zone_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(re.sub(r"[^\w]+", " ", value.casefold()).split())


def match_shipping_zone(zones, body: dict[str, Any]):
    """Prefer a city within the selected governorate over a region-wide rate."""
    address = body.get("shippingAddress") or body.get("shipping_address") or body.get("address")
    structured = address if isinstance(address, dict) else body
    city = _zone_text(structured.get("city"))
    governorate = _zone_text(structured.get("governorate"))
    free_text = f" {_zone_text(address)} "
    candidates = []
    for zone in zones:
        extra = zone.extra_data or {}
        region = _zone_text(extra.get("governorate") or zone.name)
        locality = _zone_text(extra.get("city"))
        aliases = {region, _zone_text(extra.get("name_en"))} - {""}
        if governorate and governorate not in aliases:
            continue
        if locality:
            if city and city != locality:
                continue
            if not city and f" {locality} " not in free_text:
                continue
            if not governorate and extra.get("governorate") and not city and f" {region} " not in free_text:
                continue
            rank = 2
        elif governorate or city in aliases or any(f" {name} " in free_text for name in aliases):
            rank = 1
        else:
            continue
        candidates.append((rank, len(locality or region), zone))
    return max(candidates, key=lambda item: item[:2])[2] if candidates else None


async def _shipping_total(
    session: AsyncSession,
    body: dict[str, Any],
    *,
    subtotal: Decimal | None = None,
) -> tuple[Decimal, str, dict[str, Any]]:
    config = await _shipping_configuration(session)
    threshold = money(config.get("free_shipping_threshold", 50000))
    enabled = config.get("enabled", config.get("free_shipping_enabled", True)) is not False
    qualifies = enabled and threshold > 0 and subtotal is not None and subtotal >= threshold
    policy = {
        "free_shipping_threshold": str(threshold) if enabled and threshold > 0 else None,
        "free_shipping": qualifies,
    }
    zones_model = MODEL_BY_TABLE["shipping_zones"]
    zone_id = body.get("shippingZoneId") or body.get("shipping_zone_id")
    if not zone_id and isinstance(body.get("shippingAddress"), dict):
        address = body["shippingAddress"]
        zone_id = address.get("shippingZoneId") or address.get("shipping_zone_id")
    if not zone_id and isinstance(body.get("shippingSelection"), dict):
        selection = body["shippingSelection"]
        zone_id = selection.get("shippingZoneId") or selection.get("shipping_zone_id")
    if not zone_id and any(body.get(key) for key in ("city", "governorate", "address", "shippingAddress", "shipping_address")):
        zones = (await session.scalars(
            select(zones_model)
            .where(zones_model.is_active.is_(True), zones_model.deleted_at.is_(None))
            .order_by(zones_model.sort_order, zones_model.id)
        )).all()
        matched = match_shipping_zone(zones, body)
        if matched is not None:
            zone_id = matched.id
    if zone_id:
        try:
            parsed_zone_id = uuid.UUID(str(zone_id))
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid_uuid:shippingZoneId")
        row = await session.get(zones_model, parsed_zone_id)
        if row is None or not row.is_active or row.deleted_at is not None:
            raise HTTPException(status_code=404, detail="shipping_zone_not_found")
        fee = Decimal("0.00") if qualifies else money(row.fee or 0)
        return fee, "shipping_zone", {"shipping_zone_id": str(row.id), **policy}
    # A customer must still be able to complete an order when the catalogue
    # has no governorate-specific zone yet. The web client displays the same
    # configured default fee in this case; keep the authoritative calculation
    # on the backend and record the source for later auditability.
    configured_fee = config.get("default_fee")
    default_fee = Decimal("0.00") if qualifies else money(5000 if configured_fee is None else configured_fee)
    return default_fee, "default_config", {"shipping_zone_id": None, **policy}


async def calculate_checkout_financials(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    subtotal: Decimal,
    body: dict[str, Any],
    product_discount: Decimal = Decimal("0.00"),
    coupon_lines: list[tuple[Product, int, Decimal]] | None = None,
    apply_free_shipping: bool = False,
    apply_membership_discount: bool = False,
) -> CheckoutFinancials:
    subtotal = money(subtotal)
    product_discount = min(money(product_discount), subtotal)
    merchandise_total = money(subtotal - product_discount)
    coupon_code = body.get("couponCode") or body.get("coupon_code")
    coupon_discount, coupon_id, coupon_meta = await _coupon_discount(
        session,
        code=str(coupon_code).strip() if coupon_code else None,
        subtotal=merchandise_total,
        user_id=user_id,
        coupon_lines=coupon_lines,
    )
    after_coupon = max(merchandise_total - coupon_discount, Decimal("0.00"))
    loyalty_discount, loyalty_meta = await _loyalty_discount(
        session,
        user_id=user_id,
        requested_points=(
            body.get("loyaltyPointsToRedeem")
            or body.get("loyaltyPointsRedeemed")
            or body.get("loyaltyPoints")
        ),
        eligible_amount=after_coupon,
    )
    membership_discount, membership_meta = Decimal("0.00"), {"source": "none"}
    if apply_membership_discount:
        membership_discount, membership_meta = await _membership_discount(
            session, user_id=user_id, merchandise_total=merchandise_total,
            remaining_amount=max(after_coupon - loyalty_discount, Decimal("0.00")),
        )
    shipping_total, shipping_source, shipping_meta = await _shipping_total(
        session, body, subtotal=merchandise_total if apply_free_shipping else None
    )
    if coupon_meta.get("free_shipping"):
        shipping_total = Decimal("0.00")
        shipping_meta = {**shipping_meta, "free_shipping_coupon": True}
    total = money(max(after_coupon - loyalty_discount - membership_discount, Decimal("0.00")) + shipping_total)
    breakdown = {
        "policy": "backend_decimal_half_up_2dp",
        "subtotal": str(subtotal),
        "product_discount": str(product_discount),
        "merchandise_total": str(merchandise_total),
        "coupon_discount": str(coupon_discount),
        "loyalty_discount": str(loyalty_discount),
        "membership_discount": str(membership_discount),
        "shipping_total": str(shipping_total),
        "total": str(total),
        "coupon": coupon_meta,
        "loyalty": loyalty_meta,
        "membership": membership_meta,
        "shipping": shipping_meta,
        "ignored_client_fields": [
            key
            for key in ("subtotal", "discount", "couponDiscount", "loyaltyDiscount", "membershipDiscount", "tierDiscountPercentage", "total", "grand_total", "shippingCost")
            if key in body
        ],
    }
    return CheckoutFinancials(
        subtotal=subtotal,
        product_discount=product_discount,
        coupon_discount=coupon_discount,
        loyalty_discount=loyalty_discount,
        membership_discount=membership_discount,
        shipping_total=shipping_total,
        total=total,
        coupon_id=coupon_id,
        shipping_source=shipping_source,
        breakdown=breakdown,
    )


ORDER_PAYMENT_SUCCESS_STATUSES = ("confirmed", "approved", "paid")


def payment_receipt_reference(model: Any):
    return func.lower(func.coalesce(
        func.nullif(model.extra_data["payment_receipt_id"].astext, ""),
        *(
            func.nullif(func.replace(model.extra_data[key].astext, "receipt:", ""), "")
            for key in ("receipt_url", "receiptUrl", "receiptPath")
        ),
    ))


async def confirmed_order_payment_totals(
    session: AsyncSession,
    order_ids: list[uuid.UUID] | None = None,
    *,
    created_since: datetime | None = None,
) -> dict[uuid.UUID, Decimal]:
    """Read confirmed ledgers, counting an approved receipt only once."""
    totals: dict[uuid.UUID, Decimal] = {}
    if order_ids == [] or (order_ids is None and created_since is None):
        return totals
    manual = MODEL_BY_TABLE["order_payments"]
    legacy = MODEL_BY_TABLE["payments"]
    for model, statuses in (
        (manual, ORDER_PAYMENT_SUCCESS_STATUSES),
        (legacy, (*ORDER_PAYMENT_SUCCESS_STATUSES, "completed")),
    ):
        statement = select(model.order_id, func.coalesce(func.sum(model.amount), 0)).where(
            model.order_id.is_not(None),
            model.deleted_at.is_(None),
            func.lower(model.status).in_(statuses),
        )
        if order_ids is not None:
            statement = statement.where(model.order_id.in_(order_ids))
        if created_since is not None:
            statement = statement.where(model.created_at >= created_since)
        if model is legacy:
            matching_manual = select(manual.id).where(
                manual.order_id == legacy.order_id,
                manual.deleted_at.is_(None),
                func.lower(manual.status).in_(ORDER_PAYMENT_SUCCESS_STATUSES),
                payment_receipt_reference(manual) == payment_receipt_reference(legacy),
            ).correlate(legacy).exists()
            statement = statement.where(~matching_manual)
        for order_id, amount in (await session.execute(statement.group_by(model.order_id))).all():
            totals[order_id] = money(totals.get(order_id, Decimal("0.00")) + money_or_zero(amount))
    return totals


def payment_balance_conflict(order: Order, paid: Decimal, requested: Decimal) -> HTTPException:
    total = money(order.total)
    return HTTPException(status_code=409, detail={
        "code": "payment_exceeds_order_balance",
        "message": "المبلغ يتجاوز الرصيد المتبقي للطلب.",
        "order_total": float(total),
        "current_paid": float(paid),
        "remaining_balance": float(max(total - paid, Decimal("0.00"))),
        "requested_amount": float(requested),
    })


async def receipt_amount_for_order(session: AsyncSession, order: Order, raw_amount: Any) -> Decimal:
    paid = await approved_payment_total(session, order.id)
    outstanding = max(money(order.total) - paid, Decimal("0.00"))
    amount = money(raw_amount if raw_amount is not None else outstanding)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="payment_amount_required")
    if amount > outstanding:
        raise payment_balance_conflict(order, paid, amount)
    return amount


async def approved_payment_total(session: AsyncSession, order_id: uuid.UUID) -> Decimal:
    return (await confirmed_order_payment_totals(session, [order_id])).get(order_id, Decimal("0.00"))


async def refunded_total(session: AsyncSession, order_id: uuid.UUID) -> Decimal:
    refunds_model = MODEL_BY_TABLE["refunds"]
    amount = (
        await session.execute(
            select(func.coalesce(func.sum(refunds_model.amount), 0))
            .where(
                refunds_model.order_id == order_id,
                refunds_model.deleted_at.is_(None),
                refunds_model.status.in_(["completed", "succeeded", "provider_succeeded", "manual_completed"]),
            )
        )
    ).scalar_one()
    return money_or_zero(amount)


async def refundable_payment_balance(session: AsyncSession, order_id: uuid.UUID) -> Decimal:
    paid = await approved_payment_total(session, order_id)
    already_refunded = await refunded_total(session, order_id)
    return money(max(paid - already_refunded, Decimal("0.00")))


async def sync_order_sales_payables(session: AsyncSession, order: Order, *, reopened: bool = False) -> None:
    from .marketer_referrals import sync_order_marketer_commission
    from .merchant_pricing import sync_order_partner_settlements

    await sync_order_partner_settlements(session, order, reopened=reopened)
    await sync_order_marketer_commission(session, order)


async def sync_order_payment_status(session: AsyncSession, order: Order) -> None:
    paid = await approved_payment_total(session, order.id)
    refunded = await refunded_total(session, order.id)
    total = money(order.total)
    order.extra_data = {
        **(getattr(order, "extra_data", None) or {}),
        "paid_amount": format(paid, "f"),
        "remaining_balance": format(max(total - paid, Decimal("0.00")), "f"),
    }
    if refunded >= paid and paid > 0:
        order.payment_status = "refunded"
    elif refunded > 0:
        order.payment_status = "partially_refunded"
    else:
        order.payment_status = store_payment_status(total, paid)

    await sync_order_sales_payables(session, order)


def financial_response_row(row: Any) -> dict[str, Any]:
    payload = serialize_record(row)
    for key in ("amount", "total", "subtotal", "discount_total", "shipping_total"):
        if key in payload and payload[key] is not None:
            payload[key] = str(money(payload[key]))
    return payload


async def find_idempotent_refund(
    session: AsyncSession,
    *,
    actor_id: uuid.UUID,
    endpoint: str,
    key: str,
    request_digest: str,
) -> Any | None:
    refunds_model = MODEL_BY_TABLE["refunds"]
    result = await session.execute(
        select(refunds_model).where(
            refunds_model.extra_data["idempotency_key"].astext == key,
            refunds_model.extra_data["idempotency_actor_id"].astext == str(actor_id),
            refunds_model.extra_data["idempotency_endpoint"].astext == endpoint,
        ).limit(1)
    )
    row = result.scalar_one_or_none()
    if row is None:
        return None
    if (row.extra_data or {}).get("idempotency_request_hash") != request_digest:
        raise HTTPException(status_code=409, detail="idempotency_key_conflict")
    return row
