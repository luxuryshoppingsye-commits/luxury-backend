from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from collections import OrderedDict
from io import BytesIO
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy import and_, delete, func, literal, or_, select, text, union_all
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ...database import get_session
from ...dependencies import current_bearer_user, current_user, optional_user, require_staff, user_roles
from ...config import get_settings
from ...models import MODEL_BY_TABLE
from ...models.domain import (
    Brand,
    Category,
    FileAsset,
    Order,
    OrderItem,
    Profile,
    PartnerProductDraft,
    Product,
    ProductVariant,
    User,
    UserCart,
    Wishlist,
)
from ...repositories.resources import serialize_record
from ...services.marketer_referrals import active_marketer_for_code
from ...services.merchant_pricing import contract_share, latest_partner_contract, retail_price
from ...services.catalog_policy import (
    apply_merchant_product_server_defaults,
    assert_merchant_product_payload_allowed,
    build_public_product_rows,
    is_public_product,
    new_product_clause,
    first_safe_display_text,
    normalize_product_mutation_values,
    public_product_base_clauses,
    public_product_clauses,
    public_main_storefront_response,
    public_product_response,
    public_storefront_response,
    public_brand_logo_url,
    validate_public_product_or_404,
    _public_upload_url,
)
from ...services.financial_calculator import (
    award_loyalty_points_for_fulfilled_order,
    approved_payment_total,
    calculate_checkout_financials,
    confirmed_order_payment_totals,
    line_total,
    loyalty_points,
    money,
    refundable_payment_balance,
    serialize_local_shopping_requests,
    sync_order_sales_payables,
    unit_price,
)
from ...services.merchant_order_scope import merchant_order_count, merchant_order_detail, merchant_order_list
from ...services.public_read_cache import cache_key, public_read_cache
from ...services.product_identifier import decode_compact_uuid
from ...services.commerce_rules import (
    deduct_order_inventory,
    restore_order_inventory,
    eligible_line,
    parse_strict_quantity,
    validate_product_for_sale,
    validate_customer_checkout_address,
    validate_shipping_address,
)
from ...services.partner_subscription import public_partner_storefront_clause
from ...services.payment_methods import validate_payment_method_for_checkout
from ...services.staff_permissions import effective_permissions, require_staff_permission
from ...services.audit_trail import add_audit_log
from ...services.order_state_machine import assert_allowed_transition, assert_delivery_proof, normalize_status
from ...services.notification_service import NotificationPayload, NotificationService
from ...services.payment_refund_security import receipt_references
from ...services.report_admin_services import RevenueRecognitionService
from ...storage import FileStorage


router = APIRouter(tags=["commerce"])
storage = FileStorage()


ORDER_STATUS_NOTIFICATION_LABELS = {
    "pending": "قيد الانتظار",
    "confirmed": "تم تأكيد الطلب",
    "approved": "تم اعتماد الطلب",
    "accepted": "تم اعتماد الطلب",
    "processing": "قيد التجهيز",
    "preparing": "قيد التجهيز",
    "ready_for_shipment": "الطلب جاهز للشحن",
    "shipped": "تم شحن الطلب",
    "out_for_delivery": "الطلب خرج للتوصيل",
    "delivered": "تم تسليم الطلب",
    "completed": "اكتمل الطلب",
    "cancelled": "تم إلغاء الطلب",
    "canceled": "تم إلغاء الطلب",
    "rejected": "تم رفض الطلب",
    "returned": "تم إرجاع الطلب",
}

ORDER_STATUS_NOTIFICATION_LABELS_EN = {
    "pending": "Pending",
    "confirmed": "Confirmed",
    "approved": "Approved",
    "accepted": "Accepted",
    "processing": "Being prepared",
    "preparing": "Being prepared",
    "ready_for_shipment": "Ready for shipment",
    "shipped": "Shipped",
    "out_for_delivery": "Out for delivery",
    "delivered": "Delivered",
    "completed": "Completed",
    "cancelled": "Cancelled",
    "canceled": "Cancelled",
    "rejected": "Rejected",
    "returned": "Returned",
}

RETURN_STATUS_LABELS = {
    "requested": "طلب الإرجاع مرسل",
    "approved": "تمت الموافقة على الإرجاع",
    "rejected": "تم رفض الإرجاع",
    "pickup_scheduled": "تم تحديد استلام المرتجع",
    "in_transit": "المرتجع في الطريق للمستودع",
    "received_at_warehouse": "وصل المرتجع للمستودع",
    "inspection_passed": "اجتاز المرتجع الفحص",
    "inspection_failed": "لم يجتز المرتجع الفحص",
    "refund_pending": "بانتظار تنفيذ رد المبلغ",
    "refunded": "تم رد المبلغ",
    "cancelled": "تم إلغاء طلب الإرجاع",
}
RETURN_STATUS_TRANSITIONS = {
    "requested": {"approved", "rejected", "cancelled"},
    "approved": {"pickup_scheduled", "rejected", "cancelled"},
    "pickup_scheduled": {"in_transit", "cancelled"},
    "in_transit": {"received_at_warehouse"},
    "received_at_warehouse": {"inspection_passed", "inspection_failed"},
    "inspection_passed": {"refund_pending"},
    "refund_pending": {"refunded"},
    "inspection_failed": {"rejected"},
}
RETURN_BLOCKED_TERMS = (
    "ملابس داخلية", "ملابس داخليه", "لانجري", "lingerie", "underwear", "brief", "panty",
)
RETURN_CLEARANCE_TERMS = ("تصفية", "clearance", "final sale", "final-sale", "غير قابل للإرجاع", "non returnable")


def _order_status_notification_label(status: str) -> str:
    normalized = str(status or "").strip().lower().replace(" ", "_")
    return ORDER_STATUS_NOTIFICATION_LABELS.get(normalized, str(status or "").strip())


def _order_status_notification_label_en(status: str) -> str:
    normalized = str(status or "").strip().lower().replace(" ", "_")
    return ORDER_STATUS_NOTIFICATION_LABELS_EN.get(normalized, normalized.replace("_", " ").title() or "Pending")


IDEMPOTENCY_RESPONSE_INTERNAL_FIELDS = {
    "idempotency_actor_id",
    "idempotency_endpoint",
    "idempotency_request_hash",
}


def _uuid(value: Any, field: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"invalid_uuid:{field}")


def _money(value: Any) -> Decimal:
    try:
        return max(Decimal(str(value or 0)), Decimal("0"))
    except Exception:
        return Decimal("0")


def _line_original_unit(product: Product, variant: ProductVariant | None, sale_unit: Decimal) -> Decimal:
    raw = variant.original_price if variant is not None and variant.original_price is not None else product.original_price
    try:
        original = money(raw) if raw is not None else sale_unit
    except HTTPException:
        return sale_unit
    return original if original > sale_unit else sale_unit


def _return_policy_snapshot(product: Product, unit_price: Decimal) -> dict[str, Any]:
    """Keep the return policy that applied when the order was placed."""
    extra = dict(getattr(product, "extra_data", {}) or {})
    return {
        "returnable": extra.get("returnable", extra.get("is_returnable", True)) is not False,
        "clearance": bool(extra.get("clearance") or extra.get("is_clearance") or extra.get("clearance_sale")),
        "policy_source": "checkout_snapshot",
        "unit_price": str(money(unit_price)),
    }


def _normalize_idempotency_key(value: Any) -> str | None:
    if value is None:
        return None
    key = str(value).strip()
    if not key:
        return None
    if len(key) > 120:
        raise HTTPException(status_code=400, detail="idempotency_key_too_long")
    return key


def _request_hash(body: Any) -> str:
    payload = dict(body) if isinstance(body, dict) else {"body": body}
    payload.pop("idempotencyKey", None)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_placeholder_product_image(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    normalized = value.strip().replace("\\", "/").lower()
    return normalized.endswith("/uploads/placeholders/product-default.jpg") or normalized.endswith(
        "uploads/placeholders/product-default.jpg"
    )


def _resolve_manage_product_image_urls(row: dict[str, Any]) -> dict[str, Any]:
    def _resolve(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        text = value.strip()
        if not text:
            return value
        resolved = _public_upload_url(text)
        if resolved is not None:
            return resolved
        if text.startswith(("http://", "https://")):
            return text
        return value

    for key in ("image_url", "imageUrl", "ar_image_url", "arImageUrl"):
        if key in row and row.get(key) is not None:
            row[key] = _resolve(row.get(key))
    images = row.get("images")
    if isinstance(images, list):
        resolved_images: list[str] = []
        seen_images: set[str] = set()
        for image in images:
            if isinstance(image, str):
                resolved = _resolve(image)
            elif isinstance(image, dict):
                resolved = next(
                    (
                        _resolve(image.get(nested_key))
                        for nested_key in ("url", "image_url", "imageUrl", "path", "src")
                        if image.get(nested_key) is not None
                    ),
                    None,
                )
            else:
                resolved = None
            if not isinstance(resolved, str) or not resolved or resolved in seen_images:
                continue
            seen_images.add(resolved)
            resolved_images.append(resolved)
        row["images"] = resolved_images
    return row


def _serialize_manage_product(product: Product) -> dict[str, Any]:
    row = serialize_record(product)
    _hide_placeholder_product_images(row)
    _resolve_manage_product_image_urls(row)
    display = first_safe_display_text(
        product.name,
        product.name_en,
        product.promotional_title,
        product.meta_title,
    )
    if display:
        row["display_name"] = display
    return row


async def _commerce_rows(
    session: AsyncSession, table: str, *, limit: int
) -> list[Any]:
    model = MODEL_BY_TABLE[table]
    statement = select(model)
    if "deleted_at" in model.__table__.c:
        statement = statement.where(model.__table__.c.deleted_at.is_(None))
    if "created_at" in model.__table__.c:
        statement = statement.order_by(model.__table__.c.created_at.desc())
    result = await session.execute(statement.limit(limit))
    return list(result.scalars())


def _inventory_payload_value(payload: dict[str, Any], *keys: str) -> str | None:
    """Read inventory references from both columns and legacy extra_data."""
    extra = payload.get("extra_data")
    extra = extra if isinstance(extra, dict) else {}
    for key in keys:
        value = payload.get(key)
        if value is None or not str(value).strip():
            value = extra.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return None


def _inventory_payload_quantity(payload: dict[str, Any]) -> int:
    try:
        return int(float(payload.get("quantity") or 0))
    except (TypeError, ValueError):
        return 0


async def _manage_product_inventory_summary(
    session: AsyncSession, product_ids: set[str]
) -> dict[str, list[dict[str, Any]]]:
    """Expose warehouse assignments to the admin and merchant product views."""
    if not product_ids:
        return {}
    location_payloads = [
        serialize_record(row)
        for row in await _commerce_rows(session, "inventory_locations", limit=5000)
    ]
    if not location_payloads:
        location_payloads = [
            serialize_record(row)
            for row in await _commerce_rows(session, "inventory", limit=5000)
        ]
    warehouse_payloads = [
        serialize_record(row)
        for row in await _commerce_rows(session, "warehouses", limit=500)
    ]
    warehouses = {
        str(payload.get("id")): payload
        for payload in warehouse_payloads
        if payload.get("id")
    }
    summary: dict[str, list[dict[str, Any]]] = {}
    for payload in location_payloads:
        product_id = _inventory_payload_value(payload, "product_id", "productId")
        warehouse_id = _inventory_payload_value(payload, "warehouse_id", "warehouseId")
        if not product_id or product_id not in product_ids or not warehouse_id:
            continue
        warehouse = warehouses.get(warehouse_id)
        entry = {
            "id": payload.get("id"),
            "warehouse_id": warehouse_id,
            "warehouse_name": (warehouse or {}).get("name") or "مستودع غير معروف",
            "quantity": _inventory_payload_quantity(payload),
        }
        summary.setdefault(product_id, []).append(entry)
    return summary


async def _serialize_manage_products(
    session: AsyncSession, products: list[Product]
) -> list[dict[str, Any]]:
    if not products:
        return []
    brand_ids = {product.brand_id for product in products if product.brand_id}
    supplier_ids = {product.supplier_id for product in products if product.supplier_id}
    brands_by_id: dict[uuid.UUID, Brand] = {}
    suppliers_by_id: dict[uuid.UUID, Any] = {}
    if brand_ids:
        result = await session.execute(select(Brand).where(Brand.id.in_(brand_ids)))
        brands_by_id = {row.id: row for row in result.scalars()}
    supplier_model = MODEL_BY_TABLE.get("suppliers")
    if supplier_ids and supplier_model is not None:
        result = await session.execute(
            select(supplier_model).where(supplier_model.id.in_(supplier_ids))
        )
        suppliers_by_id = {row.id: row for row in result.scalars()}
    inventory_by_product = await _manage_product_inventory_summary(
        session, {str(product.id) for product in products}
    )

    rows: list[dict[str, Any]] = []
    for product in products:
        row = _serialize_manage_product(product)
        assignments = inventory_by_product.get(str(product.id), [])
        assigned_quantity = sum(
            int(entry.get("quantity") or 0) for entry in assignments
        )
        row["inventory_locations"] = assignments
        row["warehouse_count"] = len(assignments)
        row["warehouse_id"] = (
            assignments[0]["warehouse_id"] if len(assignments) == 1 else None
        )
        row["warehouse_name"] = (
            "، ".join(
                dict.fromkeys(
                    str(entry.get("warehouse_name") or "مستودع غير معروف")
                    for entry in assignments
                )
            )
            if assignments
            else "غير موزع"
        )
        row["warehouse_quantity"] = (
            assigned_quantity
            if assignments
            else int(getattr(product, "stock_quantity", 0) or 0)
        )
        row["inventory_assignment_status"] = "assigned" if assignments else "unassigned"
        brand = brands_by_id.get(product.brand_id) if product.brand_id else None
        if brand is not None:
            row["brand_name"] = brand.name
            if brand.name_en:
                row["brand_name_en"] = brand.name_en
        supplier = suppliers_by_id.get(product.supplier_id) if product.supplier_id else None
        if supplier is not None:
            supplier_name = getattr(supplier, "name", None) or getattr(
                supplier, "business_name", None
            )
            if supplier_name:
                row["supplier_name"] = str(supplier_name).strip()
        rows.append(row)
    return rows


def _require_manage_catalog_roles(roles: set[str]) -> None:
    if not roles.intersection({"admin", "manager", "partner", "staff", "employee", "logistics"}):
        raise HTTPException(status_code=403, detail="insufficient_permissions")


async def _apply_brand_supplier_name_refs(
    session: AsyncSession, body: dict[str, Any], values: dict[str, Any]
) -> None:
    if not values.get("brand_id"):
        brand_name = str(body.get("brandName") or body.get("brand_name") or "").strip()
        if brand_name:
            existing = await session.execute(
                select(Brand)
                .where(
                    Brand.deleted_at.is_(None),
                    func.lower(func.trim(Brand.name)) == brand_name.lower(),
                )
                .limit(1)
            )
            brand = existing.scalar_one_or_none()
            if brand is None:
                brand = Brand(name=brand_name, is_active=True)
                session.add(brand)
                await session.flush()
            values["brand_id"] = brand.id
    if not values.get("supplier_id"):
        supplier_name = str(
            body.get("supplierName") or body.get("supplier_name") or ""
        ).strip()
        if not supplier_name:
            return
        supplier_model = MODEL_BY_TABLE.get("suppliers")
        if supplier_model is None:
            return
        name_column = getattr(supplier_model, "name", None)
        if name_column is None:
            return
        existing = await session.execute(
            select(supplier_model)
            .where(
                supplier_model.deleted_at.is_(None),
                func.lower(func.trim(name_column)) == supplier_name.lower(),
            )
            .limit(1)
        )
        supplier = existing.scalar_one_or_none()
        if supplier is None:
            supplier = supplier_model(name=supplier_name, is_active=True)
            session.add(supplier)
            await session.flush()
        values["supplier_id"] = supplier.id


def _hide_placeholder_product_images(row: dict[str, Any]) -> dict[str, Any]:
    for key in ("image_url", "imageUrl"):
        if _is_placeholder_product_image(row.get(key)):
            row[key] = None
    images = row.get("images")
    if isinstance(images, list):
        sanitized_images = []
        for image in images:
            if _is_placeholder_product_image(image):
                continue
            if isinstance(image, dict) and any(
                _is_placeholder_product_image(image.get(key))
                for key in ("url", "image_url", "imageUrl", "path", "src")
            ):
                continue
            sanitized_images.append(image)
        row["images"] = sanitized_images
    return row


PRODUCT_IMAGE_REQUIRED_DETAIL = {
    "code": "PRODUCT_IMAGE_REQUIRED",
    "message": "لا يمكن نشر المنتج قبل إضافة صورة رئيسية صالحة.",
}

PRODUCT_CONTENT_REQUIRED_DETAIL = {
    "code": "PRODUCT_CONTENT_REQUIRED",
    "message": "لا يمكن نشر المنتج قبل إضافة اسم تجاري واضح وصالح.",
}


_INTERNAL_VISIBLE_TEXT_PATTERNS = (
    re.compile(r"\bCODEX\b|CODEX_", re.IGNORECASE),
    re.compile(r"\bE2E\b|E2E_", re.IGNORECASE),
    re.compile(r"\bTEST\b|TEST_", re.IGNORECASE),
    re.compile(r"\bMOCK\b|\bDUMMY\b|\bSAMPLE\b|\bFIXTURE\b|RUN_ID", re.IGNORECASE),
    re.compile(r"اختبار|تجريبي", re.IGNORECASE),
    re.compile(r"^(Category|Store)\s+[0-9a-f_-]{5,}$", re.IGNORECASE),
    re.compile(r"^Imported product\b", re.IGNORECASE),
    re.compile(r"^Unknown product\b|^Unknown item\b", re.IGNORECASE),
    re.compile(
        r"^(?:ال)?منتج\s+غير\s+مت(?:وفر|اح)(?:\s+حال(?:ياً|يًا|يا))?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:(?:currently\s+)?unavailable|unavailable\s+product|product\s+(?:unavailable|not\s+available))$",
        re.IGNORECASE,
    ),
    re.compile(r"^Product\s+[0-9a-f_-]{5,}$", re.IGNORECASE),
    re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE),
)


def _safe_public_display_text(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text_value = value.strip()
    if not text_value:
        return False
    return not any(pattern.search(text_value) for pattern in _INTERNAL_VISIBLE_TEXT_PATTERNS)


def _row_has_safe_public_product_text(row: dict[str, Any]) -> bool:
    values = [
        value
        for value in (row.get("name"), row.get("name_en"))
        if isinstance(value, str) and value.strip()
    ]
    return bool(values) and all(_safe_public_display_text(value) for value in values)


def _product_has_safe_public_text(product: Product) -> bool:
    values = [
        value
        for value in (product.name, product.name_en)
        if isinstance(value, str) and value.strip()
    ]
    return bool(values) and all(_safe_public_display_text(value) for value in values)


def _product_image_upload_path(value: Any, upload_dir: Path | None = None) -> Path | None:
    if not isinstance(value, str):
        return None
    raw = value.strip().strip('"').strip("'")
    if not raw or _is_placeholder_product_image(raw):
        return None
    normalized = raw.replace("\\", "/")
    lower = normalized.lower()
    blocked_storage_host = "supa" + "base.co"
    blocked_storage_path = "/".join(("storage", "v1"))
    if blocked_storage_host in lower or blocked_storage_path in lower:
        return None
    if lower.startswith(("http://", "https://")):
        parsed = urlparse(normalized)
        host = (parsed.hostname or "").lower()
        settings = get_settings()
        allowed_hosts = {
            urlparse(settings.api_base_url).hostname,
            urlparse(settings.app_public_url).hostname,
            "testserver",
        }
        if settings.app_env != "production":
            allowed_hosts.update({"127.0.0.1", "localhost", "10.0.2.2"})
        if host not in {item for item in allowed_hosts if item}:
            return None
        path = unquote(parsed.path or "")
    elif urlparse(normalized).scheme or (len(normalized) > 2 and normalized[1:3] == ":/"):
        return None
    else:
        path = normalized
    for prefix in ("/uploads/", "uploads/", "/api/uploads/", "backend/data/uploads/"):
        if path.startswith(prefix):
            path = path[len(prefix):]
            break
    path = path.lstrip("/")
    if not path:
        return None
    relative = Path(path)
    if ".." in relative.parts:
        return None
    base = (upload_dir or get_settings().resolved_upload_dir).resolve()
    candidate = (base / relative).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        return None
    return candidate


def _product_storage_key(value: Any) -> str | None:
    """Convert a product image URL into the storage key used by FileAsset."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip().strip('"').strip("'")
    parsed = urlparse(raw)
    path = unquote(parsed.path or raw).replace("\\", "/").lstrip("/")
    if "/uploads/" in path:
        path = path.split("/uploads/", 1)[1]
    elif path.startswith("uploads/"):
        path = path[len("uploads/"):]
    if not path or ".." in Path(path).parts:
        return None
    suffix = Path(path).suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif"}:
        return None
    return path


def _product_image_values(product: Product, variants: list[ProductVariant]) -> set[str]:
    values: set[str] = set()
    rows: list[Any] = [product, *variants]
    for row in rows:
        for field in ("image_url", "imageUrl", "ar_image_url", "arImageUrl"):
            key = _product_storage_key(getattr(row, field, None))
            if key:
                values.add(key)
        images = getattr(row, "images", None)
        if isinstance(images, list):
            for image in images:
                if isinstance(image, dict):
                    image = image.get("url") or image.get("image_url") or image.get("imageUrl") or image.get("src")
                key = _product_storage_key(image)
                if key:
                    values.add(key)
    return values


async def _delete_product_file_assets(
    session: AsyncSession,
    *,
    product: Product,
    variants: list[ProductVariant],
    actor: User,
) -> int:
    """Delete unshared product image assets from local storage or R2.

    Product images are uploaded before the product is saved, so older rows may
    not have entity_id metadata. Matching by the normalized storage key keeps
    deletion working for those rows while the active-product reference check
    prevents deleting a shared image.
    """
    keys = _product_image_values(product, variants)
    if not keys:
        return 0
    await session.flush()
    other_products = list(
        (
            await session.execute(
                select(Product).where(Product.deleted_at.is_(None), Product.id != product.id)
            )
        ).scalars()
    )
    other_variants = list(
        (
            await session.execute(
                select(ProductVariant).where(ProductVariant.deleted_at.is_(None), ProductVariant.product_id != product.id)
            )
        ).scalars()
    )
    referenced_elsewhere: set[str] = set()
    for row in [*other_products, *other_variants]:
        for field in ("image_url", "imageUrl", "ar_image_url", "arImageUrl"):
            key = _product_storage_key(getattr(row, field, None))
            if key:
                referenced_elsewhere.add(key)
        images = getattr(row, "images", None)
        if isinstance(images, list):
            for image in images:
                if isinstance(image, dict):
                    image = image.get("url") or image.get("image_url") or image.get("imageUrl") or image.get("src")
                key = _product_storage_key(image)
                if key:
                    referenced_elsewhere.add(key)
    assets = list(
        (
            await session.execute(
                select(FileAsset).where(
                    FileAsset.deleted_at.is_(None),
                    FileAsset.status == "available",
                    FileAsset.storage_key.in_(keys),
                )
            )
        ).scalars()
    )
    assets_by_key = {
        str(asset.storage_key).replace("\\", "/").lstrip("/"): asset
        for asset in assets
    }
    configured_provider = (
        "cloudflare_r2"
        if str(get_settings().storage_provider or "").strip().lower() == "r2"
        else "local_uploads"
    )
    removed = 0
    now = datetime.now(timezone.utc)
    for key in sorted(keys):
        normalized_key = str(key).replace("\\", "/").lstrip("/")
        if normalized_key in referenced_elsewhere:
            continue
        asset = assets_by_key.get(normalized_key)
        provider = str(getattr(asset, "storage_provider", "") or configured_provider)
        # Legacy and direct R2 uploads may have a product URL but no FileAsset
        # row. Delete the object by its normalized key as well, while retaining
        # the active-product reference guard above.
        storage.delete_relative(normalized_key, storage_provider=provider)
        if asset is not None:
            asset.deleted_at = now
            asset.deleted_by = actor.id
            asset.status = "deleted"
        removed += 1
    return removed


def _is_configured_r2_public_image_ref(value: Any) -> bool:
    """Accept a public image that was produced by the configured R2 origin.

    R2 uploads are durable objects, so they do not have to be present in the
    Render upload directory. The upload endpoint is the trust boundary; this
    check only accepts the exact HTTPS host configured for public R2 objects
    and a safe image path.
    """
    if not isinstance(value, str):
        return False
    raw = value.strip().strip('"').strip("'")
    if not raw.lower().startswith("https://"):
        return False
    configured = urlparse(str(get_settings().r2_public_base_url or "").strip())
    parsed = urlparse(raw)
    if (
        configured.scheme != "https"
        or not configured.hostname
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.hostname.lower() != configured.hostname.lower()
    ):
        return False
    relative = unquote(parsed.path or "").lstrip("/")
    if not relative or ".." in Path(relative).parts:
        return False
    return Path(relative).suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}


def _image_magic_mime(path: Path) -> str | None:
    try:
        header = path.read_bytes()[:16]
    except OSError:
        return None
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    return None


def _valid_product_primary_image_ref(value: Any, upload_dir: Path | None = None) -> bool:
    if _is_configured_r2_public_image_ref(value):
        return True
    path = _product_image_upload_path(value, upload_dir=upload_dir)
    if path is None or not path.is_file():
        return False
    try:
        if path.stat().st_size <= 0:
            return False
    except OSError:
        return False
    extension = path.suffix.lower().lstrip(".")
    expected_by_extension = {
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "webp": "image/webp",
    }
    expected = expected_by_extension.get(extension)
    return expected is not None and _image_magic_mime(path) == expected


def _row_has_valid_public_primary_image(row: dict[str, Any], upload_dir: Path | None = None) -> bool:
    primary = row.get("image_url") or row.get("imageUrl")
    if _valid_product_primary_image_ref(primary, upload_dir=upload_dir):
        return True
    images = row.get("images")
    if isinstance(images, list):
        return any(_valid_product_primary_image_ref(image, upload_dir=upload_dir) for image in images)
    return False


def _product_has_valid_primary_image(product: Product, upload_dir: Path | None = None) -> bool:
    if _valid_product_primary_image_ref(product.image_url, upload_dir=upload_dir):
        return True
    return any(
        _valid_product_primary_image_ref(image, upload_dir=upload_dir)
        for image in (product.images or [])
    )


def _normalize_public_product_images(row: dict[str, Any]) -> dict[str, Any]:
    """Return one canonical image list and derive the primary image from it."""
    candidates: list[Any] = []
    candidates.extend((row.get("image_url"), row.get("imageUrl")))
    images = row.get("images")
    if isinstance(images, list):
        candidates.extend(images)
    normalized: list[str] = []
    for candidate in candidates:
        value = _public_upload_url(candidate)
        if value and value not in normalized:
            normalized.append(value)
    primary = normalized[0] if normalized else None
    row["image_url"] = primary
    row["imageUrl"] = primary
    row["images"] = normalized
    row["primary_image"] = primary
    return row


def _public_visibility_requires_valid_image(product: Product) -> bool:
    is_active = product.is_active if product.is_active is not None else True
    approval_status = (product.approval_status or "approved").lower()
    is_featured = bool(product.is_featured)
    has_offer = bool(str(product.promotional_title or "").strip())
    return (bool(is_active) and approval_status in {"approved", "active", "published"}) or is_featured or has_offer


def _ensure_product_image_for_public_visibility(product: Product) -> None:
    if _public_visibility_requires_valid_image(product) and not _product_has_valid_primary_image(product):
        raise HTTPException(status_code=422, detail=PRODUCT_IMAGE_REQUIRED_DETAIL)


def _ensure_product_content_for_public_visibility(product: Product) -> None:
    if _public_visibility_requires_valid_image(product) and not _product_has_safe_public_text(product):
        raise HTTPException(status_code=422, detail=PRODUCT_CONTENT_REQUIRED_DETAIL)


def _enforce_product_public_quality(product: Product, roles: set[str]) -> None:
    if get_settings().fixtures_enabled and roles.intersection({"admin", "manager"}):
        return
    _ensure_product_image_for_public_visibility(product)
    _ensure_product_content_for_public_visibility(product)


async def _advisory_xact_lock(session: AsyncSession, scope: str) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:scope)::bigint)"),
        {"scope": scope},
    )


def _serialize_order(order: Order, *, idempotency_replayed: bool | None = None) -> dict[str, Any]:
    row = serialize_record(order)
    if "assigned_to" not in row and row.get("assignee_id"):
        row["assigned_to"] = row["assignee_id"]
    for key in IDEMPOTENCY_RESPONSE_INTERNAL_FIELDS:
        row.pop(key, None)
    if idempotency_replayed is not None:
        row["idempotency_replayed"] = idempotency_replayed
    return row


def _idempotency_replay_response(
    order: Order,
    *,
    actor_id: uuid.UUID,
    endpoint: str,
    request_hash: str,
) -> dict[str, Any]:
    extra = order.extra_data or {}
    stored_actor = extra.get("idempotency_actor_id")
    if stored_actor and stored_actor != str(actor_id):
        raise HTTPException(status_code=409, detail="idempotency_key_conflict")
    if not stored_actor and order.user_id != actor_id and order.created_by != actor_id:
        raise HTTPException(status_code=409, detail="idempotency_key_conflict")
    stored_endpoint = extra.get("idempotency_endpoint")
    if stored_endpoint and stored_endpoint != endpoint:
        raise HTTPException(status_code=409, detail="idempotency_key_conflict")
    stored_hash = extra.get("idempotency_request_hash")
    if stored_hash and stored_hash != request_hash:
        raise HTTPException(status_code=409, detail="idempotency_key_conflict")
    return _serialize_order(order, idempotency_replayed=True)


async def _product_payload(session: AsyncSession, product: Product) -> dict[str, Any]:
    category = None
    brand = None
    if product.category_id:
        category = await session.get(Category, product.category_id)
    if product.brand_id:
        brand = await session.get(Brand, product.brand_id)
    row = public_product_response(product, category=category, brand=brand)
    if category:
        row["category_name"] = category.name
        row["category_slug"] = category.slug
    if brand:
        row["brand_name"] = brand.name
    return row


COURIER_ASSIGNMENT_TERMINAL_STATUSES = frozenset({"cancelled", "failed"})


def _courier_assignment_is_current(assignment: Any) -> bool:
    extra_data = getattr(assignment, "extra_data", None)
    return not isinstance(extra_data, dict) or extra_data.get("is_current") is not False


def _courier_assignment_payload(
    assignment: Any,
    couriers_by_key: dict[str, Any],
) -> dict[str, Any]:
    payload = serialize_record(assignment)
    courier_id = getattr(assignment, "courier_id", None)
    user_id = getattr(assignment, "user_id", None)
    courier = couriers_by_key.get(str(courier_id)) or couriers_by_key.get(str(user_id))
    courier_payload = serialize_record(courier) if courier is not None else None
    resolved_courier_id = getattr(courier, "id", None) if courier is not None else courier_id
    courier_name = (
        (courier_payload or {}).get("full_name")
        or (courier_payload or {}).get("name")
        or ""
    )
    payload.update(
        {
            "assignment_id": str(getattr(assignment, "id", "")),
            "courier_id": str(resolved_courier_id) if resolved_courier_id else None,
            "courier_name": courier_name or None,
            "courier_phone": (courier_payload or {}).get("phone"),
            "courier": courier_payload,
            "courier_assignment_status": getattr(assignment, "status", None),
            "courier_linked": courier is not None,
        }
    )
    return payload


async def _attach_courier_assignments(
    session: AsyncSession,
    orders: list[Order],
    payloads: list[dict[str, Any]],
) -> None:
    """Attach the same courier-link contract to admin/app order responses."""
    if not orders:
        return
    assignment_model = MODEL_BY_TABLE["courier_assignments"]
    assignment_rows = list(
        (
            await session.execute(
                select(assignment_model).where(
                    assignment_model.order_id.in_([order.id for order in orders]),
                    assignment_model.deleted_at.is_(None),
                )
            )
        ).scalars()
    )
    courier_model = MODEL_BY_TABLE["couriers"]
    courier_keys: set[uuid.UUID] = set()
    for assignment in assignment_rows:
        for value in (
            getattr(assignment, "courier_id", None),
            getattr(assignment, "user_id", None),
        ):
            if not value:
                continue
            try:
                courier_keys.add(value if isinstance(value, uuid.UUID) else uuid.UUID(str(value)))
            except (TypeError, ValueError, AttributeError):
                continue
    couriers_by_key: dict[str, Any] = {}
    if courier_keys:
        courier_rows = list(
            (
                await session.execute(
                    select(courier_model).where(
                        or_(
                            courier_model.id.in_(list(courier_keys)),
                            courier_model.user_id.in_(list(courier_keys)),
                        ),
                        courier_model.deleted_at.is_(None),
                    )
                )
            ).scalars()
        )
        for courier in courier_rows:
            couriers_by_key[str(courier.id)] = courier
            if getattr(courier, "user_id", None):
                couriers_by_key[str(courier.user_id)] = courier

    assignments_by_order: dict[uuid.UUID, list[Any]] = {}
    for assignment in assignment_rows:
        assignments_by_order.setdefault(assignment.order_id, []).append(assignment)
    payload_by_id = {order.id: payload for order, payload in zip(orders, payloads)}
    for order_id, payload in payload_by_id.items():
        candidates = [
            assignment
            for assignment in assignments_by_order.get(order_id, [])
            if _courier_assignment_is_current(assignment)
            and str(getattr(assignment, "status", "") or "").lower()
            not in COURIER_ASSIGNMENT_TERMINAL_STATUSES
        ]
        selected = max(
            candidates,
            key=lambda assignment: str(getattr(assignment, "created_at", "") or ""),
            default=None,
        )
        courier_assignment = (
            _courier_assignment_payload(selected, couriers_by_key)
            if selected is not None
            else None
        )
        payload["courier_assignment"] = courier_assignment
        payload["courier"] = (courier_assignment or {}).get("courier")
        payload["courier_id"] = (courier_assignment or {}).get("courier_id")
        payload["courier_name"] = (courier_assignment or {}).get("courier_name")
        payload["courier_phone"] = (courier_assignment or {}).get("courier_phone")
        payload["courier_assignment_id"] = (courier_assignment or {}).get("assignment_id")
        payload["courier_assignment_status"] = (courier_assignment or {}).get("courier_assignment_status")
        payload["courier_linked"] = bool(
            courier_assignment and courier_assignment.get("courier_linked")
        )


def _return_status_label(status: Any, refund_amount: Any = None) -> str:
    normalized = str(status or "requested").strip().lower()
    if refund_amount is not None and money(refund_amount) == 0:
        if normalized == "refund_pending":
            return "اجتاز المرتجع الفحص دون مبلغ للصرف"
        if normalized == "refunded":
            return "أُغلق الإرجاع دون صرف مبلغ"
    return RETURN_STATUS_LABELS.get(normalized, normalized.replace("_", " "))


def _return_policy_reason(item: OrderItem, product: Product | None, category: Category | None) -> str | None:
    item_extra = getattr(item, "extra_data", {}) or {}
    snapshot_value = item_extra.get("return_policy") if isinstance(item_extra, dict) else None
    snapshot = dict(snapshot_value) if isinstance(snapshot_value, dict) else {}
    if snapshot.get("returnable") is False:
        return "هذا المنتج غير قابل للإرجاع حسب سياسة المنتج."
    raw_product_extra = (getattr(product, "extra_data", {}) or {}) if product is not None else {}
    product_extra = dict(raw_product_extra) if isinstance(raw_product_extra, dict) else {}
    category_text = str(getattr(category, "name", "") or "")
    product_text = " ".join(
        str(value or "")
        for value in (
            getattr(item, "product_name", ""),
            getattr(product, "name", "") if product is not None else "",
            getattr(product, "promotional_title", "") if product is not None else "",
            category_text,
            " ".join(str(tag or "") for tag in (getattr(product, "tags", []) or [])) if product is not None else "",
        )
    ).strip().lower()
    if any(term in product_text for term in RETURN_BLOCKED_TERMS):
        return "الملابس الداخلية والمنتجات المشابهة غير قابلة للإرجاع."
    clearance = bool(
        snapshot.get("clearance")
        or product_extra.get("clearance")
        or product_extra.get("is_clearance")
        or product_extra.get("clearance_sale")
        or any(term in product_text for term in RETURN_CLEARANCE_TERMS)
    )
    if clearance:
        return "منتجات التصفية والبيع النهائي غير قابلة للإرجاع."
    return None


def _serialize_return(row: Any, items: list[Any] | None = None) -> dict[str, Any]:
    payload = serialize_record(row)
    payload["status_label"] = _return_status_label(getattr(row, "status", None), getattr(row, "refund_amount", None))
    payload["items"] = [serialize_record(item) for item in (items or [])]
    return payload


async def _product_payloads(
    session: AsyncSession,
    products: list[Product],
    *,
    public: bool = True,
) -> list[dict[str, Any]]:
    if not products:
        return []
    product_ids = [product.id for product in products]
    category_ids = {product.category_id for product in products if product.category_id}
    brand_ids = {product.brand_id for product in products if product.brand_id}
    categories_by_id: dict[uuid.UUID, Category] = {}
    brands_by_id: dict[uuid.UUID, Brand] = {}
    variants_by_product_id: dict[uuid.UUID, list[ProductVariant]] = {}
    review_stats_by_product_id: dict[uuid.UUID, tuple[float, int]] = {}
    if category_ids:
        result = await session.execute(select(Category).where(Category.id.in_(category_ids)))
        categories_by_id = {row.id: row for row in result.scalars()}
    if brand_ids:
        result = await session.execute(select(Brand).where(Brand.id.in_(brand_ids)))
        brands_by_id = {row.id: row for row in result.scalars()}
    if product_ids:
        result = await session.execute(
            select(ProductVariant)
            .where(
                ProductVariant.product_id.in_(product_ids),
                ProductVariant.deleted_at.is_(None),
                ProductVariant.is_active.is_(True),
            )
            .order_by(ProductVariant.sort_order)
        )
        for variant in result.scalars():
            variants_by_product_id.setdefault(variant.product_id, []).append(variant)
    review_model = MODEL_BY_TABLE.get("product_reviews")
    if review_model is not None and "rating" in review_model.__table__.c:
        review_columns = review_model.__table__.c
        review_clauses = [review_columns.product_id.in_(product_ids)]
        if "deleted_at" in review_columns:
            review_clauses.append(review_columns.deleted_at.is_(None))
        if "status" in review_columns:
            review_clauses.append(review_columns.status.in_(
                ("approved", "active", "published", "visible", "live")
            ))
        if "is_approved" in review_columns:
            review_clauses.append(review_columns.is_approved.is_(True))
        review_result = await session.execute(
            select(
                review_columns.product_id,
                func.avg(review_columns.rating),
                func.count(review_columns.rating),
            )
            .where(*review_clauses)
            .group_by(review_columns.product_id)
        )
        review_stats_by_product_id = {
            product_id: (round(float(average or 0), 2), int(count or 0))
            for product_id, average, count in review_result.all()
        }

    rows: list[dict[str, Any]] = []
    for product in products:
        category = categories_by_id.get(product.category_id)
        brand = brands_by_id.get(product.brand_id)
        if public:
            row = public_product_response(
                product,
                category=category,
                brand=brand,
                variants=variants_by_product_id.get(product.id),
            )
            if category:
                row["category_name"] = category.name
                row["category_slug"] = category.slug
            if brand:
                row["brand_name"] = brand.name
        else:
            row = serialize_record(product)
            _hide_placeholder_product_images(row)
            if product.image_url and not row.get("images"):
                row["images"] = [product.image_url]
            _normalize_public_product_images(row)
            if category:
                row["category"] = serialize_record(category)
                row["category_name"] = category.name
                row["category_slug"] = category.slug
            if brand:
                row["brand"] = serialize_record(brand)
                row["brand_name"] = brand.name
            row["variants"] = [
                serialize_record(variant)
                for variant in variants_by_product_id.get(product.id, [])
            ]
        rating_average, rating_count = review_stats_by_product_id.get(product.id, (0.0, 0))
        row["rating_average"] = rating_average
        row["rating_count"] = rating_count
        row["reviews_count"] = rating_count
        rows.append(row)
    return rows


def _public_products_statement():
    return select(Product).where(*public_product_clauses(Product))


async def _category_with_descendant_ids(
    session: AsyncSession, category_ids: set[uuid.UUID]
) -> set[uuid.UUID]:
    if not category_ids:
        return set()
    # Resolve the subtree in PostgreSQL instead of loading every active
    # category into Python for every filtered catalogue request. UNION (rather
    # than UNION ALL) also makes the query safe if legacy data contains a
    # malformed cycle.
    category_tree = (
        select(Category.id)
        .where(
            Category.id.in_(category_ids),
            Category.deleted_at.is_(None),
            Category.is_active.is_(True),
        )
        .cte("public_category_tree", recursive=True)
    )
    category_tree = category_tree.union(
        select(Category.id)
        .join(category_tree, Category.parent_id == category_tree.c.id)
        .where(
            Category.deleted_at.is_(None),
            Category.is_active.is_(True),
        )
    )
    result = await session.execute(select(category_tree.c.id))
    return set(result.scalars())


async def _apply_public_product_filters(
    session: AsyncSession,
    statement,
    *,
    featured: bool = False,
    on_sale: bool = False,
    new_only: bool = False,
    search: str | None = None,
    category_id: str | None = None,
    category_ids: str | None = None,
    category_slug: str | None = None,
    category_name: str | None = None,
    brand: str | None = None,
    brand_id: str | None = None,
    brand_slug: str | None = None,
    partner_id: str | None = None,
    supplier_id: str | None = None,
    main_store_only: bool = False,
    min_price: Decimal | None = None,
    max_price: Decimal | None = None,
):
    if featured:
        statement = statement.where(Product.is_featured.is_(True))
    if on_sale:
        statement = statement.where(Product.original_price.is_not(None), Product.original_price > Product.price)
    if new_only:
        statement = statement.where(new_product_clause(Product))
    if search and search.strip():
        term = f"%{search.strip()}%"
        matching_category_ids = select(Category.id).where(
            Category.deleted_at.is_(None),
            Category.is_active.is_(True),
            or_(
                Category.name.ilike(term),
                Category.name_en.ilike(term),
                Category.slug.ilike(term),
            ),
        )
        matching_brand_ids = select(Brand.id).where(
            Brand.deleted_at.is_(None),
            Brand.is_active.is_(True),
            or_(
                Brand.name.ilike(term),
                Brand.name_en.ilike(term),
                Brand.slug.ilike(term),
            ),
        )
        statement = statement.where(
            or_(
                Product.name.ilike(term),
                Product.name_en.ilike(term),
                Product.description.ilike(term),
                Product.sku.ilike(term),
                Product.previous_auto_sku.ilike(term),
                Product.short_code.ilike(term),
                Product.category_id.in_(matching_category_ids),
                Product.brand_id.in_(matching_brand_ids),
            )
        )
    selected_category_ids: set[uuid.UUID] = set()
    if category_id:
        selected_category_ids.add(_uuid(category_id, "categoryId"))
    if category_ids:
        for value in str(category_ids).split(","):
            if value.strip():
                selected_category_ids.add(_uuid(value.strip(), "categoryIds"))
    if category_slug and category_slug.lower() not in {"all", "products", "all-products"}:
        category = await session.execute(select(Category.id).where(Category.slug == category_slug))
        resolved = category.scalar_one_or_none()
        if resolved is None:
            return statement.where(False)
        selected_category_ids.add(resolved)
    if category_name and category_name.lower() not in {"all", "products", "all-products"}:
        category = await session.execute(
            select(Category.id).where(or_(Category.name == category_name, Category.name_en == category_name))
        )
        resolved = category.scalar_one_or_none()
        if resolved is None:
            return statement.where(False)
        selected_category_ids.add(resolved)
    if selected_category_ids:
        selected_category_ids = await _category_with_descendant_ids(
            session, selected_category_ids
        )
        statement = statement.where(Product.category_id.in_(selected_category_ids))
    if brand_id:
        statement = statement.where(Product.brand_id == _uuid(brand_id, "brandId"))
    if brand_slug or brand:
        lookup = brand_slug or brand
        found_brand = await session.execute(
            select(Brand.id).where(or_(Brand.slug == lookup, Brand.name == lookup, Brand.name_en == lookup))
        )
        resolved = found_brand.scalar_one_or_none()
        if resolved is None:
            return statement.where(False)
        statement = statement.where(Product.brand_id == resolved)
    if partner_id:
        statement = statement.where(Product.partner_id == _uuid(partner_id, "partnerId"))
    if supplier_id:
        statement = statement.where(Product.supplier_id == _uuid(supplier_id, "supplierId"))
    if main_store_only:
        statement = statement.where(Product.partner_id.is_(None))
        local_model = MODEL_BY_TABLE.get("local_merchants")
        if local_model is not None:
            local_result = await session.execute(
                select(local_model.id).where(
                    local_model.deleted_at.is_(None),
                    local_model.is_active.is_(True),
                )
            )
            local_ids = list(local_result.scalars())
            if local_ids:
                statement = statement.where(
                    or_(Product.supplier_id.is_(None), ~Product.supplier_id.in_(local_ids))
                )
    if min_price is not None:
        statement = statement.where(Product.price >= min_price)
    if max_price is not None:
        statement = statement.where(Product.price <= max_price)
    return statement


def _apply_public_product_sort(statement, sort: str):
    if sort in {"priceLow", "price_asc", "price-asc"}:
        return statement.order_by(Product.price.asc(), Product.created_at.desc())
    if sort in {"priceHigh", "price_desc", "price-desc"}:
        return statement.order_by(Product.price.desc(), Product.created_at.desc())
    if sort in {"name", "name_asc", "name-asc"}:
        return statement.order_by(Product.name.asc())
    if sort in {"discount", "best_discount"}:
        discount_rate = (Product.original_price - Product.price) / func.nullif(Product.original_price, 0)
        return statement.order_by(discount_rate.desc().nullslast(), Product.created_at.desc())
    return statement.order_by(Product.created_at.desc())


async def _catalog_products_page(
    session: AsyncSession,
    *,
    page: int,
    page_size: int,
    offset: int | None,
    sort: str,
    include_total: bool = True,
    **filters: Any,
) -> dict[str, Any]:
    key = cache_key(
        "catalog-products",
        page=page,
        page_size=page_size,
        offset=offset,
        sort=sort,
        include_total=include_total,
        filters=filters,
    )
    return await public_read_cache.get_or_set(
        key,
        lambda: _catalog_products_page_uncached(
            session,
            page=page,
            page_size=page_size,
            offset=offset,
            sort=sort,
            include_total=include_total,
            **filters,
        ),
    )


async def _catalog_products_page_uncached(
    session: AsyncSession,
    *,
    page: int,
    page_size: int,
    offset: int | None,
    sort: str,
    include_total: bool = True,
    **filters: Any,
) -> dict[str, Any]:
    safe_page_size = min(max(int(page_size or 20), 1), 5000)
    safe_page = max(int(page or 1), 1)
    safe_offset = max(int(offset), 0) if offset is not None else (safe_page - 1) * safe_page_size
    statement = await _apply_public_product_filters(session, _public_products_statement(), **filters)
    total: int | None = None
    if include_total:
        # Count only the indexed primary-key column.  Counting a subquery that
        # selects every Product column makes PostgreSQL carry a much wider
        # intermediate row set than the catalogue needs.
        total_statement = statement.with_only_columns(
            func.count(Product.id),
            maintain_column_froms=True,
        ).order_by(None)
        total_result = await session.execute(total_statement)
        total = int(total_result.scalar_one() or 0)
    result = await session.execute(_apply_public_product_sort(statement, sort).offset(safe_offset).limit(safe_page_size))
    items = await _product_payloads(session, list(result.scalars()))
    total_pages = (total + safe_page_size - 1) // safe_page_size if total is not None and total else 0
    current_page = safe_offset // safe_page_size + 1
    return {
        "items": items,
        "data": items,
        "total": total,
        "page": current_page,
        "page_size": safe_page_size,
        "limit": safe_page_size,
        "total_pages": total_pages,
        "has_next": (
            safe_offset + len(items) < total
            if total is not None
            else len(items) >= safe_page_size
        ),
        "has_previous": safe_offset > 0,
    }


_COMPACT_CATALOG_PRODUCT_FIELDS = frozenset(
    {
        "id",
        "short_code",
        "slug",
        "name",
        "name_en",
        "price",
        "original_price",
        "currency_code",
        "stock_quantity",
        "stock_status",
        "availability_status",
        "approval_status",
        "is_featured",
        "is_active",
        "is_orderable",
        "is_available_for_checkout",
        "has_variant_options",
        "track_inventory",
        "images",
        "image_url",
        "imageUrl",
        "primary_image",
        "ar_image_url",
        "arImageUrl",
        "brand",
        "brand_name",
        "supplier",
        "merchant",
        "partner_id",
        "supplier_id",
        "store_name",
        "store_name_en",
        "store_type",
        "category",
        "category_name",
        "category_slug",
        "variants",
        "rating_average",
        "rating_count",
        "reviews_count",
        "discount_percentage",
    }
)


def _compact_catalog_product_page(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the card data once, without heavy detail-page descriptions."""

    compact_items = [
        {key: value for key, value in item.items() if key in _COMPACT_CATALOG_PRODUCT_FIELDS}
        for item in payload.get("items", [])
        if isinstance(item, dict)
    ]
    compact_payload = {key: value for key, value in payload.items() if key != "data"}
    compact_payload["items"] = compact_items
    return compact_payload


@router.get("/categories")
async def categories(limit: int = Query(100, ge=1, le=5000), session: AsyncSession = Depends(get_session)):
    key = cache_key("catalog-categories", limit=limit)
    return await public_read_cache.get_or_set(key, lambda: _categories_uncached(limit=limit, session=session))


async def _categories_uncached(limit: int, session: AsyncSession) -> list[dict[str, Any]]:
    category_result = await session.execute(
        select(Category)
        .where(Category.deleted_at.is_(None), Category.is_active.is_(True))
        .order_by(Category.sort_order, Category.name)
        .limit(5000)
    )
    all_categories = list(category_result.scalars())
    if not all_categories:
        return []
    category_ids = [category.id for category in all_categories]
    product_count_result = await session.execute(
        select(Product.category_id, func.count(Product.id))
        .where(Product.category_id.in_(category_ids), *public_product_clauses(Product))
        .group_by(Product.category_id)
    )
    direct_counts = {
        category_id: int(count or 0)
        for category_id, count in product_count_result.all()
    }
    children: dict[uuid.UUID | None, list[Category]] = {}
    for category in all_categories:
        children.setdefault(category.parent_id, []).append(category)

    def total_for(category: Category, seen: set[uuid.UUID]) -> int:
        if category.id in seen:
            return direct_counts.get(category.id, 0)
        next_seen = {*seen, category.id}
        return direct_counts.get(category.id, 0) + sum(
            total_for(child, next_seen)
            for child in children.get(category.id, [])
        )

    rows = []
    for category in all_categories[: max(int(limit), 1)]:
        product_count = total_for(category, set())
        row = serialize_record(category)
        row["product_count"] = product_count
        if _safe_public_display_text(row.get("name")) or _safe_public_display_text(row.get("name_en")):
            rows.append(row)
    return rows


@router.get("/api/catalog/categories")
async def catalog_categories(limit: int = Query(500, ge=1, le=5000), session: AsyncSession = Depends(get_session)):
    return {"data": await categories(limit=limit, session=session)}


@router.get("/api/catalog/admin/categories")
async def catalog_admin_categories(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    result = await session.execute(select(Category).where(Category.deleted_at.is_(None)).order_by(Category.sort_order, Category.name))
    categories = list(result.scalars())
    if not categories:
        return {"data": []}

    product_count_result = await session.execute(
        select(Product.category_id, func.count(Product.id))
        .where(Product.category_id.in_([category.id for category in categories]), *public_product_clauses(Product))
        .group_by(Product.category_id)
    )
    direct_counts = {
        category_id: int(count or 0)
        for category_id, count in product_count_result.all()
    }
    data = []
    for category in categories:
        row = serialize_record(category)
        row["direct_product_count"] = direct_counts.get(category.id, 0)
        row["product_count"] = row["direct_product_count"]
        data.append(row)
    return {"data": data}


@router.get("/brands")
async def brands(limit: int = Query(100, ge=1, le=5000), session: AsyncSession = Depends(get_session)):
    key = cache_key("catalog-brands", limit=limit)
    return await public_read_cache.get_or_set(key, lambda: _brands_uncached(limit=limit, session=session))


def _brand_payload(brand: Brand) -> dict[str, Any]:
    payload = serialize_record(brand)
    logo_url = public_brand_logo_url(payload.get("logo_url") or payload.get("logoUrl"))
    payload["logo_url"] = logo_url
    payload["logoUrl"] = logo_url
    return payload


async def _brands_uncached(limit: int, session: AsyncSession) -> list[dict[str, Any]]:
    result = await session.execute(
        select(Brand)
        .where(Brand.deleted_at.is_(None), Brand.is_active.is_(True))
        .order_by(Brand.name)
        .limit(limit)
    )
    return [
        row
        for row in (_brand_payload(item) for item in result.scalars())
        if _safe_public_display_text(row.get("name")) or _safe_public_display_text(row.get("name_en"))
    ]

@router.get("/api/catalog/brands")
async def catalog_brands(limit: int = Query(500, ge=1, le=5000), session: AsyncSession = Depends(get_session)):
    return {"data": await brands(limit=limit, session=session)}


@router.get("/api/catalog/currencies")
async def catalog_currencies(limit: int = Query(100, ge=1, le=5000), session: AsyncSession = Depends(get_session)):
    key = cache_key("catalog-currencies", limit=limit)
    return await public_read_cache.get_or_set(key, lambda: _catalog_currencies_uncached(limit=limit, session=session))


async def _catalog_currencies_uncached(limit: int, session: AsyncSession) -> dict[str, Any]:
    model = MODEL_BY_TABLE["currencies"]
    statement = select(model)
    if "deleted_at" in model.__table__.c:
        statement = statement.where(model.__table__.c.deleted_at.is_(None))
    if "is_active" in model.__table__.c:
        statement = statement.where(model.__table__.c.is_active.is_(True))
    if "status" in model.__table__.c:
        statement = statement.where(or_(
            model.__table__.c.status.is_(None),
            model.__table__.c.status.notin_(["disabled", "inactive", "deleted"]),
        ))
    if "sort_order" in model.__table__.c:
        statement = statement.order_by(model.__table__.c.sort_order)
    elif "code" in model.__table__.c:
        statement = statement.order_by(model.__table__.c.code)
    result = await session.execute(statement.limit(limit))
    rows = [serialize_record(row) for row in result.scalars()]
    if rows:
        return {"data": rows}
    if (await session.execute(select(model.__table__.c.id).limit(1))).first() is not None:
        return {"data": []}
    # Keep the customer currency selector usable on a fresh deployment before
    # the administrator has populated the currency table. These defaults match
    # the project's built-in currency configuration.
    return {
        "data": [
            {
                "id": "default-YER",
                "code": "YER",
                "name": "الريال اليمني",
                "name_en": "Yemeni Rial",
                "symbol": "ر.ي",
                "exchange_rate": 1,
                "is_default": True,
                "is_active": True,
                "sort_order": 0,
            },
            {
                "id": "default-USD",
                "code": "USD",
                "name": "الدولار الأمريكي",
                "name_en": "US Dollar",
                "symbol": "$",
                "exchange_rate": 0.0019,
                "is_default": False,
                "is_active": True,
                "sort_order": 1,
            },
            {
                "id": "default-SAR",
                "code": "SAR",
                "name": "ريال سعودي",
                "name_en": "Saudi Riyal",
                "symbol": "ر.س",
                "exchange_rate": 0.0071,
                "is_default": False,
                "is_active": True,
                "sort_order": 2,
            },
        ][: max(int(limit), 1)],
    }


@router.get("/api/catalog/admin/brands")
async def catalog_admin_brands(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    result = await session.execute(select(Brand).where(Brand.deleted_at.is_(None)).order_by(Brand.name))
    return {"data": [_brand_payload(row) for row in result.scalars()]}


@router.get("/products")
async def products(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int | None = Query(None, ge=1, le=5000),
    limit: int | None = Query(None, ge=1, le=5000),
    offset: int = Query(0, ge=0),
    featuredOnly: bool = False,
    featured: bool | None = None,
    newOnly: bool = False,
    new_only: bool | None = None,
    is_new: bool | None = None,
    onSale: bool = False,
    search: str | None = None,
    q: str | None = None,
    categoryId: str | None = None,
    categoryIds: str | None = None,
    categorySlug: str | None = None,
    categoryName: str | None = None,
    brand: str | None = None,
    brandId: str | None = None,
    brandSlug: str | None = None,
    partnerId: str | None = None,
    supplierId: str | None = None,
    mainStoreOnly: bool | None = None,
    minPrice: Decimal | None = None,
    maxPrice: Decimal | None = None,
    sort: str = "newest",
    session: AsyncSession = Depends(get_session),
):
    response = await _catalog_products_page(
        session,
        page=page if not offset else (offset // (limit or 24)) + 1,
        page_size=page_size or limit or 24,
        offset=offset,
        sort=sort,
        include_total=False,
        featured=bool(featured or featuredOnly),
        on_sale=onSale,
        new_only=bool(new_only or newOnly or is_new),
        search=q or search,
        category_id=categoryId,
        category_ids=categoryIds,
        category_slug=categorySlug,
        category_name=categoryName,
        brand=brand,
        brand_id=brandId,
        brand_slug=brandSlug,
        supplier_id=supplierId,
        partner_id=partnerId or supplierId,
        main_store_only=bool(mainStoreOnly),
        min_price=minPrice,
        max_price=maxPrice,
    )
    return response["items"]


@router.get("/api/catalog/products")
async def catalog_products(
    page: int = Query(1, ge=1),
    page_size: int | None = Query(None, ge=1, le=5000),
    limit: int | None = Query(None, ge=1, le=5000),
    offset: int | None = Query(None, ge=0),
    q: str | None = None,
    search: str | None = None,
    categoryId: str | None = None,
    categoryIds: str | None = None,
    categorySlug: str | None = None,
    categoryName: str | None = None,
    brand: str | None = None,
    brandId: str | None = None,
    brandSlug: str | None = None,
    supplierId: str | None = None,
    partnerId: str | None = None,
    mainStoreOnly: bool = False,
    featured: bool = False,
    featuredOnly: bool = False,
    newOnly: bool = False,
    new_only: bool | None = None,
    is_new: bool | None = None,
    onSale: bool = False,
    includeTotal: bool = True,
    compact: bool = False,
    minPrice: Decimal | None = None,
    maxPrice: Decimal | None = None,
    sort: str = "newest",
    session: AsyncSession = Depends(get_session),
):
    requested_page_size = page_size or limit or 20
    compact_card_response = compact or (
        requested_page_size <= 8 and bool(onSale or featured or featuredOnly)
    )
    response = await _catalog_products_page(
        session,
        page=page,
        page_size=requested_page_size,
        offset=offset,
        sort=sort,
        include_total=includeTotal and not compact_card_response,
        featured=featured or featuredOnly,
        on_sale=onSale,
        new_only=bool(new_only or newOnly or is_new),
        search=q or search,
        category_id=categoryId,
        category_ids=categoryIds,
        category_slug=categorySlug,
        category_name=categoryName,
        brand=brand,
        brand_id=brandId,
        brand_slug=brandSlug,
        supplier_id=supplierId,
        partner_id=partnerId,
        main_store_only=mainStoreOnly,
        min_price=minPrice,
        max_price=maxPrice,
    )
    return _compact_catalog_product_page(response) if compact_card_response else response


@router.get("/api/catalog/offers")
@router.get("/offers")
async def offers(
    page: int = Query(1, ge=1),
    page_size: int | None = Query(None, ge=1, le=5000),
    limit: int | None = Query(None, ge=1, le=5000),
    offset: int = Query(0, ge=0),
    q: str | None = None,
    search: str | None = None,
    categoryId: str | None = None,
    categoryIds: str | None = None,
    categorySlug: str | None = None,
    categoryName: str | None = None,
    brand: str | None = None,
    brandId: str | None = None,
    brandSlug: str | None = None,
    supplierId: str | None = None,
    partnerId: str | None = None,
    mainStoreOnly: bool = False,
    minPrice: Decimal | None = None,
    maxPrice: Decimal | None = None,
    sort: str = "discount",
    session: AsyncSession = Depends(get_session),
):
    return await _catalog_products_page(
        session,
        page=page,
        page_size=page_size or limit or 20,
        offset=offset,
        sort=sort,
        on_sale=True,
        search=q or search,
        category_id=categoryId,
        category_ids=categoryIds,
        category_slug=categorySlug,
        category_name=categoryName,
        brand=brand,
        brand_id=brandId,
        brand_slug=brandSlug,
        supplier_id=supplierId,
        partner_id=partnerId,
        main_store_only=mainStoreOnly,
        min_price=minPrice,
        max_price=maxPrice,
    )


@router.get("/products/{product_id}")
async def product_detail(product_id: str, session: AsyncSession = Depends(get_session)):
    identifier = unquote(product_id).strip()
    if not identifier:
        raise HTTPException(status_code=404, detail="product_not_found")
    return await public_read_cache.get_or_set(
        cache_key("catalog-product-detail", identifier=identifier),
        lambda: _product_detail_uncached(identifier, session),
    )


async def _product_detail_uncached(identifier: str, session: AsyncSession) -> dict[str, Any]:
    lookup_clauses = []
    try:
        lookup_clauses.append(Product.id == uuid.UUID(identifier))
    except ValueError:
        compact_uuid = decode_compact_uuid(identifier)
        if compact_uuid is not None:
            lookup_clauses.append(Product.id == compact_uuid)
    lookup_clauses.append(Product.short_code == identifier)
    lookup_clauses.extend((Product.sku == identifier, Product.previous_auto_sku == identifier))
    product = (
        await session.execute(
            select(Product).where(or_(*lookup_clauses), *public_product_clauses(Product)).limit(1)
        )
    ).scalar_one_or_none()
    validate_public_product_or_404(product)
    rows = await build_public_product_rows(session, [product], include_variants=True)
    if not rows:
        raise HTTPException(status_code=404, detail="product_not_found")
    return rows[0]


@router.get("/api/catalog/products/{identifier}")
async def catalog_product_detail(identifier: str, session: AsyncSession = Depends(get_session)):
    return {"data": await product_detail(identifier, session)}


@router.get("/partner-storefronts")
async def partner_storefronts(limit: int = Query(80, ge=1, le=5000), session: AsyncSession = Depends(get_session)):
    return await public_read_cache.get_or_set(
        cache_key("catalog-stores-v2", limit=limit),
        lambda: _partner_storefronts_uncached(limit=limit, session=session),
    )


async def _partner_storefronts_uncached(limit: int, session: AsyncSession):
    model = MODEL_BY_TABLE["partner_storefronts"]
    local_model = MODEL_BY_TABLE["local_merchants"]
    result = await session.execute(
        select(model)
        .where(public_partner_storefront_clause(model))
        .order_by(model.name)
        .limit(limit)
    )
    storefront_rows = list(result.scalars())
    local_result = await session.execute(
        select(local_model)
        .where(local_model.deleted_at.is_(None), local_model.is_active.is_(True))
        .order_by(local_model.name)
        .limit(limit)
    )
    local_merchant_rows = list(local_result.scalars())
    storefront_partner_ids = {
        value
        for item in storefront_rows
        for value in (getattr(item, "partner_id", None), getattr(item, "user_id", None))
        if value
    }
    local_merchant_ids = {getattr(item, "id", None) for item in local_merchant_rows if getattr(item, "id", None)}
    product_owner_clause = [Product.partner_id.is_(None)]
    if storefront_partner_ids:
        product_owner_clause.append(Product.partner_id.in_(storefront_partner_ids))
    if local_merchant_ids:
        product_owner_clause.append(Product.supplier_id.in_(local_merchant_ids))
    count_result = await session.execute(
        select(Product.supplier_id, Product.partner_id, func.count(Product.id))
        .where(*public_product_clauses(Product))
        .where(or_(*product_owner_clause))
        .group_by(Product.supplier_id, Product.partner_id)
    )
    partner_product_counts: dict[Any, int] = {}
    local_product_counts: dict[Any, int] = {}
    main_store_count = 0
    for supplier_id, partner_id, count in count_result.all():
        safe_count = int(count or 0)
        if partner_id is None and supplier_id not in local_merchant_ids:
            main_store_count += safe_count
        if partner_id is not None:
            partner_product_counts[partner_id] = partner_product_counts.get(partner_id, 0) + safe_count
        if supplier_id in local_merchant_ids:
            local_product_counts[supplier_id] = local_product_counts.get(supplier_id, 0) + safe_count
    rows = []
    if main_store_count > 0:
        rows.append(public_main_storefront_response(products_count=main_store_count))
    store_rows = [(item, False) for item in storefront_rows] + [(item, True) for item in local_merchant_rows]
    store_rows.sort(key=lambda entry: str(getattr(entry[0], "name", None) or "").casefold())
    for item, is_local_merchant in store_rows:
        if _safe_public_display_text(getattr(item, "name", None)):
            partner_values = {
                value
                for value in (getattr(item, "partner_id", None), getattr(item, "user_id", None))
                if value
            }
            if is_local_merchant:
                count = int(local_product_counts.get(item.id, 0) or 0)
            else:
                count = sum(int(partner_product_counts.get(value, 0) or 0) for value in partner_values)
            # Each row above is an active storefront. Keep an approved partner
            # discoverable before its first product is published as well.
            rows.append(
                public_storefront_response(
                    item,
                    products_count=count,
                    public_id=item.id if is_local_merchant else None,
                    store_type="local" if is_local_merchant else "partner",
                )
            )
    # A partner id without a real storefront record is not a customer-facing
    # store. Do not invent a UUID-based name for it in the public catalog.
    return rows[:limit]


MAX_CATALOG_IMAGE_BYTES = 12 * 1024 * 1024
CATALOG_IMAGE_CACHE_MAX_BYTES = 64 * 1024 * 1024
CATALOG_IMAGE_CACHE_MAX_ENTRIES = 512

_catalog_image_client: httpx.AsyncClient | None = None
_catalog_image_cache: OrderedDict[str, tuple[bytes, str, str]] = OrderedDict()
_catalog_image_cache_bytes = 0
_catalog_image_locks: dict[str, asyncio.Lock] = {}


def start_catalog_image_proxy() -> httpx.AsyncClient:
    """Create one pooled upstream client for the lifetime of the API process."""
    global _catalog_image_client
    if _catalog_image_client is None or _catalog_image_client.is_closed:
        _catalog_image_client = httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=5.0, read=15.0, write=5.0, pool=5.0),
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=30.0),
            follow_redirects=False,
            headers={"Accept": "image/*", "User-Agent": "LuxuryShoppingImageProxy/1.0"},
        )
    return _catalog_image_client


async def close_catalog_image_proxy() -> None:
    global _catalog_image_client
    client = _catalog_image_client
    _catalog_image_client = None
    if client is not None and not client.is_closed:
        await client.aclose()


def _catalog_image_variant_key(relative: str, width: int | None, quality: int) -> str:
    return f"{relative}|w={width or 0}|q={quality if width is not None else 0}"


def _catalog_image_relative_path(image_path: str) -> str:
    relative = str(image_path or "").replace("\\", "/").lstrip("/").removeprefix("v2/")
    if not relative or ".." in Path(relative).parts:
        raise HTTPException(status_code=404, detail="image_not_found")
    return relative


def _catalog_image_cache_get(key: str) -> tuple[bytes, str, str] | None:
    entry = _catalog_image_cache.get(key)
    if entry is not None:
        _catalog_image_cache.move_to_end(key)
    return entry


def _catalog_image_cache_put(key: str, entry: tuple[bytes, str, str]) -> None:
    global _catalog_image_cache_bytes
    data, _, _ = entry
    if len(data) > CATALOG_IMAGE_CACHE_MAX_BYTES:
        return
    previous = _catalog_image_cache.pop(key, None)
    if previous is not None:
        _catalog_image_cache_bytes -= len(previous[0])
    _catalog_image_cache[key] = entry
    _catalog_image_cache_bytes += len(data)
    while (
        len(_catalog_image_cache) > CATALOG_IMAGE_CACHE_MAX_ENTRIES
        or _catalog_image_cache_bytes > CATALOG_IMAGE_CACHE_MAX_BYTES
    ):
        _, removed = _catalog_image_cache.popitem(last=False)
        _catalog_image_cache_bytes -= len(removed[0])


def _catalog_image_response(
    request: Request,
    entry: tuple[bytes, str, str],
    *,
    cache_status: str,
) -> Response:
    data, media_type, etag = entry
    headers = {
        "Cache-Control": "public, max-age=31536000, s-maxage=31536000, immutable",
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
        "X-Image-Cache": cache_status,
    }
    candidates = {
        value.strip()
        for value in str(request.headers.get("if-none-match") or "").split(",")
        if value.strip()
    }
    if etag in candidates or "*" in candidates:
        return Response(status_code=304, headers=headers)
    return Response(data, media_type=media_type, headers=headers)


async def _load_catalog_image_variant(
    relative: str,
    *,
    width: int | None,
    quality: int,
) -> tuple[bytes, str, str]:
    # Legacy banner records may point at the public site's hashed /assets
    # files, while older catalog records point at the historical image CDN.
    # Keep both upstreams explicit; this remains an allow-listed image proxy,
    # never a general URL fetcher.
    upstream_host = "luxuryshoppings.com" if relative.lower().startswith("assets/") else "images.luxuryshoppings.com"
    source = f"https://{upstream_host}/{relative}"
    try:
        client = start_catalog_image_proxy()
        async with client.stream("GET", source) as upstream:
            if upstream.status_code != 200:
                raise HTTPException(status_code=404, detail="image_not_found")
            declared_size = int(upstream.headers.get("content-length") or 0)
            if declared_size > MAX_CATALOG_IMAGE_BYTES:
                raise HTTPException(status_code=413, detail="image_too_large")
            chunks: list[bytes] = []
            total = 0
            async for chunk in upstream.aiter_bytes(64 * 1024):
                total += len(chunk)
                if total > MAX_CATALOG_IMAGE_BYTES:
                    raise HTTPException(status_code=413, detail="image_too_large")
                chunks.append(chunk)
            if declared_size and total != declared_size:
                raise HTTPException(status_code=502, detail="image_incomplete")
    except HTTPException:
        raise
    except (httpx.HTTPError, OSError, ValueError) as error:
        raise HTTPException(status_code=502, detail="image_upstream_unavailable") from error
    canonical = await asyncio.to_thread(
        _canonicalize_catalog_image,
        b"".join(chunks),
        max_width=width,
        quality=quality,
    )
    if canonical is None:
        raise HTTPException(status_code=502, detail="image_invalid")
    data, media_type = canonical
    return data, media_type, f'"{hashlib.sha256(data).hexdigest()}"'


async def _load_catalog_image_fingerprint(relative: str) -> tuple[str, str | None]:
    """Read immutable image metadata without downloading the image body."""
    upstream_host = "luxuryshoppings.com" if relative.lower().startswith("assets/") else "images.luxuryshoppings.com"
    source = f"https://{upstream_host}/{relative}"
    try:
        client = start_catalog_image_proxy()
        upstream = await client.head(source)
        if upstream.status_code != 200:
            raise HTTPException(status_code=404, detail="image_not_found")
        declared_size = int(upstream.headers.get("content-length") or 0)
        if declared_size > MAX_CATALOG_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="image_too_large")
        media_type = str(upstream.headers.get("content-type") or "image/webp").split(";", 1)[0].strip()
        if not media_type.lower().startswith("image/"):
            raise HTTPException(status_code=502, detail="image_invalid")
        checksum = str(
            upstream.headers.get("x-amz-meta-sha256")
            or upstream.headers.get("etag")
            or ""
        ).strip()
        return media_type, checksum or None
    except HTTPException:
        raise
    except (httpx.HTTPError, OSError, ValueError) as error:
        raise HTTPException(status_code=502, detail="image_upstream_unavailable") from error


def _catalog_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _canonicalize_catalog_image(
    data: bytes,
    *,
    max_width: int | None = None,
    quality: int = 82,
) -> tuple[bytes, str] | None:
    media_type = _catalog_image_mime(data)
    if media_type is None:
        return None
    # A legacy object can be named .webp while carrying JPEG bytes and omit
    # only the terminal EOI marker. Restore that marker before decoding.
    if media_type == "image/jpeg" and not data.endswith(b"\xff\xd9"):
        data = data + b"\xff\xd9"
    try:
        from PIL import Image, ImageOps, ImageSequence

        with Image.open(BytesIO(data)) as image:
            image.load()
            if media_type == "image/webp" and max_width is None:
                return data, media_type

            def prepare(frame):
                oriented = ImageOps.exif_transpose(frame)
                has_alpha = oriented.mode in {"RGBA", "LA"} or "transparency" in oriented.info
                converted = oriented.convert("RGBA" if has_alpha else "RGB")
                if max_width is not None and converted.width > max_width:
                    target_height = max(1, round(converted.height * max_width / converted.width))
                    converted = converted.resize((max_width, target_height), Image.Resampling.LANCZOS)
                return converted

            output = BytesIO()
            options = {"quality": 92 if max_width is None else quality, "method": 4}
            if max_width is None and getattr(image, "is_animated", False):
                loop = image.info.get("loop", 1)
                durations = []
                frames = []
                for frame in ImageSequence.Iterator(image):
                    frames.append(prepare(frame))
                    durations.append(frame.info.get("duration", 100))
                frames[0].save(output, format="WEBP", save_all=True, append_images=frames[1:],
                               duration=durations, loop=loop, **options)
            else:
                prepare(image).save(output, format="WEBP", **options)
            return output.getvalue(), "image/webp"
    except Exception:
        return None


@router.get("/catalog/brand-logo/{file_id}")
async def catalog_brand_logo(file_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    """Serve a public brand logo saved by the secure file upload flow."""
    asset = await session.get(FileAsset, file_id)
    if (
        asset is None
        or asset.deleted_at is not None
        or asset.policy_key != "site_asset"
        or asset.visibility != "public"
        or asset.status != "available"
        or asset.scan_status not in {"clean", "not_required"}
        or not str(asset.content_type or "").lower().startswith("image/")
    ):
        raise HTTPException(status_code=404, detail="brand_logo_not_found")

    response_headers = {
        "Cache-Control": "public, max-age=86400, s-maxage=604800, immutable",
        "X-Content-Type-Options": "nosniff",
    }
    if asset.storage_provider == "cloudflare_r2":
        try:
            r2_response = storage._r2_client().get_object(
                Bucket=str(storage.settings.r2_bucket),
                Key=str(asset.storage_key),
            )
            body = r2_response.get("Body")
            if body is None:
                raise HTTPException(status_code=404, detail="brand_logo_not_found")
            data = body.read()
            body.close()
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=404, detail="brand_logo_not_found") from exc
        return Response(data, media_type=asset.content_type, headers=response_headers)

    if asset.storage_provider != "local_uploads":
        raise HTTPException(status_code=404, detail="brand_logo_not_found")
    target = storage._safe_join(asset.storage_key)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="brand_logo_not_found")
    return Response(target.read_bytes(), media_type=asset.content_type, headers=response_headers)


@router.head("/catalog/image-proxy/{image_path:path}")
async def catalog_image_proxy_head(image_path: str):
    """Expose the immutable object fingerprint for gallery de-duplication."""
    relative = _catalog_image_relative_path(image_path)
    _, etag = await _load_catalog_image_fingerprint(relative)
    headers = {
        "Cache-Control": "public, max-age=31536000, s-maxage=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
        "X-Image-Cache": "METADATA",
    }
    if etag:
        headers["ETag"] = etag
    return Response(status_code=200, media_type="image/webp", headers=headers)


@router.get("/catalog/image-proxy/{image_path:path}")
async def catalog_image_proxy(
    request: Request,
    image_path: str,
    width: int | None = Query(None, alias="w", ge=64, le=1600),
    quality: int = Query(82, alias="q", ge=55, le=90),
):
    """Serve legacy CDN images with bytes and Content-Type aligned.

    This route is deliberately allow-listed to one historical image hostname;
    it is not a general URL fetcher and therefore cannot become an SSRF proxy.
    """
    relative = _catalog_image_relative_path(image_path)
    variant_key = _catalog_image_variant_key(relative, width, quality)
    cached = _catalog_image_cache_get(variant_key)
    if cached is not None:
        return _catalog_image_response(request, cached, cache_status="HIT")

    lock = _catalog_image_locks.setdefault(variant_key, asyncio.Lock())
    async with lock:
        cached = _catalog_image_cache_get(variant_key)
        if cached is not None:
            return _catalog_image_response(request, cached, cache_status="HIT")
        entry = await _load_catalog_image_variant(relative, width=width, quality=quality)
        _catalog_image_cache_put(variant_key, entry)
        return _catalog_image_response(request, entry, cache_status="MISS")


@router.get("/stores")
@router.get("/partners")
async def public_stores(limit: int = Query(500, ge=1, le=5000), session: AsyncSession = Depends(get_session)):
    return await partner_storefronts(limit=limit, session=session)


@router.get("/api/catalog/stores")
async def catalog_stores(limit: int = Query(500, ge=1, le=5000), session: AsyncSession = Depends(get_session)):
    return {"data": await partner_storefronts(limit=limit, session=session)}


@router.get("/cart")
async def get_cart(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(UserCart, Product)
        .join(Product, Product.id == UserCart.product_id)
        .where(UserCart.user_id == user.id)
        .order_by(UserCart.created_at.desc())
    )
    rows = []
    for item, product in result.all():
        row = serialize_record(item)
        row["product"] = await _product_payload(session, product)
        variant = None
        if item.variant_id:
            variant = await session.get(ProductVariant, item.variant_id)
        try:
            await eligible_line(
                session,
                product=product,
                variant=variant,
                variant_id=item.variant_id,
                quantity=parse_strict_quantity(item.quantity),
            )
            row["is_available_for_checkout"] = True
            row["availability_status"] = "available"
        except HTTPException as exc:
            row["is_available_for_checkout"] = False
            row["availability_status"] = "unavailable"
            row["availability_error"] = exc.detail
        rows.append(row)
    return rows


@router.get("/api/cart")
async def api_get_cart(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    return {"data": await get_cart(user, session)}


async def _locked_cart_catalog(session: AsyncSession, product_ids: set[uuid.UUID], variant_ids: set[uuid.UUID]):
    products = (await session.execute(select(Product).where(Product.id.in_(product_ids)).order_by(Product.id).with_for_update())).scalars()
    variants = (await session.execute(select(ProductVariant).where(ProductVariant.id.in_(variant_ids)).order_by(ProductVariant.id).with_for_update())).scalars() if variant_ids else []
    return {product.id: product for product in products}, {variant.id: variant for variant in variants}


@router.put("/api/cart")
async def api_sync_cart(request: Request, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    items = body.get("items") if isinstance(body, dict) else []
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="items_required")
    validated: list[tuple[uuid.UUID, uuid.UUID | None, int]] = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            raise HTTPException(400, "invalid_cart_item")
        product_id = _uuid(item.get("productId") or item.get("product_id"), "productId")
        variant_id = _uuid(item.get("variantId") or item.get("variant_id"), "variantId") if item.get("variantId") or item.get("variant_id") else None
        quantity = parse_strict_quantity(item.get("quantity") if "quantity" in item else 1)
        if (product_id, variant_id) in seen:
            raise HTTPException(422, "duplicate_cart_item")
        seen.add((product_id, variant_id))
        validated.append((product_id, variant_id, quantity))
    products, variants = await _locked_cart_catalog(session, {item[0] for item in validated}, {item[1] for item in validated if item[1]})
    for product_id, variant_id, quantity in validated:
        await eligible_line(session, product=products.get(product_id), variant=variants.get(variant_id), variant_id=variant_id, quantity=quantity)
    await session.execute(delete(UserCart).where(UserCart.user_id == user.id))
    rows = []
    for product_id, variant_id, quantity in validated:
        row = UserCart(user_id=user.id, product_id=product_id, variant_id=variant_id, quantity=quantity)
        session.add(row)
        rows.append(row)
    await session.commit()
    return {"data": [serialize_record(row) for row in rows]}


@router.post("/api/catalog/cart/hydrate")
async def api_hydrate_cart(request: Request, session: AsyncSession = Depends(get_session)):
    body = await request.json()
    items = body.get("items") if isinstance(body, dict) else []
    product_ids = []
    variant_ids = []
    for item in items if isinstance(items, list) else []:
        try:
            product_ids.append(uuid.UUID(str(item.get("productId") or item.get("product_id"))))
        except Exception:
            pass
        if item.get("variantId") or item.get("variant_id"):
            try:
                variant_ids.append(uuid.UUID(str(item.get("variantId") or item.get("variant_id"))))
            except Exception:
                pass
    products = []
    variants = []
    if product_ids:
        public_products = list(
            (
                await session.execute(
                    select(Product).where(Product.id.in_(product_ids), *public_product_clauses(Product))
                )
            ).scalars()
        )
        products = await build_public_product_rows(session, public_products)
    if variant_ids:
        variants = [serialize_record(row) for row in (await session.execute(select(ProductVariant).where(ProductVariant.id.in_(variant_ids), ProductVariant.deleted_at.is_(None)))).scalars()]
    return {"products": products, "variants": variants}


@router.delete("/api/cart")
async def api_clear_cart(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    return await clear_cart(user, session)


@router.post("/cart")
async def add_cart(
    request: Request,
    response: Response,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    product_id = _uuid(body.get("productId"), "productId")
    variant_id = _uuid(body.get("variantId"), "variantId") if body.get("variantId") else None
    quantity = parse_strict_quantity(body.get("quantity") if "quantity" in body else 1)
    product = (
        await session.execute(select(Product).where(Product.id == product_id).with_for_update())
    ).scalar_one_or_none()
    variant = None
    if variant_id:
        variant = (
            await session.execute(select(ProductVariant).where(ProductVariant.id == variant_id).with_for_update())
        ).scalar_one_or_none()
    await _advisory_xact_lock(session, f"cart:{user.id}:{product_id}:{variant_id or 'no-variant'}")
    result = await session.execute(
        select(UserCart).where(
            UserCart.user_id == user.id,
            UserCart.product_id == product_id,
            UserCart.variant_id.is_(variant_id) if variant_id is None else UserCart.variant_id == variant_id,
        ).with_for_update()
    )
    item = result.scalar_one_or_none()
    target_quantity = (item.quantity if item else 0) + quantity
    await eligible_line(
        session,
        product=product,
        variant=variant,
        variant_id=variant_id,
        quantity=target_quantity,
    )
    if item:
        item.quantity = target_quantity
    else:
        item = UserCart(user_id=user.id, product_id=product_id, variant_id=variant_id, quantity=quantity)
        session.add(item)
        response.status_code = 201
    await session.commit()
    row = serialize_record(item)
    row["product"] = await _product_payload(session, product)
    return row


@router.patch("/cart/{cart_id}")
async def update_cart(
    cart_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    quantity = parse_strict_quantity(body.get("quantity"))
    result = await session.execute(
        select(UserCart).where(UserCart.id == cart_id, UserCart.user_id == user.id).with_for_update()
    )
    item = result.scalar_one_or_none()
    if item is None:
        raise HTTPException(status_code=404, detail="cart_item_not_found")
    product = (
        await session.execute(select(Product).where(Product.id == item.product_id).with_for_update())
    ).scalar_one_or_none()
    variant = None
    if item.variant_id:
        variant = (
            await session.execute(select(ProductVariant).where(ProductVariant.id == item.variant_id).with_for_update())
        ).scalar_one_or_none()
    # A cart line may become unavailable after it was added. Let the customer
    # reduce that held line, while retaining the stock limit for an increase.
    await eligible_line(
        session,
        product=product,
        variant=variant,
        variant_id=item.variant_id,
        quantity=quantity,
        allow_out_of_stock=quantity < item.quantity,
    )
    item.quantity = quantity
    await session.commit()
    return serialize_record(item)


@router.delete("/cart/{cart_id}")
async def delete_cart(cart_id: uuid.UUID, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    result = await session.execute(delete(UserCart).where(UserCart.id == cart_id, UserCart.user_id == user.id))
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="cart_item_not_found")
    await session.commit()
    return {"ok": True}


@router.delete("/cart")
async def clear_cart(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    await session.execute(delete(UserCart).where(UserCart.user_id == user.id))
    await session.commit()
    return {"ok": True}


@router.get("/wishlist")
async def get_wishlist(limit: int = Query(500, ge=1, le=2000), user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    result = await session.execute(select(Wishlist).where(Wishlist.user_id == user.id).limit(limit))
    return [serialize_record(row) for row in result.scalars()]


@router.post("/wishlist")
async def add_wishlist(request: Request, response: Response, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    product_id = _uuid(body.get("productId"), "productId")
    product = await session.get(Product, product_id)
    # A wishlist is a saved reference, not a purchase reservation. Keep the
    # public-catalog checks, but do not reject products that are temporarily
    # out of stock; stock is enforced by cart and checkout operations.
    await validate_product_for_sale(session, product)
    existing = await session.execute(select(Wishlist).where(Wishlist.user_id == user.id, Wishlist.product_id == product_id))
    item = existing.scalar_one_or_none()
    if item is None:
        item = Wishlist(user_id=user.id, product_id=product_id)
        session.add(item)
        response.status_code = 201
        await session.commit()
    return serialize_record(item)


@router.delete("/wishlist/{product_id}")
async def delete_wishlist(product_id: uuid.UUID, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    await session.execute(delete(Wishlist).where(Wishlist.user_id == user.id, Wishlist.product_id == product_id))
    await session.commit()
    return Response(status_code=204)


async def _visible_orders(
    session: AsyncSession,
    user: User,
    roles: set[str],
    scope: str | None,
    limit: int,
    partner_id: uuid.UUID | None = None,
    before: Order | None = None,
):
    statement = select(Order).where(Order.deleted_at.is_(None))
    if scope == "admin":
        if partner_id is not None:
            order_ids = select(OrderItem.order_id).where(OrderItem.partner_id == partner_id)
            statement = statement.where(Order.id.in_(order_ids))
    elif scope == "partner" and "partner" in roles:
        order_ids = select(OrderItem.order_id).where(OrderItem.partner_id == user.id)
        statement = statement.where(Order.id.in_(order_ids))
    else:
        statement = statement.where(Order.user_id == user.id)
    if before is not None:
        statement = statement.where(or_(
            Order.created_at < before.created_at,
            and_(Order.created_at == before.created_at, Order.id < before.id),
        ))
    result = await session.execute(statement.order_by(Order.created_at.desc(), Order.id.desc()).limit(limit))
    return list(result.scalars())


def _manual_order_customer_name(order: Order) -> str:
    extra = getattr(order, "extra_data", None)
    customer = extra.get("customer") if isinstance(extra, dict) else None
    if not isinstance(customer, dict):
        return ""
    name = customer.get("full_name") or customer.get("fullName") or customer.get("name")
    return name.strip() if isinstance(name, str) else ""


async def _attach_current_customer_name(
    session: AsyncSession,
    order: Order,
    payload: dict[str, Any],
) -> None:
    manual_name = _manual_order_customer_name(order)
    if manual_name:
        payload["customer_name"] = manual_name
        address = payload.get("shipping_address")
        if isinstance(address, dict):
            payload["shipping_address"] = {**address, "full_name": manual_name}
        return
    user_id = getattr(order, "user_id", None)
    if user_id is None:
        return
    profile_result = await session.execute(
        select(Profile.full_name).where(
            Profile.user_id == user_id,
            Profile.deleted_at.is_(None),
        )
    )
    full_name = profile_result.scalar_one_or_none()
    current_name = str(full_name).strip() if full_name is not None else ""
    if not current_name:
        return
    payload["customer_name"] = current_name
    address = payload.get("shipping_address")
    if isinstance(address, dict):
        payload["shipping_address"] = {
            **address,
            "full_name": current_name,
        }


async def _attach_current_customer_names(
    session: AsyncSession,
    orders: list[Order],
    payloads: list[dict[str, Any]],
) -> None:
    user_ids = {
        order.user_id
        for order in orders
        if getattr(order, "user_id", None) is not None
    }
    if not user_ids:
        return
    profile_result = await session.execute(
        select(Profile.user_id, Profile.full_name).where(
            Profile.user_id.in_(user_ids),
            Profile.deleted_at.is_(None),
        )
    )
    current_names = {
        str(user_id): str(full_name).strip()
        for user_id, full_name in profile_result.all()
        if full_name is not None and str(full_name).strip()
    }
    for order, payload in zip(orders, payloads):
        current_name = _manual_order_customer_name(order) or current_names.get(str(getattr(order, "user_id", "")))
        if not current_name:
            continue
        payload["customer_name"] = current_name
        address = payload.get("shipping_address")
        if isinstance(address, dict):
            payload["shipping_address"] = {
                **address,
                "full_name": current_name,
            }


async def _payment_receipts_by_order(
    session: AsyncSession,
    order_ids: list[uuid.UUID],
) -> dict[uuid.UUID, list[Any]]:
    if not order_ids:
        return {}
    receipt_model = MODEL_BY_TABLE["payment_receipts"]
    result = await session.execute(
        select(receipt_model)
        .where(
            receipt_model.order_id.in_(order_ids),
            receipt_model.deleted_at.is_(None),
        )
        .order_by(receipt_model.created_at.desc())
    )
    rows: dict[uuid.UUID, list[Any]] = {}
    for receipt in result.scalars():
        rows.setdefault(receipt.order_id, []).append(receipt)
    return rows


def _attach_receipts_to_payment_payloads(
    payment_payloads: list[dict[str, Any]],
    receipts: list[Any],
) -> None:
    used_receipt_ids: set[str] = set()
    for payment in payment_payloads:
        current_ref = str(
            payment.get("receipt_url") or payment.get("receiptPath") or ""
        ).strip()
        if current_ref.lower().startswith("receipt:"):
            used_receipt_ids.add(current_ref.split(":", 1)[1])
            payment.setdefault("payment_receipt_id", current_ref.split(":", 1)[1])

    for payment in payment_payloads:
        current_ref = str(
            payment.get("receipt_url") or payment.get("receiptPath") or ""
        ).strip()
        if current_ref:
            continue
        receipt = next(
            (item for item in receipts if str(item.id) not in used_receipt_ids),
            None,
        )
        if receipt is None:
            break
        receipt_ref = f"receipt:{receipt.id}"
        payment.update(
            {
                "receipt_url": receipt_ref,
                "receiptPath": receipt_ref,
                "payment_receipt_id": str(receipt.id),
                "payment_receipt_status": str(receipt.status or "pending_review"),
            }
        )
        used_receipt_ids.add(str(receipt.id))

    by_id = {str(receipt.id): receipt for receipt in receipts}
    for payment in payment_payloads:
        receipt = by_id.get(str(payment.get("payment_receipt_id") or ""))
        if receipt is not None:
            payment["receipt_urls"] = receipt_references(receipt)


def _attach_latest_receipt_to_order_payload(
    payload: dict[str, Any],
    receipts: list[Any],
) -> None:
    if not receipts:
        return
    latest = receipts[0]
    receipt_ref = f"receipt:{latest.id}"
    payload["receipt_urls"] = list(dict.fromkeys(ref for receipt in receipts for ref in receipt_references(receipt)))
    payload["receipt_url"] = receipt_ref
    payload["receiptPath"] = receipt_ref
    payload["payment_receipt_id"] = str(latest.id)
    payload["payment_receipt_status"] = str(latest.status or "pending_review")


async def _serialize_orders_with_financials(session: AsyncSession, orders: list[Order]) -> list[dict[str, Any]]:
    """Return order rows with one consistent paid/remaining summary.

    The checkout model stores verified receipts in ``payments`` while the
    administration panel also records manual payment entries in
    ``order_payments``. Both are valid ledger sources; pending entries are
    deliberately excluded from the paid amount.
    """
    payloads = [_serialize_order(order) for order in orders]
    if not orders:
        return payloads

    # ``shipping_address.full_name`` is an order-time snapshot.  The admin
    # list must use the current profile name so it cannot disagree with the
    # order details view after a customer edits their profile.
    await _attach_current_customer_names(session, orders, payloads)

    order_ids = [order.id for order in orders]
    receipts_by_order = await _payment_receipts_by_order(session, order_ids)
    for order, payload in zip(orders, payloads):
        _attach_latest_receipt_to_order_payload(
            payload,
            receipts_by_order.get(order.id, []),
        )
    # The admin order-linking screen uses this endpoint to compare a local
    # order with an international request.  Returning only the order header
    # leaves legacy/production rows looking like "0 products" and makes a
    # safe manual match impossible.  Load the immutable order-line snapshot
    # in the same response instead of making the renderer guess from totals.
    item_result = await session.execute(
        select(OrderItem)
        .where(OrderItem.order_id.in_(order_ids))
        .order_by(OrderItem.created_at)
    )
    items_by_order: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for item in item_result.scalars():
        items_by_order.setdefault(item.order_id, []).append(serialize_record(item))
    for order, payload in zip(orders, payloads):
        payload["items"] = items_by_order.get(order.id, [])

    paid_by_order = await confirmed_order_payment_totals(session, order_ids)

    for order, payload in zip(orders, payloads):
        paid = paid_by_order.get(order.id, Decimal("0.00"))
        total = _money(payload.get("total"))
        payload["paid_amount"] = format(money(paid), "f")
        payload["remaining_balance"] = format(money(max(total - paid, Decimal("0.00"))), "f")
        if "payment_status" in payload and str(payload.get("payment_status") or "").lower() not in {"refunded", "partial_refund", "partially_refunded", "rejected"}:
            payload["payment_status"] = "paid" if total > 0 and paid >= total else "partial" if paid > 0 else "pending"
        payload.setdefault("shipping_cost", payload.get("shipping_total", "0"))
    await _attach_courier_assignments(session, orders, payloads)
    return payloads


@router.get("/orders/counts")
@router.get("/api/orders/counts")
async def customer_order_counts(
    user: User = Depends(current_bearer_user),
    session: AsyncSession = Depends(get_session),
):
    # Match the mobile profile: merge the three sources, then count the latest
    # 20 customer orders. Keep ownership in each branch, even for staff users.
    sources = []
    for source, model in (
        ("store", Order),
        ("local", MODEL_BY_TABLE["local_shopping_requests"]),
        ("international", MODEL_BY_TABLE["international_orders"]),
    ):
        sources.append(select(
            model.id, model.status, model.created_at, model.extra_data,
            (model.payment_status if source == "store" else literal(None)).label("payment_status"),
            (model.total if source == "store" else model.amount).label("total"),
            literal(source).label("source"),
        ).where(model.user_id == user.id, model.deleted_at.is_(None)))
    merged = union_all(*sources).subquery()
    rows = (await session.execute(
        select(merged).order_by(merged.c.created_at.desc().nulls_last(), merged.c.id).limit(20)
    )).mappings().all()

    # /orders derives confirmed payments from both existing ledgers. Only
    # load payment totals for the small, visible store-order subset.
    store_ids = [row["id"] for row in rows if row["source"] == "store"]
    paid_by_order = await confirmed_order_payment_totals(session, store_ids)

    counts = dict.fromkeys(("unpaid", "processing", "shipped", "review", "returns"), 0)
    for row in rows:
        status = str(row["status"] or ("" if row["source"] == "store" else "pending")).strip().lower()
        if not status and row["source"] != "store":
            status = "pending"
        payment = _dashboard_payment_status(row, paid_by_order)
        counts["unpaid"] += payment in {"", "unpaid", "pending_payment", "waiting_customer_payment"}
        counts["processing"] += status in {"new", "pending", "processing", "processed"}
        counts["shipped"] += status in {"shipping", "shipped", "in_transit", "delivering", "delivered", "completed"}
        counts["review"] += status in {"delivered", "completed"}
        counts["returns"] += status in {"returning", "returned", "refunded"}
    return {"data": counts}


def _dashboard_number(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else Decimal("0")
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")


def _dashboard_payment_status(row: Any, paid_by_order: dict[uuid.UUID, Decimal]) -> str:
    """Use the same source-specific normalization as mobile AppOrder factories."""
    extra = row["extra_data"] if isinstance(row["extra_data"], dict) else {}
    if row["source"] == "store":
        payment = str(row["payment_status"] or "").strip().lower()
        paid = paid_by_order.get(row["id"], Decimal("0"))
        if paid > 0 and payment not in {"refunded", "partial_refund", "partially_refunded"}:
            total = _dashboard_number(row["total"])
            return "paid" if total > 0 and paid >= total else "partial"
        return payment if payment in {"refunded", "partial_refund", "partially_refunded", "rejected"} else "unpaid"

    raw = extra.get("payment_status")
    if raw is None:
        raw = extra.get("paymentStatus")
    if row["source"] == "international":
        return str(raw or "unpaid").strip().lower() or "unpaid"

    if raw is None:
        raw = extra.get("payment")
    payment = str(raw or "").strip().lower()
    totals = (extra.get("final_price"), extra.get("finalPrice"), row["total"], extra.get("total"),
              extra.get("estimated_price"), extra.get("estimatedAmount"))
    total = next((number for value in totals if (number := _dashboard_number(value)) > 0), Decimal("0"))
    raw_paid = next((extra[key] for key in ("paid_amount", "paidAmount", "paid") if extra.get(key) is not None), None)
    paid = _dashboard_number(raw_paid)
    if (paid > 0 and total > 0 and paid >= total) or payment in {"paid", "payment_approved", "approved", "completed"}:
        return "paid"
    if paid > 0 or payment in {"partial", "partially_paid"}:
        return "partial"
    if payment in {"pending", "under_review", "manual_review"}:
        return "pending"
    if payment in {"rejected", "refunded", "partial_refund", "partially_refunded"}:
        return payment
    return "unpaid"


@router.get("/orders")
@router.get("/api/orders")
async def orders(
    request: Request,
    limit: int = Query(50, ge=1, le=1000),
    scope: str | None = None,
    partnerId: str | None = None,
    paged: bool = False,
    beforeOrder: uuid.UUID | None = None,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if scope == "admin":
        await require_staff_permission(session, user.id, roles, "orders.view")
    if scope == "partner" and "partner" in roles and not roles.intersection({"admin", "manager", "finance", "logistics", "staff", "employee"}):
        rows = await merchant_order_list(session, partner_id=user.id, limit=limit)
        return {"data": rows} if request.url.path.startswith("/api/") else rows
    partner_uuid = _uuid(partnerId, "partnerId") if partnerId else None
    if paged and scope == "admin" and request.url.path.startswith("/api/"):
        before = await session.get(Order, beforeOrder) if beforeOrder else None
        if beforeOrder and before is None:
            raise HTTPException(status_code=422, detail="invalid_order_cursor")
        page = await _visible_orders(session, user, roles, scope, limit + 1, partner_id=partner_uuid, before=before)
        return {
            "data": await _serialize_orders_with_financials(session, page[:limit]),
            "next_cursor": str(page[limit - 1].id) if len(page) > limit else None,
        }
    rows = await _serialize_orders_with_financials(session, await _visible_orders(session, user, roles, scope, limit, partner_id=partner_uuid))
    return {"data": rows} if request.url.path.startswith("/api/") else rows


@router.get("/api/partner/orders/count")
async def api_partner_order_count(
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if "partner" not in roles:
        raise HTTPException(status_code=403, detail="partner_required")
    return {"data": {"count": await merchant_order_count(session, partner_id=user.id)}}


@router.get("/api/partner/orders")
async def api_partner_orders(
    limit: int = Query(50, ge=1, le=1000),
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if "partner" not in roles:
        raise HTTPException(status_code=403, detail="partner_required")
    return {"data": await merchant_order_list(session, partner_id=user.id, limit=limit)}


def _partner_request_payload(row: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    notes = getattr(row, "notes", None)
    if isinstance(getattr(row, "extra_data", None), dict):
        payload.update(row.extra_data or {})
    if isinstance(notes, str) and notes.strip():
        try:
            decoded = json.loads(notes)
            if isinstance(decoded, dict):
                payload.update(decoded)
            else:
                payload.setdefault("description", notes)
        except json.JSONDecodeError:
            payload.setdefault("description", notes)
    raw_request_type = str(payload.get("request_type") or "custom").strip().lower()
    request_type = _PARTNER_REQUEST_TYPE_ALIASES.get(raw_request_type, raw_request_type)
    return {
        **serialize_record(row),
        "request_type": request_type,
        "title": payload.get("title") or "طلب تاجر",
        "product_name": payload.get("product_name") or "",
        "description": payload.get("description") or "",
        "quantity": payload.get("quantity") or 1,
        "estimated_value": payload.get("estimated_value"),
        "needed_by": payload.get("needed_by") or "",
        "priority": payload.get("priority") or "normal",
        "contact_phone": payload.get("contact_phone") or "",
        "reference_url": payload.get("reference_url") or "",
        "reviewed_at": payload.get("reviewed_at") or "",
        "reviewed_by": payload.get("reviewed_by") or "",
        "review_reason": payload.get("review_reason") or "",
    }


@router.get("/api/partner/requests")
async def api_partner_requests(
    limit: int = Query(50, ge=1, le=200),
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if "partner" not in roles:
        raise HTTPException(status_code=403, detail="partner_required")
    model = MODEL_BY_TABLE["partner_order_requests"]
    result = await session.execute(
        select(model)
        .where(model.partner_id == user.id, model.deleted_at.is_(None))
        .order_by(model.created_at.desc())
        .limit(limit)
    )
    return {"data": [_partner_request_payload(row) for row in result.scalars()]}


def _partner_request_admin_payload(
    row: Any,
    *,
    partner_email: str,
    partner_name: str | None,
    partner_store_name: str | None,
) -> dict[str, Any]:
    return {
        **_partner_request_payload(row),
        "partner_email": partner_email,
        "partner_name": partner_name or partner_store_name or partner_email,
        "partner_store_name": partner_store_name or "",
    }


@router.get("/api/admin/partner-requests")
async def api_admin_partner_requests(
    status: str | None = Query(None),
    limit: int = Query(200, ge=1, le=500),
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    await require_staff_permission(session, staff.id, roles, "partners.view")
    normalized_status = str(status or "").strip().lower()
    if normalized_status and normalized_status not in {
        "pending",
        "approved",
        "rejected",
        "draft",
        "processing",
        "completed",
        "cancelled",
    }:
        raise HTTPException(status_code=422, detail="invalid_partner_request_status")
    model = MODEL_BY_TABLE["partner_order_requests"]
    statement = (
        select(model, User.email, Profile.full_name, Profile.store_name)
        .join(User, model.partner_id == User.id)
        .outerjoin(Profile, Profile.user_id == model.partner_id)
        .where(model.deleted_at.is_(None))
        .order_by(model.created_at.desc())
        .limit(limit)
    )
    if normalized_status:
        statement = statement.where(func.lower(model.status) == normalized_status)
    result = await session.execute(statement)
    return {
        "data": [
            _partner_request_admin_payload(
                row,
                partner_email=email,
                partner_name=full_name,
                partner_store_name=store_name,
            )
            for row, email, full_name, store_name in result.all()
        ]
    }


@router.post("/api/partner/requests")
async def api_create_partner_request(
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if "partner" not in roles:
        raise HTTPException(status_code=403, detail="partner_required")
    payload = _partner_request_values(await request.json())
    model = MODEL_BY_TABLE["partner_order_requests"]
    async with session.begin_nested():
        row = model(
            partner_id=user.id,
            status="pending",
            notes=json.dumps(payload, ensure_ascii=False),
            extra_data=payload,
        )
        session.add(row)
        await session.flush()
    await session.commit()
    return {"data": _partner_request_payload(row)}


_PARTNER_REQUEST_TYPES = {"custom", "restock", "return", "sourcing", "customization", "supply", "service", "other"}
_PARTNER_REQUEST_TYPE_ALIASES = {
    "طلب تزويد بضاعة": "restock",
    "طلب تزويد البضاعة": "restock",
    "تزويد بضاعة": "restock",
    "restock_request": "restock",
    "procurement": "restock",
    "stock_replenishment": "restock",
    "طلب مخصص": "custom",
    "توفير منتج": "sourcing",
    "تخصيص منتج": "customization",
    "توريد": "supply",
    "خدمة": "service",
    "أخرى": "other",
}
_PARTNER_REQUEST_PRIORITIES = {"low", "normal", "high", "urgent"}
_PARTNER_REQUEST_EDITABLE_STATUSES = {"pending", "draft", "rejected"}


def _partner_request_values(body: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    current = dict(existing or {})
    request_type = str(body.get("request_type") if body.get("request_type") is not None else current.get("request_type") or "custom").strip().lower()
    request_type = _PARTNER_REQUEST_TYPE_ALIASES.get(request_type, request_type)
    if request_type not in _PARTNER_REQUEST_TYPES:
        raise HTTPException(status_code=422, detail="invalid_request_type")
    title = str(body.get("title") if body.get("title") is not None else current.get("title") or "").strip()
    product_name = str(body.get("product_name") if body.get("product_name") is not None else current.get("product_name") or title).strip()
    description = str(body.get("description") if body.get("description") is not None else current.get("description") or "").strip()
    if not title:
        raise HTTPException(status_code=422, detail="title_required")
    if not product_name:
        raise HTTPException(status_code=422, detail="product_name_required")
    if not description:
        raise HTTPException(status_code=422, detail="description_required")
    raw_quantity = body.get("quantity") if body.get("quantity") is not None else current.get("quantity", 1)
    try:
        quantity = int(raw_quantity)
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail="invalid_request_quantity") from error
    if quantity <= 0:
        raise HTTPException(status_code=422, detail="invalid_request_quantity")
    raw_value = body.get("estimated_value") if body.get("estimated_value") is not None else current.get("estimated_value")
    estimated_value = None if raw_value in (None, "") else str(money(raw_value))
    needed_by = str(body.get("needed_by") if body.get("needed_by") is not None else current.get("needed_by") or "").strip()
    if needed_by:
        try:
            datetime.strptime(needed_by, "%Y-%m-%d")
        except ValueError as error:
            raise HTTPException(status_code=422, detail="invalid_request_needed_by") from error
    priority = str(body.get("priority") if body.get("priority") is not None else current.get("priority") or "normal").strip().lower()
    if priority not in _PARTNER_REQUEST_PRIORITIES:
        raise HTTPException(status_code=422, detail="invalid_request_priority")
    return {
        "request_type": request_type,
        "title": title,
        "product_name": product_name,
        "description": description,
        "quantity": quantity,
        "estimated_value": estimated_value,
        "needed_by": needed_by,
        "priority": priority,
        "contact_phone": str(body.get("contact_phone") if body.get("contact_phone") is not None else current.get("contact_phone") or "").strip(),
        "reference_url": str(body.get("reference_url") if body.get("reference_url") is not None else current.get("reference_url") or "").strip(),
    }


async def _partner_request_row_or_404(
    session: AsyncSession,
    *,
    record_id: uuid.UUID,
    partner_id: uuid.UUID,
) -> Any:
    model = MODEL_BY_TABLE["partner_order_requests"]
    row = await session.get(model, record_id, with_for_update=True)
    if row is None or row.partner_id != partner_id or row.deleted_at is not None:
        raise HTTPException(status_code=404, detail="partner_request_not_found")
    if str(row.status or "pending").lower() not in _PARTNER_REQUEST_EDITABLE_STATUSES:
        raise HTTPException(status_code=409, detail="partner_request_locked")
    return row


@router.patch("/api/partner/requests/{record_id}")
async def api_update_partner_request(
    record_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if "partner" not in roles:
        raise HTTPException(status_code=403, detail="partner_required")
    row = await _partner_request_row_or_404(session, record_id=record_id, partner_id=user.id)
    values = _partner_request_values(await request.json(), _partner_request_payload(row))
    row.notes = json.dumps(values, ensure_ascii=False)
    row.extra_data = values
    await session.commit()
    return {"data": _partner_request_payload(row)}


@router.patch("/api/admin/partner-requests/{record_id}/review")
async def api_review_partner_request(
    record_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    await require_staff_permission(session, staff.id, roles, "partners.update")
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="invalid_review_payload")
    review_status = str(body.get("status") or "").strip().lower()
    if review_status not in {"approved", "rejected"}:
        raise HTTPException(status_code=422, detail="invalid_partner_request_review_status")
    review_reason = str(body.get("reason") or "").strip()
    if review_status == "rejected" and not review_reason:
        raise HTTPException(status_code=422, detail="partner_request_rejection_reason_required")

    model = MODEL_BY_TABLE["partner_order_requests"]
    row = await session.get(model, record_id, with_for_update=True)
    if row is None or row.deleted_at is not None:
        raise HTTPException(status_code=404, detail="partner_request_not_found")
    if str(row.status or "pending").lower() != "pending":
        raise HTTPException(status_code=409, detail="partner_request_already_reviewed")

    request_payload = _partner_request_payload(row)
    raw_payload = (
        dict(row.extra_data)
        if isinstance(getattr(row, "extra_data", None), dict)
        else {}
    )
    reviewed_at = datetime.now(timezone.utc).isoformat()
    raw_payload.update(
        {
            "reviewed_at": reviewed_at,
            "reviewed_by": str(staff.id),
            "review_reason": review_reason,
        }
    )
    row.extra_data = raw_payload
    row.status = review_status
    decision_label = "اعتمدت" if review_status == "approved" else "رُفضت"
    message = f"{decision_label} الإدارة طلبك الخاص: {request_payload['title']}"
    if review_reason:
        message = f"{message}. السبب: {review_reason}"
    await _create_notification(
        session,
        "notifications",
        user_id=row.partner_id,
        title="تحديث طلبك الخاص",
        body=message,
        notification_type=f"partner_request_{review_status}",
        category="partner",
        priority="high",
        action_type="open_partner_requests",
        url="/partner/requests",
        entity_type="partner_order_requests",
        entity_id=str(row.id),
        payload={
            "partner_request_id": str(row.id),
            "status": review_status,
            "review_reason": review_reason,
        },
        created_by=staff.id,
        deduplication_key=f"partner-request-review:{row.id}:{review_status}",
    )
    await session.commit()
    return {"data": _partner_request_payload(row)}


@router.delete("/api/partner/requests/{record_id}")
async def api_delete_partner_request(
    record_id: uuid.UUID,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if "partner" not in roles:
        raise HTTPException(status_code=403, detail="partner_required")
    model = MODEL_BY_TABLE["partner_order_requests"]
    row = await session.get(model, record_id, with_for_update=True)
    if row is None or row.partner_id != user.id:
        raise HTTPException(status_code=404, detail="partner_request_not_found")
    if row.deleted_at is not None or str(row.status or "").lower() == "deleted":
        return {"ok": True, "already_deleted": True}
    status = str(row.status or "pending").lower()
    if _partner_request_payload(row)["request_type"] == "restock" and status != "pending":
        raise HTTPException(status_code=409, detail="partner_request_locked")
    if status not in _PARTNER_REQUEST_EDITABLE_STATUSES:
        raise HTTPException(status_code=409, detail="partner_request_locked")
    row.deleted_at = datetime.now(timezone.utc)
    row.status = "deleted"
    await session.commit()
    return {"ok": True}


async def _create_notification(session: AsyncSession, table_name: str, **values: Any) -> None:
    if table_name == "notifications" and values.get("user_id"):
        order_id = values.get("order_id")
        if order_id is not None and not isinstance(order_id, uuid.UUID):
            order_id = _uuid(order_id, "order_id")
        payload = values.get("payload") if isinstance(values.get("payload"), dict) else {}
        if order_id is not None:
            payload = {**payload, "order_id": str(order_id)}
        await NotificationService(session).create_notification(
            NotificationPayload(
                user_id=values["user_id"],
                title=str(values.get("title") or "رفاهية التسوق"),
                body=str(values.get("body") or values.get("message") or ""),
                notification_type=str(values.get("type") or values.get("notification_type") or "message"),
                category=str(values.get("category") or "system"),
                priority=str(values.get("priority") or "normal"),
                image_url=values.get("image_url"),
                action_type=values.get("action_type"),
                action_url=values.get("url"),
                entity_type=values.get("entity_type") or ("order" if order_id else None),
                entity_id=values.get("entity_id") or (str(order_id) if order_id else None),
                order_id=order_id,
                payload=payload,
                created_by=values.get("created_by"),
                source=str(values.get("source") or "commerce"),
                deduplication_key=values.get("deduplication_key"),
                expires_at=values.get("expires_at"),
            )
        )
        return
    model = MODEL_BY_TABLE[table_name]
    session.add(model(**values))


async def _record_financial_side_effects(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    order_id: uuid.UUID,
    financials: Any,
) -> None:
    if financials.coupon_id and financials.coupon_discount > 0:
        usage_model = MODEL_BY_TABLE["coupon_usage"]
        session.add(usage_model(
            user_id=user_id,
            order_id=order_id,
            amount=financials.coupon_discount,
            extra_data={"coupon_id": financials.coupon_id, "amount": str(financials.coupon_discount)},
        ))
    if financials.loyalty_discount > 0:
        loyalty_meta = financials.breakdown.get("loyalty") if isinstance(financials.breakdown, dict) else None
        redeemed_points = loyalty_points(
            loyalty_meta.get("points") if isinstance(loyalty_meta, dict) else 0
        )
        if redeemed_points <= 0:
            raise HTTPException(status_code=500, detail="loyalty_points_missing")
        loyalty_model = MODEL_BY_TABLE["user_loyalty"]
        loyalty = (
            await session.execute(
                select(loyalty_model).where(loyalty_model.user_id == user_id).with_for_update().limit(1)
            )
        ).scalar_one_or_none()
        balance = int(money(loyalty.balance or 0)) if loyalty is not None else 0
        if loyalty is None or balance < redeemed_points:
            raise HTTPException(status_code=409, detail="insufficient_loyalty_points")
        loyalty.balance = money(balance - redeemed_points)
        tx_model = MODEL_BY_TABLE["points_transactions"]
        session.add(tx_model(
            user_id=user_id,
            order_id=order_id,
            type="redeem",
            amount=redeemed_points,
            description="Redeemed loyalty points during checkout",
            extra_data={
                "policy": "configured_point_value_yer",
                "points": redeemed_points,
                "point_value_yer": (loyalty_meta or {}).get("point_value_yer") if isinstance(loyalty_meta, dict) else None,
                "discount_yer": str(financials.loyalty_discount),
                "order_id": str(order_id),
            },
        ))


async def _validated_cart_lines(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    buy_now_item: dict[str, Any] | None = None,
) -> tuple[list[tuple[UserCart, Product, ProductVariant | None, Decimal]], Decimal, Decimal]:
    if buy_now_item is None:
        cart_result = await session.execute(
            select(UserCart).where(UserCart.user_id == user_id).with_for_update()
        )
        cart_items = list(cart_result.scalars())
    else:
        raw_variant_id = buy_now_item.get("variantId")
        cart_items = [UserCart(
            id=uuid.uuid4(),
            user_id=user_id,
            product_id=_uuid(buy_now_item.get("productId"), "productId"),
            variant_id=_uuid(raw_variant_id, "variantId") if raw_variant_id else None,
            quantity=parse_strict_quantity(buy_now_item.get("quantity", 1)),
        )]
    if not cart_items:
        raise HTTPException(status_code=400, detail="cart_empty")
    subtotal = Decimal("0.00")
    product_discount = Decimal("0.00")
    lines: list[tuple[UserCart, Product, ProductVariant | None, Decimal]] = []
    products, variants = await _locked_cart_catalog(session, {item.product_id for item in cart_items}, {item.variant_id for item in cart_items if item.variant_id})
    quantities: dict[tuple[uuid.UUID, uuid.UUID | None], int] = {}
    for item in cart_items:
        key = (item.product_id, item.variant_id)
        quantities[key] = quantities.get(key, 0) + parse_strict_quantity(item.quantity)
    for item in cart_items:
        quantity = parse_strict_quantity(item.quantity)
        product = products.get(item.product_id)
        variant = variants.get(item.variant_id)
        line = await eligible_line(
            session,
            product=product,
            variant=variant,
            variant_id=item.variant_id,
            quantity=quantities[(item.product_id, item.variant_id)],
        )
        original_unit = _line_original_unit(line.product, line.variant, line.unit_price)
        subtotal += line_total(original_unit, quantity)
        product_discount += line_total(original_unit - line.unit_price, quantity)
        lines.append((item, line.product, line.variant, line.unit_price))
    return lines, money(subtotal), money(product_discount)


def _checkout_buy_now_item(body: dict[str, Any]) -> dict[str, Any] | None:
    if "buyNowItem" not in body:
        return None
    item = body["buyNowItem"]
    if not isinstance(item, dict) or not item.get("productId"):
        raise HTTPException(status_code=400, detail="invalid_buy_now_item")
    return item


@router.post("/checkout/preview")
@router.post("/api/checkout/preview")
async def checkout_preview(
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid_checkout_request")
    validate_payment_method = await validate_payment_method_for_checkout(
        session,
        body.get("paymentMethod") or body.get("payment_method"),
    )
    shipping_address = validate_customer_checkout_address(
        body.get("shippingAddress") or body.get("shipping_address")
    )
    body = {**body, "shippingAddress": shipping_address}
    lines, subtotal, product_discount = await _validated_cart_lines(
        session, user.id, buy_now_item=_checkout_buy_now_item(body)
    )
    financials = await calculate_checkout_financials(
        session,
        user_id=user.id,
        subtotal=subtotal,
        product_discount=product_discount,
        coupon_lines=[(product, item.quantity, unit) for item, product, _variant, unit in lines],
        apply_free_shipping=True,
        apply_membership_discount=True,
        body=body,
    )
    return {
        "checkoutMode": "buy_now" if "buyNowItem" in body else "cart",
        "items": [
            {
                "cart_item_id": str(item.id),
                "product_id": str(product.id),
                "variant_id": str(variant.id) if variant else None,
                "quantity": item.quantity,
                "unit_price": str(money(unit)),
                "line_total": str(line_total(unit, item.quantity)),
            }
            for item, product, variant, unit in lines
        ],
        "unavailable_items": [],
        "subtotal": str(financials.subtotal),
        "product_discount": str(financials.product_discount),
        "coupon_discount": str(financials.coupon_discount),
        "loyalty_discount": str(financials.loyalty_discount),
        "membership_discount": str(financials.membership_discount),
        "shipping_cost": str(financials.shipping_total),
        "total": str(financials.total),
        "currency": "YER",
        "coupon_status": financials.breakdown.get("coupon"),
        "points_to_redeem": body.get("loyaltyPointsToRedeem") or body.get("loyaltyPoints") or 0,
        "validation_warnings": [],
        "pricing_version": financials.breakdown["policy"],
        "breakdown": financials.breakdown,
    }


@router.post("/orders/checkout")
async def checkout(
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid_checkout_request")
    payment_method = await validate_payment_method_for_checkout(
        session,
        body.get("paymentMethod") or body.get("payment_method"),
    )
    shipping_address = validate_customer_checkout_address(
        body.get("shippingAddress") or body.get("shipping_address")
    )
    body = {**body, "shippingAddress": shipping_address}
    key = _normalize_idempotency_key(idempotency_key or body.get("idempotencyKey"))
    request_hash = _request_hash(body)
    if key:
        await _advisory_xact_lock(session, f"idempotency:/orders/checkout:{key}")
        existing = await session.execute(select(Order).where(Order.idempotency_key == str(key)))
        order = existing.scalar_one_or_none()
        if order:
            return _idempotency_replay_response(
                order,
                actor_id=user.id,
                endpoint="/orders/checkout",
                request_hash=request_hash,
            )
    async with session.begin_nested():
        lines, subtotal, product_discount = await _validated_cart_lines(
            session, user.id, buy_now_item=_checkout_buy_now_item(body)
        )
        financials = await calculate_checkout_financials(
            session,
            user_id=user.id,
            subtotal=subtotal,
            product_discount=product_discount,
            coupon_lines=[(product, item.quantity, unit) for item, product, _variant, unit in lines],
            apply_free_shipping=True,
            apply_membership_discount=True,
            body=body,
        )
        marketer = await active_marketer_for_code(session, body.get("referral_code"))
        order = Order(
            user_id=user.id,
            status="pending",
            subtotal=financials.subtotal,
            shipping_total=financials.shipping_total,
            discount_total=financials.discount_total,
            total=financials.total,
            currency_code="YER",
            payment_method=payment_method,
            payment_status="pending",
            shipping_address=shipping_address,
            notes=body.get("notes"),
            idempotency_key=str(key) if key else None,
            extra_data={
                "financial_breakdown": financials.breakdown,
                "coupon_id": financials.coupon_id,
                "shipping_source": financials.shipping_source,
                **(
                    {"marketer_id": str(marketer.id)}
                    if marketer is not None and marketer.user_id != user.id
                    else {}
                ),
                **({
                    "idempotency_actor_id": str(user.id),
                    "idempotency_endpoint": "/orders/checkout",
                    "idempotency_request_hash": request_hash,
                } if key else {}),
            },
        )
        session.add(order)
        await session.flush()
        await _record_financial_side_effects(
            session,
            user_id=user.id,
            order_id=order.id,
            financials=financials,
        )
        for item, product, variant, calculated_unit_price in lines:
            order_item = OrderItem(id=uuid.uuid4(),
                order_id=order.id,
                product_id=product.id,
                variant_id=variant.id if variant else None,
                product_name=product.name,
                product_image=product.image_url,
                quantity=item.quantity,
                unit_price=calculated_unit_price,
                total_price=line_total(calculated_unit_price, item.quantity),
                partner_id=product.partner_id,
                extra_data={
                    "pricing_snapshot": {"unit_price": str(money(calculated_unit_price)), "quantity": item.quantity},
                    "return_policy": _return_policy_snapshot(product, calculated_unit_price),
                },
            )
            session.add(order_item)
            await deduct_order_inventory(session, product=product, variant=variant, item=order_item)
        history_model = MODEL_BY_TABLE["order_status_history"]
        session.add(history_model(order_id=order.id, status="pending", notes="Order created", extra_data={"new_status": "pending"}))
        payment_model = MODEL_BY_TABLE["order_payments"]
        session.add(payment_model(order_id=order.id, status="pending", type=payment_method, amount=financials.total))
        await _create_notification(
            session, "notifications", user_id=user.id, recipient_id=user.id,
            order_id=order.id, title="تم استلام طلبك", body=f"تم إنشاء الطلب {order.order_number}",
            message=f"تم إنشاء الطلب {order.order_number}", type="order_created", status="new", is_read=False,
            category="order", priority="high", payload={"deep_link": f"/orders/{order.id}"},
            deduplication_key=f"order-created:{order.id}",
        )
        await _create_notification(
            session, "admin_notifications", title="طلب جديد",
            body=f"وصل طلب جديد {order.order_number}", message=f"وصل طلب جديد {order.order_number}",
            type="new_order", status="new", is_read=False, extra_data={"order_id": str(order.id)},
        )
        if "buyNowItem" not in body:
            await session.execute(delete(UserCart).where(UserCart.user_id == user.id))
    await session.commit()
    public_read_cache.clear()
    response.status_code = 201
    return _serialize_order(order, idempotency_replayed=False if key else None)


@router.post("/admin/manual-order")
async def create_manual_order(
    request: Request,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    admin: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid_manual_order_request")
    payment_method = await validate_payment_method_for_checkout(
        session,
        body.get("paymentMethod") or body.get("payment_method"),
    )
    key = _normalize_idempotency_key(idempotency_key or body.get("idempotencyKey"))
    request_hash = _request_hash(body)
    if key:
        await _advisory_xact_lock(session, f"idempotency:/admin/manual-order:{key}")
        existing = await session.execute(
            select(Order).where(Order.idempotency_key == str(key))
        )
        previous = existing.scalar_one_or_none()
        if previous is not None:
            return _idempotency_replay_response(
                previous,
                actor_id=admin.id,
                endpoint="/admin/manual-order",
                request_hash=request_hash,
            )

    customer_id = _uuid(body.get("customerId"), "customerId")
    customer = await session.get(User, customer_id)
    if customer is None or not customer.is_active or customer.deleted_at is not None:
        raise HTTPException(status_code=404, detail="customer_not_found")
    shipping_address = validate_shipping_address(
        body.get("shippingAddress")
        or body.get("shipping_address")
        or {
            "recipientName": body.get("customerName") or customer.email,
            "phone": body.get("customerPhone"),
            "city": body.get("city"),
            "address": body.get("address"),
        }
    )
    body = {**body, "shippingAddress": shipping_address}
    raw_items = body.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise HTTPException(status_code=400, detail="order_items_required")

    async with session.begin_nested():
        subtotal = Decimal("0.00")
        product_discount = Decimal("0.00")
        lines: list[tuple[Product, ProductVariant | None, int, Decimal]] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                raise HTTPException(status_code=400, detail="invalid_order_item")
            product_id = _uuid(raw.get("productId"), "productId")
            variant_id = _uuid(raw.get("variantId") or raw.get("variant_id"), "variantId") if raw.get("variantId") or raw.get("variant_id") else None
            quantity = parse_strict_quantity(raw.get("quantity") if "quantity" in raw else 1)
            product_result = await session.execute(
                select(Product).where(Product.id == product_id).with_for_update()
            )
            product = product_result.scalar_one_or_none()
            variant = None
            if variant_id:
                variant = (
                    await session.execute(select(ProductVariant).where(ProductVariant.id == variant_id).with_for_update())
                ).scalar_one_or_none()
            line = await eligible_line(session, product=product, variant=variant, variant_id=variant_id, quantity=quantity)
            original_unit = _line_original_unit(line.product, line.variant, line.unit_price)
            subtotal += line_total(original_unit, quantity)
            product_discount += line_total(original_unit - line.unit_price, quantity)
            lines.append((line.product, line.variant, quantity, line.unit_price))

        financials = await calculate_checkout_financials(
            session,
            user_id=customer.id,
            subtotal=subtotal,
            product_discount=product_discount,
            coupon_lines=[(product, quantity, unit) for product, _variant, quantity, unit in lines],
            body=body,
        )
        order = Order(
            user_id=customer.id,
            created_by=admin.id,
            status="pending",
            subtotal=financials.subtotal,
            shipping_total=financials.shipping_total,
            discount_total=financials.discount_total,
            total=financials.total,
            currency_code="YER",
            payment_method=payment_method,
            payment_status="pending",
            shipping_address=shipping_address,
            notes=body.get("notes"),
            idempotency_key=str(key) if key else None,
            extra_data={
                "source": "admin_manual",
                "coupon_code": body.get("couponCode"),
                "financial_breakdown": financials.breakdown,
                "coupon_id": financials.coupon_id,
                "shipping_source": financials.shipping_source,
                **({
                    "idempotency_actor_id": str(admin.id),
                    "idempotency_endpoint": "/admin/manual-order",
                    "idempotency_request_hash": request_hash,
                } if key else {}),
            },
        )
        session.add(order)
        await session.flush()
        await _record_financial_side_effects(
            session,
            user_id=customer.id,
            order_id=order.id,
            financials=financials,
        )
        for product, variant, quantity, calculated_unit_price in lines:
            order_item = OrderItem(id=uuid.uuid4(),
                order_id=order.id,
                product_id=product.id,
                variant_id=variant.id if variant else None,
                product_name=product.name,
                product_image=product.image_url,
                quantity=quantity,
                unit_price=calculated_unit_price,
                total_price=line_total(calculated_unit_price, quantity),
                partner_id=product.partner_id,
                extra_data={"pricing_snapshot": {"unit_price": str(money(calculated_unit_price)), "quantity": quantity}},
            )
            session.add(order_item)
            await deduct_order_inventory(session, product=product, variant=variant, item=order_item)
        history_model = MODEL_BY_TABLE["order_status_history"]
        session.add(history_model(
            order_id=order.id,
            status="pending",
            notes="أنشأ المشرف الطلب يدويًا",
            extra_data={"created_by": str(admin.id)},
        ))
        payment_model = MODEL_BY_TABLE["order_payments"]
        session.add(payment_model(
            order_id=order.id,
            status="pending",
            type=payment_method,
            amount=financials.total,
        ))
        await _create_notification(
            session,
            "notifications",
            user_id=customer.id,
            recipient_id=customer.id,
            order_id=order.id,
            title="تم إنشاء طلبك",
            body=f"أنشأ المشرف الطلب {order.order_number}",
            message=f"أنشأ المشرف الطلب {order.order_number}",
            type="order_created",
            status="new",
            is_read=False,
            category="order",
            priority="high",
            payload={"deep_link": f"/orders/{order.id}"},
            deduplication_key=f"order-created:{order.id}",
        )
        add_audit_log(
            session,
            user_id=admin.id,
            action="manual_order_created",
            description=f"Created order {order.order_number}",
            extra_data={
                "action": "create",
                "table_name": "orders",
                "record_id": str(order.id),
                "order_id": str(order.id),
                "customer_id": str(customer.id),
            },
        )
    await session.commit()
    return _serialize_order(order, idempotency_replayed=False if key else None)


@router.get("/orders/stores")
async def ordered_stores(
    limit: int = 50,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    result = await session.execute(
        select(OrderItem, Product, Order)
        .join(Order, Order.id == OrderItem.order_id)
        .join(Product, Product.id == OrderItem.product_id, isouter=True)
        .where(Order.user_id == user.id)
        .order_by(Order.created_at.desc())
    )
    summaries: dict[str, dict[str, Any]] = {}
    for item, product, order in result.all():
        partner_id = str(product.partner_id) if product and product.partner_id else "main-store"
        row = summaries.setdefault(
            partner_id,
            {
                "store_id": partner_id,
                "store_name": "\u0627\u0644\u0645\u062a\u062c\u0631 \u0627\u0644\u0631\u0626\u064a\u0633\u064a",
                "_order_ids": set(),
                "items_count": 0,
                "last_order_at": order.created_at.isoformat(),
            },
        )
        row["_order_ids"].add(str(order.id))
        row["items_count"] += item.quantity
        if order.created_at and order.created_at.isoformat() > row["last_order_at"]:
            row["last_order_at"] = order.created_at.isoformat()
    rows = []
    for row in summaries.values():
        order_ids = row.pop("_order_ids", set())
        row["orders_count"] = len(order_ids)
        rows.append(row)
    return rows[:limit]


@router.get("/api/orders/local-shopping")
async def api_user_local_shopping_orders(
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    """Return the authenticated customer's local-shopping requests."""
    model = MODEL_BY_TABLE["local_shopping_requests"]
    result = await session.execute(
        select(model)
        .where(model.user_id == user.id, model.deleted_at.is_(None))
        .order_by(model.created_at.desc())
        .limit(500)
    )
    return {"data": await serialize_local_shopping_requests(session, list(result.scalars()))}


@router.get("/api/orders/international-shopping")
async def api_user_international_shopping_orders(
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    """Return only the authenticated customer's international orders."""
    model = MODEL_BY_TABLE["international_orders"]
    result = await session.execute(
        select(model)
        .where(model.user_id == user.id, model.deleted_at.is_(None))
        .order_by(model.created_at.desc())
        .limit(500)
    )
    return {"data": await RevenueRecognitionService.international_order_financial_payloads(session, list(result.scalars()))}


@router.get("/api/orders/international-shopping/{order_id}")
async def api_user_international_shopping_order_detail(
    order_id: uuid.UUID,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    """Return one international-shopping request owned by the customer."""
    model = MODEL_BY_TABLE["international_orders"]
    row = await session.get(model, order_id)
    if row is None or row.deleted_at is not None or row.user_id != user.id:
        raise HTTPException(status_code=404, detail="international_order_not_found")
    payload = (await RevenueRecognitionService.international_order_financial_payloads(session, [row]))[0]
    return {"data": payload}


@router.post("/api/orders/international-shopping/{order_id}/accept-quote")
async def api_user_accept_international_quote(
    order_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    try:
        body = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=422, detail="international_quote_version_required") from error
    quote_version = body.get("pricing_updated_at") if isinstance(body, dict) else None
    if not isinstance(quote_version, str) or not quote_version:
        raise HTTPException(status_code=422, detail="international_quote_version_required")

    model = MODEL_BY_TABLE["international_orders"]
    row = (
        await session.execute(
            select(model)
            .where(model.id == order_id, model.user_id == user.id, model.deleted_at.is_(None))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="international_order_not_found")

    extra = dict(row.extra_data or {})
    if quote_version != extra.get("pricing_updated_at"):
        raise HTTPException(status_code=409, detail="international_quote_changed")

    payload = (await RevenueRecognitionService.international_order_financial_payloads(session, [row]))[0]
    if extra.get("quote_accepted_version") == quote_version:
        return {"data": payload}
    if not payload["can_accept_quote"]:
        raise HTTPException(status_code=409, detail="international_quote_unavailable")

    accepted_at = datetime.now(timezone.utc).isoformat()
    row.status = "waiting_customer_payment"
    row.extra_data = {
        **extra,
        "quote_accepted_version": quote_version,
        "quote_accepted_at": accepted_at,
    }
    payload.update(
        status=row.status,
        can_accept_quote=False,
        quote_accepted_version=quote_version,
        quote_accepted_at=accepted_at,
    )
    await session.commit()
    return {"data": payload}


@router.get("/orders/{order_id}/courier-assignment")
@router.get("/api/orders/{order_id}/courier-assignment")
async def order_courier_assignment(
    order_id: uuid.UUID,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    order = await session.get(Order, order_id)
    is_staff = "orders.view" in await effective_permissions(session, user.id, roles)
    if order is None or order.deleted_at is not None or (order.user_id != user.id and not is_staff):
        raise HTTPException(status_code=404, detail="order_not_found")
    payload: dict[str, Any] = {}
    await _attach_courier_assignments(session, [order], [payload])
    return {
        "data": payload.get("courier_assignment"),
        "courier_linked": payload.get("courier_linked", False),
    }


@router.get("/orders/{order_id}")
@router.get("/api/orders/{order_id}")
async def order_detail(
    request: Request,
    order_id: uuid.UUID,
    scope: str | None = None,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    is_staff = "orders.view" in await effective_permissions(session, user.id, roles)
    if (scope == "partner" or request.url.path.startswith("/api/partner/")) and "partner" in roles and not is_staff:
        payload = await merchant_order_detail(session, partner_id=user.id, order_id=order_id)
        return {"data": payload} if request.url.path.startswith("/api/") else payload
    identity = (
        await session.execute(
            select(Order.user_id).where(Order.id == order_id, Order.deleted_at.is_(None)).limit(1)
        )
    ).scalar_one_or_none()
    if identity is None:
        raise HTTPException(status_code=404, detail="order_not_found")
    if identity != user.id and not is_staff and "partner" in roles:
        payload = await merchant_order_detail(session, partner_id=user.id, order_id=order_id)
        return {"data": payload} if request.url.path.startswith("/api/") else payload
    order = await session.get(Order, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="order_not_found")
    if order.user_id != user.id and not is_staff:
        raise HTTPException(status_code=404, detail="order_not_found")
    item_rows = list(
        (
            await session.execute(
                select(OrderItem).where(OrderItem.order_id == order_id)
            )
        ).scalars()
    )
    serialized_items: list[dict[str, Any]] = []
    for item in item_rows:
        product = await session.get(Product, item.product_id) if item.product_id else None
        category = await session.get(Category, product.category_id) if product and product.category_id else None
        policy_reason = _return_policy_reason(item, product, category)
        item_payload = serialize_record(item)
        item_payload["returnable"] = policy_reason is None
        if policy_reason:
            item_payload["return_policy_reason"] = policy_reason
        serialized_items.append(item_payload)
    history_model = MODEL_BY_TABLE["order_status_history"]
    history = await session.execute(select(history_model).where(history_model.order_id == order_id).order_by(history_model.created_at))
    payment_model = MODEL_BY_TABLE["order_payments"]
    payments = await session.execute(select(payment_model).where(payment_model.order_id == order_id))
    payment_payloads = [serialize_record(row) for row in payments.scalars()]
    receipts_by_order = await _payment_receipts_by_order(session, [order_id])
    order_receipts = receipts_by_order.get(order_id, [])
    _attach_receipts_to_payment_payloads(payment_payloads, order_receipts)
    shipping_model = MODEL_BY_TABLE["order_shipping"]
    shipping = await session.execute(select(shipping_model).where(shipping_model.order_id == order_id).limit(1))
    shipping_row = shipping.scalar_one_or_none()
    returns_model = MODEL_BY_TABLE["returns"]
    return_rows = list(
        (
            await session.execute(
                select(returns_model)
                .where(returns_model.order_id == order_id, returns_model.deleted_at.is_(None))
                .order_by(returns_model.created_at.desc())
            )
        ).scalars()
    )
    return_items_model = MODEL_BY_TABLE["return_items"]
    return_item_rows = list(
        (
            await session.execute(
                select(return_items_model)
                .where(return_items_model.order_id == order_id, return_items_model.deleted_at.is_(None))
                .order_by(return_items_model.created_at)
            )
        ).scalars()
    )
    items_by_return: dict[str, list[Any]] = {}
    for return_item in return_item_rows:
        items_by_return.setdefault(str(return_item.return_id), []).append(return_item)
    order_payload = _serialize_order(order)
    paid = await approved_payment_total(session, order.id)
    total = money(order.total)
    order_payload["paid_amount"] = format(paid, "f")
    order_payload["remaining_balance"] = format(max(total - paid, Decimal("0.00")), "f")
    if str(order.payment_status or "").lower() not in {"refunded", "partial_refund", "partially_refunded", "rejected"}:
        order_payload["payment_status"] = "paid" if total > 0 and paid >= total else "partial" if paid > 0 else "pending"
    _attach_latest_receipt_to_order_payload(order_payload, order_receipts)
    payload = {
        "order": order_payload,
        "items": serialized_items,
        "payments": payment_payloads,
        "history": [serialize_record(row) for row in history.scalars()],
        "shipping": serialize_record(shipping_row) if shipping_row is not None else None,
        "shippingHistory": [],
        "notes": order.notes,
        "receiptPath": order_payload.get("receiptPath"),
        "receipt_urls": order_payload.get("receipt_urls", []),
        "customerReceived": bool((order.extra_data or {}).get("customer_received_at")),
        "returns": [_serialize_return(row, items_by_return.get(str(row.id), [])) for row in return_rows],
    }
    await _attach_current_customer_name(session, order, payload["order"])
    await _attach_courier_assignments(session, [order], [payload["order"]])
    return {"data": payload} if False else payload


@router.post("/orders/{order_id}/received")
@router.post("/api/orders/{order_id}/received")
async def confirm_customer_order_received(
    order_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    """Let the owner confirm a dispatched order and record delivery once."""
    body = await request.json()
    if not isinstance(body, dict):
        body = {}
    order = (
        await session.execute(
            select(Order)
            .where(Order.id == order_id, Order.user_id == user.id, Order.deleted_at.is_(None))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="order_not_found")
    previous_status = normalize_status(order.status)
    if previous_status not in {"shipped", "out_for_delivery", "delivered", "completed"}:
        raise HTTPException(status_code=409, detail="order_not_delivered")
    extra = dict(order.extra_data or {})
    already_confirmed = bool(extra.get("customer_received_at"))
    if not already_confirmed:
        now = datetime.now(timezone.utc).isoformat()
        if previous_status not in {"delivered", "completed"}:
            order.status = "delivered"
            session.add(MODEL_BY_TABLE["order_status_history"](
                order_id=order.id, status="delivered", notes="أكد العميل وصول الطلب.",
                extra_data={"previous_status": previous_status, "new_status": "delivered", "actor": "customer", "actor_id": str(user.id)},
            ))
            await award_loyalty_points_for_fulfilled_order(session, order)
        extra.update({
            "customer_received_at": now,
            "customer_received_by": str(user.id),
            "customer_confirmed_received": True,
        })
        order.extra_data = extra
        await sync_order_sales_payables(session, order)
        history_model = MODEL_BY_TABLE["order_status_history"]
        session.add(history_model(
            order_id=order.id,
            status="customer_received",
            notes=body.get("note") or "أكد العميل استلام الطلب.",
            extra_data={
                "actor": "customer",
                "confirmed_at": now,
                "previous_status": previous_status,
                "new_status": "customer_received",
            },
        ))
        await _create_notification(
            session,
            "admin_notifications",
            title="تأكيد استلام طلب",
            body=f"أكد العميل استلام الطلب {order.order_number}.",
            message=f"أكد العميل استلام الطلب {order.order_number}.",
            type="customer_order_received",
            status="new",
            is_read=False,
            category="order",
            priority="normal",
            entity_type="order",
            entity_id=str(order.id),
            payload={"order_id": str(order.id), "customer_id": str(user.id)},
            deduplication_key=f"customer-order-received:{order.id}",
        )
        add_audit_log(session, user_id=user.id, action="customer_order_received",
            description=f"Customer confirmed receipt of order {order.order_number}",
            extra_data={"order_id": str(order.id), "previous_status": previous_status, "new_status": order.status})
        await session.commit()
    return {"order": _serialize_order(order), "customerReceived": True, "idempotent": already_confirmed}


@router.post("/orders/{order_id}/returns", status_code=201)
@router.post("/api/orders/{order_id}/returns", status_code=201)
async def create_customer_return_request(
    order_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    """Create a whole-order or item-level return request after delivery confirmation."""
    body = await request.json()
    if not isinstance(body, dict):
        body = {}
    if body.get("confirmedReceived") is not True and body.get("confirmed_received") is not True:
        raise HTTPException(status_code=409, detail="return_requires_received_confirmation")
    order = (
        await session.execute(
            select(Order)
            .where(Order.id == order_id, Order.user_id == user.id, Order.deleted_at.is_(None))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="order_not_found")
    if normalize_status(order.status) not in {"delivered", "completed"}:
        raise HTTPException(status_code=409, detail="order_not_delivered")
    order_extra = dict(order.extra_data or {})
    if not order_extra.get("customer_received_at"):
        now = datetime.now(timezone.utc).isoformat()
        order_extra.update({
            "customer_received_at": now,
            "customer_received_by": str(user.id),
            "customer_confirmed_received": True,
        })
        order.extra_data = order_extra

    order_items = list((await session.execute(select(OrderItem).where(OrderItem.order_id == order.id))).scalars())
    if not order_items:
        raise HTTPException(status_code=409, detail="order_has_no_items")
    requested_rows = body.get("items")
    if not isinstance(requested_rows, list) or not requested_rows:
        requested_rows = [{"orderItemId": str(item.id), "quantity": item.quantity} for item in order_items]
    by_id = {str(item.id): item for item in order_items}
    active_return_items_model = MODEL_BY_TABLE["return_items"]
    active_return_statuses = {"requested", "approved", "pickup_scheduled", "in_transit", "received_at_warehouse", "inspection_passed", "refund_pending", "refunded"}
    active_rows = list(
        (
            await session.execute(
                select(active_return_items_model).where(
                    active_return_items_model.order_id == order.id,
                    active_return_items_model.deleted_at.is_(None),
                    active_return_items_model.status.in_(tuple(active_return_statuses)),
                )
            )
        ).scalars()
    )
    used_quantity: dict[str, int] = {}
    for row in active_rows:
        key = str(row.order_item_id)
        used_quantity[key] = used_quantity.get(key, 0) + int(row.quantity or 0)

    selected: list[tuple[OrderItem, int, Product | None, Category | None]] = []
    blocked: list[dict[str, Any]] = []
    seen_item_ids: set[str] = set()
    for raw in requested_rows:
        if not isinstance(raw, dict):
            continue
        item_id = str(raw.get("orderItemId") or raw.get("order_item_id") or raw.get("id") or "").strip()
        item = by_id.get(item_id)
        if item is None or item_id in seen_item_ids:
            raise HTTPException(status_code=422, detail="invalid_return_item")
        seen_item_ids.add(item_id)
        try:
            quantity = int(raw.get("quantity") or item.quantity)
        except (TypeError, ValueError):
            quantity = 0
        available = int(item.quantity or 0) - used_quantity.get(item_id, 0)
        if quantity < 1 or quantity > available:
            raise HTTPException(status_code=409, detail="return_quantity_exceeds_available")
        product = await session.get(Product, item.product_id) if item.product_id else None
        category = await session.get(Category, product.category_id) if product and product.category_id else None
        reason = _return_policy_reason(item, product, category)
        if reason:
            blocked.append({"order_item_id": item_id, "product_name": item.product_name, "reason": reason})
            continue
        selected.append((item, quantity, product, category))
    if blocked:
        raise HTTPException(status_code=422, detail={"code": "return_items_not_eligible", "items": blocked})
    if not selected:
        raise HTTPException(status_code=422, detail="return_items_required")

    amount = money(sum((money(item.unit_price) * quantity for item, quantity, _product, _category in selected), Decimal("0.00")))
    configured_fee = order_extra.get("return_fee_amount")
    fee = money(configured_fee) if configured_fee is not None else money(order.shipping_total)
    fee = min(fee, amount)
    eligible_amount = money(max(amount - fee, Decimal("0.00")))
    refund_amount = min(eligible_amount, await refundable_payment_balance(session, order.id))
    reason = str(body.get("reason") or "تغيير رغبة العميل").strip()[:500]
    refund_method = str(body.get("refundMethod") or body.get("refund_method") or "original_payment").strip().lower()
    if refund_method not in {"original_payment", "store_credit", "wallet_transfer", "cash"}:
        raise HTTPException(status_code=422, detail="invalid_refund_method")
    returns_model = MODEL_BY_TABLE["returns"]
    return_row = returns_model(
        order_id=order.id,
        user_id=user.id,
        status="requested",
        amount=amount,
        fee=fee,
        refund_amount=refund_amount,
        reason=reason,
        refund_method=refund_method,
        requested_by=user.id,
        extra_data={
            "fee_policy": "shipping_total_capped_at_selected_items" if configured_fee is None else "order_configured_return_fee",
            "currency_code": order.currency_code,
            "confirmed_received_at": order_extra.get("customer_received_at"),
            "history": [{"status": "requested", "at": datetime.now(timezone.utc).isoformat(), "actor": "customer"}],
        },
    )
    session.add(return_row)
    await session.flush()
    for item, quantity, _product, _category in selected:
        session.add(active_return_items_model(
            return_id=return_row.id,
            order_id=order.id,
            user_id=user.id,
            order_item_id=item.id,
            product_id=item.product_id,
            product_name=item.product_name,
            quantity=quantity,
            unit_price=str(money(item.unit_price)),
            amount=money(item.unit_price) * quantity,
            status="requested",
            reason=reason,
        ))
    await _create_notification(
        session,
        "admin_notifications",
        title="طلب إرجاع جديد",
        body=f"طلب العميل إرجاع {len(selected)} منتج من الطلب {order.order_number}.",
        message=f"طلب العميل إرجاع {len(selected)} منتج من الطلب {order.order_number}.",
        type="order_return_requested",
        status="new",
        is_read=False,
        category="order",
        priority="high",
        entity_type="return",
        entity_id=str(return_row.id),
        payload={"return_id": str(return_row.id), "order_id": str(order.id), "refund_amount": str(refund_amount)},
        deduplication_key=f"return-request:{return_row.id}",
    )
    await session.commit()
    return _serialize_return(return_row, [])


@router.get("/api/admin/returns")
async def list_admin_returns(
    status_filter: str | None = Query(None, alias="status"),
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if not roles.intersection({"admin", "manager", "logistics", "finance", "staff"}):
        raise HTTPException(status_code=403, detail="returns_permission_required")
    permissions = await effective_permissions(session, staff.id, roles)
    if not permissions.intersection({"orders.view", "finance.view", "accounting.view"}):
        raise HTTPException(status_code=403, detail="returns_permission_required")
    model = MODEL_BY_TABLE["returns"]
    statement = select(model).where(model.deleted_at.is_(None)).order_by(model.created_at.desc()).limit(500)
    if status_filter:
        statement = statement.where(model.status == status_filter.strip().lower())
    rows = list((await session.execute(statement)).scalars())
    item_model = MODEL_BY_TABLE["return_items"]
    item_rows = list((await session.execute(select(item_model).where(item_model.deleted_at.is_(None), item_model.return_id.in_([row.id for row in rows])))).scalars()) if rows else []
    items_by_return: dict[str, list[Any]] = {}
    for item in item_rows:
        items_by_return.setdefault(str(item.return_id), []).append(item)
    return {"data": [_serialize_return(row, items_by_return.get(str(row.id), [])) for row in rows]}


@router.patch("/api/admin/returns/{return_id}/status")
async def update_return_status(
    return_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if not roles.intersection({"admin", "manager", "logistics", "finance", "staff"}):
        raise HTTPException(status_code=403, detail="returns_permission_required")
    body = await request.json()
    if not isinstance(body, dict):
        body = {}
    next_status = str(body.get("status") or "").strip().lower()
    permission = "finance.update" if next_status in {"refund_pending", "refunded"} else "orders.update"
    await require_staff_permission(session, staff.id, roles, permission)
    model = MODEL_BY_TABLE["returns"]
    row = (await session.execute(select(model).where(model.id == return_id, model.deleted_at.is_(None)).with_for_update())).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="return_not_found")
    current = str(row.status or "requested").strip().lower()
    if current == next_status:
        return {"data": _serialize_return(row)}
    if next_status not in RETURN_STATUS_TRANSITIONS.get(current, set()):
        raise HTTPException(status_code=409, detail="invalid_return_transition")
    order = await session.get(Order, row.order_id, with_for_update=True)
    if order is None:
        raise HTTPException(status_code=404, detail="order_not_found")
    extra = dict(row.extra_data or {})
    if next_status == "refund_pending":
        amount = money(row.refund_amount)
        if amount > await refundable_payment_balance(session, order.id):
            raise HTTPException(status_code=409, detail="refund_exceeds_paid_amount")
        refunds_model = MODEL_BY_TABLE["refunds"]
        existing_refund = (
            await session.execute(select(refunds_model).where(refunds_model.extra_data["return_id"].astext == str(row.id), refunds_model.deleted_at.is_(None)).limit(1))
        ).scalar_one_or_none()
        if existing_refund is None and amount > 0:
            refund = refunds_model(
                order_id=order.id,
                user_id=order.user_id,
                status="requires_manual_action",
                amount=amount,
                reason=f"Return {return_id}: {row.reason or 'customer return'}",
                extra_data={
                    "return_id": str(row.id),
                    "refund_method": row.refund_method,
                    "requires_manual_action": True,
                    "manual_completion_required": True,
                    "provider_status": "blocked_credentials",
                    "requested_by": str(staff.id),
                },
            )
            session.add(refund)
            await session.flush()
            extra["refund_id"] = str(refund.id)
        extra["refund_created_at"] = datetime.now(timezone.utc).isoformat()
        finance_title = "استرداد جاهز للتنفيذ" if amount > 0 else "مرتجع دون مبلغ للصرف"
        finance_message = (
            f"اجتاز طلب الإرجاع للطلب {order.order_number} الفحص وأصبح جاهزاً للصرف."
            if amount > 0 else f"اجتاز طلب الإرجاع للطلب {order.order_number} الفحص دون مبلغ للصرف."
        )
        await _create_notification(
            session,
            "admin_notifications",
            title=finance_title,
            body=finance_message,
            message=finance_message,
            type="order_return_refund_pending",
            status="new",
            is_read=False,
            category="finance",
            priority="high",
            extra_data={
                "return_id": str(row.id),
                "order_id": str(order.id),
                "refund_id": extra.get("refund_id"),
                "refund_amount": str(amount),
            },
        )
    if next_status == "refunded":
        refund_id = extra.get("refund_id")
        if not refund_id and money(row.refund_amount) > 0:
            raise HTTPException(status_code=409, detail="return_refund_not_created")
        if refund_id:
            refunds_model = MODEL_BY_TABLE["refunds"]
            refund = await session.get(refunds_model, _uuid(refund_id, "refund_id"))
            if refund is None or str(refund.status or "").lower() not in {"completed", "succeeded", "provider_succeeded", "manual_completed"}:
                raise HTTPException(status_code=409, detail="return_refund_not_completed")
    extra["history"] = [*(extra.get("history") or []), {"status": next_status, "at": datetime.now(timezone.utc).isoformat(), "actor": str(staff.id), "note": body.get("note")}]
    if body.get("note"):
        extra["review_note"] = str(body.get("note"))[:500]
    row.status = next_status
    row.reviewed_by = staff.id
    row.reviewed_at = datetime.now(timezone.utc)
    row.extra_data = extra
    item_model = MODEL_BY_TABLE["return_items"]
    item_rows = list(
        (
            await session.execute(
                select(item_model).where(
                    item_model.return_id == row.id,
                    item_model.deleted_at.is_(None),
                )
            )
        ).scalars()
    )
    for item_row in item_rows:
        item_row.status = next_status
    customer_message = f"{_return_status_label(next_status, row.refund_amount)} للطلب {order.order_number}."
    await _create_notification(
        session,
        "notifications",
        user_id=order.user_id,
        recipient_id=order.user_id,
        order_id=order.id,
        title="تحديث طلب الإرجاع",
        body=customer_message,
        message=customer_message,
        type="order_return_update",
        status="new",
        is_read=False,
        category="order",
        priority="high",
        entity_type="return",
        entity_id=str(row.id),
        payload={"return_id": str(row.id), "order_id": str(order.id), "return_status": next_status},
        deduplication_key=f"return-status:{row.id}:{next_status}",
    )
    await session.commit()
    return {"data": _serialize_return(row, item_rows)}


@router.get("/api/partner/orders/{order_id}")
async def api_partner_order_detail(
    order_id: uuid.UUID,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if "partner" not in roles:
        raise HTTPException(status_code=403, detail="partner_required")
    return {"data": await merchant_order_detail(session, partner_id=user.id, order_id=order_id)}


@router.patch("/api/partner/orders/{order_id}/status")
async def api_partner_order_status(
    order_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    """Partners can view only their order rows; fulfillment is staff-owned."""
    if "partner" not in roles:
        raise HTTPException(status_code=403, detail="partner_required")
    raise HTTPException(status_code=403, detail="partner_order_status_read_only")


@router.post("/orders/{order_id}/status")
@router.patch("/api/orders/{order_id}/status")
async def change_order_status(
    order_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if not roles.intersection({"admin", "manager", "logistics", "staff", "employee", "courier", "delivery"}):
        raise HTTPException(status_code=403, detail="insufficient_permissions")
    courier_actor = bool(roles.intersection({"courier", "delivery"}) and not roles.intersection({"admin", "manager", "logistics", "staff", "employee"}))
    if not courier_actor:
        await require_staff_permission(session, user.id, roles, "orders.update")
    body = await request.json()
    next_status = str(body.get("nextStatus") or body.get("status") or "").strip()
    if not next_status:
        raise HTTPException(status_code=400, detail="order_status_required")
    result = await session.execute(select(Order).where(Order.id == order_id).with_for_update())
    order = result.scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="order_not_found")
    if courier_actor:
        assignment_model = MODEL_BY_TABLE["courier_assignments"]
        courier_assignments = list(
            (
                await session.execute(
                    select(assignment_model).where(
                        assignment_model.order_id == order.id,
                        or_(assignment_model.user_id == user.id, assignment_model.courier_id == user.id),
                        assignment_model.deleted_at.is_(None),
                        assignment_model.status.in_(["active", "assigned", "accepted", "picked_up", "out_for_delivery"]),
                    ).with_for_update()
                )
            ).scalars()
        )
        assignment = next((row for row in courier_assignments if _courier_assignment_is_current(row)), None)
        if assignment is None:
            raise HTTPException(status_code=403, detail="courier_not_assigned")
    previous, next_status = assert_allowed_transition(order.status, next_status, courier=courier_actor)
    if next_status in {"delivered", "completed"}:
        assignment_model = MODEL_BY_TABLE["courier_assignments"]
        order_assignments = list(
            (
                await session.execute(
                    select(assignment_model).where(
                        assignment_model.order_id == order.id,
                        assignment_model.deleted_at.is_(None),
                    ).with_for_update()
                )
            ).scalars()
        )
        current_assignment = next(
            (
                row for row in order_assignments
                if _courier_assignment_is_current(row)
                and str(getattr(row, "status", "") or "").strip().lower()
                not in COURIER_ASSIGNMENT_TERMINAL_STATUSES
            ),
            None,
        )
        if current_assignment is None:
            raise HTTPException(status_code=409, detail="courier_assignment_required_for_delivery")
    # Couriers must provide delivery proof. Staff and administrators can
    # record a delivery from the operations panel only after a courier is
    # explicitly linked, so the final order state remains traceable.
    if courier_actor:
        assert_delivery_proof(next_status, body)
    if next_status == "cancelled":
        await restore_order_inventory(session, order)
    order.status = next_status
    await award_loyalty_points_for_fulfilled_order(session, order)
    await sync_order_sales_payables(session, order)
    history_model = MODEL_BY_TABLE["order_status_history"]
    history = history_model(id=uuid.uuid4(), order_id=order.id, status=next_status, notes=body.get("note"), extra_data={"previous_status": previous, "new_status": next_status})
    session.add(history)
    add_audit_log(
        session,
        user_id=user.id,
        action="order_status_changed",
        description=f"Changed order {order.order_number} status from {previous} to {next_status}",
        extra_data={
            "action": "update",
            "table_name": "orders",
            "record_id": str(order.id),
            "order_id": str(order.id),
            "previous_status": previous,
            "new_status": next_status,
        },
    )
    await _create_notification(
        session, "notifications", user_id=order.user_id, recipient_id=order.user_id,
        order_id=order.id, title="تحديث حالة الطلب",
        body=f"{_order_status_notification_label(next_status)}.",
        message=f"{_order_status_notification_label(next_status)}.",
        type="order_status", status="new", is_read=False,
        category="order", priority="high",
        payload={
            "deep_link": f"/orders/{order.id}",
            "order_status": next_status,
            "title_en": "Order status updated",
            "body_en": f"Your order status is now {_order_status_notification_label_en(next_status)}.",
        },
        deduplication_key=f"order-status:{order.id}:{history.id}",
    )
    await session.commit()
    if next_status == "cancelled":
        public_read_cache.clear()
    return serialize_record(order)


@router.post("/api/admin/orders/{order_id}/status/rollback")
async def rollback_order_status(
    order_id: uuid.UUID,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    """Revert only the latest status event through an audited admin action."""
    if not roles.intersection({"admin", "manager"}):
        raise HTTPException(status_code=403, detail="admin_rollback_required")
    await require_staff_permission(session, user.id, roles, "orders.update")
    order = (
        await session.execute(select(Order).where(Order.id == order_id).with_for_update())
    ).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="order_not_found")
    history_model = MODEL_BY_TABLE["order_status_history"]
    latest = (
        await session.execute(
            select(history_model)
            .where(history_model.order_id == order.id)
            .order_by(history_model.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    current_status = normalize_status(order.status or "pending")
    latest_extra = dict(getattr(latest, "extra_data", None) or {}) if latest is not None else {}
    if latest is None or normalize_status(getattr(latest, "status", "")) != current_status:
        raise HTTPException(status_code=409, detail="no_rollback_available")
    if latest_extra.get("actor") == "admin_rollback":
        raise HTTPException(status_code=409, detail="no_rollback_available")
    previous_status = normalize_status(latest_extra.get("previous_status"))
    if not previous_status or previous_status == current_status:
        raise HTTPException(status_code=409, detail="no_rollback_available")
    order.status = previous_status
    await sync_order_sales_payables(session, order, reopened=True)
    session.add(history_model(
        order_id=order.id,
        status=previous_status,
        notes="Admin rollback of the latest order status",
        extra_data={
            "previous_status": current_status,
            "new_status": previous_status,
            "actor": "admin_rollback",
            "rollback_of": str(latest.id),
        },
    ))
    add_audit_log(
        session,
        user_id=user.id,
        action="order_status_rolled_back",
        description=f"Rolled back order {order.order_number} status from {current_status} to {previous_status}",
        extra_data={
            "action": "update",
            "table_name": "orders",
            "record_id": str(order.id),
            "order_id": str(order.id),
            "previous_status": current_status,
            "new_status": previous_status,
        },
    )
    await _create_notification(
        session, "notifications", user_id=order.user_id, order_id=order.id,
        title="التراجع عن حالة الطلب",
        body=f"تم التراجع عن آخر تحديث. حالة طلبك الآن: {_order_status_notification_label(previous_status)}.",
        type="order_status_rolled_back", category="order", priority="high",
        created_by=user.id,
        payload={
            "deep_link": f"/orders/{order.id}",
            "order_status": previous_status,
            "previous_status": current_status,
            "title_en": "Order status reverted",
            "body_en": f"The latest status update was reverted. Your order status is now {_order_status_notification_label_en(previous_status)}.",
        },
        deduplication_key=f"order-status-rollback:{order.id}:{latest.id}",
    )
    await session.commit()
    return serialize_record(order)


@router.post("/orders/{order_id}/cancel")
@router.post("/api/orders/{order_id}/cancel")
async def cancel_customer_order(
    order_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    """Cancel an order owned by the customer before it reaches a terminal state.

    Cancellation is deliberately separate from the staff status endpoint. It
    restores tracked inventory exactly once, records an audit/history entry,
    and leaves financial refund decisions to the finance workflow.
    """
    body = await request.json()
    if not isinstance(body, dict):
        body = {}
    order = (
        await session.execute(
            select(Order)
            .where(Order.id == order_id, Order.user_id == user.id, Order.deleted_at.is_(None))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="order_not_found")

    previous, next_status = assert_allowed_transition(order.status, "cancelled")
    await restore_order_inventory(session, order)

    order.status = next_status
    history_model = MODEL_BY_TABLE["order_status_history"]
    session.add(
        history_model(
            order_id=order.id,
            status=next_status,
            notes=body.get("note") or "Customer requested cancellation",
            extra_data={"previous_status": previous, "new_status": next_status, "actor": "customer"},
        )
    )
    add_audit_log(
        session,
        user_id=user.id,
        action="customer_order_cancelled",
        description=f"Customer cancelled order {order.order_number}",
        extra_data={
            "action": "update",
            "table_name": "orders",
            "record_id": str(order.id),
            "order_id": str(order.id),
            "previous_status": previous,
            "inventory_restored": True,
        },
    )
    await _create_notification(
        session,
        "admin_notifications",
        title="إلغاء طلب",
        body=f"ألغى العميل الطلب {order.order_number}",
        message=f"ألغى العميل الطلب {order.order_number}",
        type="order_cancelled",
        status="new",
        is_read=False,
        extra_data={"order_id": str(order.id), "user_id": str(user.id)},
    )
    await session.commit()
    public_read_cache.clear()
    return serialize_record(order)


@router.get("/orders/stores-legacy", include_in_schema=False)
async def ordered_stores(limit: int = 50, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(OrderItem, Product, Order)
        .join(Order, Order.id == OrderItem.order_id)
        .join(Product, Product.id == OrderItem.product_id, isouter=True)
        .where(Order.user_id == user.id)
        .order_by(Order.created_at.desc())
    )
    summaries: dict[str, dict[str, Any]] = {}
    for item, product, order in result.all():
        partner_id = str(product.partner_id) if product and product.partner_id else "main-store"
        row = summaries.setdefault(partner_id, {"store_id": partner_id, "store_name": "المتجر الرئيسي", "_order_ids": set(), "items_count": 0, "last_order_at": order.created_at.isoformat()})
        row["_order_ids"].add(str(order.id))
        row["items_count"] += item.quantity
    rows = []
    for row in summaries.values():
        order_ids = row.pop("_order_ids", set())
        row["orders_count"] = len(order_ids)
        rows.append(row)
    return rows[:limit]


def _require_product_owner(product: Product, user: User, roles: set[str]) -> None:
    if roles.intersection({"admin", "manager", "staff", "employee", "logistics"}):
        return
    if "partner" in roles and product.partner_id == user.id:
        return
    raise HTTPException(status_code=403, detail="product_access_denied")


@router.get("/manage/products")
async def manage_products(
    limit: int = Query(1000, ge=1, le=2000),
    partnerOnly: bool = False,
    netPrices: bool = False,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if not roles.intersection({"admin", "manager", "partner", "staff", "employee", "logistics"}):
        raise HTTPException(status_code=403, detail="insufficient_permissions")
    statement = select(Product).where(Product.deleted_at.is_(None))
    if partnerOnly or not roles.intersection({"admin", "manager", "staff", "employee", "logistics"}):
        statement = statement.where(Product.partner_id == user.id)
    result = await session.execute(statement.order_by(Product.updated_at.desc()).limit(limit))
    products = list(result.scalars())
    rows = await _serialize_manage_products(session, products)
    if netPrices and "partner" in roles and not roles.intersection({"admin", "manager"}):
        share = contract_share(await latest_partner_contract(session, user.id))
        return [_merchant_edit_prices(row, product, share) for row, product in zip(rows, products)]
    return rows


def _partner_draft_payload(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict) or set(body) != {"formData", "productImages", "arImageUrl"}:
        raise HTTPException(status_code=422, detail="invalid_product_draft")
    form = body["formData"]
    images = body["productImages"]
    ar_image = body["arImageUrl"]
    allowed_fields = {
        "name", "description", "price", "originalPrice", "costPrice", "sku", "stockQuantity",
        "categoryId", "brandId", "tags", "metaTitle", "metaDescription",
        "promotionalTitle", "richDescription",
    }
    if not isinstance(form, dict) or set(form) - allowed_fields:
        raise HTTPException(status_code=422, detail="invalid_product_draft")
    for key, value in form.items():
        if key == "tags":
            if not isinstance(value, list) or len(value) > 30 or any(not isinstance(tag, str) or len(tag) > 100 for tag in value):
                raise HTTPException(status_code=422, detail="invalid_product_draft")
        elif not isinstance(value, str) or len(value) > 20000:
            raise HTTPException(status_code=422, detail="invalid_product_draft")
    if not isinstance(images, list) or len(images) > 10 or any(not isinstance(image, str) or len(image) > 2048 for image in images):
        raise HTTPException(status_code=422, detail="invalid_product_draft")
    if not isinstance(ar_image, str) or len(ar_image) > 2048:
        raise HTTPException(status_code=422, detail="invalid_product_draft")
    if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > 131072:
        raise HTTPException(status_code=413, detail="product_draft_too_large")
    return body


@router.get("/api/partner/product-schema")
async def partner_product_schema(roles: set[str] = Depends(user_roles)):
    if "partner" not in roles:
        raise HTTPException(status_code=403, detail="partner_access_required")
    return {"data": {"cost_price": True}}


@router.get("/api/partner/product-draft")
async def partner_product_draft(
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if "partner" not in roles:
        raise HTTPException(status_code=403, detail="partner_access_required")
    draft = await session.get(PartnerProductDraft, user.id)
    return {"data": {**draft.payload, "updatedAt": draft.updated_at.isoformat()} if draft else None}


@router.put("/api/partner/product-draft")
async def save_partner_product_draft(
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if "partner" not in roles:
        raise HTTPException(status_code=403, detail="partner_access_required")
    payload = _partner_draft_payload(await request.json())
    statement = insert(PartnerProductDraft).values(partner_id=user.id, payload=payload)
    statement = statement.on_conflict_do_update(
        index_elements=[PartnerProductDraft.partner_id],
        set_={"payload": payload, "updated_at": func.now()},
    )
    await session.execute(statement)
    await session.commit()
    draft = await session.get(PartnerProductDraft, user.id)
    return {"data": {**draft.payload, "updatedAt": draft.updated_at.isoformat()}}


@router.delete("/api/partner/product-draft")
async def remove_partner_product_draft(
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if "partner" not in roles:
        raise HTTPException(status_code=403, detail="partner_access_required")
    await session.execute(delete(PartnerProductDraft).where(PartnerProductDraft.partner_id == user.id))
    await session.commit()
    return {"ok": True}

@router.get("/manage/brands")
async def manage_brands(
    limit: int = Query(500, ge=1, le=1000),
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    _require_manage_catalog_roles(roles)
    result = await session.execute(
        select(Brand)
        .where(Brand.deleted_at.is_(None), Brand.is_active.is_not(False))
        .order_by(Brand.name)
        .limit(limit)
    )
    return [_brand_payload(row) for row in result.scalars()]


@router.get("/manage/suppliers")
async def manage_suppliers(
    limit: int = Query(500, ge=1, le=1000),
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    _require_manage_catalog_roles(roles)
    supplier_model = MODEL_BY_TABLE.get("suppliers")
    if supplier_model is None:
        return []
    result = await session.execute(
        select(supplier_model)
        .where(
            supplier_model.deleted_at.is_(None),
            supplier_model.is_active.is_not(False),
        )
        .order_by(supplier_model.name)
        .limit(limit)
    )
    return [serialize_record(row) for row in result.scalars()]


@router.post("/manage/brands", status_code=201)
async def manage_create_brand(
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    _require_manage_catalog_roles(roles)
    body = await request.json()
    name = str(body.get("name") or "").strip()
    if len(name) < 2:
        raise HTTPException(status_code=422, detail="brand_name_required")
    logo_url = str(body.get("logoUrl") or body.get("logo_url") or "").strip() or None
    brand = Brand(name=name, is_active=True, logo_url=logo_url)
    session.add(brand)
    await session.commit()
    await session.refresh(brand)
    return _brand_payload(brand)


@router.post("/manage/suppliers", status_code=201)
async def manage_create_supplier(
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    _require_manage_catalog_roles(roles)
    if "partner" in roles and not roles.intersection(
        {"admin", "manager", "staff", "employee", "logistics"}
    ):
        raise HTTPException(status_code=403, detail="supplier_management_admin_only")
    body = await request.json()
    name = str(body.get("name") or body.get("business_name") or "").strip()
    if len(name) < 2:
        raise HTTPException(status_code=422, detail="supplier_name_required")
    supplier_model = MODEL_BY_TABLE.get("suppliers")
    if supplier_model is None:
        raise HTTPException(status_code=503, detail="suppliers_unavailable")
    logo_url = str(body.get("logoUrl") or body.get("logo_url") or "").strip() or None
    supplier = supplier_model(name=name, is_active=True)
    if logo_url and hasattr(supplier, "logo_url"):
        supplier.logo_url = logo_url
    session.add(supplier)
    await session.commit()
    await session.refresh(supplier)
    return serialize_record(supplier)


@router.get("/api/catalog/admin/products")
async def catalog_admin_products(
    limit: int = Query(2000, ge=1, le=2000),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    result = await session.execute(
        select(Product).where(Product.deleted_at.is_(None)).order_by(Product.updated_at.desc()).limit(limit)
    )
    products = list(result.scalars())
    rows = await _product_payloads(session, products, public=False)
    assignments_by_product = await _manage_product_inventory_summary(
        session, {str(product.id) for product in products}
    )
    for row in rows:
        product_id = str(row.get("id") or "")
        assignments = assignments_by_product.get(product_id, [])
        row["inventory_locations"] = assignments
        row["warehouse_count"] = len(assignments)
        row["warehouse_id"] = (
            assignments[0]["warehouse_id"] if len(assignments) == 1 else None
        )
        row["warehouse_name"] = (
            "، ".join(
                dict.fromkeys(
                    str(entry.get("warehouse_name") or "مستودع غير معروف")
                    for entry in assignments
                )
            )
            if assignments
            else "غير موزع"
        )
        row["warehouse_quantity"] = (
            sum(int(entry.get("quantity") or 0) for entry in assignments)
            if assignments
            else int(row.get("stock_quantity") or 0)
        )
        row["inventory_assignment_status"] = (
            "assigned" if assignments else "unassigned"
        )
    return {"data": rows}


async def _merchant_priced_values(session, partner_id, values: dict[str, Any], *, net_input: bool, existing=None, currency="YER") -> dict[str, Any]:
    """Persist retail prices and retain the merchant input for later edits."""
    extra = dict(getattr(existing, "extra_data", None) or {})
    pricing = dict(extra.get("merchant_pricing") or {})
    if not net_input:
        for key in ("price", "original_price"):
            if key in pricing and key in values and values[key] != getattr(existing, key, None):
                pricing.pop(key)
                values["extra_data"] = {**extra, "merchant_pricing": pricing}
        return values
    if not any(key in values for key in ("price", "original_price")):
        return values
    share = contract_share(await latest_partner_contract(session, partner_id, for_update=True))
    for key in ("price", "original_price"):
        if key not in values:
            continue
        amount = values[key]
        retail = getattr(existing, key, None)
        if key not in pricing and existing is not None and retail is not None and money(retail * share / 100) == amount:
            values[key] = retail
            continue
        pricing[key] = None if amount is None else str(amount)
        if amount is not None:
            values[key] = retail_price(amount, share, currency or "YER")
    if pricing:
        values["extra_data"] = {**extra, "merchant_pricing": pricing}
    return values


def _merchant_edit_prices(row: dict[str, Any], record, share: Decimal | None = None) -> dict[str, Any]:
    pricing = (getattr(record, "extra_data", None) or {}).get("merchant_pricing", {})
    for key in ("price", "original_price"):
        if key in pricing:
            row[key] = pricing[key]
        elif share is not None and getattr(record, key, None) is not None:
            row[key] = str(money(getattr(record, key) * share / 100))
    return row


def _product_values(body: dict[str, Any], user: User, roles: set[str], *, partial: bool) -> dict[str, Any]:
    mapping = {
        "name": "name", "nameEn": "name_en", "sku": "sku", "description": "description",
        "richDescription": "rich_description", "price": "price", "originalPrice": "original_price", "costPrice": "cost_price",
        "currencyCode": "currency_code", "stockQuantity": "stock_quantity", "minStockQuantity": "min_stock_quantity",
        "trackInventory": "track_inventory", "isActive": "is_active", "isFeatured": "is_featured",
        "approvalStatus": "approval_status", "approvalNotes": "approval_notes", "categoryId": "category_id",
        "brandId": "brand_id", "supplierId": "supplier_id", "partnerId": "partner_id",
        "imageUrl": "image_url", "arImageUrl": "ar_image_url", "images": "images", "tags": "tags", "metaTitle": "meta_title",
        "metaDescription": "meta_description", "promotionalTitle": "promotional_title",
        # The React admin client uses the database-style snake_case names.
        # Keep both contracts valid so create/update behave identically.
        "name_en": "name_en", "rich_description": "rich_description", "original_price": "original_price", "cost_price": "cost_price",
        "currency_code": "currency_code", "stock_quantity": "stock_quantity", "min_stock_quantity": "min_stock_quantity",
        "track_inventory": "track_inventory", "is_active": "is_active", "is_featured": "is_featured",
        "approval_status": "approval_status", "approval_notes": "approval_notes", "category_id": "category_id",
        "brand_id": "brand_id", "supplier_id": "supplier_id", "partner_id": "partner_id",
        "image_url": "image_url", "ar_image_url": "ar_image_url", "meta_title": "meta_title", "meta_description": "meta_description",
        "promotional_title": "promotional_title",
    }
    is_merchant = "partner" in roles and not roles.intersection({"admin", "manager"})
    if is_merchant:
        assert_merchant_product_payload_allowed(body)
    values = {target: body[source] for source, target in mapping.items() if source in body}
    for field in ("category_id", "brand_id", "supplier_id", "partner_id"):
        if values.get(field):
            values[field] = _uuid(values[field], field)
    if is_merchant:
        values["partner_id"] = user.id
        values = apply_merchant_product_server_defaults(values)
    return normalize_product_mutation_values(values, partial=partial)


async def _validate_product_references(session: AsyncSession, values: dict[str, Any]) -> None:
    if values.get("category_id"):
        category = await session.get(Category, values["category_id"])
        if category is None or category.deleted_at is not None or category.is_active is False:
            raise HTTPException(status_code=422, detail={"code": "invalid_category", "message": "Category is not available"})
    if values.get("brand_id"):
        brand = await session.get(Brand, values["brand_id"])
        if brand is None or brand.deleted_at is not None or brand.is_active is False:
            raise HTTPException(status_code=422, detail={"code": "invalid_brand", "message": "Brand is not available"})


@router.post("/manage/products", status_code=201)
async def create_product(request: Request, user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, user.id, roles, "products.create")
    if not roles.intersection({"admin", "manager", "partner"}):
        raise HTTPException(status_code=403, detail="insufficient_permissions")
    body = await request.json()
    values = _product_values(body, user, roles, partial=False)
    if "partner" in roles and not roles.intersection({"admin", "manager"}):
        values = await _merchant_priced_values(session, user.id, values, net_input=request.query_params.get("netPrices") == "true", currency=values.get("currency_code"))
    values.setdefault("is_active", True)
    if "name" not in values:
        raise HTTPException(status_code=422, detail={"code": "product_name_required", "message": "Product name is required"})
    await _apply_brand_supplier_name_refs(session, body, values)
    await _validate_product_references(session, values)
    product = Product(**values)
    _enforce_product_public_quality(product, roles)
    session.add(product)
    await session.flush()
    if "partner" in roles and not roles.intersection({"admin", "manager"}):
        await NotificationService(session).create_notification(
            NotificationPayload(
                user_id=product.partner_id or user.id,
                title="منتجك قيد المراجعة",
                body=(
                    f"تم حفظ المنتج {product.name} وإرساله للمراجعة والتوثيق. "
                    "ستصلك رسالة عند الموافقة أو الرفض مع السبب."
                ),
                notification_type="product_submitted_for_review",
                category="system",
                priority="high",
                action_type="open_product",
                action_url="/partner/products",
                entity_type="products",
                entity_id=str(product.id),
                payload={
                    "productId": str(product.id),
                    "approvalStatus": str(product.approval_status or "pending"),
                    "deep_link": "/partner/products",
                },
                created_by=user.id,
                deduplication_key=f"product-review:{product.id}:submitted",
            )
        )
    await session.commit()
    row = serialize_record(product)
    return _merchant_edit_prices(row, product) if request.query_params.get("netPrices") == "true" and "partner" in roles and not roles.intersection({"admin", "manager"}) else row


@router.post("/api/partner/products", status_code=201)
async def create_partner_product(
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if "partner" not in roles:
        raise HTTPException(status_code=403, detail="partner_access_required")
    # This route is explicitly a merchant submission, even for a user who also has an admin role.
    return await create_product(request, user, {"partner"}, session)


@router.patch("/manage/products/bulk-active")
async def activate_products_bulk(
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    """Update many product visibility flags in one transaction.

    The mobile admin screen used to issue one HTTP request per product. That
    made a large selection hit the API rate limit and report a misleading
    partial result. The bulk endpoint keeps the mutation atomic and returns a
    count so the client can only report success after the database commit.
    """
    await require_staff_permission(session, user.id, roles, "products.activate")
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="product_ids_required")
    raw_ids = body.get("productIds")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(status_code=422, detail="product_ids_required")
    if len(raw_ids) > 2000:
        raise HTTPException(status_code=422, detail="too_many_product_ids")
    product_ids = [_uuid(value, "productIds") for value in raw_ids]
    requested_active = body.get("isActive") is not False
    if requested_active and not roles.intersection(
        {"admin", "manager", "staff", "employee", "logistics"}
    ):
        raise HTTPException(status_code=403, detail="product_activation_admin_only")

    result = await session.execute(
        select(Product).where(
            Product.id.in_(product_ids),
            Product.deleted_at.is_(None),
        )
    )
    products = list(result.scalars())
    if len(products) != len(set(product_ids)):
        raise HTTPException(status_code=404, detail="product_not_found")
    updated_ids: list[str] = []
    failed_products: list[dict[str, str]] = []
    for product in products:
        previous_values = (
            product.is_active,
            product.is_featured,
            product.approval_status,
        )
        try:
            _require_product_owner(product, user, roles)
            product.is_active = requested_active
            if not requested_active:
                product.is_featured = False
                product.approval_status = "inactive"
            _enforce_product_public_quality(product, roles)
        except HTTPException as error:
            product.is_active, product.is_featured, product.approval_status = previous_values
            detail = error.detail
            if isinstance(detail, dict):
                code = str(detail.get("code") or "PRODUCT_UPDATE_FAILED")
                message = str(detail.get("message") or code)
            else:
                code = str(detail or "PRODUCT_UPDATE_FAILED")
                message = code
            failed_products.append(
                {
                    "productId": str(product.id),
                    "code": code,
                    "message": message,
                }
            )
        else:
            updated_ids.append(str(product.id))
    await session.commit()
    return {
        "updatedCount": len(updated_ids),
        "isActive": requested_active,
        "productIds": updated_ids,
        "failedCount": len(failed_products),
        "failedProducts": failed_products,
    }


@router.patch("/manage/products/{product_id}")
async def update_product(product_id: uuid.UUID, request: Request, user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, user.id, roles, "products.update")
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="product_not_found")
    _require_product_owner(product, user, roles)
    body = await request.json()
    values = _product_values(body, user, roles, partial=True)
    if "partner" in roles and not roles.intersection({"admin", "manager"}):
        values = apply_merchant_product_server_defaults(values, existing=product)
    if product.partner_id:
        values = await _merchant_priced_values(session, product.partner_id, values, net_input="partner" in roles and not roles.intersection({"admin", "manager"}) and request.query_params.get("netPrices") == "true", existing=product, currency=values.get("currency_code", product.currency_code))
    await _apply_brand_supplier_name_refs(session, body, values)
    await _validate_product_references(session, values)
    for key, value in values.items():
        setattr(product, key, value)
    _enforce_product_public_quality(product, roles)
    await session.commit()
    row = serialize_record(product)
    return _merchant_edit_prices(row, product) if request.query_params.get("netPrices") == "true" and "partner" in roles and not roles.intersection({"admin", "manager"}) else row


@router.patch("/manage/products/{product_id}/featured")
async def feature_product(product_id: uuid.UUID, request: Request, user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, user.id, roles, "products.feature")
    if not roles.intersection({"admin", "manager", "staff", "employee", "logistics"}):
        raise HTTPException(status_code=403, detail="featured_admin_only")
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="product_not_found")
    _require_product_owner(product, user, roles)
    body = await request.json()
    product.is_featured = bool(body.get("isFeatured"))
    _enforce_product_public_quality(product, roles)
    await session.commit()
    return serialize_record(product)


@router.patch("/manage/products/{product_id}/active")
async def activate_product(product_id: uuid.UUID, request: Request, user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, user.id, roles, "products.activate")
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="product_not_found")
    _require_product_owner(product, user, roles)
    body = await request.json()
    requested_active = body.get("isActive") is not False
    if requested_active and not roles.intersection({"admin", "manager", "staff", "employee", "logistics"}):
        raise HTTPException(status_code=403, detail="product_activation_admin_only")
    product.is_active = requested_active
    if not product.is_active:
        product.is_featured = False
        product.approval_status = "inactive"
    _enforce_product_public_quality(product, roles)
    await session.commit()
    return serialize_record(product)


@router.post("/manage/products/{product_id}/disable")
async def disable_product(product_id: uuid.UUID, user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, user.id, roles, "products.activate")
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="product_not_found")
    _require_product_owner(product, user, roles)
    product.is_active = False
    product.is_featured = False
    product.approval_status = "inactive"
    await session.commit()
    return serialize_record(product)


@router.delete("/manage/products/{product_id}")
async def delete_product(product_id: uuid.UUID, user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, user.id, roles, "products.delete")
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="product_not_found")
    _require_product_owner(product, user, roles)
    now = datetime.now(timezone.utc)
    product.is_active = False
    product.is_featured = False
    product.approval_status = "deleted"
    product.deleted_at = now
    variants = list(
        (
            await session.execute(
                select(ProductVariant).where(
                    ProductVariant.product_id == product_id,
                    ProductVariant.deleted_at.is_(None),
                )
            )
        ).scalars()
    )
    for variant in variants:
        variant.is_active = False
        variant.deleted_at = now
    removed_assets = await _delete_product_file_assets(
        session,
        product=product,
        variants=variants,
        actor=user,
    )
    add_audit_log(
        session,
        user_id=user.id,
        action="products.delete",
        description=f"Deleted products record {product_id}",
        extra_data={
            "action": "delete",
            "table_name": "products",
            "record_id": str(product_id),
            "source": "manage_products_api",
            "deleted_variant_count": len(variants),
        },
    )
    await session.commit()
    return {"ok": True, "removed_assets": removed_assets, "data": serialize_record(product)}


@router.get("/manage/products/{product_id}/variants")
async def manage_variants(product_id: uuid.UUID, netPrices: bool = False, user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, user.id, roles, "products.view")
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="product_not_found")
    _require_product_owner(product, user, roles)
    result = await session.execute(select(ProductVariant).where(ProductVariant.product_id == product_id, ProductVariant.deleted_at.is_(None)))
    if netPrices and "partner" in roles and not roles.intersection({"admin", "manager"}):
        share = contract_share(await latest_partner_contract(session, product.partner_id))
        return [_merchant_edit_prices(serialize_record(row), row, share) for row in result.scalars()]
    return [serialize_record(row) for row in result.scalars()]


@router.post("/manage/products/{product_id}/variants")
async def upsert_variant(product_id: uuid.UUID, request: Request, response: Response, user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="product_not_found")
    _require_product_owner(product, user, roles)
    body = await request.json()
    if body.get("productId") or body.get("product_id"):
        requested_product_id = _uuid(body.get("productId") or body.get("product_id"), "productId")
        if requested_product_id != product_id:
            raise HTTPException(status_code=403, detail="variant_product_mismatch")
    variant = None
    if body.get("id"):
        variant_id = _uuid(body["id"], "id")
        variant = (
            await session.execute(
                select(ProductVariant).where(
                    ProductVariant.id == variant_id,
                    ProductVariant.product_id == product_id,
                    ProductVariant.deleted_at.is_(None),
                ).limit(1)
            )
        ).scalar_one_or_none()
        if variant is None:
            raise HTTPException(status_code=404, detail="variant_not_found")
    if variant is None:
        variant = ProductVariant(product_id=product_id)
        session.add(variant)
        response.status_code = 201
    mapping = {"color": "color", "colorHex": "color_hex", "size": "size", "price": "price", "originalPrice": "original_price", "stockQuantity": "stock_quantity", "sku": "sku", "images": "images", "isActive": "is_active", "sortOrder": "sort_order"}
    raw_values = {target: body[source] for source, target in mapping.items() if source in body}
    values = normalize_product_mutation_values(raw_values, partial=True)
    if product.partner_id:
        values = await _merchant_priced_values(session, product.partner_id, values, net_input="partner" in roles and not roles.intersection({"admin", "manager"}) and request.query_params.get("netPrices") == "true", existing=variant, currency=product.currency_code)
    for target, value in values.items():
        setattr(variant, target, value)
    if product.partner_id and not roles.intersection({"admin", "manager"}):
        product.approval_status = "pending"
        product.is_active = False
    await session.commit()
    row = serialize_record(variant)
    return _merchant_edit_prices(row, variant) if request.query_params.get("netPrices") == "true" and "partner" in roles and not roles.intersection({"admin", "manager"}) else row


@router.delete("/manage/product-variants/{variant_id}")
async def delete_variant(variant_id: uuid.UUID, user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    variant = await session.get(ProductVariant, variant_id)
    if variant is None:
        raise HTTPException(status_code=404, detail="variant_not_found")
    product = await session.get(Product, variant.product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="product_not_found")
    _require_product_owner(product, user, roles)
    variant.deleted_at = datetime.now(timezone.utc)
    variant.is_active = False
    add_audit_log(
        session,
        user_id=user.id,
        action="product_variants.delete",
        description=f"Deleted product_variants record {variant_id}",
        extra_data={
            "action": "delete",
            "table_name": "product_variants",
            "record_id": str(variant_id),
            "source": "manage_product_variants_api",
        },
    )
    await session.commit()
    return {"ok": True}
