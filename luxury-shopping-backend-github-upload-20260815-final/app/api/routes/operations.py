from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import uuid
import zipfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from io import BytesIO
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from sqlalchemy import and_, delete, func, literal_column, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.dialects.postgresql import insert as pg_insert
from starlette.datastructures import Headers
from ...services.merchant_pricing import contract_share, latest_partner_contract as _latest_partner_contract, partner_rate as _partner_rate, reprice_merchant_catalog
from ...services.product_preview import product_preview_image

from ...config import BACKEND_DIR, get_settings
from ...database import SessionFactory, get_session
from ...dependencies import bearer, current_bearer_user, current_user, optional_user, require_admin, require_courier, require_marketer, require_partner, require_staff, user_roles
from ...services.marketer_referrals import (
    PAYABLE_COMMISSION_STATUSES,
    active_marketer_for_code,
    marketer_commission_totals,
)
from ...models import MODEL_BY_TABLE, RESOURCE_TABLES
from ...models.domain import FileAsset, Order, OrderItem, Product, ProductVariant, Profile, User, UserRole
from ...repositories.resources import (
    ResourceRepository,
    _notify_customer_resource_update,
    _resource_order_status_labels,
    record_data_access,
    serialize_record,
)
from ...security.tokens import decode_token
from ...services.auth_service import (
    _canonical_role,
    _roles_from_any,
    account_security_for,
    auth_payload,
    bump_security_version,
    create_user,
    revoke_all_refresh_tokens,
    roles_for,
)
from ...services.audit_trail import add_audit_log
from ...services.partner_payouts import pay_partner
from ...services.staff_permissions import effective_permissions, require_staff_permission
from ...services.store_review_compat import (
    create_handover_store_review,
    fetch_admin_store_reviews,
    fetch_public_store_reviews,
    fetch_user_store_review,
    mask_store_review_name,
    update_handover_store_review_status,
)
from ...services.catalog_policy import (
    build_public_product_rows,
    new_product_clause,
    normalize_product_mutation_values,
    public_brand_logo_url,
    public_product_base_clauses,
    public_product_clauses,
    public_main_storefront_response,
    public_storefront_response,
    validate_public_product_or_404,
)
from ...services.category_integrity import (
    create_category_record,
    soft_delete_category_record,
    update_category_record,
)
from ...services.function_service import execute_function, execute_public_ai_chat
from ...services.firebase_auth_service import firebase_admin_configuration_status
from ...services.image_pipeline import prepare_image_upload
from ...services.commerce_rules import deduct_order_inventory, eligible_line, parse_strict_quantity
from ...services.financial_calculator import (
    advisory_xact_lock,
    approved_payment_total,
    confirmed_order_payment_totals,
    store_payment_status,
    financial_response_row,
    find_idempotent_refund,
    loyalty_next_tier_min_points,
    loyalty_program_settings,
    loyalty_tier_catalog,
    loyalty_tier_for_points,
    LOCAL_PAYMENT_SUCCESS_STATUSES,
    local_request_total,
    money,
    ORDER_PAYMENT_SUCCESS_STATUSES,
    payment_balance_conflict,
    payment_receipt_reference,
    reconcile_loyalty_for_user,
    receipt_amount_for_order,
    refunded_total,
    request_hash,
    serialize_local_shopping_requests,
    sync_order_payment_status,
    _coupon_discount,
    _shipping_total,
)
from ...services.outbox_service import process_email_outbox, process_whatsapp_outbox
from ...services.notification_service import (
    NotificationPayload,
    NotificationService,
    create_payment_status_notification,
    customer_notification_visible_clause,
)
from ...services.payment_refund_security import (
    receipt_references,
    RECEIPT_PENDING_STATUSES,
    create_payment_receipt,
    _parse_required_receipt_form,
    create_refund_request,
    issue_signed_receipt_url,
    list_payment_receipts_for_review,
    require_finance_actor,
    review_payment_receipt,
    signed_receipt_file_response,
    update_refund_workflow_status,
)
from ...services.payment_methods import (
    COD_PAYMENT_METHOD,
    PAYMENT_METHODS_SETTING_KEY,
    normalize_payment_method_rows,
    normalize_payment_method_key,
    payment_account_options,
    payment_method_has_recipient,
    payment_methods_payload,
    read_payment_method_rows,
)
from ...services.partner_subscription import (
    subscription_payload,
    update_partner_subscription,
)
from ...services.public_read_cache import cache_key, public_read_cache
from ...services.remote_image import download_product_image
from ...services.product_identifier import decode_compact_uuid
from ...services.order_state_machine import effective_courier_assignment_status
from ...services.realtime import (
    REALTIME_PROTOCOL,
    RealtimeEventService,
    RealtimeTicketService,
    extract_realtime_ticket,
    receive_secure_message,
    realtime_hub,
)

logger = logging.getLogger(__name__)
from ...services.report_admin_services import (
    AdminCustomerAccessService,
    BootstrapVisibilityService,
    CampaignService,
    COURIER_ACTIVE_STATUSES,
    EXCLUDED_ORDER_STATUSES,
    CourierLocationService,
    FormSettingsPersistenceService,
    LoyaltyTierService,
    OperationalDayService,
    ReportGenerationService,
    RevenueRecognitionService,
    SupportWorkflowService,
    SyncCursorService,
    ThemeAdminService,
    _date_range,
    _theme_payload_safe,
    _validate_theme_setting_value,
    _validate_theme_settings_collection,
)
from ...services.r2_migration import R2MigrationService
from ...services.secure_backup import BackupCoordinator
from ...storage import FileStorage, StoragePolicyRegistry
from .commerce import (
    _courier_assignment_payload,
    _delete_product_file_assets,
    _serialize_orders_with_financials,
    _validated_cart_lines,
    _checkout_buy_now_item,
)


router = APIRouter(tags=["operations"])
storage = FileStorage()
SEED_UPLOADS_ZIP = BACKEND_DIR / "seed_data" / "uploads_seed.zip"
MERCHANT_APPLICATION_REVIEW_STATUSES = (
    "pending",
    "reviewing",
    "under_review",
    "pending_review",
    "pending_merchant_review",
    "submitted",
)
MERCHANT_APPLICATION_ACTIVE_STATUSES = ("approved", "active")
PARTNER_STOREFRONT_CATEGORY_KEYS = frozenset(
    {
        "fashion",
        "beauty",
        "accessories",
        "electronics",
        "home",
        "kids",
        "food",
    }
)
PARTNER_NOTIFICATION_TYPES = frozenset(
    {
        "partner_application_approved",
        "partner_application_rejected",
        "partner_order_status_changed",
        "product_submitted_for_review",
        "product_approved",
        "product_rejected",
        "storefront_approved",
        "storefront_rejected",
        "store_review_approved",
        "support_reply",
    }
)
PARTNER_NOTIFICATION_ENTITY_TYPES = frozenset(
    {
        "products",
        "partner_applications",
        "partner_storefronts",
        "partner_coupons",
        "partner_order_requests",
        "partner_contracts",
    }
)


async def _queue_email_push_mirror(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    title: str,
    body: str,
    notification_type: str,
    category: str,
    created_by: uuid.UUID | None = None,
    deduplication_key: str | None = None,
) -> None:
    """Mirror a direct email workflow in the app and on the registered phone."""
    await NotificationService(session).create_notification(
        NotificationPayload(
            user_id=user_id,
            title=title,
            body=body,
            notification_type=notification_type,
            category=category,
            priority="high" if category == "security" else "normal",
            created_by=created_by,
            source="operations_email_mirror",
            deduplication_key=deduplication_key,
            delivery_channels=("in_app", "mobile_push", "web_push"),
        )
    )
SEED_UPLOADS_SAMPLE = "products/0039c8877ec3f5759d10cb9b.webp"
ADMIN_NOTIFICATION_ROLES = {"admin", "manager"}
DIRECT_RECEIPT_INPUT_FIELDS = frozenset(
    {
        "receipt_url",
        "receiptUrl",
        "image_url",
        "imageUrl",
        "proof_url",
        "proofUrl",
        "base64",
        "dataBase64",
        "external_url",
        "externalUrl",
    }
)


async def _record_and_publish_realtime(
    session: AsyncSession,
    *,
    channel: str,
    event: str,
    payload: dict[str, Any],
    dedupe_key: str | None = None,
    user_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    recorded = await RealtimeEventService().record_event(
        session,
        channel=channel,
        event=event,
        payload=payload,
        dedupe_key=dedupe_key,
        user_id=user_id,
    )
    await realtime_hub.publish_recorded_event(
        channel,
        {
            "event": event,
            "type": event,
            "payload": payload,
            "event_id": recorded.get("event_id") or recorded.get("id"),
            "channel": channel,
        },
    )
    return recorded


PAYMENT_RECORD_STATUSES = frozenset({"pending", "confirmed", "approved", "paid", "rejected"})
UPLOAD_FORBIDDEN_CLIENT_FIELDS = frozenset(
    {
        "bucket",
        "path",
        "storage_path",
        "storagePath",
        "storage_key",
        "storageKey",
        "url",
        "fileUrl",
        "file_url",
        "dataBase64",
        "base64",
        "externalUrl",
        "external_url",
    }
)


def _file_asset_response(asset: FileAsset, *, public_url: str | None) -> dict[str, Any]:
    return {
        "id": str(asset.id),
        "file_id": str(asset.id),
        "url": public_url,
        "path": f"file:{asset.id}",
        "category": asset.policy_key,
        "policy_key": asset.policy_key,
        "mime_type": asset.content_type,
        "size_bytes": asset.size_bytes,
        "sha256": asset.checksum_sha256,
        "visibility": asset.visibility,
        "scan_status": asset.scan_status,
        "storage_ref": f"file:{asset.id}",
    }


def _asset_public_url(request: Request, asset: FileAsset) -> str | None:
    if asset.visibility != "public":
        return None
    if asset.storage_provider == "cloudflare_r2":
        base_url = str(get_settings().r2_public_base_url).rstrip("/")
        return f"{base_url}/{asset.storage_key.lstrip('/')}"
    return f"{str(request.base_url).rstrip('/')}/uploads/{asset.storage_key}"


def _roles_can_access_file(asset: FileAsset, user: User, roles: set[str]) -> bool:
    if roles.intersection({"admin", "manager", "staff", "finance"}):
        return True
    if asset.owner_user_id == user.id or asset.created_by == user.id:
        return True
    if "partner" in roles and asset.owner_user_id == user.id:
        return True
    return False


async def _record_file_asset(
    session: AsyncSession,
    *,
    stored,
    user: User,
    owner_user_id: uuid.UUID | None = None,
    entity_type: str | None = None,
    entity_id: uuid.UUID | None = None,
    image_metadata: dict[str, Any] | None = None,
) -> FileAsset:
    asset = FileAsset(
        owner_user_id=owner_user_id or user.id,
        created_by=user.id,
        policy_key=stored.policy_key,
        visibility=stored.visibility,
        storage_provider=stored.storage_provider,
        storage_bucket=stored.storage_bucket,
        storage_key=stored.relative_path,
        original_filename=stored.original_filename,
        content_type=stored.content_type,
        size_bytes=stored.size,
        checksum_sha256=stored.sha256,
        status="available",
        scan_status=stored.scan_status,
        scan_provider=stored.scan_provider,
        entity_type=entity_type,
        entity_id=entity_id,
        extra_data={
            "quarantine_path": stored.quarantine_path,
            "upload_policy": stored.policy_key,
            "storage_visibility": stored.visibility,
            **(image_metadata or {}),
        },
    )
    session.add(asset)
    add_audit_log(
        session,
        user_id=user.id,
        action="file.uploaded",
        description=f"Uploaded {stored.policy_key} file",
        extra_data={
            "action": "create",
            "table_name": "file_assets",
            "record_id": str(asset.id),
            "file_id": str(asset.id),
            "policy_key": stored.policy_key,
            "visibility": stored.visibility,
            "size_bytes": stored.size,
            "sha256": stored.sha256,
            **(image_metadata or {}),
        },
    )
    await session.flush()
    await session.refresh(asset)
    return asset


async def _secure_upload_from_request(
    request: Request,
    *,
    user: User,
    roles: set[str],
    session: AsyncSession,
    forced_policy: str | None = None,
    owner_user_id: uuid.UUID | None = None,
    entity_type: str | None = None,
    entity_id: uuid.UUID | None = None,
    commit: bool = True,
    uploaded_file: UploadFile | None = None,
) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "").lower()
    if uploaded_file is None and not content_type.startswith("multipart/form-data"):
        if "application/json" in content_type:
            body = await request.json()
            if isinstance(body, dict) and UPLOAD_FORBIDDEN_CLIENT_FIELDS.intersection(body.keys()):
                raise HTTPException(status_code=422, detail="multipart_file_required")
        raise HTTPException(status_code=422, detail="multipart_file_required")
    form = await request.form() if uploaded_file is None else {}
    forbidden = UPLOAD_FORBIDDEN_CLIENT_FIELDS.intersection(form.keys())
    if forbidden:
        raise HTTPException(status_code=422, detail="client_storage_fields_forbidden")
    uploaded = uploaded_file if uploaded_file is not None else form.get("file")
    if not isinstance(uploaded, UploadFile) and not (hasattr(uploaded, "filename") and hasattr(uploaded, "read")):
        raise HTTPException(status_code=422, detail="missing_file")
    policy_key = forced_policy or str(form.get("purpose") or form.get("category") or "").strip()
    policy = StoragePolicyRegistry.resolve(policy_key)
    if forced_policy is None and policy.key == "payment_receipt":
        raise HTTPException(status_code=422, detail="payment_receipts_must_use_order_endpoint")
    data = await uploaded.read()
    image_metadata: dict[str, Any] = {}
    upload_content_type = str(getattr(uploaded, "content_type", "") or "").lower()
    upload_filename = str(getattr(uploaded, "filename", "") or "file")
    if upload_content_type.startswith("image/") or Path(upload_filename).suffix.lower() in {
        ".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif"
    }:
        # Scan the original bytes before the image pipeline normalizes them.
        # Re-encoding can remove an appended active-content signature and
        # would otherwise let a malicious upload reach the storage scanner as
        # a clean transformed image.
        if policy.requires_scan:
            raw_scan = storage.scanner.scan(data, upload_content_type)
            if raw_scan.status != "clean":
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "malware_or_active_content_detected",
                        "scan_status": raw_scan.status,
                        "scan_provider": raw_scan.provider,
                        "signature": raw_scan.signature,
                    },
                )
        try:
            prepared = await prepare_image_upload(
                data,
                upload_filename,
                upload_content_type,
                policy_key=policy.key,
                max_bytes=min(policy.max_bytes, get_settings().max_upload_bytes),
            )
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=415, detail="invalid_image_upload") from exc
        data = prepared.data
        file_name = prepared.filename
        image_metadata = {
            "image_pipeline": "webp",
            "image_width": prepared.width,
            "image_height": prepared.height,
            "original_size_bytes": prepared.original_size_bytes,
            "ai_enhanced": prepared.enhanced,
            "ai_provider": prepared.provider,
        }
    else:
        file_name = upload_filename
    if policy.key == "product_image":
        checksum = hashlib.sha256(data).hexdigest()
        existing_asset = (
            await session.execute(
                select(FileAsset)
                .where(
                    FileAsset.owner_user_id == (owner_user_id or user.id),
                    FileAsset.policy_key == policy.key,
                    FileAsset.checksum_sha256 == checksum,
                    FileAsset.status == "available",
                    FileAsset.deleted_at.is_(None),
                )
                .order_by(FileAsset.created_at.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing_asset is not None:
            payload = _file_asset_response(
                existing_asset, public_url=_asset_public_url(request, existing_asset)
            )
            payload["reused"] = True
            return payload
    stored = storage.save_bytes(policy.key, file_name, data, str(request.base_url), roles=roles)
    asset = await _record_file_asset(
        session,
        stored=stored,
        user=user,
        owner_user_id=owner_user_id,
        entity_type=entity_type,
        entity_id=entity_id,
        image_metadata=image_metadata,
    )
    if commit:
        await session.commit()
    return _file_asset_response(asset, public_url=_asset_public_url(request, asset))


def _uuid(value: Any, field: str = "id") -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail=f"invalid_uuid:{field}")


async def _rows(session: AsyncSession, table: str, *, clauses=(), limit=500, order_desc=True, order_by=()):
    model = MODEL_BY_TABLE[table]
    statement = select(model)
    if "deleted_at" in model.__table__.c:
        statement = statement.where(model.__table__.c.deleted_at.is_(None))
    if clauses:
        statement = statement.where(*clauses)
    if order_by:
        statement = statement.order_by(*order_by)
    elif "created_at" in model.__table__.c:
        statement = statement.order_by(model.__table__.c.created_at.desc() if order_desc else model.__table__.c.created_at.asc())
    result = await session.execute(statement.limit(limit))
    return list(result.scalars())


PUBLIC_STATUS_VALUES = frozenset({"", "active", "approved", "published", "enabled", "visible"})


def _is_public_listing_row(row: dict[str, Any]) -> bool:
    if row.get("deleted_at"):
        return False
    if row.get("is_active") is False:
        return False
    status = str(row.get("status") or "").strip().lower()
    return status in PUBLIC_STATUS_VALUES


def _sort_public_listing_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: (int(row.get("sort_order") or 0), str(row.get("name") or row.get("name_en") or "")))


def _money_from_payload(value: Any) -> Decimal:
    try:
        amount = Decimal(str(value or "0"))
    except Exception:
        raise HTTPException(status_code=422, detail="invalid_amount")
    if amount < 0:
        raise HTTPException(status_code=422, detail="invalid_amount")
    return amount


def _first_text(*values: Any, default: str = "") -> str:
    for value in values:
        text_value = str(value or "").strip()
        if text_value:
            return text_value
    return default


def _international_order_number_value(order_id: Any, created_at: Any) -> str:
    if isinstance(created_at, datetime):
        created_date = created_at.astimezone(timezone.utc).strftime("%Y%m%d")
    else:
        created_date = datetime.now(timezone.utc).strftime("%Y%m%d")
    normalized_id = str(order_id or uuid.uuid4()).replace("-", "").upper()
    return f"INTL-{created_date}-{normalized_id}"


_PARTNER_COUPON_TYPES = frozenset({"percentage", "fixed"})
_PARTNER_COUPON_SCOPES = frozenset({"all", "products", "categories"})
_PARTNER_COUPON_AUDIENCES = frozenset({"all", "new_customers", "loyalty_members"})


def _coupon_datetime(value: Any, field: str) -> datetime | None:
    if value is None or not str(value).strip():
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=f"invalid_coupon_{field}") from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _coupon_ids(value: Any, field: str) -> list[str]:
    raw_values = value if isinstance(value, list) else str(value or "").split(",")
    ids: list[str] = []
    for raw_value in raw_values:
        text_value = str(raw_value or "").strip()
        if not text_value:
            continue
        try:
            normalized = str(uuid.UUID(text_value))
        except (TypeError, ValueError) as error:
            raise HTTPException(status_code=422, detail=f"invalid_coupon_{field}") from error
        if normalized not in ids:
            ids.append(normalized)
    return ids


def _coupon_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _partner_coupon_values(body: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Normalize the merchant campaign fields kept with the coupon record."""
    current = dict(existing or {})
    title = _first_text(body.get("title"), body.get("name"), current.get("title"), default="كوبون خصم")
    code = _first_text(body.get("code"), current.get("code")).upper().replace(" ", "")
    if not code:
        raise HTTPException(status_code=422, detail="coupon_code_required")
    discount_type = _first_text(body.get("discount_type"), body.get("type"), current.get("discount_type"), default="percentage").lower()
    if discount_type not in _PARTNER_COUPON_TYPES:
        raise HTTPException(status_code=422, detail="invalid_coupon_discount_type")
    raw_value = body.get("discount_value") if body.get("discount_value") is not None else body.get("amount")
    discount_value = _money_from_payload(raw_value if raw_value is not None else current.get("discount_value"))
    if discount_value <= 0 or (discount_type == "percentage" and discount_value > 100):
        raise HTTPException(status_code=422, detail="invalid_coupon_discount_value")
    minimum_order = _money_from_payload(
        body.get("minimum_order_amount")
        if body.get("minimum_order_amount") is not None
        else current.get("minimum_order_amount")
    )
    max_uses_raw = body.get("max_uses") if body.get("max_uses") is not None else current.get("max_uses", 0)
    try:
        max_uses = int(max_uses_raw or 0)
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail="invalid_coupon_max_uses") from error
    if max_uses < 0:
        raise HTTPException(status_code=422, detail="invalid_coupon_max_uses")
    valid_from = _coupon_datetime(
        body.get("valid_from") if body.get("valid_from") is not None else current.get("valid_from"),
        "valid_from",
    )
    valid_until = _coupon_datetime(
        body.get("valid_until") if body.get("valid_until") is not None else current.get("valid_until"),
        "valid_until",
    )
    today = datetime.now(timezone.utc).date()
    if valid_from and valid_from.date() < today:
        raise HTTPException(status_code=422, detail="coupon_start_date_in_past")
    if valid_until and valid_until.date() < today:
        raise HTTPException(status_code=422, detail="coupon_end_date_in_past")
    if valid_from and valid_until and valid_until <= valid_from:
        raise HTTPException(status_code=422, detail="coupon_end_must_follow_start")
    scope = _first_text(body.get("scope"), current.get("scope"), default="all").lower()
    if scope not in _PARTNER_COUPON_SCOPES:
        raise HTTPException(status_code=422, detail="invalid_coupon_scope")
    product_ids = _coupon_ids(
        body.get("product_ids") if body.get("product_ids") is not None else current.get("product_ids"),
        "product_ids",
    )
    category_ids = _coupon_ids(
        body.get("category_ids") if body.get("category_ids") is not None else current.get("category_ids"),
        "category_ids",
    )
    if scope == "products" and not product_ids:
        raise HTTPException(status_code=422, detail="coupon_products_required")
    if scope == "categories" and not category_ids:
        raise HTTPException(status_code=422, detail="coupon_categories_required")
    audience = _first_text(body.get("audience"), current.get("audience"), default="all").lower()
    if audience not in _PARTNER_COUPON_AUDIENCES:
        raise HTTPException(status_code=422, detail="invalid_coupon_audience")
    return {
        "title": title,
        "code": code,
        "amount": discount_value,
        "expires_at": valid_until,
        "extra_data": {
            "title": title,
            "discount_type": discount_type,
            "discount_value": float(discount_value),
            "minimum_order_amount": float(minimum_order),
            "max_uses": max_uses,
            "usage_limit": max_uses,
            "valid_from": valid_from.isoformat() if valid_from else None,
            "valid_until": valid_until.isoformat() if valid_until else None,
            "scope": scope,
            "product_ids": product_ids,
            "category_ids": category_ids,
            "audience": audience,
            "notify_customers": _coupon_bool(
                body.get("notify_customers"), _coupon_bool(current.get("notify_customers"))
            ),
        },
    }


async def _assert_partner_coupon_targets(
    session: AsyncSession,
    *,
    partner_id: uuid.UUID,
    values: dict[str, Any],
) -> None:
    """Keep merchant coupons within that merchant's own catalog."""
    campaign = values["extra_data"]
    scope = str(campaign.get("scope") or "all").lower()
    if scope == "all":
        return
    owned_rows = await session.execute(
        select(Product.id, Product.category_id).where(
            Product.partner_id == partner_id,
            Product.deleted_at.is_(None),
        )
    )
    owned_catalog_rows = owned_rows.all()
    owned_products = {str(product_id) for product_id, _ in owned_catalog_rows}
    if scope == "products":
        requested_products = {str(value) for value in campaign.get("product_ids") or []}
        if not requested_products.issubset(owned_products):
            raise HTTPException(status_code=422, detail="coupon_products_not_owned")
        return
    owned_categories = {
        str(category_id)
        for _, category_id in owned_catalog_rows
        if category_id is not None
    }
    requested_categories = {str(value) for value in campaign.get("category_ids") or []}
    if not requested_categories.issubset(owned_categories):
        raise HTTPException(status_code=422, detail="coupon_categories_not_owned")


async def _assert_coupon_code_available(
    session: AsyncSession,
    code: str,
    *,
    partner_coupon_id: uuid.UUID | None = None,
    customer_coupon_id: uuid.UUID | None = None,
) -> None:
    partner_model = MODEL_BY_TABLE["partner_coupons"]
    customer_model = MODEL_BY_TABLE["coupons"]
    partner_query = select(partner_model.id).where(
        func.upper(partner_model.code) == code,
        partner_model.deleted_at.is_(None),
    )
    if partner_coupon_id is not None:
        partner_query = partner_query.where(partner_model.id != partner_coupon_id)
    if (await session.execute(partner_query.limit(1))).scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="coupon_code_exists")
    customer_query = select(customer_model.id).where(
        func.upper(customer_model.code) == code,
        customer_model.deleted_at.is_(None),
    )
    if customer_coupon_id is not None:
        customer_query = customer_query.where(customer_model.id != customer_coupon_id)
    if (await session.execute(customer_query.limit(1))).scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="coupon_code_exists")


async def _partner_coupon_store_name(session: AsyncSession, partner_id: uuid.UUID) -> str:
    storefront_model = MODEL_BY_TABLE["partner_storefronts"]
    store_name = (
        await session.execute(
            select(storefront_model.name)
            .where(
                storefront_model.deleted_at.is_(None),
                or_(
                    storefront_model.partner_id == partner_id,
                    storefront_model.user_id == partner_id,
                ),
            )
            .order_by(storefront_model.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return _first_text(store_name, default="متجر التاجر")


def _partner_coupon_notification_content(
    *,
    campaign: dict[str, Any],
    coupon_code: str,
    partner_id: uuid.UUID,
) -> tuple[str, str, str, dict[str, Any]]:
    store_name = _first_text(campaign.get("store_name"), default="متجر التاجر")
    scope = str(campaign.get("scope") or "all").lower()
    scope_text = {
        "products": f"لمنتجات محددة من متجر {store_name} فقط",
        "categories": f"لتصنيفات محددة من متجر {store_name} فقط",
    }.get(scope, f"لجميع منتجات متجر {store_name} فقط")
    title = _first_text(campaign.get("title"), default="كوبون خصم")
    discount_value = campaign.get("discount_value") or 0
    discount_type = campaign.get("discount_type") or "percentage"
    discount_label = (
        f"{discount_value:g}%"
        if discount_type == "percentage"
        else f"{discount_value:g} ر.ي"
    )
    product_ids = list(campaign.get("product_ids") or [])
    action_url = (
        f"/product/{product_ids[0]}"
        if scope == "products" and product_ids
        else f"/products?partnerId={partner_id}"
    )
    body = f"{title}: استخدم {coupon_code} واحصل على خصم {discount_label}. صالح {scope_text}."
    return (
        "كوبون خصم",
        body,
        action_url,
        {
            "coupon_code": coupon_code,
            "discount": discount_label,
            "partner_id": str(partner_id),
            "store_name": store_name,
            "scope": scope,
            "scope_text": scope_text,
            "store_only": True,
        },
    )


def _partner_coupon_notification_revision(campaign: dict[str, Any]) -> str:
    revision_fields = {
        key: campaign.get(key)
        for key in (
            "title",
            "code",
            "discount_type",
            "discount_value",
            "minimum_order_amount",
            "max_uses",
            "valid_from",
            "valid_until",
            "scope",
            "product_ids",
            "category_ids",
            "audience",
        )
    }
    serialized = json.dumps(
        revision_fields,
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]


async def _notify_coupon_customers(
    session: AsyncSession,
    *,
    actor: User,
    coupon: Any,
    campaign: dict[str, Any],
) -> int:
    """Create an opt-in in-app/push announcement for the selected audience."""
    if not campaign.get("notify_customers"):
        return 0
    preferences = MODEL_BY_TABLE["notification_preferences"]
    preference_rows = await session.execute(
        select(preferences.user_id, preferences.promotional_notifications).where(
            preferences.deleted_at.is_(None)
        )
    )
    opted_in = {user_id: enabled for user_id, enabled in preference_rows.all()}
    customer_rows = await session.execute(
        select(User.id)
        .join(UserRole, UserRole.user_id == User.id)
        .where(
            User.is_active.is_(True),
            User.deleted_at.is_(None),
            User.id != actor.id,
            UserRole.role == "customer",
        )
        .limit(1000)
    )
    customer_ids = list(customer_rows.scalars().all())
    audience = str(campaign.get("audience") or "all").lower()
    if audience == "new_customers" and customer_ids:
        prior_customer_ids = set(
            (
                await session.execute(
                    select(Order.user_id).where(
                        Order.user_id.in_(customer_ids),
                        Order.deleted_at.is_(None),
                    )
                )
            ).scalars().all()
        )
        customer_ids = [customer_id for customer_id in customer_ids if customer_id not in prior_customer_ids]
    elif audience == "loyalty_members" and customer_ids:
        loyalty_model = MODEL_BY_TABLE["user_loyalty"]
        loyalty_customer_ids = set(
            (
                await session.execute(
                    select(loyalty_model.user_id).where(
                        loyalty_model.user_id.in_(customer_ids),
                        loyalty_model.deleted_at.is_(None),
                    )
                )
            ).scalars().all()
        )
        customer_ids = [customer_id for customer_id in customer_ids if customer_id in loyalty_customer_ids]
    title, body, action_url, payload = _partner_coupon_notification_content(
        campaign=campaign,
        coupon_code=str(coupon.code),
        partner_id=actor.id,
    )
    notification_revision = _partner_coupon_notification_revision(campaign)
    payloads = [
        NotificationPayload(
            user_id=customer_id,
            title=title,
            body=body,
            notification_type="coupon",
            category="promotional",
            action_url=action_url,
            entity_type="coupon",
            entity_id=str(coupon.id),
            payload=payload,
            created_by=actor.id,
            source="partner_coupon_campaign",
            deduplication_key=f"coupon-campaign:{coupon.id}:{notification_revision}:{customer_id}",
            delivery_channels=("in_app", "mobile_push", "web_push"),
        )
        for customer_id in customer_ids
        if opted_in.get(customer_id, True) is not False
    ]
    if payloads:
        await NotificationService(session).create_bulk_notifications(payloads)
    return len(payloads)


def _global_site_logo_url(value: Any) -> str | None:
    """Return a browser-safe URL for legacy and current site-assets refs."""
    raw = _first_text(value)
    if not raw or raw.lower().startswith("file:"):
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return raw
    path = "/" + (parsed.path or raw.split("?", 1)[0]).replace("\\", "/").lstrip("/")
    marker = "/site-assets/"
    marker_index = path.lower().find(marker)
    if marker_index < 0:
        return raw
    known_hosts = {
        "api.luxuryshoppings.com",
        "images.luxuryshoppings.com",
        "luxuryshoppings.com",
        "www.luxuryshoppings.com",
        "localhost",
        "127.0.0.1",
    }
    if parsed.netloc and (parsed.hostname or "").lower() not in known_hosts:
        return raw
    relative = "site-assets/" + path[marker_index + len(marker) :].lstrip("/")
    parts = [part for part in relative.split("/") if part]
    if not parts or ".." in parts:
        return None
    encoded = "/".join(quote(part, safe="") for part in parts)
    settings = get_settings()
    api_base = str(settings.api_base_url or "").rstrip("/")
    if settings.app_env == "production" and api_base:
        return f"{api_base}/api/catalog/image-proxy/{encoded}"
    return f"/api/catalog/image-proxy/{encoded}"


def _normalize_global_site_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if "logo_url" in payload:
        normalized = _global_site_logo_url(payload.get("logo_url"))
        if normalized:
            payload["logo_url"] = normalized
    return payload


async def _public_resource_rows(session: AsyncSession, table: str, *, limit: int = 500) -> list[dict[str, Any]]:
    rows = [serialize_record(row) for row in await _rows(session, table, limit=limit)]
    if table == "global_sites":
        rows = [_normalize_global_site_payload(row) for row in rows]
    return _sort_public_listing_rows([row for row in rows if _is_public_listing_row(row)])


def _partner_option_from_storefront(row: dict[str, Any]) -> dict[str, Any]:
    partner_id = str(row.get("partner_id") or row.get("user_id") or row.get("id") or "")
    store_name = _first_text(row.get("store_name"), row.get("name"), row.get("name_en"), default="متجر محلي")
    return {
        **row,
        "id": str(row.get("id") or partner_id),
        "user_id": partner_id,
        "partner_id": partner_id,
        "store_name": store_name,
        "full_name": store_name,
    }


def _jsonable(value: Any) -> Any:
    if isinstance(value, (uuid.UUID, datetime)):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


async def _count(session: AsyncSession, table: str, *clauses: Any) -> int:
    model = MODEL_BY_TABLE.get(table)
    if model is None:
        return 0
    statement = select(func.count()).select_from(model)
    if "deleted_at" in model.__table__.c:
        statement = statement.where(model.__table__.c.deleted_at.is_(None))
    if clauses:
        statement = statement.where(*clauses)
    return int((await session.execute(statement)).scalar_one())


async def _customer_count(session: AsyncSession, *clauses: Any) -> int:
    """Count active customer accounts without including staff/partner users."""
    statement = (
        select(func.count(func.distinct(User.id)))
        .select_from(User)
        .join(UserRole, UserRole.user_id == User.id)
        .where(User.deleted_at.is_(None), UserRole.role == "customer")
    )
    if clauses:
        statement = statement.where(*clauses)
    return int((await session.execute(statement)).scalar_one())


async def _sum_amount(session: AsyncSession, table: str, *clauses: Any, column: str = "amount") -> Decimal:
    model = MODEL_BY_TABLE.get(table)
    if model is None or column not in model.__table__.c:
        return Decimal("0")
    statement = select(func.coalesce(func.sum(model.__table__.c[column]), 0)).select_from(model)
    if "deleted_at" in model.__table__.c:
        statement = statement.where(model.__table__.c.deleted_at.is_(None))
    if clauses:
        statement = statement.where(*clauses)
    return Decimal(str((await session.execute(statement)).scalar_one() or 0))


async def _sum_amount_converted(
    session: AsyncSession,
    table: str,
    rates: dict[str, Decimal],
    target_code: str,
    *clauses: Any,
) -> Decimal:
    """Sum a finance table in one currency, grouping before conversion."""

    model = MODEL_BY_TABLE[table]
    currency_column = getattr(model, "currency_code", None)
    currency = currency_column if currency_column is not None else func.coalesce(
        model.extra_data.op("->>")(literal_column("'currency_code'")),
        model.extra_data.op("->>")(literal_column("'currencyCode'")),
        literal_column("'YER'"),
    )
    statement = select(currency, func.coalesce(func.sum(model.amount), 0)).where(
        model.deleted_at.is_(None), *clauses
    ).group_by(currency)
    groups = (await session.execute(statement)).all()
    return money(sum(
        (_admin_convert_amount(amount, code, rates, target_code) for code, amount in groups),
        Decimal("0"),
    ))


async def _status_counts(session: AsyncSession, table: str, column: str = "status") -> dict[str, int]:
    model = MODEL_BY_TABLE.get(table)
    if model is None or column not in model.__table__.c:
        return {}
    statement = select(model.__table__.c[column], func.count()).select_from(model).group_by(model.__table__.c[column])
    if "deleted_at" in model.__table__.c:
        statement = statement.where(model.__table__.c.deleted_at.is_(None))
    result = await session.execute(statement)
    return {str(status or "unknown"): int(count) for status, count in result.all()}


async def _public_rows(
    session: AsyncSession,
    table: str,
    *,
    clauses=(),
    limit: int = 500,
    order_desc: bool = False,
) -> list[Any]:
    model = MODEL_BY_TABLE[table]
    statement = select(model)
    columns = model.__table__.c
    if "deleted_at" in columns:
        statement = statement.where(columns.deleted_at.is_(None))
    if "is_active" in columns:
        statement = statement.where(columns.is_active.is_(True))
    if "status" in columns:
        statement = statement.where(columns.status.notin_(["disabled", "inactive", "deleted", "draft"]))
    if clauses:
        statement = statement.where(*clauses)
    if "sort_order" in columns:
        statement = statement.order_by(columns.sort_order)
    elif "created_at" in columns:
        statement = statement.order_by(columns.created_at.desc() if order_desc else columns.created_at.asc())
    result = await session.execute(statement.limit(limit))
    return list(result.scalars())


def _add_audit_log(
    session: AsyncSession,
    user_id: uuid.UUID,
    action: str,
    description: str,
    *,
    table_name: str | None = None,
    record_id: uuid.UUID | str | None = None,
) -> None:
    extra_data = {
        key: value
        for key, value in {
            "action": action,
            "table_name": table_name,
            "record_id": str(record_id) if record_id is not None else None,
        }.items()
        if value is not None
    }
    add_audit_log(
        session,
        user_id=user_id,
        action=action,
        description=description,
        extra_data=extra_data,
    )


def _storage_diagnostics() -> dict[str, Any]:
    settings = get_settings()
    upload_dir = settings.resolved_upload_dir
    products_dir = upload_dir / "products"
    product_file_count = 0
    if products_dir.is_dir():
        product_file_count = sum(1 for path in products_dir.rglob("*") if path.is_file())
    return {
        "upload_dir_exists": upload_dir.is_dir(),
        "upload_dir_name": upload_dir.name,
        "upload_dir_writable": upload_dir.is_dir() and os.access(upload_dir, os.W_OK),
        "product_upload_files": product_file_count,
        "seed_uploads_zip_exists": SEED_UPLOADS_ZIP.is_file(),
        "seed_uploads_zip_bytes": SEED_UPLOADS_ZIP.stat().st_size if SEED_UPLOADS_ZIP.is_file() else 0,
        "seed_sample_exists": (upload_dir / SEED_UPLOADS_SAMPLE).is_file(),
    }


@router.get("/health")
@router.get("/api/health")
async def health():
    settings = get_settings()
    public_payload = {
        "status": "ok",
        "mode": "postgresql",
        "database": "connected",
        "database_connected": True,
    }
    # Keep detailed counts and runtime diagnostics available to local
    # development/tests, but never expose database names, fixture flags, or
    # catalog counts from the public production health endpoint.
    if settings.app_env not in {"development", "test"}:
        return public_payload
    async with SessionFactory() as session:
        counts = {}
        for table in ("users", "products", "categories", "orders"):
            model = MODEL_BY_TABLE[table]
            counts[table] = int((await session.execute(select(func.count()).select_from(model))).scalar_one())
    return {
        **public_payload,
        "app_env": settings.app_env,
        "database_name": settings.database_name,
        "allow_test_fixtures": settings.allow_test_fixtures,
        "fixtures_enabled": settings.fixtures_enabled,
        "storage_environment": settings.storage_environment,
        "storage": _storage_diagnostics(),
        **counts,
    }


@router.get("/health/live")
async def health_live():
    settings = get_settings()
    if settings.app_env not in {"development", "test"}:
        return {"status": "ok"}
    return {
        "status": "ok",
        "app_env": settings.app_env,
        "database_name": settings.database_name,
        "fixtures_enabled": settings.fixtures_enabled,
        "storage_environment": settings.storage_environment,
        "storage": _storage_diagnostics(),
    }


@router.get("/health/storage")
async def health_storage(_: User = Depends(require_admin)):
    return storage.r2_diagnostics()


async def _critical_schema_ready(session: AsyncSession) -> dict[str, Any]:
    required_tables = (
        "users",
        "user_roles",
        "profiles",
        "refresh_tokens",
        "login_attempts",
        "account_security",
        "refresh_token_security",
        "verification_tokens",
        "password_reset_token_state",
        "phone_otp_tokens",
        "notification_preferences",
        "push_tokens",
        "web_push_subscriptions",
        "notification_outbox",
        "notification_delivery_attempts",
    )
    result = await session.execute(
        text(
            """
            select unnest(cast(:required_tables as text[])) as table_name
            except
            select tablename from pg_catalog.pg_tables where schemaname = 'public'
            """
        ),
        {"required_tables": list(required_tables)},
    )
    missing = [str(row[0]) for row in result]
    return {"ready": not missing, "missing_tables": missing}


@router.get("/health/ready")
async def health_ready(session: AsyncSession = Depends(get_session)):
    settings = get_settings()
    critical_schema = {"ready": False, "missing_tables": []}
    try:
        # Reuse the request session for both probes.  Opening one engine
        # connection in database_ready() and another one for the schema query
        # added a full network round trip to every Render health check.
        await session.execute(text("SELECT 1"))
        critical_schema = await _critical_schema_ready(session)
    except Exception:
        critical_schema = {"ready": False, "missing_tables": ["schema_check_failed"]}
    ready = bool(critical_schema.get("ready"))
    public_payload = {
        "status": "ok" if ready else "unavailable",
        "mode": "postgresql",
        "database": "connected" if ready else "unavailable",
        "database_connected": ready,
    }
    if settings.app_env not in {"development", "test"}:
        return public_payload
    return {
        **public_payload,
        "critical_schema": critical_schema,
        "app_env": settings.app_env,
        "database_name": settings.database_name,
        "fixtures_enabled": settings.fixtures_enabled,
        "storage_environment": settings.storage_environment,
        "storage": _storage_diagnostics(),
    }


def _alembic_head_revision() -> str | None:
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        cfg = Config(str(BACKEND_DIR / "alembic.ini"))
        script = ScriptDirectory.from_config(cfg)
        return script.get_current_head()
    except Exception:
        return None


@router.get("/version")
@router.get("/api/version")
async def api_version():
    settings = get_settings()
    commit_sha = (
        os.environ.get("RENDER_GIT_COMMIT")
        or os.environ.get("GIT_COMMIT")
        or os.environ.get("SOURCE_VERSION")
        or "unknown"
    )
    build_time = os.environ.get("BUILD_TIME") or os.environ.get("RENDER_BUILD_CREATED_AT")
    return {
        "commit_sha": commit_sha,
        "build_time": build_time,
        "app_env": settings.app_env,
        "alembic_revision": _alembic_head_revision(),
        "api_version": "2.0.0",
    }


@router.get("/deployment/status")
async def deployment_status(session: AsyncSession = Depends(get_session)):
    version = (await session.execute(select(func.max(MODEL_BY_TABLE["deployment_checks"].created_at)))).scalar_one_or_none()
    return {"status": "ready", "database": "postgresql", "state_json_runtime": False, "last_check": version.isoformat() if version else None}


@router.get("/sync/status")
async def sync_status(
    stream: str = Query("default"),
    device_id: str = Query("server", alias="deviceId"),
    platform: str = Query("unknown"),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    return await SyncCursorService().status(session, user=user, stream=stream, device_id=device_id, platform=platform)


@router.post("/api/sync/{stream}/pull")
async def sync_pull(stream: str, request: Request, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    return await SyncCursorService().pull(session, user=user, stream=stream, body=await request.json())


@router.get("/sync/bootstrap")
async def sync_bootstrap(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    return await BootstrapVisibilityService.bootstrap(session, user=user)


def _site_content_payload(row: Any) -> dict[str, Any]:
    """Expose site content using the contract consumed by the admin/storefront UI.

    ``site_content`` is a compatibility table whose canonical columns are
    ``name`` and ``body``.  The frontend contract uses ``key`` and
    ``content``; image URLs and metadata live in ``extra_data``.
    """
    extra = dict(getattr(row, "extra_data", None) or {})
    payload = serialize_record(row)
    payload.update(
        {
            "key": str(getattr(row, "name", None) or extra.get("key") or ""),
            "content": getattr(row, "body", None),
            "image_url": extra.get("image_url") or extra.get("imageUrl"),
            "metadata": extra.get("metadata") if isinstance(extra.get("metadata"), dict) else {},
        }
    )
    return payload


async def _site_content_compat_rows(session: AsyncSession) -> list[dict[str, Any]]:
    """Return the content-page contract from every supported storage seam.

    The web content editor historically used ``site_content`` while the live
    storefront stores the hero in ``theme_settings`` and the logo/contact
    values in ``site_settings``.  Keep the editor contract stable and read
    the live values when the compatibility table has no corresponding row.
    """
    payloads = [_site_content_payload(row) for row in await _public_rows(session, "site_content")]
    by_key = {
        str(payload.get("key") or payload.get("name") or ""): payload
        for payload in payloads
        if str(payload.get("key") or payload.get("name") or "")
    }

    theme_model = MODEL_BY_TABLE["theme_settings"]
    hero_rows = await _public_rows(
        session,
        "theme_settings",
        clauses=(theme_model.name == "hero",),
        limit=1,
    )
    legacy_hero = by_key.get("hero_banner") or {}
    if hero_rows:
        theme_record = serialize_record(hero_rows[0])
        theme_value = theme_record.get("value")
        if not isinstance(theme_value, dict):
            theme_value = {}
        legacy_metadata = legacy_hero.get("metadata") if isinstance(legacy_hero.get("metadata"), dict) else {}
        metadata = {
            **legacy_metadata,
            "buttonText": theme_value.get("buttonText") or legacy_metadata.get("buttonText") or "",
            "buttonLink": theme_value.get("buttonLink") or legacy_metadata.get("buttonLink") or "/products",
        }
        by_key["hero_banner"] = {
            **legacy_hero,
            **theme_record,
            "key": "hero_banner",
            "title": theme_value.get("title") or legacy_hero.get("title") or "",
            "content": theme_value.get("subtitle") or theme_value.get("content") or legacy_hero.get("content") or "",
            "image_url": theme_value.get("imageUrl") or theme_value.get("image_url") or legacy_hero.get("image_url") or legacy_hero.get("imageUrl") or "",
            "metadata": metadata,
        }

    settings_model = MODEL_BY_TABLE["site_settings"]
    setting_rows = await _public_rows(
        session,
        "site_settings",
        clauses=(settings_model.name.in_(("header_logo", "contact_phone", "contact_email", "contact_whatsapp")),),
        limit=20,
    )
    setting_values: dict[str, dict[str, Any]] = {}
    for row in setting_rows:
        record = serialize_record(row)
        setting_key = str(record.get("name") or record.get("setting_key") or "")
        value = record.get("setting_value") or record.get("value")
        if isinstance(value, dict):
            setting_values[setting_key] = value

    logo_value = setting_values.get("header_logo") or {}
    logo_url = str(logo_value.get("url") or logo_value.get("value") or "").strip()
    if logo_url:
        by_key["logo"] = {"key": "logo", "image_url": logo_url, "metadata": {}}

    contact = dict((by_key.get("contact_info") or {}).get("metadata") or {})
    for setting_key, field in (("contact_phone", "phone"), ("contact_email", "email"), ("contact_whatsapp", "whatsapp")):
        value = setting_values.get(setting_key) or {}
        candidate = value.get("number") or value.get("email") or value.get("value") or ""
        if candidate:
            contact[field] = candidate
    if contact:
        by_key["contact_info"] = {"key": "contact_info", "metadata": contact}

    return list(by_key.values())


@router.get("/api/content/site")
@router.get("/content/site")
async def public_site_content(session: AsyncSession = Depends(get_session)):
    # Content edits are user-visible immediately; do not let a process-local
    # snapshot hide a newly uploaded logo or hero banner.
    return await _public_site_content_uncached(session)


async def _public_site_content_uncached(session: AsyncSession) -> dict[str, Any]:
    return {"data": await _site_content_compat_rows(session)}


@router.get("/content/menus")
async def public_site_menus(admin: bool = False, session: AsyncSession = Depends(get_session)):
    return await public_read_cache.get_or_set(
        cache_key("content-menus", admin=admin),
        lambda: _public_site_menus_uncached(session),
    )


async def _public_site_menus_uncached(session: AsyncSession) -> dict[str, Any]:
    return {"data": [serialize_record(row) for row in await _public_rows(session, "site_menus")]}


@router.get("/content/social-links")
async def public_social_links(admin: bool = False, session: AsyncSession = Depends(get_session)):
    return await public_read_cache.get_or_set(
        cache_key("content-social-links", admin=admin),
        lambda: _public_social_links_uncached(session),
    )


async def _public_social_links_uncached(session: AsyncSession) -> dict[str, Any]:
    return {"data": [serialize_record(row) for row in await _public_rows(session, "social_links")]}


@router.get("/content/theme")
async def public_theme_settings(session: AsyncSession = Depends(get_session)):
    # Theme values are small and must reflect an admin publish immediately.
    # Do not serve a process-local snapshot here; the API middleware also
    # marks this response as no-store.
    return await _public_theme_settings_uncached(session)


async def _public_theme_settings_uncached(session: AsyncSession) -> dict[str, Any]:
    return {"data": [serialize_record(row) for row in await _public_rows(session, "theme_settings", limit=200)]}


@router.get("/content/settings/public/{setting_key}")
async def public_setting(setting_key: str, session: AsyncSession = Depends(get_session)):
    return await public_read_cache.get_or_set(
        cache_key("content-setting", setting_key=setting_key),
        lambda: _public_setting_uncached(setting_key, session),
    )


async def _public_setting_uncached(setting_key: str, session: AsyncSession) -> dict[str, Any]:
    model = MODEL_BY_TABLE["site_settings"]
    columns = model.__table__.c
    clauses = []
    if "name" in columns:
        clauses.append(columns.name == setting_key)
    if "setting_key" in columns:
        clauses.append(columns.setting_key == setting_key)
    if "extra_data" in columns:
        # Older deployments kept the key inside the JSON compatibility
        # column.  Include it as a fallback, but prefer the canonical name
        # below so a legacy duplicate cannot hide the saved value.
        clauses.append(columns.extra_data["setting_key"].astext == setting_key)
    if not clauses:
        return {"data": None}
    order_by = []
    if "name" in columns:
        order_by.append((columns.name == setting_key).desc())
    if "updated_at" in columns:
        order_by.append(columns.updated_at.desc())
    result = await session.execute(
        select(model)
        .where(or_(*clauses))
        .order_by(*order_by)
        .limit(1)
    )
    row = result.scalars().first()
    if row is None:
        return {"data": None}
    record = serialize_record(row)
    return {"data": {"setting_key": setting_key, "setting_value": record.get("setting_value") or record.get("value") or record.get("extra_data") or record}}


async def _public_sections_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    session: AsyncSession = Depends(get_session),
) -> User | None:
    try:
        return await optional_user(request=request, credentials=credentials, session=session)
    except HTTPException:
        return None


@router.get("/content/sections")
async def public_page_sections(
    page: str = "home",
    admin: bool = False,
    user: User | None = Depends(_public_sections_user),
    session: AsyncSession = Depends(get_session),
):
    if admin:
        if user is None:
            raise HTTPException(status_code=401, detail="authentication_required")
        roles = set(await roles_for(session, user.id))
        if not roles.intersection({"admin", "manager", "staff", "employee"}):
            raise HTTPException(status_code=403, detail="insufficient_permissions")
        if page == "home":
            await _ensure_home_page_sections(session)
        return await _public_page_sections_uncached(page, session)
    return await public_read_cache.get_or_set(
        cache_key("content-sections", page=page),
        lambda: _public_page_sections_uncached(page, session),
    )


async def _public_page_sections_uncached(page: str, session: AsyncSession) -> dict[str, Any]:
    model = MODEL_BY_TABLE["page_sections"]
    columns = model.__table__.c
    clauses = []
    if "page" in columns:
        clauses.append(columns.page == page)
    elif "page_key" in columns:
        clauses.append(columns.page_key == page)
    # The storefront needs to distinguish "no page configuration exists"
    # from "the administrator intentionally hid every section".  The old
    # generic public-row filter removed hidden sections before the client could
    # make that distinction, so visibility/order controls appeared ineffective.
    statement = select(model).where(*clauses)
    if "deleted_at" in columns:
        statement = statement.where(columns.deleted_at.is_(None))
    if "sort_order" in columns:
        statement = statement.order_by(columns.sort_order)
    result = await session.execute(statement.limit(500))
    records = [serialize_record(row) for row in result.scalars()]
    for record in records:
        visible = record.get("is_visible")
        if visible is None:
            visible = record.get("is_active", True)
        record["is_visible"] = _blog_bool(visible, default=True)
        try:
            record["sort_order"] = int(record.get("sort_order") or 0)
        except (TypeError, ValueError):
            record["sort_order"] = 0
    return {"data": records}


@router.get("/content/pages/{slug}")
async def public_static_page(slug: str, session: AsyncSession = Depends(get_session)):
    return await public_read_cache.get_or_set(
        cache_key("content-page", slug=slug),
        lambda: _public_static_page_uncached(slug, session),
    )


async def _public_static_page_uncached(slug: str, session: AsyncSession) -> dict[str, Any]:
    model = MODEL_BY_TABLE["static_pages"]
    columns = model.__table__.c
    clauses = [columns.slug == slug]
    if "deleted_at" in columns:
        clauses.append(columns.deleted_at.is_(None))
    if "is_active" in columns:
        clauses.append(columns.is_active.is_(True))
    if "status" in columns:
        clauses.append(columns.status.in_(("active", "published")))
    result = await session.execute(select(model).where(*clauses).limit(1))
    row = result.scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="page_not_found")
    return {"data": serialize_record(row)}


@router.get("/suppliers")
async def public_suppliers(
    type: str | None = Query(None),
    active: bool | None = Query(None),
    session: AsyncSession = Depends(get_session),
):
    return await public_read_cache.get_or_set(
        cache_key("public-suppliers", type=type, active=active),
        lambda: _public_suppliers_uncached(type, active, session),
    )


async def _public_suppliers_uncached(type: str | None, active: bool | None, session: AsyncSession) -> dict[str, Any]:
    model = MODEL_BY_TABLE["suppliers"]
    columns = model.__table__.c
    clauses = []
    if type and "supplier_type" in columns:
        clauses.append(or_(columns.supplier_type == type, columns.supplier_type == "both"))
    if active is not None and "is_active" in columns:
        clauses.append(columns.is_active.is_(active))
    rows = await _public_rows(session, "suppliers", clauses=clauses, limit=500)
    return {"data": [serialize_record(row) for row in rows]}


@router.get("/suppliers/counts/products")
async def supplier_product_counts(session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(Product.supplier_id, Product.partner_id, func.count(Product.id))
        .where(*public_product_clauses(Product))
        .group_by(Product.supplier_id, Product.partner_id)
    )
    counts: dict[str, int] = {"main-store": 0}
    for supplier_id, partner_id, count in result.all():
        safe_count = int(count or 0)
        if supplier_id:
            counts[str(supplier_id)] = counts.get(str(supplier_id), 0) + safe_count
        if partner_id:
            counts[str(partner_id)] = counts.get(str(partner_id), 0) + safe_count
        if supplier_id is None and partner_id is None:
            counts["main-store"] += safe_count
    return {"data": counts}


@router.get("/suppliers/counts/orders")
async def supplier_order_counts(session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(OrderItem.partner_id, func.count(OrderItem.id))
        .where(OrderItem.partner_id.is_not(None))
        .group_by(OrderItem.partner_id)
    )
    return {"data": {str(partner_id): int(count) for partner_id, count in result.all() if partner_id}}


def _partner_storefront_payload(row: Any | None, profile: Profile | None = None) -> dict[str, Any]:
    payload = serialize_record(row) if row is not None else {}
    storefront_name = _first_text(
        payload.get("store_name"),
        payload.get("storeName"),
        payload.get("name"),
        payload.get("business_name"),
    )
    profile_name = _first_text(getattr(profile, "store_name", None))
    owner_name = _first_text(getattr(profile, "full_name", None))
    if profile_name and (
        not storefront_name
        or storefront_name in {"متجر", "متجر التاجر"}
        or storefront_name == owner_name
    ):
        store_name = profile_name
    else:
        store_name = storefront_name or profile_name or "متجر"
    logo_url = _first_text(
        payload.get("logo_url"),
        payload.get("store_logo_url"),
        payload.get("logoUrl"),
        payload.get("storeLogoUrl"),
        getattr(profile, "store_logo_url", None),
    )
    description = _first_text(
        payload.get("description"),
        payload.get("store_description"),
        payload.get("storeDescription"),
        getattr(profile, "store_description", None),
    )
    payload.update(
        {
            "name": store_name,
            "store_name": store_name,
            "storeName": store_name,
            "logo_url": logo_url,
            "store_logo_url": logo_url,
            "logoUrl": logo_url,
            "storeLogoUrl": logo_url,
            "description": description,
            "store_description": description,
            "storeDescription": description,
        }
    )
    return payload


@router.get("/partner/storefront")
async def get_partner_storefront(user: User = Depends(require_partner), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["partner_storefronts"]
    result = await session.execute(select(model).where(or_(model.user_id == user.id, model.partner_id == user.id)).limit(1))
    row = result.scalar_one_or_none()
    profile = (
        await session.execute(
            select(Profile).where(Profile.user_id == user.id, Profile.deleted_at.is_(None)).limit(1)
        )
    ).scalar_one_or_none()
    # Keep the read response aligned with the write response and the web API
    # client.  Previously PUT returned {data: ...}, while GET returned the
    # record directly.  That made a successful save look lost after reload in
    # clients that correctly read response.data.
    data = _partner_storefront_payload(row, profile)
    data["partner_commission_rate"] = float(contract_share(await _latest_partner_contract(session, user.id)))
    return {"data": data}


@router.put("/partner/storefront")
async def save_partner_storefront(request: Request, user: User = Depends(require_partner), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    model = MODEL_BY_TABLE["partner_storefronts"]
    result = await session.execute(select(model).where(or_(model.user_id == user.id, model.partner_id == user.id)).with_for_update())
    row = result.scalar_one_or_none()
    profile = (
        await session.execute(
            select(Profile).where(Profile.user_id == user.id, Profile.deleted_at.is_(None)).with_for_update().limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        row = model(
            user_id=user.id,
            partner_id=user.id,
            name=_first_text(body.get("storeName"), body.get("store_name"), body.get("name"), default="متجر"),
            status="pending",
            is_active=False,
        )
        session.add(row)
    mapping = {
        "storeName": "name",
        "store_name": "name",
        "name": "name",
        "email": "email",
        "phone": "phone",
        "description": "description",
        "storeDescription": "description",
        "store_description": "description",
        "logoUrl": "logo_url",
        "logo_url": "logo_url",
        "storeLogoUrl": "logo_url",
        "store_logo_url": "logo_url",
    }
    for source, target in mapping.items():
        if source in body:
            setattr(row, target, body[source])
    if profile is not None:
        if "storeName" in body or "store_name" in body or "name" in body:
            profile.store_name = _first_text(
                body.get("storeName"), body.get("store_name"), body.get("name"), default=""
            ) or None
        if "logoUrl" in body or "logo_url" in body or "storeLogoUrl" in body or "store_logo_url" in body:
            profile.store_logo_url = _first_text(
                body.get("logoUrl"),
                body.get("logo_url"),
                body.get("storeLogoUrl"),
                body.get("store_logo_url"),
                default="",
            ) or None
        if "description" in body or "storeDescription" in body or "store_description" in body:
            profile.store_description = _first_text(
                body.get("description"),
                body.get("storeDescription"),
                body.get("store_description"),
                default="",
            ) or None
    if "storeCategories" in body or "store_categories" in body:
        raw_categories = body.get("storeCategories", body.get("store_categories"))
        if not isinstance(raw_categories, list):
            raise HTTPException(status_code=422, detail="store_categories_must_be_a_list")
        categories = list(
            dict.fromkeys(
                str(value).strip().lower()
                for value in raw_categories
                if str(value).strip().lower() in PARTNER_STOREFRONT_CATEGORY_KEYS
            )
        )
        if len(categories) != len(
            {
                str(value).strip().lower()
                for value in raw_categories
                if str(value).strip()
            }
        ):
            raise HTTPException(status_code=422, detail="invalid_store_category")
        row.extra_data = {
            **(row.extra_data or {}),
            "store_categories": categories,
        }
    for source, target, maximum in (
        ("storeCity", "store_city", 120),
        ("storeAddress", "store_address", 500),
        ("storeGovernorate", "store_governorate", 160),
    ):
        if source in body:
            value = str(body[source] or "").strip()
            if len(value) > maximum:
                raise HTTPException(status_code=422, detail="store_details_too_long")
            row.extra_data = {**(row.extra_data or {}), target: value}
    # Flush and refresh before serializing so the response is the same value a
    # new request will read after the transaction has committed.  This also
    # makes database defaults and server-side timestamps visible immediately.
    await session.flush()
    await session.commit()
    await session.refresh(row)
    return {"data": _partner_storefront_payload(row, profile)}


@router.get("/admin/partner-storefronts")
async def admin_partner_storefronts(
    limit: int = Query(500, ge=1, le=2000),
    status: str | None = Query(None),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    model = MODEL_BY_TABLE["partner_storefronts"]
    clauses = [model.deleted_at.is_(None)]
    normalized_status = str(status or "").strip().lower()
    if normalized_status:
        clauses.append(model.status == normalized_status)
    result = await session.execute(
        select(model)
        .where(*clauses)
        .order_by(model.updated_at.desc(), model.created_at.desc())
        .limit(limit)
    )
    return {"data": [serialize_record(row) for row in result.scalars()]}


@router.post("/admin/partner-storefronts/{storefront_id}/review")
async def review_partner_storefront(
    storefront_id: uuid.UUID,
    request: Request,
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    status = str(body.get("status") or "").lower().strip()
    if status not in {"approved", "rejected"}:
        raise HTTPException(status_code=422, detail="invalid_storefront_status")
    reason = str(
        body.get("reason")
        or body.get("rejectionReason")
        or body.get("approvalNotes")
        or ""
    ).strip()
    if status == "rejected" and not reason:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "storefront_rejection_reason_required",
                "message": "اكتب سبب رفض المتجر قبل الحفظ.",
            },
        )
    model = MODEL_BY_TABLE["partner_storefronts"]
    row = await session.get(model, storefront_id, with_for_update=True)
    if row is None or getattr(row, "deleted_at", None) is not None:
        raise HTTPException(status_code=404, detail="storefront_not_found")
    row.status = status
    row.is_active = status == "approved"
    if "extra_data" in row.__table__.c:
        metadata = dict(getattr(row, "extra_data", None) or {})
        metadata["review_reason"] = reason if status == "rejected" else None
        metadata["reviewed_by"] = str(admin.id)
        metadata["reviewed_at"] = datetime.now(timezone.utc).isoformat()
        row.extra_data = metadata
    partner_id = getattr(row, "partner_id", None) or getattr(row, "user_id", None)
    if partner_id:
        title = (
            "مبروك تمت الموافقة على متجرك"
            if status == "approved"
            else "تم رفض طلب متجرك"
        )
        message = (
            "تمت الموافقة على متجرك وأصبح جاهزاً لاستقبال المنتجات والعملاء."
            if status == "approved"
            else f"سبب الرفض: {reason}"
        )
        await NotificationService(session).create_notification(
            NotificationPayload(
                user_id=partner_id,
                title=title,
                body=message,
                notification_type=f"storefront_{status}",
                category="partner",
                priority="high",
                entity_type="partner_storefronts",
                entity_id=str(row.id),
                payload={
                    "title_en": "Your store was approved" if status == "approved" else "Your store was rejected",
                    "body_en": (
                        "Your store was approved and is ready for customers."
                        if status == "approved"
                        else f"Reason for rejection: {reason}" if reason else "Your store request was rejected. Please contact support."
                    ),
                    "deep_link": "/partner/products",
                    **({"rejectionReason": reason} if status == "rejected" and reason else {}),
                },
                created_by=admin.id,
                deduplication_key=f"storefront-review:{row.id}:{status}:{getattr(row, 'updated_at', None)}",
                delivery_channels=("in_app", "mobile_push", "web_push"),
            )
        )
    await session.commit()
    return {"data": serialize_record(row)}


def _partner_notification_preferences_payload(row: Any | None) -> dict[str, Any]:
    defaults = {
        "partner_id": None,
        "orders_enabled": True,
        "promotions_enabled": False,
        "updates_enabled": True,
        "weekly_enabled": True,
        "status": "active",
        "is_active": True,
    }
    if row is None:
        return defaults
    payload = serialize_record(row)
    # Older production schemas keep the channel switches in ``extra_data``
    # instead of dedicated boolean columns.  Merge those values before
    # applying defaults so a successful save remains visible after reload.
    extra_data = getattr(row, "extra_data", None)
    if isinstance(extra_data, dict):
        for key in defaults:
            if key in extra_data and extra_data[key] is not None:
                payload[key] = extra_data[key]
    payload.update({
        key: payload.get(key, fallback)
        for key, fallback in defaults.items()
        if key not in payload or payload.get(key) is None
    })
    return payload


@router.get("/partner/notification-preferences")
@router.get("/api/partner/notification-preferences")
async def get_partner_notification_preferences(
    user: User = Depends(require_partner),
    session: AsyncSession = Depends(get_session),
):
    model = MODEL_BY_TABLE["partner_notification_preferences"]
    row = (
        await session.execute(
            select(model)
            .where(model.partner_id == user.id, model.deleted_at.is_(None))
            .order_by(model.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return {"data": _partner_notification_preferences_payload(row)}


@router.put("/partner/notification-preferences")
@router.patch("/partner/notification-preferences")
@router.put("/api/partner/notification-preferences")
@router.patch("/api/partner/notification-preferences")
async def save_partner_notification_preferences(
    request: Request,
    user: User = Depends(require_partner),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    model = MODEL_BY_TABLE["partner_notification_preferences"]
    row = (
        await session.execute(
            select(model)
            .where(model.partner_id == user.id, model.deleted_at.is_(None))
            .order_by(model.updated_at.desc())
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        row = model(partner_id=user.id, status="active", is_active=True)
        session.add(row)
    aliases = {
        "orders_enabled": ("orders_enabled", "ordersEnabled", "order_updates"),
        "promotions_enabled": ("promotions_enabled", "promotionsEnabled", "promotional_notifications"),
        "updates_enabled": ("updates_enabled", "updatesEnabled", "system_notifications"),
        "weekly_enabled": ("weekly_enabled", "weeklyEnabled"),
    }
    for target, keys in aliases.items():
        for key in keys:
            if key in body:
                value = body[key]
                if not isinstance(value, bool):
                    raise HTTPException(status_code=422, detail=f"{target}_must_be_boolean")
                # The production table is intentionally extensible and keeps
                # channel-specific switches in extra_data.  Older deployments
                # do not have dedicated boolean columns, so assigning an
                # unmapped SQLAlchemy attribute would appear to succeed but
                # would be lost after the request committed.
                if target in row.__table__.c:
                    setattr(row, target, value)
                else:
                    extra_data = dict(getattr(row, "extra_data", {}) or {})
                    extra_data[target] = value
                    row.extra_data = extra_data
                break
    row.status = "active"
    row.is_active = True
    await session.flush()
    await session.commit()
    await session.refresh(row)
    return {"data": _partner_notification_preferences_payload(row)}


@router.get("/partner/agreement")
@router.get("/api/partner/agreement")
async def get_partner_agreement(
    user: User = Depends(require_partner),
    session: AsyncSession = Depends(get_session),
):
    model = MODEL_BY_TABLE["partner_contracts"]
    row = (
        await session.execute(
            select(model)
            .where(model.partner_id == user.id, model.deleted_at.is_(None))
            .order_by(model.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    payload = serialize_record(row) if row is not None else {}
    extra = row.extra_data if row is not None and isinstance(row.extra_data, dict) else {}
    payload.update(extra)
    payload.setdefault("version", "1.0")
    payload.setdefault("status", "pending")
    payload["accepted"] = payload.get("accepted") is True or payload.get("status") in {"accepted", "active"} and payload.get("accepted_at") is not None
    return {"data": payload}


@router.post("/partner/agreement/accept")
@router.post("/api/partner/agreement/accept")
async def accept_partner_agreement(
    request: Request,
    user: User = Depends(require_partner),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    if body.get("confirmed") is not True:
        raise HTTPException(status_code=422, detail="agreement_confirmation_required")
    model = MODEL_BY_TABLE["partner_contracts"]
    row = (
        await session.execute(
            select(model)
            .where(model.partner_id == user.id, model.deleted_at.is_(None))
            .order_by(model.updated_at.desc())
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()
    now = datetime.now(timezone.utc).isoformat()
    if row is None:
        row = model(partner_id=user.id, status="active", is_active=True, extra_data={})
        session.add(row)
    row.status = "active"
    row.is_active = True
    existing_extra_data = row.extra_data if isinstance(row.extra_data, dict) else {}
    subscription_data = {}
    if not str(existing_extra_data.get("subscription_status") or "").strip():
        subscription_data = {
            "subscription_status": "pending_payment",
            "subscription_plan": "monthly",
            "subscription_amount": str(get_settings().partner_subscription_amount_yer),
            "subscription_currency": "YER",
            "subscription_period_days": get_settings().partner_subscription_period_days,
        }
    row.extra_data = {
        **existing_extra_data,
        **subscription_data,
        "version": str(body.get("version") or "1.0"),
        "accepted": True,
        "accepted_at": now,
        "accepted_by": str(user.id),
        "acceptance_source": "merchant_app",
    }
    await session.commit()
    payload = serialize_record(row)
    payload.update(row.extra_data or {})
    payload["accepted"] = True
    return {"data": payload}


@router.get("/partner/account-deletion-request")
@router.get("/api/partner/account-deletion-request")
async def get_partner_account_deletion_request(
    user: User = Depends(require_partner),
    session: AsyncSession = Depends(get_session),
):
    model = MODEL_BY_TABLE["account_deletion_requests"]
    row = (
        await session.execute(
            select(model)
            .where(
                model.user_id == user.id,
                model.status.in_(("pending", "processing")),
                model.deleted_at.is_(None),
            )
            .order_by(model.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return {"data": serialize_record(row) if row is not None else None}


@router.post("/partner/account-deletion-request", status_code=201)
@router.post("/api/partner/account-deletion-request", status_code=201)
async def request_partner_account_deletion(
    request: Request,
    user: User = Depends(require_partner),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    if str(body.get("confirmation") or "").strip() != "رفاهية التسوق":
        raise HTTPException(
            status_code=422,
            detail="partner_account_deletion_confirmation_required",
        )
    model = MODEL_BY_TABLE["account_deletion_requests"]
    existing = (
        await session.execute(
            select(model)
            .where(
                model.user_id == user.id,
                model.status.in_(("pending", "processing")),
                model.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail="account_deletion_already_pending")
    row = model(
        user_id=user.id,
        status="pending",
        reason="طلب حذف حساب التاجر بانتظار موافقة الإدارة.",
    )
    session.add(row)
    await session.flush()
    payload = serialize_record(row)
    await session.commit()
    return {"data": payload}


@router.get("/partner/subscription")
@router.get("/api/partner/subscription")
async def get_partner_subscription(
    user: User = Depends(require_partner),
    session: AsyncSession = Depends(get_session),
):
    contract = await _latest_partner_contract(session, user.id)
    receipt_model = MODEL_BY_TABLE["payment_receipts"]
    pending_receipt = (
        await session.execute(
            select(receipt_model)
            .where(
                receipt_model.user_id == user.id,
                receipt_model.deleted_at.is_(None),
                receipt_model.status.in_(tuple(RECEIPT_PENDING_STATUSES)),
                receipt_model.extra_data["payment_type"].astext == "merchant_subscription",
            )
            .order_by(receipt_model.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return {
        "data": {
            **subscription_payload(
                contract,
                pending_payment_id=str(pending_receipt.id) if pending_receipt is not None else None,
            ),
            "payment_methods": payment_methods_payload(await read_payment_method_rows(session)),
        }
    }


@router.post("/partner/subscription/payment", status_code=201)
@router.post("/api/partner/subscription/payment", status_code=201)
async def submit_partner_subscription_payment(
    request: Request,
    user: User = Depends(require_partner),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    contract = await _latest_partner_contract(session, user.id, for_update=True)
    current_subscription = subscription_payload(contract)
    form = await request.form()
    candidate = form.get("file") or form.get("receipt") or form.get("proof")
    if not isinstance(candidate, UploadFile) and not (hasattr(candidate, "filename") and hasattr(candidate, "read")):
        raise HTTPException(status_code=422, detail="payment_proof_file_required")
    method_key = normalize_payment_method_key(form.get("paymentMethod") or form.get("payment_method"))
    if not method_key or method_key == COD_PAYMENT_METHOD:
        raise HTTPException(status_code=422, detail="subscription_payment_method_required")
    configured_method = next(
        (
            row
            for row in await read_payment_method_rows(session)
            if row.get("provider_key") == method_key and row.get("is_active") is True
        ),
        None,
    )
    if configured_method is None:
        raise HTTPException(status_code=409, detail="payment_method_disabled")
    if not payment_method_has_recipient(configured_method):
        raise HTTPException(status_code=409, detail="payment_method_recipient_unconfigured")

    receipt_model = MODEL_BY_TABLE["payment_receipts"]
    existing_pending = (
        await session.execute(
            select(receipt_model.id)
            .where(
                receipt_model.user_id == user.id,
                receipt_model.deleted_at.is_(None),
                receipt_model.status.in_(tuple(RECEIPT_PENDING_STATUSES)),
                receipt_model.extra_data["payment_type"].astext == "merchant_subscription",
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing_pending is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "subscription_payment_already_pending",
                "payment_id": str(existing_pending),
            },
        )

    expected_amount = current_subscription["amount"]
    period_days = current_subscription["period_days"]
    upload = await _secure_upload_from_request(
        request,
        user=user,
        roles=roles,
        session=session,
        forced_policy="payment_receipt",
        commit=False,
    )
    asset = await session.get(FileAsset, _uuid(upload["id"], "file_id"), with_for_update=True)
    if asset is None:
        raise HTTPException(status_code=422, detail="payment_proof_file_required")
    row = receipt_model(
        order_id=None,
        user_id=user.id,
        status="pending_review",
        image_url=None,
        amount=Decimal(str(expected_amount)),
        extra_data={
            "payment_type": "merchant_subscription",
            "partner_id": str(user.id),
            "payment_method": method_key,
            "transaction_reference": str(
                form.get("transactionReference") or form.get("transaction_reference") or ""
            ).strip()[:160] or None,
            "period_days": period_days,
            "subscription_status": current_subscription["status"],
            "file_asset_id": str(asset.id),
            "mime_type": asset.content_type,
            "size_bytes": asset.size_bytes,
            "checksum_sha256": asset.checksum_sha256,
            "receipt_payload_policy": "metadata_only_no_embedded_payload_no_external_url",
        },
    )
    session.add(row)
    await session.flush()
    asset.entity_type = "merchant_subscription"
    asset.entity_id = row.id
    row.image_url = f"receipt:{row.id}"
    _add_audit_log(
        session,
        user.id,
        "partner.subscription_payment.uploaded",
        f"Uploaded merchant subscription payment proof {row.id}",
    )
    await session.commit()
    return {
        "data": {
            "id": str(row.id),
            "payment_id": str(row.id),
            "status": row.status,
            "amount": expected_amount,
            "payment_method": method_key,
            "subscription": subscription_payload(contract, pending_payment_id=str(row.id)),
        }
    }


@router.get("/api/admin/partner-subscriptions")
async def admin_partner_subscriptions(
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    storefront_model = MODEL_BY_TABLE["partner_storefronts"]
    contract_model = MODEL_BY_TABLE["partner_contracts"]
    receipt_model = MODEL_BY_TABLE["payment_receipts"]
    storefronts = list(
        (
            await session.execute(
                select(storefront_model)
                .where(storefront_model.deleted_at.is_(None))
                .order_by(storefront_model.name.asc())
                .limit(1000)
            )
        ).scalars()
    )
    partner_ids = {
        getattr(storefront, "partner_id", None) or getattr(storefront, "user_id", None)
        for storefront in storefronts
        if getattr(storefront, "partner_id", None) or getattr(storefront, "user_id", None)
    }
    contracts = {}
    if partner_ids:
        contract_rows = (
            await session.execute(
                select(contract_model)
                .where(contract_model.partner_id.in_(partner_ids), contract_model.deleted_at.is_(None))
                .order_by(contract_model.updated_at.desc())
            )
        ).scalars()
        for contract in contract_rows:
            contracts.setdefault(contract.partner_id, contract)
    pending_by_partner = {}
    if partner_ids:
        receipt_rows = (
            await session.execute(
                select(receipt_model)
                .where(
                    receipt_model.user_id.in_(partner_ids),
                    receipt_model.deleted_at.is_(None),
                    receipt_model.status.in_(tuple(RECEIPT_PENDING_STATUSES)),
                    receipt_model.extra_data["payment_type"].astext == "merchant_subscription",
                )
                .order_by(receipt_model.created_at.desc())
            )
        ).scalars()
        for receipt in receipt_rows:
            partner_id = str((receipt.extra_data or {}).get("partner_id") or receipt.user_id)
            pending_by_partner.setdefault(partner_id, receipt)
    data = []
    for storefront in storefronts:
        partner_id = getattr(storefront, "partner_id", None) or getattr(storefront, "user_id", None)
        contract = contracts.get(partner_id)
        pending_receipt = pending_by_partner.get(str(partner_id))
        data.append(
            {
                "partner_id": str(partner_id),
                "partnerId": str(partner_id),
                "store_name": getattr(storefront, "name", None) or "متجر التاجر",
                "storeName": getattr(storefront, "name", None) or "متجر التاجر",
                "storefront_status": getattr(storefront, "status", None),
                "subscription": subscription_payload(
                    contract,
                    pending_payment_id=str(pending_receipt.id) if pending_receipt is not None else None,
                ),
                "pending_payment_id": str(pending_receipt.id) if pending_receipt is not None else None,
            }
        )
    return {"data": data}


@router.patch("/api/admin/partner-subscriptions/{partner_id}")
async def update_admin_partner_subscription(
    partner_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="subscription_payload_required")
    status_value = str(body.get("status") or "").strip().lower()
    if not status_value:
        raise HTTPException(status_code=422, detail="subscription_status_required")
    try:
        payload = await update_partner_subscription(
            session,
            partner_id=partner_id,
            status=status_value,
            actor_id=staff.id,
            expires_at=body.get("expiresAt") or body.get("expires_at"),
            period_days=body.get("periodDays") or body.get("period_days"),
            amount=body.get("amount"),
            reason=body.get("reason"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _add_audit_log(
        session,
        staff.id,
        "admin.partner_subscription.update",
        f"Updated merchant subscription {partner_id} to {status_value}",
    )
    await session.commit()
    return {"data": payload}


_PARTNER_OPTION_TABLES = {
    "brands": "brands",
    "colors": "color_options",
    "sizes": "size_options",
}


def _partner_option_table(option: str) -> str:
    table = _PARTNER_OPTION_TABLES.get(option.strip().lower())
    if table is None:
        raise HTTPException(status_code=404, detail="partner_option_not_found")
    return table


def _partner_option_permission(option: str, action: str) -> str:
    scope = "brands" if option.strip().lower() == "brands" else "product_options"
    return f"{scope}.{action}"


def _validate_merchant_size_name(name: str) -> None:
    if (
        name.lower() == "general"
        or "," in name
        or "،" in name
        or re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", name, re.IGNORECASE)
    ):
        raise HTTPException(status_code=422, detail="invalid_merchant_size_name")


def _partner_option_owner_id(row: Any) -> str:
    payload = dict(row) if isinstance(row, dict) else serialize_record(row)
    extra_data = payload.get("extra_data")
    extra_data = extra_data if isinstance(extra_data, dict) else {}
    owner_id = (
        payload.get("partner_id")
        or payload.get("partnerId")
        or extra_data.get("partner_id")
        or extra_data.get("partnerId")
    )
    return str(owner_id or "")


def _partner_option_clause(model: Any, partner_id: uuid.UUID):
    return model.extra_data["partner_id"].astext == str(partner_id)


def _partner_option_response(row: Any, partner_id: uuid.UUID) -> dict[str, Any]:
    """Return a catalog option with an explicit merchant-management flag.

    A visible option without this flag is a global catalog value.  The client
    must never infer ownership from an arbitrary field on the record, because
    that could expose edit or delete actions for a default value.
    """
    payload = dict(row) if isinstance(row, dict) else serialize_record(row)
    can_manage = _partner_option_owner_id(payload) == str(partner_id)
    payload["can_manage"] = can_manage
    payload["is_default"] = not can_manage
    if can_manage:
        payload["approval_status"] = "approved" if bool(payload.get("is_active", True)) else "pending"
    return payload


@router.get("/partner/product-options/{option}")
async def list_partner_product_options(
    option: str,
    include_inactive: bool = False,
    user: User = Depends(require_partner),
    session: AsyncSession = Depends(get_session),
):
    table = _partner_option_table(option)
    rows = await _rows(session, table, limit=500)
    # Global catalog options are available to every merchant. A merchant may
    # also see options it owns, but never options created by another merchant.
    visible_rows = []
    for row in rows:
        owner_id = _partner_option_owner_id(row)
        is_owned = owner_id == str(user.id)
        if not include_inactive and getattr(row, "is_active", True) is False and not is_owned:
            continue
        if owner_id in (None, "", str(user.id)):
            visible_rows.append(row)
    return {"data": [_partner_option_response(row, user.id) for row in visible_rows]}


@router.post("/partner/product-options/{option}", status_code=201)
async def create_partner_product_option(
    option: str,
    request: Request,
    user: User = Depends(require_partner),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    table = _partner_option_table(option)
    await require_staff_permission(
        session,
        user.id,
        roles,
        _partner_option_permission(option, "create"),
    )
    body = await request.json()
    name = _first_text(body.get("name"), body.get("label"))
    if not name:
        raise HTTPException(status_code=422, detail="option_name_required")
    if table == "size_options":
        _validate_merchant_size_name(name)
    logo_url = _first_text(body.get("logo_url"), body.get("logoUrl"))
    is_brand = table == "brands"
    row = await _api_create(
        session,
        table,
        {
            "name": name,
            **({"name_en": _first_text(body.get("name_en"), body.get("nameEn")) or None} if is_brand else {}),
            "code": body.get("code"),
            "is_active": not is_brand,
            "status": "pending" if is_brand else "active",
            **({"approval_status": "pending"} if is_brand else {}),
            "partner_id": user.id,
            **({"logo_url": logo_url} if is_brand and logo_url else {}),
        },
        user,
    )
    await session.commit()
    return {"data": _partner_option_response(row, user.id)}


@router.patch("/partner/product-options/{option}/{record_id}")
async def update_partner_product_option(
    option: str,
    record_id: uuid.UUID,
    request: Request,
    user: User = Depends(require_partner),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    table = _partner_option_table(option)
    await require_staff_permission(
        session,
        user.id,
        roles,
        _partner_option_permission(option, "update"),
    )
    model = MODEL_BY_TABLE[table]
    row = await session.get(model, record_id, with_for_update=True)
    if row is None or _partner_option_owner_id(row) != str(user.id):
        raise HTTPException(status_code=404, detail="partner_option_not_found")
    body = await request.json()
    name = _first_text(body.get("name"), body.get("label"), row.name)
    if table == "size_options" and name != row.name:
        _validate_merchant_size_name(name)
    row.name = name
    if table == "brands" and ("logo_url" in body or "logoUrl" in body):
        row.logo_url = _first_text(body.get("logo_url"), body.get("logoUrl")) or None
    if hasattr(row, "code") and body.get("code") is not None:
        row.code = str(body.get("code") or "")
    await session.commit()
    return {"data": _partner_option_response(row, user.id)}


@router.delete("/partner/product-options/{option}/{record_id}")
async def delete_partner_product_option(
    option: str,
    record_id: uuid.UUID,
    user: User = Depends(require_partner),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    table = _partner_option_table(option)
    await require_staff_permission(
        session,
        user.id,
        roles,
        _partner_option_permission(option, "delete"),
    )
    model = MODEL_BY_TABLE[table]
    row = await session.get(model, record_id, with_for_update=True)
    if row is None or _partner_option_owner_id(row) != str(user.id):
        raise HTTPException(status_code=404, detail="partner_option_not_found")
    await session.delete(row)
    await session.commit()
    return {"ok": True}


@router.get("/partner/coupons/count")
async def count_partner_coupons(
    user: User = Depends(require_partner),
    session: AsyncSession = Depends(get_session),
):
    model = MODEL_BY_TABLE["partner_coupons"]
    count = (
        await session.execute(
            select(func.count()).select_from(model).where(
                model.partner_id == user.id,
                model.deleted_at.is_(None),
            )
        )
    ).scalar_one()
    return {"data": {"count": int(count)}}


@router.get("/partner/coupons")
async def list_partner_coupons(
    user: User = Depends(require_partner),
    session: AsyncSession = Depends(get_session),
):
    rows = await _rows(
        session,
        "partner_coupons",
        clauses=(MODEL_BY_TABLE["partner_coupons"].partner_id == user.id,),
        limit=500,
    )
    return {"data": [serialize_record(row) for row in rows]}


@router.get("/coupons")
@router.get("/api/coupons")
async def customer_coupons(
    user: User = Depends(current_bearer_user),
    session: AsyncSession = Depends(get_session),
):
    now = datetime.now(timezone.utc)
    model = MODEL_BY_TABLE["coupons"]
    scope = model.extra_data["scope"].astext
    owner_id = func.coalesce(
        model.extra_data["user_id"].astext,
        model.extra_data["exclusive_user_id"].astext,
    )
    rows = (
        await session.execute(
            select(model)
            .where(
                model.is_active.is_(True),
                model.deleted_at.is_(None),
                or_(model.expires_at.is_(None), model.expires_at >= now),
                or_(scope == "public", and_(scope == "user", owner_id == str(user.id))),
            )
            .order_by(model.created_at.desc())
        )
    ).scalars().all()
    data = []
    for row in rows:
        extra = dict(row.extra_data or {})
        try:
            valid_from = _coupon_datetime(extra.get("valid_from"), "valid_from")
            valid_until = (
                _coupon_datetime(extra.get("valid_until"), "valid_until")
                or _coupon_datetime(row.expires_at, "valid_until")
            )
        except HTTPException:
            continue
        if (valid_from and valid_from > now) or (valid_until and valid_until < now):
            continue
        data.append({
            "id": str(row.id),
            "code": row.code,
            "title": extra.get("title") or row.title,
            "description": extra.get("description"),
            "discount_type": extra.get("discount_type") or "fixed",
            "discount_value": extra.get("discount_value", float(row.amount or 0)),
            "min_order_amount": extra.get("min_order_amount", extra.get("minimum_order_amount", 0)),
            "max_discount": extra.get("max_discount", extra.get("maximum_discount")),
            "valid_from": valid_from.isoformat() if valid_from else None,
            "valid_until": valid_until.isoformat() if valid_until else None,
            "is_active": True,
            "scope": extra["scope"],
            "user_id": (extra.get("user_id") or extra.get("exclusive_user_id")) if extra["scope"] == "user" else None,
            "usage_limit": extra.get("usage_limit", extra.get("max_uses")),
            "used_count": extra.get("used_count", extra.get("current_uses", 0)),
        })
    return {"data": data}


@router.get("/api/catalog/products/{product_id}/coupons")
async def public_product_coupons(
    product_id: str,
    session: AsyncSession = Depends(get_session),
):
    """Return only currently usable merchant campaigns for one public product."""
    parsed_product_id = decode_compact_uuid(product_id)
    if parsed_product_id is None:
        try:
            parsed_product_id = uuid.UUID(product_id)
        except (TypeError, ValueError) as error:
            raise HTTPException(status_code=404, detail="product_not_found") from error
    product = validate_public_product_or_404(await session.get(Product, parsed_product_id))
    now = datetime.now(timezone.utc)
    coupon_model = MODEL_BY_TABLE["coupons"]
    rows = (
        await session.execute(
            select(coupon_model)
            .where(
                coupon_model.is_active.is_(True),
                coupon_model.deleted_at.is_(None),
                or_(coupon_model.expires_at.is_(None), coupon_model.expires_at > now),
            )
            .order_by(coupon_model.created_at.desc())
            .limit(300)
        )
    ).scalars().all()
    campaigns: list[dict[str, Any]] = []
    for coupon in rows:
        extra = dict(coupon.extra_data or {})
        partner_id = str(extra.get("partner_id") or "")
        if not partner_id or partner_id != str(product.partner_id or ""):
            continue
        valid_from = _coupon_datetime(extra.get("valid_from"), "valid_from")
        if valid_from and valid_from > now:
            continue
        scope = str(extra.get("scope") or "all").lower()
        product_ids = {str(item) for item in extra.get("product_ids") or []}
        category_ids = {str(item) for item in extra.get("category_ids") or []}
        if scope == "products" and str(product.id) not in product_ids:
            continue
        if scope == "categories" and str(product.category_id or "") not in category_ids:
            continue
        campaigns.append(
            {
                "id": str(coupon.id),
                "code": coupon.code,
                "title": extra.get("title") or coupon.title or "كوبون خصم",
                "discount_type": extra.get("discount_type") or "fixed",
                "discount_value": extra.get("discount_value", float(coupon.amount or 0)),
                "minimum_order_amount": extra.get("minimum_order_amount", 0),
                "valid_until": extra.get("valid_until") or (coupon.expires_at.isoformat() if coupon.expires_at else None),
                "scope": scope,
            }
        )
    return {"data": campaigns}


@router.get("/api/catalog/coupons")
async def public_catalog_coupons(session: AsyncSession = Depends(get_session)):
    """Return currently published coupons for customer discovery."""
    now = datetime.now(timezone.utc)
    coupon_model = MODEL_BY_TABLE["coupons"]
    rows = (
        await session.execute(
            select(coupon_model)
            .where(
                coupon_model.is_active.is_(True),
                coupon_model.deleted_at.is_(None),
                or_(coupon_model.expires_at.is_(None), coupon_model.expires_at > now),
            )
            .order_by(coupon_model.created_at.desc())
            .limit(50)
        )
    ).scalars().all()
    coupons: list[dict[str, Any]] = []
    for coupon in rows:
        extra = dict(coupon.extra_data or {})
        valid_from = _coupon_datetime(extra.get("valid_from"), "valid_from")
        if valid_from and valid_from > now:
            continue
        valid_until = _coupon_datetime(extra.get("valid_until"), "valid_until")
        if valid_until and valid_until <= now:
            continue
        try:
            max_uses = int(extra.get("max_uses") or 0)
            current_uses = int(extra.get("current_uses") or 0)
        except (TypeError, ValueError):
            max_uses = 0
            current_uses = 0
        if max_uses > 0 and current_uses >= max_uses:
            continue
        expires_at = valid_until or coupon.expires_at
        coupons.append(
            {
                "id": str(coupon.id),
                "code": coupon.code,
                "title": extra.get("title") or coupon.title or "كوبون خصم",
                "discount_type": extra.get("discount_type") or "fixed",
                "discount_value": extra.get("discount_value", float(coupon.amount or 0)),
                "minimum_order_amount": extra.get("minimum_order_amount", 0),
                "valid_until": expires_at.isoformat() if isinstance(expires_at, datetime) else expires_at,
                "store_name": extra.get("store_name") or "رفاهية التسوق",
            }
        )
    return {"data": coupons}


@router.post("/partner/coupons", status_code=201)
async def create_partner_coupon(
    request: Request,
    user: User = Depends(require_partner),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    values = _partner_coupon_values(body)
    await _assert_partner_coupon_targets(session, partner_id=user.id, values=values)
    await _assert_coupon_code_available(session, values["code"])
    partner_model = MODEL_BY_TABLE["partner_coupons"]
    customer_model = MODEL_BY_TABLE["coupons"]
    campaign = {
        **values["extra_data"],
        "store_name": await _partner_coupon_store_name(session, user.id),
        "partner_id": str(user.id),
    }
    partner_coupon = partner_model(
        partner_id=user.id,
        code=values["code"],
        amount=values["amount"],
        status="active",
        is_active=True,
        expires_at=values["expires_at"],
        extra_data=campaign,
    )
    session.add(partner_coupon)
    await session.flush()
    customer_coupon = customer_model(
        code=values["code"],
        title=values["title"],
        amount=values["amount"],
        status="active",
        is_active=True,
        expires_at=values["expires_at"],
        extra_data={
            **campaign,
            "partner_coupon_id": str(partner_coupon.id),
            "partner_id": str(user.id),
            "source": "partner_coupon",
        },
    )
    session.add(customer_coupon)
    await session.flush()
    partner_coupon.extra_data = {
        **campaign,
        "customer_coupon_id": str(customer_coupon.id),
    }
    notified_customers = await _notify_coupon_customers(
        session,
        actor=user,
        coupon=customer_coupon,
        campaign=campaign,
    )
    await session.commit()
    payload = serialize_record(partner_coupon)
    payload["notified_customers"] = notified_customers
    return {"data": payload}


@router.patch("/partner/coupons/{record_id}")
async def update_partner_coupon(
    record_id: uuid.UUID,
    request: Request,
    user: User = Depends(require_partner),
    session: AsyncSession = Depends(get_session),
):
    model = MODEL_BY_TABLE["partner_coupons"]
    row = await session.get(model, record_id, with_for_update=True)
    if row is None or row.partner_id != user.id:
        raise HTTPException(status_code=404, detail="coupon_not_found")
    body = await request.json()
    existing = dict(row.extra_data or {})
    existing["code"] = row.code
    existing["discount_value"] = existing.get("discount_value", float(row.amount or 0))
    values = _partner_coupon_values(body, existing)
    is_active = _coupon_bool(body.get("is_active"), bool(row.is_active))
    await _assert_partner_coupon_targets(session, partner_id=user.id, values=values)
    linked_id = existing.get("customer_coupon_id")
    customer_coupon_id = _uuid(linked_id, "customer_coupon_id") if linked_id else None
    await _assert_coupon_code_available(
        session,
        values["code"],
        partner_coupon_id=row.id,
        customer_coupon_id=customer_coupon_id,
    )
    campaign = {
        **values["extra_data"],
        "store_name": _first_text(
            existing.get("store_name"),
            await _partner_coupon_store_name(session, user.id),
        ),
        "partner_id": str(user.id),
    }
    row.code = values["code"]
    row.amount = values["amount"]
    row.expires_at = values["expires_at"]
    row.is_active = is_active
    row.status = "active" if is_active else "inactive"
    row.extra_data = {
        **campaign,
        "customer_coupon_id": str(customer_coupon_id) if customer_coupon_id else None,
    }
    customer_model = MODEL_BY_TABLE["coupons"]
    customer_coupon = None
    if customer_coupon_id is not None:
        customer_coupon = await session.get(customer_model, customer_coupon_id, with_for_update=True)
        if customer_coupon is not None:
            customer_coupon.code = values["code"]
            customer_coupon.title = values["title"]
            customer_coupon.amount = values["amount"]
            customer_coupon.expires_at = values["expires_at"]
            customer_coupon.is_active = is_active
            customer_coupon.status = "active" if is_active else "inactive"
            customer_coupon.extra_data = {
                **campaign,
                "partner_coupon_id": str(row.id),
                "partner_id": str(user.id),
                "source": "partner_coupon",
            }
    if customer_coupon is None:
        customer_coupon = customer_model(
            code=values["code"],
            title=values["title"],
            amount=values["amount"],
            status="active" if is_active else "inactive",
            is_active=is_active,
            expires_at=values["expires_at"],
            extra_data={
                **campaign,
                "partner_coupon_id": str(row.id),
                "partner_id": str(user.id),
                "source": "partner_coupon",
            },
        )
        session.add(customer_coupon)
        await session.flush()
        row.extra_data = {**campaign, "customer_coupon_id": str(customer_coupon.id)}
    notified_customers = (
        await _notify_coupon_customers(
            session,
            actor=user,
            coupon=customer_coupon,
            campaign=campaign,
        )
        if customer_coupon is not None
        else 0
    )
    await session.commit()
    payload = serialize_record(row)
    payload["notified_customers"] = notified_customers
    return {"data": payload}


@router.delete("/partner/coupons/{record_id}")
async def delete_partner_coupon(
    record_id: uuid.UUID,
    user: User = Depends(require_partner),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    await require_staff_permission(session, user.id, roles, "coupons.delete")
    model = MODEL_BY_TABLE["partner_coupons"]
    row = await session.get(model, record_id, with_for_update=True)
    if row is None or row.partner_id != user.id:
        raise HTTPException(status_code=404, detail="coupon_not_found")
    linked_id = (row.extra_data or {}).get("customer_coupon_id")
    if linked_id:
        try:
            customer_coupon = await session.get(MODEL_BY_TABLE["coupons"], _uuid(linked_id, "customer_coupon_id"), with_for_update=True)
        except HTTPException:
            customer_coupon = None
        if customer_coupon is not None:
            customer_coupon.is_active = False
            customer_coupon.status = "deleted"
            customer_coupon.deleted_at = datetime.now(timezone.utc)
    row.is_active = False
    row.status = "deleted"
    row.deleted_at = datetime.now(timezone.utc)
    await session.commit()
    return {"ok": True}


@router.get("/admin/partner-applications")
async def partner_applications(limit: int = 500, admin: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    return [serialize_record(row) for row in await _rows(session, "partner_applications", limit=limit)]


@router.post("/admin/partner-applications/{application_id}/review")
async def review_partner_application(application_id: uuid.UUID, request: Request, admin: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    status = str(body.get("status") or "").lower()
    if status not in {"approved", "rejected"}:
        raise HTTPException(status_code=400, detail="invalid_application_status")
    reason = str(body.get("reason") or body.get("rejectionReason") or "").strip()
    if status == "rejected" and not reason:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "partner_rejection_reason_required",
                "message": "اكتب سبب رفض طلب المتجر قبل الحفظ.",
            },
        )
    model = MODEL_BY_TABLE["partner_applications"]
    result = await session.execute(select(model).where(model.id == application_id).with_for_update())
    application = result.scalar_one_or_none()
    if application is None:
        raise HTTPException(status_code=404, detail="application_not_found")
    application.status = status
    application.reviewed_by = admin.id
    application.reviewed_at = datetime.now(timezone.utc)
    if "extra_data" in application.__table__.c:
        metadata = dict(getattr(application, "extra_data", None) or {})
        metadata["review_reason"] = reason if status == "rejected" else None
        application.extra_data = metadata
    if status == "approved" and application.user_id:
        approved_user = await session.get(User, application.user_id, with_for_update=True)
        if approved_user is not None:
            account_state = await account_security_for(session, approved_user.id, for_update=True)
            approved_user.is_active = True
            account_state.account_status = "active"
            account_state.disabled_at = None
            if account_state.email_verified_at is None:
                account_state.email_verified_at = application.reviewed_at
            await bump_security_version(session, approved_user, reason="merchant_approved", request=request)
        role = await session.get(UserRole, {"user_id": application.user_id, "role": "partner"})
        if role is None:
            session.add(UserRole(user_id=application.user_id, role="partner"))
        storefront_model = MODEL_BY_TABLE["partner_storefronts"]
        storefront_result = await session.execute(
            select(storefront_model)
            .where(
                or_(
                    storefront_model.user_id == application.user_id,
                    storefront_model.partner_id == application.user_id,
                ),
                storefront_model.deleted_at.is_(None),
            )
            .order_by(storefront_model.updated_at.desc())
            .limit(1)
            .with_for_update()
        )
        storefront = storefront_result.scalar_one_or_none()
        if storefront is None:
            storefront = storefront_model(
                user_id=application.user_id, partner_id=application.user_id,
                name=application.name or "متجر", email=application.email, phone=application.phone,
                status="active", description=application.description, logo_url=application.logo_url, is_active=True,
            )
            session.add(storefront)
        else:
            storefront.status = "active"
            storefront.is_active = True
        business_type = str((application.extra_data or {}).get("business_type") or "").strip()
        store_categories = [
            str(value).strip().lower()
            for value in ((application.extra_data or {}).get("store_categories") or [])
            if str(value).strip().lower() in PARTNER_STOREFRONT_CATEGORY_KEYS
        ]
        store_details = {
            key: str((application.extra_data or {}).get(key) or "").strip()
            for key in ("store_city", "store_address")
            if str((application.extra_data or {}).get(key) or "").strip()
        }
        if business_type or store_categories or store_details:
            storefront.extra_data = {
                **(storefront.extra_data or {}),
                **store_details,
                **({"business_type": business_type} if business_type else {}),
                **({"store_categories": list(dict.fromkeys(store_categories))} if store_categories else {}),
            }
        contract_model = MODEL_BY_TABLE["partner_contracts"]
        contract_result = await session.execute(
            select(contract_model)
            .where(contract_model.partner_id == application.user_id, contract_model.deleted_at.is_(None))
            .order_by(contract_model.updated_at.desc())
            .limit(1)
            .with_for_update()
        )
        contract = contract_result.scalar_one_or_none()
        if contract is None:
            contract = contract_model(
                partner_id=application.user_id,
                status="active",
                is_active=True,
                extra_data={
                    "subscription_status": "pending_payment",
                    "subscription_plan": "monthly",
                    "subscription_amount": str(get_settings().partner_subscription_amount_yer),
                    "subscription_currency": "YER",
                    "subscription_period_days": get_settings().partner_subscription_period_days,
                },
            )
            session.add(contract)
        elif not str((contract.extra_data or {}).get("subscription_status") or "").strip():
            contract.extra_data = {
                **(contract.extra_data or {}),
                "subscription_status": "pending_payment",
                "subscription_plan": "monthly",
                "subscription_amount": str(get_settings().partner_subscription_amount_yer),
                "subscription_currency": "YER",
                "subscription_period_days": get_settings().partner_subscription_period_days,
            }
    elif status == "rejected" and application.user_id:
        rejected_user = await session.get(User, application.user_id, with_for_update=True)
        if rejected_user is not None:
            account_state = await account_security_for(session, rejected_user.id, for_update=True)
            current_roles = set(await roles_for(session, rejected_user.id))
            protected_roles = {"admin", "manager", "finance", "logistics", "staff", "employee", "courier", "delivery"}
            if not current_roles.intersection(protected_roles):
                rejected_user.is_active = False
                account_state.account_status = "merchant_rejected"
                account_state.disabled_at = application.reviewed_at
            if "partner" in current_roles:
                role = await session.get(UserRole, {"user_id": rejected_user.id, "role": "partner"})
                if role is not None:
                    await session.delete(role)
            await bump_security_version(session, rejected_user, reason="merchant_rejected", request=request)
    # Persist the account, role, storefront and contract transition first. Push
    # delivery and legacy session cleanup are supporting work and must not make
    # the administrator see a failed review after the state change succeeded.
    await session.commit()
    reviewed_application_id = application.id
    reviewed_user_id = application.user_id
    reviewed_at = application.reviewed_at
    application_payload = serialize_record(application)
    if reviewed_user_id:
        title = "تمت الموافقة على طلب متجرك" if status == "approved" else "نعتذر عن عدم الموافقة على طلب متجرك"
        message = (
            "تمت الموافقة على طلب متجرك. افتح التطبيق واقبل اتفاقية التاجر لبدء تجهيز متجرك."
            if status == "approved"
            else f"نعتذر، تعذرت الموافقة على طلب متجرك. السبب: {reason}"
        )
        try:
            if status == "rejected":
                await revoke_all_refresh_tokens(session, reviewed_user_id, now=reviewed_at)
            await NotificationService(session).create_notification(
                NotificationPayload(
                    user_id=reviewed_user_id,
                    title=title,
                    body=message,
                    notification_type=f"partner_application_{status}",
                    category="partner",
                    priority="high",
                    entity_type="partner_applications",
                    entity_id=str(reviewed_application_id),
                    payload=(
                        {
                            "title_en": "Your merchant application was approved",
                            "body_en": "Your merchant account is ready. Review and accept the merchant agreement to continue.",
                            "deep_link": "/partner/agreement?required=1",
                        }
                        if status == "approved"
                        else {
                            "title_en": "Your merchant application was rejected",
                            "body_en": "Your merchant application was not approved. Review the reason and submit a new request when it is resolved.",
                            "deep_link": "/join",
                            "rejectionReason": reason,
                        }
                    ),
                    created_by=admin.id,
                    deduplication_key=(
                        f"partner-application-review:{reviewed_application_id}:{status}:"
                        f"{reviewed_at.isoformat()}"
                    ),
                    delivery_channels=("in_app", "mobile_push", "web_push"),
                )
            )
            await session.commit()
        except Exception:
            await session.rollback()
            logger.exception(
                "Partner application %s changed to %s, but post-review delivery failed",
                reviewed_application_id,
                status,
            )
    approved_user = await session.get(User, reviewed_user_id) if reviewed_user_id else None
    auth = None
    if approved_user is not None:
        try:
            auth = await auth_payload(session, approved_user, issue_tokens=False)
        except Exception:
            await session.rollback()
            logger.exception(
                "Partner application %s changed to %s, but the response auth snapshot failed",
                reviewed_application_id,
                status,
            )
    return {"application": application_payload, "auth": auth}


@router.get("/admin/customers")
async def admin_customers(
    limit: int = 500,
    admin: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return await AdminCustomerAccessService.list_customers(session, roles=roles, limit=limit, full=True)


@router.get("/api/admin/account-deletion-requests", dependencies=[Depends(current_bearer_user)])
async def admin_account_deletion_requests(
    status: str = Query("pending"),
    limit: int = Query(200, ge=1, le=1000),
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    request_model = MODEL_BY_TABLE["account_deletion_requests"]
    profile_model = MODEL_BY_TABLE["profiles"]
    normalized_status = str(status or "pending").strip().lower()
    statement = (
        select(request_model, User, profile_model)
        .join(User, User.id == request_model.user_id)
        .outerjoin(
            profile_model,
            and_(
                profile_model.user_id == User.id,
                profile_model.deleted_at.is_(None),
            ),
        )
        .where(request_model.deleted_at.is_(None))
        .order_by(request_model.created_at.desc())
        .limit(limit)
    )
    if normalized_status != "all":
        statement = statement.where(request_model.status == normalized_status)
    result = await session.execute(statement)
    data = []
    for deletion_request, user, profile in result.all():
        data.append(
            {
                **serialize_record(deletion_request),
                "user_email": user.email,
                "user": {
                    "id": str(user.id),
                    "email": user.email,
                    "is_active": bool(user.is_active),
                    "full_name": getattr(profile, "full_name", None) if profile else None,
                    "phone": getattr(profile, "phone", None) if profile else None,
                },
            }
        )
    return {"data": data}


async def _hide_user_store_data(
    session: AsyncSession,
    user_id: uuid.UUID,
    now: datetime,
) -> dict[str, int]:
    """Soft-disable a deleted user's stores and hide their catalog products."""
    storefront_count = 0
    local_merchant_ids: set[uuid.UUID] = set()
    product_owner_ids: set[uuid.UUID] = {user_id}

    for table_name in ("partner_storefronts", "local_merchants"):
        model = MODEL_BY_TABLE.get(table_name)
        if model is None:
            continue
        owner_clauses = []
        user_column = getattr(model, "user_id", None)
        partner_column = getattr(model, "partner_id", None)
        if user_column is not None:
            owner_clauses.append(user_column == user_id)
        if partner_column is not None:
            owner_clauses.append(partner_column == user_id)
        if not owner_clauses:
            continue

        rows = (
            await session.execute(
                select(model)
                .where(or_(*owner_clauses), model.deleted_at.is_(None))
                .with_for_update()
            )
        ).scalars().all()
        for row in rows:
            row.is_active = False
            row.status = "deleted"
            row.deleted_at = now
            if table_name == "local_merchants":
                local_merchant_ids.add(row.id)
            for owner_id in (
                getattr(row, "user_id", None),
                getattr(row, "partner_id", None),
            ):
                if owner_id:
                    product_owner_ids.add(owner_id)
            if "extra_data" in row.__table__.c:
                metadata = dict(getattr(row, "extra_data", None) or {})
                metadata.update(
                    {
                        "account_deletion": True,
                        "account_deletion_at": now.isoformat(),
                    }
                )
                row.extra_data = metadata
            storefront_count += 1

    product_clauses = [Product.partner_id.in_(product_owner_ids)]
    if local_merchant_ids:
        product_clauses.append(Product.supplier_id.in_(local_merchant_ids))
    products = (
        await session.execute(
            select(Product)
            .where(
                Product.deleted_at.is_(None),
                or_(*product_clauses),
            )
            .with_for_update()
        )
    ).scalars().all()
    for product in products:
        product.is_active = False
        product.approval_status = "deleted"
        product.approval_notes = "تم إخفاء المنتج بعد حذف حساب مالكه."

    return {
        "storefronts": storefront_count,
        "products": len(products),
    }


@router.patch("/api/admin/account-deletion-requests/{request_id}")
async def review_account_deletion_request(
    request_id: uuid.UUID,
    request: Request,
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    next_status = str(body.get("status") or "").strip().lower()
    if next_status not in {"approved", "rejected"}:
        raise HTTPException(status_code=422, detail="invalid_account_deletion_status")

    request_model = MODEL_BY_TABLE["account_deletion_requests"]
    deletion_request = await session.get(request_model, request_id, with_for_update=True)
    if deletion_request is None or getattr(deletion_request, "deleted_at", None) is not None:
        raise HTTPException(status_code=404, detail="account_deletion_request_not_found")
    if str(deletion_request.status or "").lower() not in {"pending", "processing"}:
        raise HTTPException(status_code=409, detail="account_deletion_request_already_reviewed")

    target_user = await session.get(User, deletion_request.user_id, with_for_update=True)
    if target_user is None:
        raise HTTPException(status_code=404, detail="account_owner_not_found")

    now = datetime.now(timezone.utc)
    deletion_request.status = next_status
    if "extra_data" in deletion_request.__table__.c:
        metadata = dict(getattr(deletion_request, "extra_data", None) or {})
        metadata["reviewed_by"] = str(admin.id)
        metadata["reviewed_at"] = now.isoformat()
        metadata["review_reason"] = str(body.get("reason") or "").strip() or None
        deletion_request.extra_data = metadata

    account_state = await account_security_for(session, target_user.id, for_update=True)
    hidden_store_data = {"storefronts": 0, "products": 0}
    if next_status == "approved":
        target_user.is_active = False
        target_user.deleted_at = now
        account_state.account_status = "deleted"
        account_state.disabled_at = now
        hidden_store_data = await _hide_user_store_data(session, target_user.id, now)
        await bump_security_version(session, target_user, reason="account_deletion_approved")
        await revoke_all_refresh_tokens(session, target_user.id, now=now)
    else:
        target_user.is_active = True
        target_user.deleted_at = None
        account_state.account_status = "active"
        account_state.disabled_at = None
        await bump_security_version(session, target_user, reason="account_deletion_rejected")

    rejection_reason = str(body.get("reason") or "").strip()
    notification_title = (
        "تمت الموافقة على حذف حسابك"
        if next_status == "approved"
        else "تم رفض طلب حذف حسابك"
    )
    notification_body = (
        "تم حذف حسابك وإيقاف متجرك وإخفاء منتجاته. تم الاحتفاظ بسجلات الطلبات والفواتير اللازمة."
        if next_status == "approved"
        else "تم رفض طلب حذف الحساب. حسابك ما زال فعالًا ويمكنك تسجيل الدخول بشكل طبيعي."
    )
    if next_status == "rejected" and rejection_reason:
        notification_body = f"{notification_body} سبب الرفض: {rejection_reason}"
    await NotificationService(session).create_notification(
        NotificationPayload(
            user_id=target_user.id,
            title=notification_title,
            body=notification_body,
            notification_type=f"account_deletion_{next_status}",
            category="account_security",
            priority="high",
            action_url="/account" if next_status == "rejected" else "/",
            entity_type="account_deletion_requests",
            entity_id=str(deletion_request.id),
            payload={
                "status": next_status,
                "title_en": (
                    "Your account deletion request was approved"
                    if next_status == "approved"
                    else "Your account deletion request was rejected"
                ),
                "body_en": (
                    "Your account and store were disabled. Order and invoice records were retained."
                    if next_status == "approved"
                    else "Your account remains active and you can sign in normally."
                ),
            },
            created_by=admin.id,
            source="account_deletion_review",
            deduplication_key=f"account-deletion-review:{deletion_request.id}:{next_status}",
        )
    )

    await session.commit()
    return {
        "data": serialize_record(deletion_request),
        "status": next_status,
        "hidden_store_data": hidden_store_data,
    }


SECTION_TABLES = {
    "suppliers": "suppliers", "warehouses": "warehouses", "inventory": "inventory",
    "brands": "brands", "categories": "categories", "merchants": "partner_profiles",
    "currencies": "currencies", "banners": "banners", "forms": "form_settings",
}


CONTENT_TABLES = {
    "menus": "site_menus",
    "social-links": "social_links",
    "theme": "theme_settings",
    "site": "site_settings",
    # Custom elements have their own persistence table.  Sending them to
    # page_sections made the dashboard appear to save successfully while the
    # element could not be read back by the storefront.
    "custom-elements": "custom_elements",
    "sections": "page_sections",
    "pages": "static_pages",
    "blog": "site_content",
    "forms": "form_settings",
    "shipping-zones": "shipping_zones",
}


PUBLIC_CONTENT_STATUSES = {"", "active", "published", "enabled", "visible", "live"}


def _blog_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"false", "0", "no", "off", "inactive", "disabled", "draft", "unpublished"}:
            return False
        if normalized in {"true", "1", "yes", "on", "active", "enabled", "published", "visible", "live"}:
            return True
    return bool(value)


def _blog_article_is_published(row: dict[str, Any]) -> bool:
    if "is_published" in row:
        return _blog_bool(row.get("is_published"), default=False)
    if row.get("is_active") is False:
        return False
    return str(row.get("status") or "").strip().lower() in PUBLIC_CONTENT_STATUSES


def _blog_article_payload(value: Any) -> dict[str, Any]:
    item = serialize_record(value) if hasattr(value, "__table__") else dict(value or {})
    extra = dict(getattr(value, "extra_data", None) or {}) if hasattr(value, "__table__") else dict(item.get("extra_data") or {})

    def first_text(*keys: str, default: str = "") -> str:
        for key in keys:
            candidate = item.get(key)
            if candidate is None:
                candidate = extra.get(key)
            if str(candidate or "").strip():
                return str(candidate).strip()
        return default

    published = _blog_article_is_published({**extra, **item})
    published_at = item.get("published_at") or extra.get("published_at")
    if published and not published_at:
        published_at = item.get("created_at")
    keywords = item.get("keywords")
    if keywords is None:
        keywords = extra.get("keywords")
    if isinstance(keywords, str):
        keywords = [word.strip() for word in keywords.split(",") if word.strip()]
    if not isinstance(keywords, list):
        keywords = []
    try:
        views_count = int(item.get("views_count") or extra.get("views_count") or 0)
    except (TypeError, ValueError):
        views_count = 0
    return {
        **item,
        "title": first_text("title", "name", default="مقال بدون عنوان"),
        "title_en": item.get("title_en") or extra.get("title_en"),
        "slug": first_text("slug", default=str(item.get("id") or "")),
        "excerpt": item.get("excerpt") if item.get("excerpt") is not None else extra.get("excerpt"),
        "excerpt_en": item.get("excerpt_en") if item.get("excerpt_en") is not None else extra.get("excerpt_en"),
        "content": item.get("content") or item.get("body") or extra.get("content") or "",
        "content_en": item.get("content_en") or extra.get("content_en"),
        "cover_image": item.get("cover_image") or item.get("image_url") or extra.get("cover_image"),
        "meta_title": item.get("meta_title") or extra.get("meta_title"),
        "meta_description": item.get("meta_description") or extra.get("meta_description"),
        "keywords": keywords,
        "category": first_text("category", default="general"),
        "author_name": first_text("author_name", default="رفاهية التسوق"),
        "is_published": published,
        "is_featured": _blog_bool(item.get("is_featured") if item.get("is_featured") is not None else extra.get("is_featured")),
        "views_count": views_count,
        "published_at": published_at,
        "created_by": item.get("created_by") or extra.get("created_by"),
    }


async def _blog_source_rows(session: AsyncSession) -> list[Any]:
    """Read the canonical blog table and the legacy site-content table.

    Older deployments wrote articles to ``site_content`` while the resource
    schema exposes ``blog_articles``. Reading both keeps existing content
    visible and lets new writes use one durable table.
    """
    rows: list[Any] = []
    seen_keys: set[str] = set()
    for table in ("blog_articles", "site_content"):
        for row in await _rows(session, table, limit=500):
            payload = _blog_article_payload(row)
            key = str(payload.get("slug") or payload.get("id") or "")
            if key and key in seen_keys:
                continue
            if key:
                seen_keys.add(key)
            rows.append(row)
    return rows


def _normalize_blog_body(
    body: Any,
    *,
    existing: Any = None,
    for_create: bool = False,
    table: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="blog_payload_required")
    table = table or (str(existing.__table__.name) if existing is not None else "blog_articles")
    model = MODEL_BY_TABLE[table]
    values: dict[str, Any] = {}
    extra = dict(getattr(existing, "extra_data", None) or {}) if existing is not None else {}
    for key, value in body.items():
        if key in model.__table__.c and key not in {"id", "created_at", "updated_at", "deleted_at", "extra_data"}:
            values[key] = _jsonable(value)
        elif key not in {"content", "cover_image", "is_published", "published_at"}:
            extra[key] = _jsonable(value)

    title = _first_text(body.get("title"), body.get("name"))
    if for_create or "title" in body or "name" in body:
        if len(title) < 2:
            raise HTTPException(status_code=422, detail="blog_title_required")
        values["title"] = title
        if "name" in model.__table__.c:
            values["name"] = title
    slug = _first_text(body.get("slug"), body.get("name"), title)
    if slug and "slug" in model.__table__.c:
        values["slug"] = "-".join(slug.split())[:500]
    content = body.get("content") if "content" in body else body.get("body")
    if content is not None:
        values["body"] = str(content)
        extra["content"] = str(content)
    elif for_create:
        raise HTTPException(status_code=422, detail="blog_content_required")
    if "cover_image" in body:
        extra["cover_image"] = _jsonable(body.get("cover_image"))
        if "image_url" in model.__table__.c:
            values["image_url"] = _jsonable(body.get("cover_image"))

    current_item = _blog_article_payload(existing) if existing is not None else {}
    if "is_published" in body:
        published = _blog_bool(body.get("is_published"))
    elif for_create:
        published = False
    elif "status" in body:
        published = str(body.get("status") or "").strip().lower() in PUBLIC_CONTENT_STATUSES
    else:
        published = _blog_bool(current_item.get("is_published"), default=False)
    values["status"] = "published" if published else "draft"
    if "is_active" in model.__table__.c:
        values["is_active"] = published
    extra["is_published"] = published
    if "published_at" in body:
        extra["published_at"] = _jsonable(body.get("published_at"))
    elif published:
        extra.setdefault("published_at", current_item.get("published_at") or datetime.now(timezone.utc).isoformat())
    else:
        extra["published_at"] = None
    return values, extra


async def public_optional_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    session: AsyncSession = Depends(get_session),
) -> User | None:
    try:
        return await optional_user(request=request, credentials=credentials, session=session)
    except HTTPException:
        return None


async def _resource_data(session: AsyncSession, table: str, *, limit: int = 500) -> list[dict[str, Any]]:
    if table not in RESOURCE_TABLES:
        raise HTTPException(status_code=404, detail="resource_not_found")
    return [serialize_record(row) for row in await _rows(session, table, limit=limit)]


def _public_content_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    public_rows: list[dict[str, Any]] = []
    for row in rows:
        if row.get("deleted_at"):
            continue
        if row.get("is_active") is False:
            continue
        status = str(row.get("status") or "").strip().lower()
        if status not in PUBLIC_CONTENT_STATUSES:
            continue
        if "is_published" in row and not _blog_bool(row.get("is_published"), default=False):
            continue
        public_rows.append(row)
    return public_rows


def _public_setting_payload(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    match = next((row for row in rows if row.get("name") == key or row.get("key") == key or row.get("setting_key") == key), None)
    if match is None:
        return {"data": None}
    value = match.get("value")
    if value is None:
        value = match.get("extra_data")
    if value is None:
        metadata = {"id", "created_at", "updated_at", "deleted_at", "name", "key", "setting_key", "setting_value", "status", "is_active"}
        value = {field: field_value for field, field_value in match.items() if field not in metadata}
    return {"data": {**match, "setting_key": key, "setting_value": value}}


@router.get("/api/catalog/currencies")
async def api_catalog_currencies(session: AsyncSession = Depends(get_session)):
    return {"data": await _resource_data(session, "currencies")}


@router.get("/api/catalog/categories")
async def api_catalog_categories(session: AsyncSession = Depends(get_session)):
    category_model = MODEL_BY_TABLE["categories"]
    product_model = MODEL_BY_TABLE["products"]
    result = await session.execute(
        select(category_model, func.count(product_model.id).label("product_count"))
        .outerjoin(
            product_model,
            and_(product_model.category_id == category_model.id, *public_product_clauses(product_model)),
        )
        .where(category_model.deleted_at.is_(None), category_model.is_active.is_(True))
        .group_by(category_model.id)
        .order_by(category_model.sort_order.asc(), category_model.name.asc())
    )
    data = []
    for category, product_count in result.all():
        row = serialize_record(category)
        row["direct_product_count"] = int(product_count or 0)
        row["product_count"] = int(product_count or 0)
        data.append(row)
    return {"data": data}


@router.get("/api/catalog/brands")
async def api_catalog_brands(session: AsyncSession = Depends(get_session)):
    brand_model = MODEL_BY_TABLE["brands"]
    product_model = MODEL_BY_TABLE["products"]
    result = await session.execute(
        select(brand_model, func.count(product_model.id).label("product_count"))
        .outerjoin(
            product_model,
            and_(product_model.brand_id == brand_model.id, *public_product_clauses(product_model)),
        )
        .where(brand_model.deleted_at.is_(None), brand_model.is_active.is_(True))
        .group_by(brand_model.id)
        .order_by(brand_model.name.asc())
    )
    data = []
    for brand, product_count in result.all():
        row = serialize_record(brand)
        logo_url = public_brand_logo_url(row.get("logo_url") or row.get("logoUrl"))
        row["logo_url"] = logo_url
        row["logoUrl"] = logo_url
        row["product_count"] = int(product_count or 0)
        data.append(row)
    return {"data": data}


@router.get("/api/catalog/products")
async def api_catalog_products(
    page: int = Query(1, ge=1),
    page_size: int | None = Query(None, ge=1, le=5000),
    limit: int | None = Query(None, ge=1, le=5000),
    q: str | None = None,
    categoryId: str | None = None,
    categoryIds: str | None = None,
    categorySlug: str | None = None,
    categoryName: str | None = None,
    brand: str | None = None,
    brandId: str | None = None,
    brandSlug: str | None = None,
    supplierId: str | None = None,
    partnerId: uuid.UUID | None = None,
    mainStoreOnly: bool | None = None,
    minPrice: Decimal | None = None,
    maxPrice: Decimal | None = None,
    featured: bool | None = None,
    new_only: bool | None = None,
    newOnly: bool | None = None,
    is_new: bool | None = None,
    onSale: bool | None = None,
    sort: str = "newest",
    includeTotal: bool = Query(
        True,
        description="Return the exact COUNT(*) total. Mobile catalog views can disable this extra query.",
    ),
    session: AsyncSession = Depends(get_session),
):
    model = MODEL_BY_TABLE["products"]
    columns = model.__table__.c
    requested_page_size = page_size or limit
    offset = (page - 1) * requested_page_size if requested_page_size else 0
    clauses: list[Any] = public_product_clauses(model)

    if q:
        search = f"%{q.strip()}%"
        search_clauses = []
        for column_name in ("name", "name_en", "description", "sku", "previous_auto_sku", "short_code"):
            if column_name in columns:
                search_clauses.append(columns[column_name].ilike(search))
        if search_clauses:
            clauses.append(or_(*search_clauses))

    category_values = [value.strip() for value in (categoryIds or "").split(",") if value.strip()]
    if categoryId:
        category_values.append(categoryId)
    parsed_category_ids = []
    for value in category_values:
        try:
            parsed_category_ids.append(uuid.UUID(value))
        except ValueError:
            continue
    if parsed_category_ids and "category_id" in columns:
        clauses.append(columns["category_id"].in_(parsed_category_ids))

    category_model = MODEL_BY_TABLE.get("categories")
    if category_model is not None and "category_id" in columns and (categorySlug or categoryName):
        category_clauses = []
        if categorySlug and "slug" in category_model.__table__.c:
            category_clauses.append(category_model.__table__.c.slug == categorySlug)
        if categoryName:
            name_match = f"%{categoryName.strip()}%"
            for column_name in ("name", "name_en"):
                if column_name in category_model.__table__.c:
                    category_clauses.append(category_model.__table__.c[column_name].ilike(name_match))
        if category_clauses:
            category_ids = select(category_model.__table__.c.id).where(or_(*category_clauses))
            clauses.append(columns["category_id"].in_(category_ids))

    brand_values = [brandId] if brandId else []
    parsed_brand_ids = []
    for value in brand_values:
        try:
            parsed_brand_ids.append(uuid.UUID(str(value)))
        except ValueError:
            continue
    if parsed_brand_ids and "brand_id" in columns:
        clauses.append(columns["brand_id"].in_(parsed_brand_ids))

    brand_model = MODEL_BY_TABLE.get("brands")
    if brand_model is not None and "brand_id" in columns and (brandSlug or brand):
        brand_clauses = []
        if brandSlug and "slug" in brand_model.__table__.c:
            brand_clauses.append(brand_model.__table__.c.slug == brandSlug)
        if brand:
            brand_match = f"%{brand.strip()}%"
            for column_name in ("name", "name_en"):
                if column_name in brand_model.__table__.c:
                    brand_clauses.append(brand_model.__table__.c[column_name].ilike(brand_match))
        if brand_clauses:
            brand_ids = select(brand_model.__table__.c.id).where(or_(*brand_clauses))
            clauses.append(columns["brand_id"].in_(brand_ids))

    if isinstance(partnerId, uuid.UUID):
        owner_filter = columns["partner_id"] == partnerId
        if supplierId == str(partnerId) and "supplier_id" in columns:
            owner_filter = or_(owner_filter, columns["supplier_id"] == partnerId)
        clauses.append(owner_filter)
    elif supplierId:
        for column_name in ("supplier_id", "partner_id"):
            if column_name in columns:
                try:
                    clauses.append(columns[column_name] == uuid.UUID(supplierId))
                except ValueError:
                    clauses.append(columns[column_name] == supplierId)
                break

    if mainStoreOnly is True and "partner_id" in columns:
        clauses.append(columns["partner_id"].is_(None))
    if featured is True and "is_featured" in columns:
        clauses.append(columns["is_featured"].is_(True))
    if new_only is True or newOnly is True or is_new is True:
        clauses.append(new_product_clause(model))
    if minPrice is not None and "price" in columns:
        clauses.append(columns["price"] >= minPrice)
    if maxPrice is not None and "price" in columns:
        clauses.append(columns["price"] <= maxPrice)
    if onSale is True and "original_price" in columns and "price" in columns:
        clauses.append(and_(columns["original_price"].is_not(None), columns["original_price"] > columns["price"]))

    total: int | None = None
    if includeTotal:
        total = int(
            (
                await session.execute(
                    select(func.count()).select_from(model).where(*clauses)
                )
            ).scalar_one()
        )
    statement = select(model).where(*clauses)
    if sort == "price_asc" and "price" in columns:
        statement = statement.order_by(columns["price"].asc())
    elif sort == "price_desc" and "price" in columns:
        statement = statement.order_by(columns["price"].desc())
    elif sort in {"name", "name_asc"} and "name" in columns:
        statement = statement.order_by(columns["name"].asc())
    elif "created_at" in columns:
        statement = statement.order_by(columns["created_at"].desc())
    if requested_page_size:
        statement = statement.offset(offset).limit(requested_page_size)
    result = await session.execute(statement)
    products = list(result.scalars())
    rows = await build_public_product_rows(session, products)
    effective_page_size = requested_page_size or total or len(products)
    total_pages = (
        (total + effective_page_size - 1) // effective_page_size
        if total and effective_page_size
        else 0
    )
    return {
        "items": rows,
        "data": rows,
        "total": total,
        "page": page,
        "page_size": effective_page_size,
        "limit": effective_page_size,
        "total_pages": total_pages,
        "has_next": bool(
            requested_page_size
            and (
                page < total_pages
                if includeTotal
                else len(products) >= requested_page_size
            )
        ),
        "has_previous": bool(
            requested_page_size
            and page > 1
            and (total_pages > 0 if includeTotal else True)
        ),
        "visibility": {
            "customer": "approved_catalog_excluding_private_statuses",
            "admin": "all_products_via_api_catalog_admin_products",
        },
    }


@router.get("/api/catalog/products/{identifier}")
async def api_catalog_product(identifier: str, session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["products"]
    clauses = []
    try:
        clauses.append(model.id == uuid.UUID(identifier))
    except ValueError:
        compact_uuid = decode_compact_uuid(identifier)
        if compact_uuid is not None:
            clauses.append(model.id == compact_uuid)
    if "short_code" in model.__table__.c:
        clauses.append(model.short_code == identifier)
    if "slug" in model.__table__.c:
        clauses.append(model.slug == identifier)
    if "sku" in model.__table__.c:
        clauses.extend((model.sku == identifier, model.previous_auto_sku == identifier))
    if not clauses:
        raise HTTPException(status_code=404, detail="product_not_found")
    row = (
        await session.execute(
            select(model).where(or_(*clauses), *public_product_clauses(model)).limit(1)
        )
    ).scalar_one_or_none()
    validate_public_product_or_404(row)
    rows = await build_public_product_rows(session, [row], include_variants=True)
    if not rows:
        raise HTTPException(status_code=404, detail="product_not_found")
    return {"data": rows[0]}


@router.get("/api/catalog/products/{product_id}/variants")
async def api_catalog_product_variants(product_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    product = (
        await session.execute(
            select(Product).where(Product.id == product_id, *public_product_clauses(Product)).limit(1)
        )
    ).scalar_one_or_none()
    validate_public_product_or_404(product)
    variants = (
        await session.execute(
            select(ProductVariant)
            .where(
                ProductVariant.product_id == product_id,
                ProductVariant.deleted_at.is_(None),
                ProductVariant.is_active.is_(True),
            )
            .order_by(ProductVariant.created_at.asc())
        )
    ).scalars()
    return {"data": [serialize_record(row) for row in variants]}


@router.get("/api/catalog/recommendations")
async def api_catalog_recommendations(
    currentProductId: uuid.UUID | None = None,
    categoryId: uuid.UUID | None = None,
    brandId: uuid.UUID | None = None,
    limit: int = Query(default=8, ge=1, le=24),
    session: AsyncSession = Depends(get_session),
):
    clauses: list[Any] = list(public_product_clauses(Product))
    if currentProductId:
        clauses.append(Product.id != currentProductId)
    if categoryId:
        clauses.append(Product.category_id == categoryId)
    if brandId:
        clauses.append(Product.brand_id == brandId)
    statement = select(Product).where(*clauses).order_by(Product.created_at.desc()).limit(limit)
    products = list((await session.execute(statement)).scalars())
    if not products and (categoryId or brandId):
        fallback_clauses: list[Any] = list(public_product_clauses(Product))
        if currentProductId:
            fallback_clauses.append(Product.id != currentProductId)
        products = list(
            (
                await session.execute(
                    select(Product).where(*fallback_clauses).order_by(Product.created_at.desc()).limit(limit)
                )
            ).scalars()
        )
    return {"data": await build_public_product_rows(session, products)}


@router.get("/api/catalog/settings")
async def api_catalog_settings(session: AsyncSession = Depends(get_session)):
    return await public_read_cache.get_or_set(
        cache_key("catalog-settings"),
        lambda: _api_catalog_settings_uncached(session),
    )


async def _api_catalog_settings_uncached(session: AsyncSession) -> dict[str, Any]:
    rows = await _resource_data(session, "site_settings")
    return {"data": {str(row.get("name") or row.get("key") or row.get("id")): row.get("extra_data") or row for row in rows}}


async def _lock_payment_orders(session: AsyncSession, table: str, order_ids: list[Any]) -> list[tuple[Order, Decimal]]:
    if table not in {"order_payments", "payments"}:
        return []
    ids = sorted({uuid.UUID(str(value)) for value in order_ids if value}, key=str)
    if not ids:
        return []
    orders = (await session.execute(
        select(Order).where(Order.id.in_(ids)).order_by(Order.id).with_for_update()
    )).scalars().all()
    return [(order, await approved_payment_total(session, order.id)) for order in orders]


async def _sync_payment_orders(session: AsyncSession, orders: list[tuple[Order, Decimal]]) -> None:
    for order, previous_paid in orders:
        paid = await approved_payment_total(session, order.id)
        if paid > previous_paid and paid > money(order.total):
            raise payment_balance_conflict(order, previous_paid, money(paid - previous_paid))
        await sync_order_payment_status(session, order)


async def _validate_order_payment_receipt(session: AsyncSession, table: str, row: Any) -> None:
    if table != "order_payments" or not row.order_id:
        return
    if str(row.status or "").lower() not in ORDER_PAYMENT_SUCCESS_STATUSES:
        return
    extra = row.extra_data or {}
    reference = str(extra.get("payment_receipt_id") or extra.get("receipt_url") or extra.get("receiptUrl") or extra.get("receiptPath") or "").strip().removeprefix("receipt:").lower()
    if not reference:
        return
    model = MODEL_BY_TABLE["order_payments"]
    duplicate = (await session.execute(select(model.id).where(
        model.order_id == row.order_id,
        model.id != row.id,
        model.deleted_at.is_(None),
        func.lower(model.status).in_(ORDER_PAYMENT_SUCCESS_STATUSES),
        payment_receipt_reference(model) == reference,
    ).limit(1))).scalar_one_or_none()
    if duplicate is not None:
        raise HTTPException(status_code=409, detail="payment_receipt_already_recorded")


async def _create_resource_row(session: AsyncSession, table: str, body: dict[str, Any]) -> dict[str, Any]:
    if table == "categories":
        return await create_category_record(session, body)
    model = MODEL_BY_TABLE[table]
    values = {key: value for key, value in body.items() if key in model.__table__.c and key not in {"id", "created_at", "updated_at", "deleted_at", "extra_data"}}
    extra = {key: _jsonable(value) for key, value in body.items() if key not in model.__table__.c}
    row = model(**values, extra_data=extra) if "extra_data" in model.__table__.c else model(**values)
    payment_orders = await _lock_payment_orders(session, table, [getattr(row, "order_id", None)])
    session.add(row)
    await session.flush()
    if payment_orders:
        await _validate_order_payment_receipt(session, table, row)
    await _sync_payment_orders(session, payment_orders)
    return serialize_record(row)


@router.get("/api/admin/stats")
async def api_admin_stats(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    counts = {}
    for key in ("users", "products", "orders", "categories", "brands"):
        model = MODEL_BY_TABLE.get(key)
        if model is not None:
            counts[key] = int((await session.execute(select(func.count()).select_from(model))).scalar_one())
    return {"data": counts}


_DASHBOARD_MONTHLY_TARGET_KEY = "admin_dashboard_monthly_target"


async def _admin_currency_context(session: AsyncSession) -> tuple[dict[str, Decimal], dict[str, Any]]:
    currency_rows = [serialize_record(row) for row in await _rows(session, "currencies", limit=500)]
    active = [
        row
        for row in currency_rows
        if row.get("is_active") is True and row.get("deleted_at") is None
    ]
    return RevenueRecognitionService.reporting_currency(active)


def _admin_convert_amount(amount: Any, currency: Any, rates: dict[str, Decimal], target_code: str) -> Decimal:
    code = str(currency or "YER").strip().upper() or "YER"
    source_rate = rates.get(code)
    if source_rate is None:
        raise HTTPException(status_code=503, detail=f"admin_exchange_rate_missing:{code}")
    return Decimal(str(amount or 0)) / source_rate * rates[target_code]


async def _dashboard_monthly_target_yer(session: AsyncSession) -> Decimal | None:
    model = MODEL_BY_TABLE["site_settings"]
    row = (
        await session.execute(
            select(model).where(model.name == _DASHBOARD_MONTHLY_TARGET_KEY, model.deleted_at.is_(None)).limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    try:
        target = Decimal(str((row.extra_data or {}).get("target_yer")))
    except (ValueError, TypeError, ArithmeticError):
        return None
    return target if target.is_finite() and target > 0 else None


async def _admin_order_period_counts(
    session: AsyncSession, *, today: datetime, week: datetime, month: datetime
) -> tuple[int, int, int]:
    totals = [0, 0, 0]
    for table in ("orders", "local_shopping_requests", "international_orders"):
        model = MODEL_BY_TABLE[table]
        statement = select(
            func.count(model.id).filter(model.created_at >= today),
            func.count(model.id).filter(model.created_at >= week),
            func.count(model.id).filter(model.created_at >= month),
        ).where(model.deleted_at.is_(None), ~func.lower(model.status).in_(tuple(EXCLUDED_ORDER_STATUSES)))
        counts = (await session.execute(statement)).one()
        for index, count in enumerate(counts):
            totals[index] += int(count or 0)
    return tuple(totals)


def _admin_kpi_period_bounds(now: datetime) -> tuple[datetime, datetime, datetime, datetime]:
    business_now = now.astimezone(timezone(timedelta(hours=3)))
    local_today = business_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return (
        local_today.astimezone(timezone.utc),
        (local_today - timedelta(days=1)).astimezone(timezone.utc),
        now - timedelta(days=7),
        local_today.replace(day=1).astimezone(timezone.utc),
    )


@router.get("/api/admin/dashboard/target")
async def api_admin_dashboard_target(admin: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    rates, selected = await _admin_currency_context(session)
    target_yer = await _dashboard_monthly_target_yer(session)
    code = str(selected["code"]).upper()
    amount = _admin_convert_amount(target_yer, "YER", rates, code) if target_yer is not None else None
    return {"data": {"amount": float(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if amount is not None else None,
                     "currencyCode": code, "currencySymbol": selected.get("symbol") or code}}


@router.patch("/api/admin/dashboard/target")
async def api_update_admin_dashboard_target(
    request: Request, admin: User = Depends(require_admin), session: AsyncSession = Depends(get_session)
):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="dashboard_target_amount_required")
    try:
        amount = Decimal(str(body.get("amount")))
    except (ValueError, TypeError, ArithmeticError) as error:
        raise HTTPException(status_code=422, detail="dashboard_target_amount_invalid") from error
    if not amount.is_finite() or amount <= 0 or amount > Decimal("1000000000000"):
        raise HTTPException(status_code=422, detail="dashboard_target_amount_invalid")
    rates, selected = await _admin_currency_context(session)
    code = str(selected["code"]).upper()
    target_yer = _admin_convert_amount(amount, code, rates, "YER")
    model = MODEL_BY_TABLE["site_settings"]
    row = (
        await session.execute(
            select(model).where(model.name == _DASHBOARD_MONTHLY_TARGET_KEY, model.deleted_at.is_(None)).limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        row = model(name=_DASHBOARD_MONTHLY_TARGET_KEY, status="active", is_active=True)
        session.add(row)
    row.extra_data = {"target_yer": str(target_yer.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))}
    _add_audit_log(session, admin.id, "admin.dashboard.target.update", "Updated monthly revenue target")
    await session.commit()
    return await api_admin_dashboard_target(admin=admin, session=session)


@router.get("/api/dashboard/live-kpis")
async def api_dashboard_live_kpis(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    now = datetime.now(timezone.utc)
    today, yesterday, week, month = _admin_kpi_period_bounds(now)
    user_model = MODEL_BY_TABLE["users"]
    rates, selected = await _admin_currency_context(session)
    currency_code = str(selected["code"]).upper()
    def period_revenue(rows: list[Any]) -> Decimal:
        return sum(
            (_admin_convert_amount(row.net_revenue, row.currency_code, rates, currency_code) for row in rows),
            Decimal("0"),
        )
    today_rows = await RevenueRecognitionService.order_rows(session, start=today)
    yesterday_rows = await RevenueRecognitionService.order_rows(session, start=yesterday, end=today - timedelta(microseconds=1))
    week_rows = await RevenueRecognitionService.order_rows(session, start=week)
    month_rows = await RevenueRecognitionService.order_rows(session, start=month)
    today_revenue = period_revenue(today_rows)
    yesterday_revenue = period_revenue(yesterday_rows)
    week_revenue = period_revenue(week_rows)
    month_revenue = period_revenue(month_rows)
    today_orders, week_orders, month_orders = await _admin_order_period_counts(
        session, today=today, week=week, month=month
    )
    active_products = await _count(session, "products", MODEL_BY_TABLE["products"].is_active.is_(True))
    new_customers = await _customer_count(session, user_model.created_at >= now - timedelta(days=30))
    month_paid_count = len(month_rows)
    target_yer = await _dashboard_monthly_target_yer(session)
    target = _admin_convert_amount(target_yer, "YER", rates, currency_code) if target_yer is not None else None
    return {"data": {
        "currencyCode": currency_code,
        "currencySymbol": selected.get("symbol") or currency_code,
        "todayRevenue": float(today_revenue),
        "yesterdayRevenue": float(yesterday_revenue),
        "weekRevenue": float(week_revenue),
        "monthRevenue": float(month_revenue),
        "todayOrders": today_orders,
        "weekOrders": week_orders,
        "monthOrders": month_orders,
        "todayPaidOrders": len(today_rows),
        "weekPaidOrders": len(week_rows),
        "avgOrderValue": float(month_revenue / month_paid_count) if month_paid_count else 0,
        "monthPaidOrders": month_paid_count,
        "newCustomers": new_customers,
        "newCustomersDays": 30,
        "activeProducts": active_products,
        "targetAmount": float(target.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if target is not None else None,
        "targetProgress": float(min((month_revenue / target) * 100, Decimal("100"))) if target else None,
        "pendingLocalRequests": await _count(session, "local_shopping_requests", MODEL_BY_TABLE["local_shopping_requests"].status.in_(("new", "pending", "reviewing"))),
        "pendingIntOrders": await _count(session, "international_orders", MODEL_BY_TABLE["international_orders"].status.in_(("new", "pending", "reviewing"))),
    }}


@router.get("/api/dashboard/operations-overview")
async def api_dashboard_operations_overview(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    order_statuses = await _status_counts(session, "orders")
    payment_statuses = await _status_counts(session, "orders", "payment_status")
    int_statuses = await _status_counts(session, "international_orders")
    local_statuses = await _status_counts(session, "local_shopping_requests")
    total_orders = sum(order_statuses.values())
    delivered = order_statuses.get("delivered", 0)
    paid = payment_statuses.get("paid", 0)
    return {"data": {
        "orderStatuses": order_statuses,
        "paymentStatuses": payment_statuses,
        "intStatuses": int_statuses,
        "localStatuses": local_statuses,
        "totalOrders": total_orders,
        "fulfillmentRate": round((delivered / total_orders) * 100, 2) if total_orders else 0,
        "collectionRate": round((paid / total_orders) * 100, 2) if total_orders else 0,
    }}


@router.get("/api/dashboard/system-health")
async def api_dashboard_system_health(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    order_model = MODEL_BY_TABLE["orders"]
    product_model = MODEL_BY_TABLE["products"]
    payment_receipt_model = MODEL_BY_TABLE["payment_receipts"]
    partner_model = MODEL_BY_TABLE["partner_applications"]
    partner_storefront_model = MODEL_BY_TABLE["partner_storefronts"]
    marketer_model = MODEL_BY_TABLE["marketers"]
    security_model = MODEL_BY_TABLE["security_events"]
    stuck_cutoff = datetime.now(timezone.utc) - timedelta(days=1)
    inventory_counts = _canonical_inventory_stock_counts(await _canonical_inventory_payloads(session))
    return {"data": {
        "total_orders": await _count(session, "orders"),
        "stuck_orders": await _count(session, "orders", order_model.status.in_(("pending", "new", "processing")), order_model.created_at < stuck_cutoff),
        "pending_payments": await _count(session, "payment_receipts", payment_receipt_model.status.in_(("pending", "uploaded", "reviewing"))),
        "balance_mismatch": bool(await _count(session, "orders", order_model.status == "delivered", order_model.payment_status != "paid")),
        "active_partners": await _count(session, "partner_storefronts", partner_storefront_model.status.in_(("active", "approved"))),
        "pending_partners": await _count(session, "partner_applications", partner_model.status.in_(("pending", "reviewing"))),
        "unsettled": float(await _sum_amount(session, "partner_settlements", MODEL_BY_TABLE["partner_settlements"].status.in_(("pending", "unpaid")))),
        "active_marketers": await _count(session, "marketers", marketer_model.status.in_(("active", "approved"))),
        "pending_commissions": float(await _sum_amount(session, "marketer_commissions", MODEL_BY_TABLE["marketer_commissions"].status.in_(("pending", "unpaid")))),
        "pending_international": await _count(session, "international_orders", MODEL_BY_TABLE["international_orders"].status.in_(("pending", "new", "reviewing"))),
        # Do not infer a missing link from workflow status. A processed
        # international order can still be unlinked, while a pending one can
        # already be linked. Use the same bidirectional relation resolver as
        # the order-linking screen so dashboard alerts and the screen agree.
        "unlinked": await _unlinked_international_count(session),
        "out_of_stock": inventory_counts["out_of_stock"],
        "low_stock": inventory_counts["low_stock"],
        "blocked_actions": await _count(session, "security_events", security_model.status.in_(("blocked", "rejected"))),
    }}


@router.get("/api/dashboard/quick-stats")
async def api_dashboard_quick_stats(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    order_model = MODEL_BY_TABLE["orders"]
    receipt_model = MODEL_BY_TABLE["payment_receipts"]
    product_model = MODEL_BY_TABLE["products"]
    partner_model = MODEL_BY_TABLE["partner_applications"]
    ticket_model = MODEL_BY_TABLE["support_tickets"]
    return {"data": {
        "pendingOrders": await _count(session, "orders", order_model.status.in_(("pending", "new", "processing"))),
        "pendingPayments": await _count(session, "payment_receipts", receipt_model.status.in_(("pending", "uploaded", "reviewing"))),
        "pendingProducts": await _count(session, "products", product_model.approval_status.in_(("pending", "reviewing"))),
        "pendingPartners": await _count(session, "partner_applications", partner_model.status.in_(("pending", "reviewing"))),
        "pendingIntOrders": await _count(session, "international_orders", MODEL_BY_TABLE["international_orders"].status.in_(("pending", "new", "reviewing"))),
        "pendingLocalRequests": await _count(session, "local_shopping_requests", MODEL_BY_TABLE["local_shopping_requests"].status.in_(("pending", "new", "reviewing"))),
        "unreadMessages": await _count(session, "support_tickets", ticket_model.status.in_(("new", "open", "pending"))),
        "totalPendingCommissions": float(await _sum_amount(session, "marketer_commissions", MODEL_BY_TABLE["marketer_commissions"].status.in_(("pending", "unpaid")))),
        "totalPendingSettlements": float(await _sum_amount(session, "partner_settlements", MODEL_BY_TABLE["partner_settlements"].status.in_(("pending", "unpaid")))),
    }}


@router.get("/api/dashboard/pending-actions")
async def api_dashboard_pending_actions(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    items: list[dict[str, Any]] = []
    order_model = MODEL_BY_TABLE["orders"]
    for row in await _rows(session, "orders", clauses=(order_model.status.in_(("pending", "new", "processing")),), limit=8):
        items.append({"id": str(row.id), "type": "order", "title": f"Order {row.order_number}", "subtitle": row.status, "time": row.created_at.isoformat(), "priority": "high" if row.created_at < datetime.now(timezone.utc) - timedelta(days=1) else "normal", "link": f"/admin/orders?highlight={row.id}"})
    partner_model = MODEL_BY_TABLE["partner_applications"]
    for row in await _rows(session, "partner_applications", clauses=(partner_model.status.in_(("pending", "reviewing")),), limit=5):
        items.append({"id": str(row.id), "type": "partner", "title": row.name or row.email or "Partner application", "subtitle": row.status, "time": row.created_at.isoformat(), "priority": "normal", "link": "/admin/partner-applications"})
    return {"data": items[:12]}


@router.get("/api/dashboard/smart-alerts")
async def api_dashboard_smart_alerts(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    order_model = MODEL_BY_TABLE["orders"]
    product_model = MODEL_BY_TABLE["products"]
    stuck_orders = []
    for row in await _rows(session, "orders", clauses=(order_model.status.in_(("pending", "new", "processing")), order_model.created_at < datetime.now(timezone.utc) - timedelta(days=1)), limit=10):
        stuck_orders.append({"id": str(row.id), "order_number": row.order_number, "created_at": row.created_at.isoformat()})
    inventory_counts = _canonical_inventory_stock_counts(await _canonical_inventory_payloads(session))
    return {"data": {
        "pending_payments": await _count(session, "payment_receipts", MODEL_BY_TABLE["payment_receipts"].status.in_(("pending", "uploaded", "reviewing"))),
        "low_stock": inventory_counts["low_stock"],
        "out_of_stock": inventory_counts["out_of_stock"],
        "pending_partners": await _count(session, "partner_applications", MODEL_BY_TABLE["partner_applications"].status.in_(("pending", "reviewing"))),
        "balance_issues": await _count(session, "orders", order_model.status == "delivered", order_model.payment_status != "paid"),
        "pending_commissions": float(await _sum_amount(session, "marketer_commissions", MODEL_BY_TABLE["marketer_commissions"].status.in_(("pending", "unpaid")))),
        "pending_settlements": float(await _sum_amount(session, "partner_settlements", MODEL_BY_TABLE["partner_settlements"].status.in_(("pending", "unpaid")))),
        "unlinked_international": await _unlinked_international_count(session),
        "stuck_orders": stuck_orders,
    }}


@router.get("/api/dashboard/sales-chart")
async def api_dashboard_sales_chart(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    orders_rows = [serialize_record(row) for row in await _rows(session, "orders", limit=200)]
    return {"data": {"orders": orders_rows, "categorySales": []}}


@router.get("/api/dashboard/recent-activity")
async def api_dashboard_recent_activity(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    rows = []
    for row in await _rows(session, "audit_logs", limit=20):
        rows.append({"id": str(row.id), "type": getattr(row, "type", "activity"), "title": getattr(row, "type", "activity"), "description": getattr(row, "description", ""), "time": row.created_at.isoformat()})
    return {"data": rows}


@router.get("/api/dashboard/financial-reconciliation")
async def api_dashboard_financial_reconciliation(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    rates, selected = await _admin_currency_context(session)
    target_code = str(selected["code"]).upper()

    def converted(amount: Any, currency: Any) -> Decimal:
        return _admin_convert_amount(amount, currency, rates, target_code)

    async def resource_total(table: str, *, start: datetime | None = None, statuses: tuple[str, ...] = ()) -> Decimal:
        model = MODEL_BY_TABLE[table]
        currency = func.coalesce(
            model.extra_data.op("->>")("currency_code"),
            model.extra_data.op("->>")("currencyCode"),
            "YER",
        )
        statement = select(currency, func.coalesce(func.sum(model.amount), 0)).where(model.deleted_at.is_(None))
        if start is not None:
            statement = statement.where(model.created_at >= start)
        if statuses:
            statement = statement.where(func.lower(model.status).in_(statuses))
        statement = statement.group_by(currency)
        return sum((converted(amount, code) for code, amount in (await session.execute(statement)).all()), Decimal("0"))

    regular_orders = await RevenueRecognitionService.eligible_orders(session)
    supplemental_orders = await RevenueRecognitionService._supplemental_orders(session)
    booked = sum((converted(row.total, row.currency_code) for row in regular_orders), Decimal("0"))
    booked += sum(
        (
            converted(
                RevenueRecognitionService._supplemental_payload_total(payload),
                payload.get("currency_code") or payload.get("currencyCode"),
            )
            for _, record in supplemental_orders
            for payload in (serialize_record(record),)
        ),
        Decimal("0"),
    )
    recognized_rows = await RevenueRecognitionService.order_rows(session)
    paid = sum((converted(row.payment_total, row.currency_code) for row in recognized_rows), Decimal("0"))
    refunds = sum((converted(row.refund_total, row.currency_code) for row in recognized_rows), Decimal("0"))
    month_start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    monthly_rows = await RevenueRecognitionService.order_rows(session, start=month_start)
    monthly_income = sum((converted(row.net_revenue, row.currency_code) for row in monthly_rows), Decimal("0"))
    expense_tables = ("general_expenses", "employee_payments", "partner_payments", "marketer_payments")
    monthly_expenses = Decimal("0")
    total_expenses = Decimal("0")
    for table in expense_tables:
        monthly_expenses += await resource_total(table, start=month_start)
        total_expenses += await resource_total(table)
    booked_after_refunds = booked - refunds
    collected_after_refunds = paid - refunds
    outstanding = booked - paid
    rounded = lambda value: float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return {"data": {
        "currencyCode": target_code,
        "currencySymbol": selected.get("symbol") or target_code,
        "totalRevenue": rounded(booked_after_refunds),
        "totalCollected": rounded(collected_after_refunds),
        "totalOutstanding": rounded(outstanding),
        "collectionRate": round(float(collected_after_refunds / booked_after_refunds * 100), 2) if booked_after_refunds > 0 else 0,
        "partnerPayables": rounded(await resource_total("partner_settlements", statuses=("pending", "unpaid"))),
        "partnerPaid": rounded(await resource_total("partner_payments", statuses=("paid", "completed", "approved"))),
        "marketerPayables": rounded(await resource_total("marketer_commissions", statuses=("pending", "earned", "approved", "unpaid"))),
        "marketerPaid": rounded(await resource_total("marketer_payments", statuses=("paid", "completed", "approved"))),
        "generalExpenses": rounded(total_expenses),
        "monthlyRevenue": rounded(monthly_income),
        "monthlyExpenses": rounded(monthly_expenses),
    }}


@router.get("/api/dashboard/inventory-alerts")
async def api_dashboard_inventory_alerts(
    warehouse_id: str | None = Query(default=None, alias="warehouseId"),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    movement_payloads = [serialize_record(row) for row in await _rows(session, "inventory_movements", limit=200)]
    if warehouse_id:
        movement_payloads = [
            payload
            for payload in movement_payloads
            if _inventory_reference_id(payload, "warehouse_id", "warehouseId") == warehouse_id
        ]
    return {"data": {
        "inventory": await _canonical_inventory_payloads(session, warehouse_id),
        "movements": movement_payloads,
    }}


@router.get("/api/dashboard/customer-insights")
async def api_dashboard_customer_insights(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "orders", limit=200)]}


@router.get("/api/dashboard/sales-insights")
async def api_dashboard_sales_insights(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "orders", limit=200)]}


@router.get("/api/dashboard/marketer-stats")
async def api_dashboard_marketer_stats(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": {"marketers": [serialize_record(row) for row in await _rows(session, "marketers", limit=200)], "commissions": [serialize_record(row) for row in await _rows(session, "marketer_commissions", limit=200)]}}


@router.get("/api/admin/partners/options")
async def api_admin_partner_options(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    storefront_model = MODEL_BY_TABLE["partner_storefronts"]
    profile_model = MODEL_BY_TABLE["profiles"]
    result = await session.execute(
        select(storefront_model)
        .where(storefront_model.deleted_at.is_(None), storefront_model.is_active.is_(True))
        .order_by(storefront_model.name.asc(), storefront_model.created_at.desc())
        .limit(1000)
    )
    storefronts = list(result.scalars())
    partner_ids = {
        value
        for storefront in storefronts
        for value in (getattr(storefront, "partner_id", None), getattr(storefront, "user_id", None))
        if value
    }
    profiles: dict[uuid.UUID, Profile] = {}
    if partner_ids:
        profile_result = await session.execute(
            select(profile_model).where(profile_model.user_id.in_(partner_ids))
        )
        profiles = {profile.user_id: profile for profile in profile_result.scalars()}
    data = []
    for storefront in storefronts:
        partner_id = getattr(storefront, "partner_id", None) or getattr(storefront, "user_id", None)
        if partner_id is None:
            continue
        profile = profiles.get(partner_id)
        storefront_row = serialize_record(storefront)
        profile_name = getattr(profile, "full_name", None) if profile else None
        store_name = _first_text(
            storefront_row.get("name"),
            getattr(profile, "store_name", None) if profile else None,
            profile_name,
            storefront_row.get("email"),
            default="متجر التاجر",
        )
        data.append({
            **storefront_row,
            "id": str(partner_id),
            "user_id": str(partner_id),
            "partner_id": str(partner_id),
            "full_name": profile_name or store_name,
            "store_name": store_name,
            "email": storefront_row.get("email") or getattr(profile, "email", None),
            "phone": storefront_row.get("phone") or getattr(profile, "phone", None),
        })
    return {"data": data}


@router.get("/api/partnership/users/options")
async def api_partnership_user_options(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    partner_role_ids = select(UserRole.user_id).where(UserRole.role == "partner")
    storefront_model = MODEL_BY_TABLE["partner_storefronts"]
    storefront_partner_ids = select(storefront_model.partner_id).where(
        storefront_model.deleted_at.is_(None), storefront_model.partner_id.is_not(None)
    )
    storefront_user_ids = select(storefront_model.user_id).where(
        storefront_model.deleted_at.is_(None), storefront_model.user_id.is_not(None)
    )
    result = await session.execute(
        select(User, Profile)
        .outerjoin(Profile, Profile.user_id == User.id)
        .where(
            User.deleted_at.is_(None),
            User.is_active.is_(True),
            User.id.not_in(partner_role_ids),
            User.id.not_in(storefront_partner_ids),
            User.id.not_in(storefront_user_ids),
        )
        .order_by(Profile.full_name.asc().nullslast(), User.email.asc())
        .limit(1000)
    )
    data = []
    for user, profile in result.all():
        data.append({
            "id": str(user.id),
            "user_id": str(user.id),
            "email": user.email,
            "full_name": getattr(profile, "full_name", None) or user.email,
            "phone": getattr(profile, "phone", None),
            "city": getattr(profile, "city", None),
        })
    return {"data": data}


@router.get("/api/admin/customers")
async def api_admin_customers_alias(
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    customers = await AdminCustomerAccessService.list_customers(
        session, roles=roles, limit=500, full=bool(roles.intersection({"admin", "manager"}))
    )
    if not customers:
        return {"data": customers}
    rates, selected = await _admin_currency_context(session)
    code = str(selected["code"]).upper()
    user_ids = {uuid.UUID(row["user_id"]) for row in customers}
    order_owners = dict(
        (
            await session.execute(
                select(Order.id, Order.user_id).where(Order.user_id.in_(user_ids), Order.deleted_at.is_(None))
            )
        ).all()
    )
    collected_by_user: dict[uuid.UUID, Decimal] = {}
    for order in await RevenueRecognitionService._regular_order_rows(session):
        user_id = order_owners.get(order.order_id)
        if user_id is not None:
            collected_by_user[user_id] = collected_by_user.get(user_id, Decimal("0")) + _admin_convert_amount(
                order.net_revenue, order.currency_code, rates, code
            )
    for customer in customers:
        collected = collected_by_user.get(uuid.UUID(customer["user_id"]), Decimal("0"))
        customer["total_spent"] = format(collected.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
        customer["currency_code"] = code
        customer["currency_symbol"] = selected.get("symbol") or code
    return {"data": customers}


@router.get("/api/admin/customers/stats")
async def api_admin_customer_stats(
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if not roles.intersection({"admin", "manager", "finance"}):
        raise HTTPException(status_code=403, detail="customer_access_denied")
    customer_ids = select(UserRole.user_id).where(UserRole.role == "customer")
    customer_clause = (User.deleted_at.is_(None), User.id.in_(customer_ids))
    total = int((await session.execute(select(func.count(User.id)).where(*customer_clause))).scalar_one())
    new_since = datetime.now(timezone.utc) - timedelta(days=30)
    new_customers = int(
        (await session.execute(select(func.count(User.id)).where(*customer_clause, User.created_at >= new_since))).scalar_one()
    )
    vip = int(
        (
            await session.execute(
                select(func.count(User.id))
                .join(Profile, Profile.user_id == User.id)
                .where(*customer_clause, Profile.deleted_at.is_(None), func.lower(Profile.classification) == "vip")
            )
        ).scalar_one()
    )
    eligible_statuses = tuple(EXCLUDED_ORDER_STATUSES)
    order_sources = (Order, MODEL_BY_TABLE["local_shopping_requests"], MODEL_BY_TABLE["international_orders"])
    has_order = or_(
        *(
            select(model.id)
            .where(model.user_id == User.id, model.deleted_at.is_(None), ~func.lower(model.status).in_(eligible_statuses))
            .exists()
            for model in order_sources
        )
    )
    with_orders = int((await session.execute(select(func.count(User.id)).where(*customer_clause, has_order))).scalar_one())
    rates, selected = await _admin_currency_context(session)
    code = str(selected["code"]).upper()
    recognized = await RevenueRecognitionService.order_rows(session)
    collected = sum(
        (_admin_convert_amount(row.net_revenue, row.currency_code, rates, code) for row in recognized),
        Decimal("0"),
    )
    return {"data": {
        "total": total,
        "newCustomers": new_customers,
        "newCustomersDays": 30,
        "vip": vip,
        "withOrders": with_orders,
        "collectedRevenue": float(collected.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "currencyCode": code,
        "currencySymbol": selected.get("symbol") or code,
    }}


@router.patch("/api/admin/customers/{user_id}/status")
async def api_admin_update_customer_status(
    user_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if not roles.intersection({"admin", "manager"}):
        raise HTTPException(status_code=403, detail="customer_status_permission_denied")
    target = await session.get(User, user_id, with_for_update=True)
    if target is None or target.deleted_at is not None:
        raise HTTPException(status_code=404, detail="customer_not_found")
    if target.id == staff.id:
        raise HTTPException(status_code=409, detail="cannot_change_own_status")
    target_roles = set(await roles_for(session, target.id))
    if target_roles.intersection({"admin", "manager"}):
        raise HTTPException(status_code=403, detail="protected_staff_account")

    body = await request.json()
    raw_status = body.get("is_active", body.get("isActive"))
    if isinstance(raw_status, bool):
        is_active = raw_status
    elif isinstance(raw_status, (int, float)) and raw_status in {0, 1}:
        is_active = bool(raw_status)
    elif isinstance(raw_status, str) and raw_status.strip().lower() in {"true", "1", "yes", "on", "active", "enabled"}:
        is_active = True
    elif isinstance(raw_status, str) and raw_status.strip().lower() in {"false", "0", "no", "off", "inactive", "disabled"}:
        is_active = False
    else:
        raise HTTPException(status_code=422, detail="is_active_boolean_required")

    account_state = await account_security_for(session, target.id, for_update=True)
    target.is_active = is_active
    now = datetime.now(timezone.utc)
    if is_active:
        account_state.account_status = "active"
        account_state.disabled_at = None
        reason = "admin_customer_enabled"
    else:
        account_state.account_status = "admin_disabled"
        account_state.disabled_at = now
        reason = "admin_customer_disabled"
        await revoke_all_refresh_tokens(session, target.id, now=now)
    await bump_security_version(session, target, reason=reason, request=request)
    await session.commit()
    return {"data": {"id": str(target.id), "user_id": str(target.id), "email": target.email, "is_active": target.is_active}}


@router.patch("/api/admin/customers/{profile_id}")
async def api_admin_update_customer(
    profile_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    if not roles.intersection({"admin", "manager"}):
        raise HTTPException(status_code=403, detail="customer_update_permission_denied")
    model = MODEL_BY_TABLE["profiles"]
    row = await session.get(model, profile_id)
    if row is None:
        row = (
            await session.execute(
                select(model).where(model.user_id == profile_id)
            )
        ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="profile_not_found")
    body = await request.json()
    previous_classification = getattr(row, "classification", None)
    extra = dict(getattr(row, "extra_data", {}) or {})
    for key, value in body.items():
        if key in model.__table__.c and key not in {"id", "created_at", "user_id"}:
            setattr(row, key, value)
        else:
            extra[key] = _jsonable(value)
    if "extra_data" in model.__table__.c:
        row.extra_data = extra
    await _notify_customer_resource_update(
        session,
        "profiles",
        row,
        {"classification": previous_classification},
        body,
        staff.id,
    )
    await session.commit()
    return {"data": serialize_record(row)}


@router.post("/api/admin/profiles/lookup")
async def api_admin_profiles_lookup(
    request: Request,
    staff: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    await require_staff_permission(session, staff.id, roles, "orders.view")
    body = await request.json()
    ids = [uuid.UUID(str(value)) for value in body.get("user_ids", [])]
    model = MODEL_BY_TABLE["profiles"]
    statement = select(model).where(model.user_id.in_(ids))
    if not roles.intersection({"admin", "manager"}):
        statement = statement.where(model.user_id.in_(select(Order.user_id).where(Order.deleted_at.is_(None))))
    rows = (await session.execute(statement)).scalars().all() if ids else []
    data = []
    for row in rows:
        item = serialize_record(row)
        data.append({"id": item.get("id"), "user_id": item.get("user_id"), "full_name": item.get("full_name"), "phone": item.get("phone"), "city": item.get("city")})
    return {"data": data}


@router.get("/api/admin/contact-messages")
async def api_admin_contact_messages(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    data = []
    for row in await _rows(session, "contact_messages", limit=500):
        payload = serialize_record(row)
        # The contact_messages table stores the lifecycle in status. Expose
        # the UI-friendly read flag as well so replies/read actions survive a
        # reload without relying on a non-existent database column.
        payload["is_read"] = str(getattr(row, "status", "new") or "new").lower() != "new"
        data.append(payload)
    return {"data": data}


@router.get("/api/partnership/partners")
async def api_partnership_partners(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    storefront_model = MODEL_BY_TABLE["partner_storefronts"]
    profile_model = MODEL_BY_TABLE["profiles"]
    contract_model = MODEL_BY_TABLE["partner_contracts"]
    product_model = MODEL_BY_TABLE["products"]
    storefront_result = await session.execute(
        select(storefront_model)
        .where(storefront_model.deleted_at.is_(None))
        .order_by(storefront_model.created_at.desc())
        .limit(1000)
    )
    storefronts = list(storefront_result.scalars())
    partner_ids = {
        value
        for storefront in storefronts
        for value in (getattr(storefront, "partner_id", None), getattr(storefront, "user_id", None))
        if value
    }
    if not partner_ids:
        return {"data": []}
    profile_result = await session.execute(
        select(profile_model).where(profile_model.user_id.in_(partner_ids))
    )
    profiles = {profile.user_id: profile for profile in profile_result.scalars()}
    count_result = await session.execute(
        select(product_model.partner_id, func.count(product_model.id))
        .where(product_model.partner_id.in_(partner_ids), product_model.deleted_at.is_(None))
        .group_by(product_model.partner_id)
    )
    product_counts = {partner_id: int(count or 0) for partner_id, count in count_result.all()}
    contract_result = await session.execute(
        select(contract_model)
        .where(contract_model.partner_id.in_(partner_ids), contract_model.deleted_at.is_(None))
        .order_by(contract_model.updated_at.desc())
    )
    contracts = {}
    for contract in contract_result.scalars():
        contracts.setdefault(contract.partner_id, contract)
    data = []
    for storefront in storefronts:
        partner_id = getattr(storefront, "partner_id", None) or getattr(storefront, "user_id", None)
        if partner_id is None:
            continue
        row = serialize_record(storefront)
        profile = profiles.get(partner_id)
        contract = contracts.get(partner_id)
        contract_extra = getattr(contract, "extra_data", {}) if contract else {}
        if not isinstance(contract_extra, dict):
            contract_extra = {}
        name = _first_text(
            getattr(profile, "full_name", None) if profile else None,
            row.get("name"),
            row.get("email"),
            default="متجر التاجر",
        )
        rate = contract_extra.get("commissionRate", contract_extra.get("rate", 85))
        data.append({
            **row,
            "id": str(partner_id),
            "user_id": str(partner_id),
            "partner_id": str(partner_id),
            "name": name,
            "full_name": name,
            "store_name": row.get("name") or getattr(profile, "store_name", None) or name,
            "email": row.get("email") or getattr(profile, "email", None),
            "phone": row.get("phone") or getattr(profile, "phone", None) or "-",
            "city": getattr(profile, "city", None) or "-",
            "joinedAt": row.get("created_at"),
            "productsCount": product_counts.get(partner_id, 0),
            "commissionRate": rate,
            "status": row.get("status") or ("active" if row.get("is_active") else "inactive"),
            "subscription": subscription_payload(contract),
        })
    return {"data": data}


@router.get("/api/partnership/applications")
async def api_partnership_applications(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "partner_applications", limit=500)]}


@router.get("/api/payments/accounts")
async def api_public_payment_accounts(session: AsyncSession = Depends(get_session)):
    return {"data": payment_account_options(await read_payment_method_rows(session))}


@router.get("/api/payment-methods")
async def api_public_payment_methods(session: AsyncSession = Depends(get_session)):
    return payment_methods_payload(await read_payment_method_rows(session))


@router.get("/api/admin/payment-methods")
async def api_admin_payment_methods(
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    return payment_methods_payload(await read_payment_method_rows(session))


@router.patch("/api/admin/payment-methods")
async def api_update_payment_methods(
    request: Request,
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    current = await read_payment_method_rows(session)
    rows = normalize_payment_method_rows(body.get("methods"), base_rows=current)
    model = MODEL_BY_TABLE["site_settings"]
    result = await session.execute(
        select(model)
        .where(model.name == PAYMENT_METHODS_SETTING_KEY, model.deleted_at.is_(None))
        .limit(1)
    )
    setting = result.scalar_one_or_none()
    if setting is None:
        setting = model(name=PAYMENT_METHODS_SETTING_KEY, status="active", is_active=True)
        session.add(setting)
    setting.status = "active"
    setting.is_active = True
    setting.extra_data = {"configured_by_admin": True, "methods": rows}
    _add_audit_log(
        session,
        admin.id,
        "admin.payment_methods.update",
        "Updated payment method availability",
    )
    await session.commit()
    return payment_methods_payload(rows)


@router.get("/api/shopping/global-sites")
async def api_public_global_sites(
    limit: int = Query(100, ge=1, le=500),
    session: AsyncSession = Depends(get_session),
):
    return {"data": await _public_resource_rows(session, "global_sites", limit=limit)}


@router.get("/api/shopping/local/options")
async def api_public_local_options(
    session: AsyncSession = Depends(get_session),
):
    merchants = await _public_resource_rows(session, "local_merchants", limit=500)
    storefronts = await _public_resource_rows(session, "partner_storefronts", limit=500)
    partners = [_partner_option_from_storefront(row) for row in storefronts]
    return {"data": {"merchants": merchants, "partners": partners}}


@router.get("/api/shopping/local/partners/{partner_id}/products")
async def api_public_local_partner_products(
    partner_id: str,
    session: AsyncSession = Depends(get_session),
):
    partner_uuid = _uuid(partner_id, "partner_id")
    product_model = MODEL_BY_TABLE["products"]
    result = await session.execute(
        select(product_model)
        .where(*public_product_clauses(product_model), product_model.partner_id == partner_uuid)
        .order_by(product_model.created_at.desc())
        .limit(500)
    )
    rows = await build_public_product_rows(session, list(result.scalars()), include_variants=True)
    return {"data": rows}


_LOCAL_REQUEST_STATUS_LABELS = {
    "pending": "طلبك قيد الانتظار",
    "new": "تم استلام طلبك",
    "reviewing": "طلبك قيد المراجعة",
    "under_review": "طلبك قيد المراجعة",
    "approved": "تمت الموافقة على طلبك",
    "confirmed": "تم تأكيد طلبك",
    "accepted": "تم قبول طلبك",
    "processing": "طلبك قيد التجهيز",
    "ready_for_shipment": "طلبك جاهز للشحن",
    "shipped": "تم شحن طلبك",
    "out_for_delivery": "طلبك خرج للتوصيل",
    "delivered": "تم تسليم طلبك",
    "completed": "اكتمل طلبك",
    "rejected": "تم رفض طلبك",
    "cancelled": "تم إلغاء طلبك",
    "canceled": "تم إلغاء طلبك",
}
_LOCAL_REQUEST_STATUS_LABELS_EN = {
    "pending": "Your request is pending",
    "new": "Your request was received",
    "reviewing": "Your request is under review",
    "under_review": "Your request is under review",
    "approved": "Your request was approved",
    "confirmed": "Your request was confirmed",
    "accepted": "Your request was accepted",
    "processing": "Your request is being prepared",
    "ready_for_shipment": "Your request is ready for shipment",
    "shipped": "Your request was shipped",
    "out_for_delivery": "Your request is out for delivery",
    "delivered": "Your request was delivered",
    "completed": "Your request was completed",
    "rejected": "Your request was rejected",
    "cancelled": "Your request was cancelled",
    "canceled": "Your request was cancelled",
}


def _local_request_status_key(status: Any) -> str:
    return str(status or "pending").strip().lower().replace(" ", "_") or "pending"


async def _create_local_request_notification(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    request_id: str,
    status: Any,
    created: bool = False,
    created_by: uuid.UUID | None = None,
) -> None:
    status_key = _local_request_status_key(status)
    status_label = _LOCAL_REQUEST_STATUS_LABELS.get(status_key, f"حالة طلبك: {status_key.replace('_', ' ')}")
    status_label_en = _LOCAL_REQUEST_STATUS_LABELS_EN.get(status_key, f"Your request status: {status_key.replace('_', ' ').title()}")
    title = "تم استلام طلب التسوق المحلي" if created else "تحديث حالة طلب التسوق المحلي"
    title_en = "Local shopping request received" if created else "Local shopping request status updated"
    body = "تم استلام طلب التسوق المحلي وسيتم مراجعته قريبًا." if created else f"{status_label}."
    body_en = "Your local shopping request was received and will be reviewed soon." if created else f"{status_label_en}."
    await NotificationService(session).create_notification(
        NotificationPayload(
            user_id=user_id,
            title=title,
            body=body,
            notification_type="order_created" if created else "order_status",
            category="order",
            priority="high",
            action_type="open_local_shopping",
            action_url="/local-shopping",
            entity_type="local_shopping_request",
            entity_id=request_id or None,
            payload={
                "local_request_id": request_id,
                "local_request_status": status_key,
                "deep_link": "/local-shopping",
                "title_en": title_en,
                "body_en": body_en,
            },
            created_by=created_by,
            source="local_shopping",
            deduplication_key=f"local-request-created:{request_id}" if created else f"local-request-status:{request_id}:{status_key}",
        )
    )


@router.get("/api/shopping/local/requests")
async def api_user_local_shopping_requests(
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    model = MODEL_BY_TABLE["local_shopping_requests"]
    statement = select(model)
    if not roles.intersection({"admin", "manager", "staff"}):
        statement = statement.where(model.user_id == user.id)
    result = await session.execute(statement.order_by(model.created_at.desc()).limit(500))
    return {"data": await serialize_local_shopping_requests(session, list(result.scalars()))}


@router.get("/api/shopping/local/requests/{request_id}")
async def api_user_local_shopping_request_detail(
    request_id: uuid.UUID,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    model = MODEL_BY_TABLE["local_shopping_requests"]
    row = await session.get(model, request_id)
    if row is None or row.deleted_at is not None:
        raise HTTPException(status_code=404, detail="local_shopping_request_not_found")
    if not roles.intersection({"admin", "manager", "staff"}) and row.user_id != user.id:
        raise HTTPException(status_code=404, detail="local_shopping_request_not_found")
    serialized = await serialize_local_shopping_requests(session, [row])
    return {"data": serialized[0]}


@router.get("/api/shopping/local/requests/{request_id}/attachments/{file_id}")
async def api_local_shopping_attachment(
    request_id: uuid.UUID,
    file_id: uuid.UUID,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    """Serve a request image only after checking the request and asset owner."""

    local_request = await session.get(MODEL_BY_TABLE["local_shopping_requests"], request_id)
    asset = await session.get(FileAsset, file_id)
    staff_access = bool(roles.intersection({"admin", "manager", "staff", "finance"}))
    payload = serialize_record(local_request) if local_request is not None else {}
    refs = list(payload.get("image_urls") or [])
    for item in payload.get("items") or []:
        if isinstance(item, dict):
            refs.extend(item.get("image_urls") or [])
            refs.append(item.get("product_image_url") or item.get("image_url") or "")
    linked = any(str(ref).strip().lower() == f"file:{file_id}" or str(ref).endswith(f"/attachments/{file_id}") for ref in refs)

    if (
        local_request is None
        or local_request.deleted_at is not None
        or asset is None
        or asset.deleted_at is not None
        or not linked
        or asset.owner_user_id != local_request.user_id
        or str(asset.content_type or "").lower() not in {"image/jpeg", "image/png", "image/webp"}
        or asset.policy_key != "customer_request_attachment"
        or asset.status != "available"
        or asset.scan_status not in {"clean", "not_required"}
        or (not staff_access and local_request.user_id != user.id)
        or (not staff_access and asset.owner_user_id not in {None, local_request.user_id})
    ):
        raise HTTPException(status_code=404, detail="local_attachment_not_found")
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if asset.storage_provider == "cloudflare_r2":
        def read_image():
            object_response = storage._r2_client().get_object(
                Bucket=str(asset.storage_bucket or storage.settings.r2_bucket), Key=str(asset.storage_key)
            )
            body = object_response.get("Body")
            if body is None:
                raise HTTPException(404, "local_attachment_not_found")
            try:
                data = body.read(10 * 1024 * 1024 + 1)
                if not data:
                    raise HTTPException(404, "local_attachment_not_found")
                if len(data) > 10 * 1024 * 1024:
                    raise HTTPException(413, "local_attachment_too_large")
                return data
            finally:
                body.close()

        try:
            async with asyncio.timeout(20):
                data = await asyncio.to_thread(read_image)
        except HTTPException:
            raise
        except Exception as exc:
            error = getattr(exc, "response", {}) or {}
            code = str(error.get("Error", {}).get("Code") or "") if isinstance(error, dict) else ""
            if code in {"NoSuchKey", "NoSuchBucket", "404"}:
                raise HTTPException(404, "local_attachment_not_found") from None
            raise HTTPException(503, "local_attachment_storage_unavailable") from None
        return Response(data, media_type=asset.content_type, headers=headers)

    if asset.storage_provider != "local_uploads":
        raise HTTPException(status_code=404, detail="local_attachment_not_found")
    target = storage._safe_join(asset.storage_key)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="local_attachment_not_found")
    return FileResponse(target, media_type=asset.content_type, headers=headers)


@router.post("/api/shopping/local/requests", status_code=201)
async def api_create_local_shopping_request(
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    raw_items = body.get("items")
    items = raw_items if isinstance(raw_items, list) and raw_items else None
    item_descriptions: list[str] = []
    total_quantity = 0
    total_amount = Decimal("0")
    if items is not None:
        for item in items:
            if not isinstance(item, dict):
                raise HTTPException(status_code=422, detail="invalid_item")
            try:
                item_quantity = int(item.get("quantity") or 1)
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail="invalid_quantity")
            if item_quantity < 1 or item_quantity > 100:
                raise HTTPException(status_code=422, detail="invalid_quantity")
            item_description = _first_text(
                item.get("description"),
                item.get("product_description"),
                item.get("product_name"),
                item.get("product_url"),
                default="منتج محلي",
            )
            item_descriptions.append(item_description)
            total_quantity += item_quantity
            total_amount += _money_from_payload(
                item.get("amount")
                or item.get("unit_price")
                or item.get("estimated_price")
                or 0
            ) * item_quantity
        quantity = total_quantity
        description = _first_text(
            body.get("product_description"),
            body.get("description"),
            ", ".join(item_descriptions[:3]),
            default="طلب تسوق محلي متعدد المنتجات",
        )
        amount = total_amount
    else:
        description = _first_text(body.get("product_description"), body.get("description"))
        if len(description) < 10:
            raise HTTPException(status_code=422, detail="product_description_required")
        try:
            quantity = int(body.get("quantity") or 1)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="invalid_quantity")
        if quantity < 1 or quantity > 100:
            raise HTTPException(status_code=422, detail="invalid_quantity")
        amount = _money_from_payload(body.get("amount") or body.get("estimated_amount") or 0)
    payload = {
        **body,
        "user_id": user.id,
        "status": "pending",
        "description": description,
        "quantity": quantity,
        "amount": amount,
    }
    row = await _api_create(session, "local_shopping_requests", payload, user)
    request_id = str(row.get("id") or "").strip()
    if request_id:
        await _create_local_request_notification(
            session,
            user_id=user.id,
            request_id=request_id,
            status="pending",
            created=True,
            created_by=user.id,
        )
    await session.commit()
    return {"data": row}


def _international_image_refs(item: dict[str, Any]) -> list[str]:
    images = []
    for key in ("image_urls", "cart_images"):
        values = item.get(key, [])
        if not isinstance(values, list) or len(values) > 10 or any(not isinstance(ref, str) for ref in values):
            raise HTTPException(422, "invalid_international_images")
        images.extend(values)
    primary = item.get("image_url")
    if primary is not None and not isinstance(primary, str):
        raise HTTPException(422, "invalid_international_images")
    refs = list(dict.fromkeys(ref.strip() for ref in [primary or "", *images] if ref.strip()))
    if len(refs) > 10:
        raise HTTPException(422, "international_image_limit_exceeded")
    return refs


async def _validate_international_images(session: AsyncSession, items: list[dict[str, Any]], user_id: uuid.UUID) -> None:
    for item in items:
        refs = _international_image_refs(item)
        for ref in refs:
            if ref.startswith("file:"):
                try:
                    asset = await session.get(FileAsset, uuid.UUID(ref[5:]))
                except ValueError:
                    raise HTTPException(422, "invalid_international_image") from None
                if (asset is None or asset.owner_user_id != user_id or asset.deleted_at is not None
                    or asset.policy_key != "customer_request_attachment" or asset.status != "available"
                    or asset.scan_status not in {"clean", "not_required"}
                    or asset.content_type not in {"image/jpeg", "image/png", "image/webp"}):
                    raise HTTPException(422, "invalid_international_image")
            elif not ref.startswith("https://") or len(ref) > 2048:
                raise HTTPException(422, "invalid_international_image")
        if refs:
            item["image_url"] = refs[0]
            item["image_urls"] = refs


@router.post("/api/shopping/international/orders", status_code=201)
async def api_create_international_shopping_order(
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    items = body.get("items")
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=422, detail="items_required")
    total = Decimal("0")
    descriptions: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            raise HTTPException(status_code=422, detail="invalid_item")
        try:
            quantity = int(item.get("quantity") or 1)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="invalid_quantity")
        if quantity < 1:
            raise HTTPException(status_code=422, detail="invalid_quantity")
        unit_price = _money_from_payload(item.get("unit_price") or item.get("estimated_price") or 0)
        total += unit_price * quantity
        descriptions.append(_first_text(item.get("product_name"), item.get("url"), default="منتج دولي"))
    await _validate_international_images(session, items, user.id)
    description = _first_text(body.get("notes"), ", ".join(descriptions[:3]), default="طلب شراء دولي")
    row = await _api_create(
        session,
        "international_orders",
        {
            **body,
            "user_id": user.id,
            "status": "pending",
            "description": description[:500],
            "amount": total,
        },
        user,
    )
    await session.commit()
    return {"data": row}


@router.get("/api/admin-shopping/international-orders")
async def api_admin_international_orders(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    rows = await _rows(session, "international_orders", limit=500)
    orders = await _international_order_payloads(session, rows)
    profiles_by_id = {
        str(profile["id"]): profile
        for profile in (order.get("profiles") for order in orders)
        if isinstance(profile, dict) and profile.get("id")
    }
    return {"data": {"orders": orders, "profiles": list(profiles_by_id.values())}}


@router.get("/api/admin-shopping/international-orders/{order_id}/items/{item_index}/preview-image")
async def api_admin_international_preview_image(order_id: uuid.UUID, item_index: int, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, set(await roles_for(session, staff.id)), "international.view")
    order = await session.get(MODEL_BY_TABLE["international_orders"], order_id)
    items = (order.extra_data or {}).get("items", []) if order is not None else []
    if not isinstance(items, list):
        items = []
    if order is None or order.deleted_at is not None or item_index < 0 or item_index >= len(items) or not isinstance(items[item_index], dict):
        raise HTTPException(404, "international_order_item_not_found")
    data, mime = await product_preview_image(items[item_index].get("url") or "")
    return Response(data, media_type=mime, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/api/orders/international-shopping/{order_id}/attachments/{file_id}")
async def api_customer_international_order_attachment(
    order_id: uuid.UUID,
    file_id: uuid.UUID,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    order = await session.get(MODEL_BY_TABLE["international_orders"], order_id)
    if order is None or order.deleted_at is not None or order.user_id != user.id:
        raise HTTPException(status_code=404, detail="international_attachment_not_found")
    return await api_admin_international_order_attachment(order_id, file_id, staff=user, session=session)


@router.get("/api/admin-shopping/international-orders/{order_id}/attachments/{file_id}")
async def api_admin_international_order_attachment(
    order_id: uuid.UUID,
    file_id: uuid.UUID,
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    order = await session.get(MODEL_BY_TABLE["international_orders"], order_id)
    asset = await session.get(FileAsset, file_id)
    items = (order.extra_data or {}).get("items", []) if order is not None else []
    linked_to_order = any(
        isinstance(item, dict)
        and f"file:{file_id}" in [ref.lower() for ref in _international_image_refs(item)]
        for item in (items if isinstance(items, list) else [])
    )
    if (
        order is None
        or order.deleted_at is not None
        or asset is None
        or asset.deleted_at is not None
        or not linked_to_order
        or asset.owner_user_id != order.user_id
        or asset.policy_key != "customer_request_attachment"
        or asset.status != "available"
        or asset.scan_status not in {"clean", "not_required"}
        or str(asset.content_type or "").lower() not in {"image/jpeg", "image/png", "image/webp"}
    ):
        raise HTTPException(status_code=404, detail="international_attachment_not_found")

    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if asset.storage_provider == "cloudflare_r2":
        def read_image():
            object_response = storage._r2_client().get_object(
                Bucket=str(asset.storage_bucket or storage.settings.r2_bucket), Key=str(asset.storage_key)
            )
            body = object_response.get("Body")
            if body is None:
                raise HTTPException(404, "international_attachment_not_found")
            try:
                data = body.read(10 * 1024 * 1024 + 1)
                if not data:
                    raise HTTPException(404, "international_attachment_not_found")
                if len(data) > 10 * 1024 * 1024:
                    raise HTTPException(413, "international_attachment_too_large")
                return data
            finally:
                body.close()

        try:
            async with asyncio.timeout(20):
                data = await asyncio.to_thread(read_image)
        except HTTPException:
            raise
        except Exception as exc:
            error = getattr(exc, "response", {}) or {}
            code = str(error.get("Error", {}).get("Code") or "") if isinstance(error, dict) else ""
            if code in {"NoSuchKey", "NoSuchBucket", "404"}:
                raise HTTPException(404, "international_attachment_not_found") from None
            raise HTTPException(503, "international_attachment_storage_unavailable") from None
        return Response(data, media_type=asset.content_type, headers=headers)

    if asset.storage_provider != "local_uploads":
        raise HTTPException(status_code=404, detail="international_attachment_not_found")
    target = storage._safe_join(asset.storage_key)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="international_attachment_not_found")
    return FileResponse(target, media_type=asset.content_type, headers=headers)


@router.get("/api/admin-shopping/purchases")
async def api_admin_purchases(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "international_purchases", limit=500)]}


@router.get("/api/admin-shopping/purchases-unlinked-orders")
async def api_admin_purchases_unlinked(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    rows = [
        row
        for row in await _rows(session, "international_orders", limit=500)
        if not _international_purchase_link_id(row)
        and str(row.status or "").lower() in {"new", "pending", "reviewing"}
    ]
    return {"data": await _international_order_payloads(session, rows)}


@router.get("/api/admin-shopping/purchases/{purchase_id}")
async def api_admin_purchase_details(purchase_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    purchase_model = MODEL_BY_TABLE["international_purchases"]
    purchase = await session.get(purchase_model, purchase_id)
    if purchase is None or purchase.deleted_at is not None:
        raise HTTPException(status_code=404, detail="international_purchase_not_found")

    order_rows = [
        row
        for row in await _rows(session, "international_orders", limit=500)
        if _international_purchase_link_id(row) == _canonical_order_link_id(purchase_id)
    ]
    orders = await _international_order_payloads(session, order_rows)
    items: list[dict[str, Any]] = []
    for order in orders:
        order_items = order.get("items") if isinstance(order.get("items"), list) else []
        for index, item in enumerate(order_items):
            if not isinstance(item, dict):
                continue
            items.append(
                {
                    "id": f"{order.get('id')}-{index}",
                    "profiles": order.get("profiles"),
                    "order_id": order.get("id"),
                    "product_name": item.get("product_name") or item.get("notes") or "منتج دولي",
                    "product_url": item.get("product_url") or item.get("url"),
                    "quantity": item.get("quantity") or 1,
                    "size": item.get("size"),
                    "unit_price": item.get("unit_price") or item.get("final_price") or item.get("estimated_price") or 0,
                    "total_customer_cost": item.get("line_total") or item.get("subtotal") or item.get("total_customer_cost") or 0,
                    "currency_code": item.get("currency_code") or item.get("item_currency_code") or order.get("currency_code"),
                }
            )
    return {
        "data": {
            "purchase": serialize_record(purchase),
            "orders": orders,
            "items": items,
        }
    }


@router.get("/api/admin-shopping/local-requests")
async def api_admin_local_requests(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    requests = await _rows(session, "local_shopping_requests", limit=500)
    return {"data": {
        "requests": await serialize_local_shopping_requests(session, requests),
        "merchants": [serialize_record(row) for row in await _rows(session, "local_merchants", limit=500)],
    }}


ORDER_LINK_INTERNATIONAL_KEYS = (
    "linked_international_order_id",
    "linkedInternationalOrderId",
)
ORDER_LINK_LOCAL_KEYS = (
    "linked_local_order_id",
    "linkedLocalOrderId",
)


def _canonical_order_link_id(value: Any) -> str | None:
    """Normalize historical link values before comparing UUIDs from extra_data."""
    text_value = _first_text(value)
    if not text_value:
        return None
    try:
        return str(uuid.UUID(text_value))
    except (TypeError, ValueError, AttributeError):
        return text_value.casefold()


def _order_link_value(row: Any, keys: tuple[str, ...]) -> str | None:
    if isinstance(row, dict):
        nested = row.get("extra_data") or row.get("extraData")
        extra = nested if isinstance(nested, dict) else row
    else:
        extra = dict(getattr(row, "extra_data", None) or {})
    return _canonical_order_link_id(_first_text(*(extra.get(key) for key in keys)))


def _linked_international_ids(
    international_rows: list[Any],
    local_rows: list[Any],
) -> set[str]:
    """Resolve both directions of the persisted one-to-one link contract."""
    local_ids = {_canonical_order_link_id(row.id) for row in local_rows}
    linked_ids: set[str] = set()
    for local_row in local_rows:
        international_id = _order_link_value(local_row, ORDER_LINK_INTERNATIONAL_KEYS)
        if international_id:
            linked_ids.add(international_id)
    for international_row in international_rows:
        local_id = _order_link_value(international_row, ORDER_LINK_LOCAL_KEYS)
        if local_id and local_id in local_ids:
            international_id = _canonical_order_link_id(international_row.id)
            if international_id:
                linked_ids.add(international_id)
    return linked_ids


def _purchase_linked_international_ids(
    international_rows: list[Any],
    purchase_rows: list[Any],
) -> set[str]:
    """Return international orders that reference an existing grouped purchase."""
    purchase_ids = {_canonical_order_link_id(row.id) for row in purchase_rows}
    linked_ids: set[str] = set()
    for international_row in international_rows:
        purchase_id = _international_purchase_link_id(international_row)
        international_id = _canonical_order_link_id(international_row.id)
        if purchase_id in purchase_ids and international_id:
            linked_ids.add(international_id)
    return linked_ids


async def _unlinked_international_count(session: AsyncSession) -> int:
    international_rows = await _rows(session, "international_orders", limit=1000)
    local_rows = await _rows(session, "orders", limit=2000)
    purchase_rows = await _rows(session, "international_purchases", limit=500)
    linked_ids = _linked_international_ids(international_rows, local_rows)
    linked_ids.update(_purchase_linked_international_ids(international_rows, purchase_rows))
    terminal_statuses = {"cancelled", "canceled", "returned", "refunded"}
    return sum(
        1
        for row in international_rows
        if str(row.status or "").strip().lower() not in terminal_statuses
        and _canonical_order_link_id(row.id) not in linked_ids
    )


@router.get("/api/admin-shopping/order-links/international")
async def api_admin_order_links(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    international_rows = await _rows(session, "international_orders", limit=500)
    local_rows = await _rows(session, "orders", limit=1000)
    purchase_rows = await _rows(session, "international_purchases", limit=500)
    linked_ids = _linked_international_ids(international_rows, local_rows)
    purchase_linked_ids = _purchase_linked_international_ids(international_rows, purchase_rows)
    linked_ids.update(purchase_linked_ids)
    linked_by_international: dict[str, dict[str, Any]] = {}
    for local_row in local_rows:
        international_id = _order_link_value(local_row, ORDER_LINK_INTERNATIONAL_KEYS)
        if international_id:
            linked_by_international.setdefault(international_id, serialize_record(local_row))
    local_by_id = {_canonical_order_link_id(row.id): row for row in local_rows}
    for international_row in international_rows:
        local_id = _order_link_value(international_row, ORDER_LINK_LOCAL_KEYS)
        if local_id and local_id in local_by_id:
            linked_by_international.setdefault(
                _canonical_order_link_id(international_row.id),
                serialize_record(local_by_id[local_id]),
            )
    purchase_linked_by_international = {
        _canonical_order_link_id(row.id): _international_purchase_link_id(row)
        for row in international_rows
        if _canonical_order_link_id(row.id) in purchase_linked_ids
    }
    international_payloads = await _international_order_payloads(session, international_rows)
    for payload in international_payloads:
        international_id = _canonical_order_link_id(payload.get("id"))
        linked_local = linked_by_international.get(international_id)
        payload["linked_order_id"] = linked_local.get("id") if linked_local else None
        payload["linked_local_order_id"] = linked_local.get("id") if linked_local else None
        payload["linked_purchase_id"] = purchase_linked_by_international.get(international_id)
    international_ids = {_canonical_order_link_id(row.id) for row in international_rows}
    linked_count = len(linked_ids.intersection(international_ids))
    return {
        "data": international_payloads,
        "meta": {
            "total": len(international_payloads),
            "linked": linked_count,
            "unlinked": len(international_payloads) - linked_count,
        },
    }


def _loyalty_settings_payload(row: Any) -> dict[str, Any]:
    """Expose the saved compatibility fields with their latest values."""

    payload = serialize_record(row)
    extra = getattr(row, "extra_data", None)
    if isinstance(extra, dict):
        for key, value in extra.items():
            payload[key] = _jsonable(value)
    return payload


@router.get("/api/loyalty/tiers")
async def api_loyalty_tiers(session: AsyncSession = Depends(get_session)):
    return {"data": await LoyaltyTierService.list_real_tiers(session)}


@router.get("/api/loyalty/settings")
@router.get("/loyalty/settings", include_in_schema=False)
async def api_loyalty_settings(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [_loyalty_settings_payload(row) for row in await _rows(session, "loyalty_settings", limit=50)]}


INVENTORY_OUT_MOVEMENT_TYPES = frozenset({"out", "remove", "decrease"})


def _inventory_reference_id(payload: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = payload.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return None


def _inventory_quantity(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _enrich_inventory_payload(
    payload: dict[str, Any],
    products: dict[str, dict[str, Any]],
    warehouses: dict[str, dict[str, Any]],
    *,
    movement: bool = False,
) -> dict[str, Any]:
    normalized = dict(payload)
    product_id = _inventory_reference_id(normalized, "product_id", "productId")
    warehouse_id = _inventory_reference_id(normalized, "warehouse_id", "warehouseId")
    if product_id:
        normalized["product_id"] = product_id
    if warehouse_id:
        normalized["warehouse_id"] = warehouse_id
    if product_id and product_id in products:
        normalized["product"] = products[product_id]
    if warehouse_id and warehouse_id in warehouses:
        normalized["warehouse"] = warehouses[warehouse_id]
    if movement:
        movement_type = str(normalized.get("movement_type") or normalized.get("type") or "adjustment").strip().lower()
        quantity = abs(_inventory_quantity(normalized.get("quantity")))
        normalized["movement_type"] = movement_type
        normalized["signed_quantity"] = -quantity if movement_type in INVENTORY_OUT_MOVEMENT_TYPES else quantity
    else:
        normalized["quantity"] = _inventory_quantity(normalized.get("quantity"))
        if normalized.get("min_quantity") in (None, ""):
            product = normalized.get("product") or {}
            normalized["min_quantity"] = _inventory_quantity(product.get("min_stock_quantity"), 5) or 5
    return normalized


async def _inventory_reference_maps(session: AsyncSession) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    product_rows = await _rows(session, "products", limit=5000)
    warehouse_rows = await _rows(session, "warehouses", limit=500)
    products = {
        str(row.id): serialize_record(row)
        for row in product_rows
    }
    warehouses = {
        str(row.id): serialize_record(row)
        for row in warehouse_rows
    }
    return products, warehouses


async def _canonical_inventory_payloads(
    session: AsyncSession,
    warehouse_id: str | None = None,
) -> list[dict[str, Any]]:
    """Build one inventory row per product from warehouse stock plus legacy stock.

    ``products.stock_quantity`` is the aggregate stock used by older records,
    while ``inventory_locations`` stores the warehouse split.  A product can
    therefore have both assigned and still-unassigned stock.  The projection
    keeps that remainder visible instead of silently dropping it.
    """
    product_rows = await _rows(session, "products", limit=5000)
    products, warehouses = await _inventory_reference_maps(session)
    location_payloads = [serialize_record(row) for row in await _rows(session, "inventory_locations", limit=5000)]
    if not location_payloads:
        location_payloads = [serialize_record(row) for row in await _rows(session, "inventory", limit=5000)]
    is_unassigned = warehouse_id == "unassigned"
    grouped: dict[str, list[dict[str, Any]]] = {}
    for payload in location_payloads:
        product_id = _inventory_reference_id(payload, "product_id", "productId")
        if not product_id:
            continue
        row_warehouse_id = _inventory_reference_id(payload, "warehouse_id", "warehouseId")
        if warehouse_id:
            if is_unassigned:
                if row_warehouse_id:
                    continue
            elif row_warehouse_id != warehouse_id:
                continue
        grouped.setdefault(product_id, []).append(payload)

    result: list[dict[str, Any]] = []
    for product_row in product_rows:
        product_id = str(product_row.id)
        product = products.get(product_id)
        if product is None:
            continue
        rows = grouped.get(product_id, [])
        all_rows = [
            payload
            for payload in location_payloads
            if _inventory_reference_id(payload, "product_id", "productId") == product_id
        ]
        assigned_rows = [
            payload
            for payload in all_rows
            if (
                _inventory_reference_id(payload, "warehouse_id", "warehouseId")
                in warehouses
            )
        ]
        assigned_quantity = sum(
            _inventory_quantity(row.get("quantity")) for row in assigned_rows
        )
        all_location_quantity = sum(
            _inventory_quantity(row.get("quantity")) for row in all_rows
        )
        aggregate_quantity = max(
            _inventory_quantity(product.get("stock_quantity")),
            all_location_quantity,
        )

        if warehouse_id:
            if is_unassigned:
                # The product column is the aggregate; subtract only stock
                # already assigned to a real warehouse.  This also keeps a
                # product with no location row visible as unassigned.
                quantity = max(aggregate_quantity - assigned_quantity, 0)
                if not all_rows and aggregate_quantity == 0:
                    continue
                source = rows[0] if rows else {}
                source_warehouse_id = None
                warehouse_label = "غير موزع"
            else:
                if not rows:
                    # A selected warehouse must contain an explicit product
                    # location; do not manufacture a zero-stock assignment.
                    continue
                quantity = sum(_inventory_quantity(row.get("quantity")) for row in rows)
                source = rows[0]
                source_warehouse_id = warehouse_id
                warehouse_label = None
        else:
            quantity = aggregate_quantity
            source = all_rows[0] if all_rows else {}
            assigned_warehouse_ids = list(dict.fromkeys(
                _inventory_reference_id(row, "warehouse_id", "warehouseId")
                for row in assigned_rows
            ))
            unassigned_quantity = max(aggregate_quantity - assigned_quantity, 0)
            if len(assigned_warehouse_ids) == 1 and unassigned_quantity == 0:
                source_warehouse_id = assigned_warehouse_ids[0]
                warehouse_label = None
            elif assigned_warehouse_ids:
                source_warehouse_id = None
                warehouse_label = "متعدد المستودعات" if unassigned_quantity == 0 else "متعدد المستودعات / غير موزع"
            else:
                source_warehouse_id = None
                warehouse_label = "غير موزع"
        payload = {
            "id": source.get("id") or f"product:{product_id}",
            "product_id": product_id,
            "warehouse_id": source_warehouse_id,
            "quantity": quantity,
            "min_quantity": product.get("min_stock_quantity") or 5,
            "product": product,
        }
        if source_warehouse_id and source_warehouse_id in warehouses:
            payload["warehouse"] = warehouses[source_warehouse_id]
        elif warehouse_label:
            # The frontend can now distinguish an unassigned product from a
            # missing API value without pretending it belongs to a warehouse.
            payload["warehouse"] = {"id": None, "name": warehouse_label}
            payload["warehouse_name"] = warehouse_label
        result.append(_enrich_inventory_payload(payload, products, warehouses))
    return result


async def _warehouse_summary_payloads(session: AsyncSession) -> list[dict[str, Any]]:
    """Add current stored-product counts to the warehouse listing response."""
    warehouse_rows = await _rows(session, "warehouses", limit=500)
    product_rows = await _rows(session, "products", limit=5000)
    location_rows = await _rows(session, "inventory_locations", limit=5000)
    if not location_rows:
        location_rows = await _rows(session, "inventory", limit=5000)

    warehouse_ids = {str(row.id) for row in warehouse_rows}
    summary: dict[str, dict[str, Any]] = {}
    product_locations: dict[str, list[dict[str, Any]]] = {}
    for row in location_rows:
        payload = serialize_record(row)
        warehouse_id = _inventory_reference_id(payload, "warehouse_id", "warehouseId")
        product_id = _inventory_reference_id(payload, "product_id", "productId")
        if not product_id:
            continue
        product_locations.setdefault(product_id, []).append(payload)
        if not warehouse_id or warehouse_id not in warehouse_ids:
            continue
        quantity = _inventory_quantity(payload.get("quantity"))
        warehouse_summary = summary.setdefault(
            warehouse_id,
            {"product_ids": set(), "total_quantity": 0},
        )
        # A linked product remains a warehouse product even when its current
        # quantity is zero.  The quantity and the relationship are separate
        # facts and must not be conflated in the summary.
        warehouse_summary["product_ids"].add(product_id)
        warehouse_summary["total_quantity"] += quantity

    unassigned_product_count = 0
    unassigned_quantity = 0
    for product in product_rows:
        product_id = str(product.id)
        locations = product_locations.get(product_id, [])
        assigned_quantity = sum(
            _inventory_quantity(payload.get("quantity"))
            for payload in locations
            if _inventory_reference_id(payload, "warehouse_id", "warehouseId")
            in warehouse_ids
        )
        location_quantity = sum(
            _inventory_quantity(payload.get("quantity")) for payload in locations
        )
        aggregate_quantity = max(
            _inventory_quantity(getattr(product, "stock_quantity", 0)),
            location_quantity,
        )
        quantity = max(aggregate_quantity - assigned_quantity, 0)
        if quantity > 0:
            unassigned_product_count += 1
            unassigned_quantity += quantity

    data = []
    for row in warehouse_rows:
        payload = serialize_record(row)
        warehouse_summary = summary.get(
            str(payload.get("id") or ""),
            {"product_ids": set(), "total_quantity": 0},
        )
        payload["product_count"] = len(warehouse_summary["product_ids"])
        payload["products_count"] = payload["product_count"]
        payload["total_quantity"] = int(warehouse_summary["total_quantity"])
        payload["unassigned_product_count"] = unassigned_product_count
        payload["unassigned_quantity"] = unassigned_quantity
        data.append(payload)
    return data


def _canonical_inventory_stock_counts(payloads: list[dict[str, Any]]) -> dict[str, int]:
    """Return dashboard stock counts from the same projection as inventory screens."""
    active_rows = [
        payload
        for payload in payloads
        if (payload.get("product") or {}).get("is_active", True) is not False
    ]
    quantities = [_inventory_quantity(payload.get("quantity")) for payload in active_rows]
    return {
        "out_of_stock": sum(1 for quantity in quantities if quantity <= 0),
        "low_stock": sum(1 for quantity in quantities if 0 < quantity <= 5),
    }


@router.get("/api/admin/inventory/warehouses")
async def api_inventory_warehouses(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, set(await roles_for(session, staff.id)), "inventory.view")
    # Keep the dropdown and the warehouses page on the same relationship-aware
    # response so neither view can report a different product count.
    return {"data": await _warehouse_summary_payloads(session)}


@router.get("/api/admin/inventory/products")
async def api_inventory_products(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, set(await roles_for(session, staff.id)), "inventory.view")
    return {"data": [serialize_record(row) for row in await _rows(session, "products", limit=500)]}


@router.get("/api/admin/inventory/locations")
async def api_inventory_locations(
    warehouse_id: str | None = Query(default=None, alias="warehouseId"),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    await require_staff_permission(session, staff.id, set(await roles_for(session, staff.id)), "inventory.view")
    return {"data": await _canonical_inventory_payloads(session, warehouse_id)}


@router.get("/api/admin/inventory/movements")
async def api_inventory_movements(
    warehouse_id: str | None = Query(default=None, alias="warehouseId"),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    await require_staff_permission(session, staff.id, set(await roles_for(session, staff.id)), "inventory.view")
    movement_payloads = [serialize_record(row) for row in await _rows(session, "inventory_movements", limit=500)]
    if warehouse_id:
        movement_payloads = [
            payload
            for payload in movement_payloads
            if _inventory_reference_id(payload, "warehouse_id", "warehouseId") == warehouse_id
        ]
    products, warehouses = await _inventory_reference_maps(session)
    return {
        "data": [
            _enrich_inventory_payload(payload, products, warehouses, movement=True)
            for payload in movement_payloads
        ]
    }


@router.post("/api/admin/inventory/movements", status_code=201)
async def api_create_inventory_movement(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    movement_type = str(body.get("movement_type") or body.get("type") or "in").strip().lower()
    if movement_type not in {"in", "out", "remove", "decrease", "adjustment", "assignment"}:
        raise HTTPException(status_code=422, detail="movement_type_invalid")
    permission = "inventory.adjust" if movement_type in {"adjustment", "assignment"} else "inventory.create"
    permissions = await effective_permissions(session, staff.id, set(await roles_for(session, staff.id)))
    if not {permission, "inventory.update"}.intersection(permissions):
        raise HTTPException(status_code=403, detail={"code": "staff_permission_denied", "permission": permission})
    warehouse_id = str(body.get("warehouse_id") or body.get("warehouseId") or "")
    if not warehouse_id:
        raise HTTPException(status_code=422, detail="warehouse_required")
    try:
        warehouse_uuid = uuid.UUID(warehouse_id)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="warehouse_invalid") from exc
    warehouse_model = MODEL_BY_TABLE["warehouses"]
    warehouse = await session.get(warehouse_model, warehouse_uuid)
    if warehouse is None or getattr(warehouse, "deleted_at", None) is not None:
        raise HTTPException(status_code=404, detail="warehouse_not_found")
    try:
        product_id = uuid.UUID(str(body.get("product_id") or body.get("productId")))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="product_required") from exc
    raw_quantity = body.get("quantity") or 0
    try:
        quantity = int(raw_quantity)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="quantity_invalid") from exc
    if isinstance(raw_quantity, bool) or isinstance(raw_quantity, float) and raw_quantity != quantity:
        raise HTTPException(status_code=422, detail="quantity_invalid")
    if quantity <= 0:
        raise HTTPException(status_code=422, detail="quantity_must_be_positive")
    product = await session.get(Product, product_id, with_for_update=True)
    if product is None or product.deleted_at is not None:
        raise HTTPException(status_code=404, detail="product_not_found")
    loc_model = MODEL_BY_TABLE["inventory_locations"]
    all_locations = await _rows(
        session,
        "inventory_locations",
        clauses=(loc_model.extra_data["product_id"].astext == str(product_id),),
        limit=5000,
    )
    aggregate_quantity_before = max(
        _inventory_quantity(getattr(product, "stock_quantity", 0)),
        sum(_inventory_quantity(dict(row.extra_data or {}).get("quantity")) for row in all_locations),
    )
    if movement_type == "assignment":
        assigned_quantity = sum(
            _inventory_quantity(dict(row.extra_data or {}).get("quantity"))
            for row in all_locations
            if _inventory_reference_id(
                serialize_record(row), "warehouse_id", "warehouseId"
            )
        )
        available_unassigned = max(
            aggregate_quantity_before - assigned_quantity,
            0,
        )
        if quantity > available_unassigned:
            raise HTTPException(status_code=409, detail="insufficient_unassigned_inventory")
    clauses = (loc_model.extra_data["warehouse_id"].astext == warehouse_id, loc_model.extra_data["product_id"].astext == str(product_id))
    locations = await _rows(session, "inventory_locations", clauses=clauses, limit=1)
    location = locations[0] if locations else loc_model(name=f"{warehouse_id}:{product_id}", status="active", is_active=True, extra_data={"warehouse_id": warehouse_id, "product_id": str(product_id), "quantity": 0})
    if not locations:
        session.add(location)
        await session.flush()
    extra = dict(location.extra_data or {})
    current = int(extra.get("quantity") or 0)
    delta = -quantity if movement_type in {"out", "remove", "decrease"} else quantity
    if current + delta < 0:
        raise HTTPException(status_code=409, detail="insufficient_inventory")
    extra["quantity"] = current + delta
    location.extra_data = extra
    if movement_type != "assignment":
        # Product.stock_quantity is the aggregate balance and may include a
        # legacy/unassigned remainder. Replacing it with the location sum
        # would silently discard that remainder after a warehouse movement.
        product.stock_quantity = max(aggregate_quantity_before + delta, 0)
    row = await _api_create(session, "inventory_movements", {
        "product_id": product_id,
        "quantity": quantity,
        "type": movement_type,
        "status": "completed",
        "notes": body.get("notes") or "",
        "warehouse_id": warehouse_id,
        "inventory_location_id": str(location.id),
    }, staff)
    await session.commit()
    return {"data": row}


@router.get("/api/catalog/admin/options/colors")
async def api_color_options(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "color_options", limit=500)]}


@router.post("/api/catalog/admin/options/colors", status_code=201)
async def api_create_color_option(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("color_options", request, session, staff)


@router.patch("/api/catalog/admin/options/colors/{record_id}")
async def api_update_color_option(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("color_options", request, session, staff, record_id, "update")


@router.delete("/api/catalog/admin/options/colors/{record_id}")
async def api_delete_color_option(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("color_options", request, session, staff, record_id, "delete")


@router.get("/api/catalog/admin/options/sizes")
async def api_size_options(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [_serialize_size_option(row) for row in await _rows(session, "size_options", limit=500)]}


def _size_option_values(raw: Any) -> list[str]:
    if isinstance(raw, str):
        values = raw.split(",")
    elif isinstance(raw, (list, tuple, set)):
        values = list(raw)
    else:
        values = []
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = str(value or "").strip()
        if cleaned and cleaned not in seen:
            result.append(cleaned)
            seen.add(cleaned)
    return result


def _normalize_size_option_body(body: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    values = dict(body)
    category = values.get("category_type") or values.get("category_id") or values.get("category")
    if category is not None:
        category = str(category).strip()
        if not category:
            raise HTTPException(status_code=422, detail={"code": "size_category_required", "message": "يجب اختيار فئة المقاسات"})
        values["category_type"] = category
        values.setdefault("name", category)
        values.setdefault("code", category)
    if "sizes" in values:
        sizes = _size_option_values(values.get("sizes"))
        if not sizes:
            raise HTTPException(status_code=422, detail={"code": "size_values_required", "message": "أدخل مقاسًا واحدًا على الأقل"})
        values["sizes"] = sizes
    elif not partial:
        raise HTTPException(status_code=422, detail={"code": "size_values_required", "message": "أدخل مقاسًا واحدًا على الأقل"})
    if not partial:
        values.setdefault("status", "active")
        values.setdefault("is_active", True)
    return values


def _serialize_size_option(row: Any) -> dict[str, Any]:
    payload = serialize_record(row)
    return _serialize_size_option_payload(payload)


def _serialize_size_option_payload(payload: dict[str, Any]) -> dict[str, Any]:
    payload = dict(payload)
    category = (
        payload.get("category_type")
        or payload.get("category_id")
        or payload.get("category")
        or payload.get("name")
        or payload.get("code")
        or ""
    )
    sizes = _size_option_values(
        payload.get("sizes")
        or payload.get("size_values")
        or payload.get("values")
        or payload.get("options")
    )
    payload["category_type"] = str(category).strip()
    payload["sizes"] = sizes
    return payload


@router.post("/api/catalog/admin/options/sizes", status_code=201)
async def api_create_size_option(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await _api_create(session, "size_options", _normalize_size_option_body(await request.json()), staff)
    await session.commit()
    return {"data": _serialize_size_option_payload(row)}


@router.patch("/api/catalog/admin/options/sizes/{record_id}")
async def api_update_size_option(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await _api_update(session, "size_options", record_id, _normalize_size_option_body(await request.json(), partial=True), staff)
    await session.commit()
    return {"data": _serialize_size_option_payload(row)}


@router.delete("/api/catalog/admin/options/sizes/{record_id}")
async def api_delete_size_option(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("size_options", request, session, staff, record_id, "delete")


@router.get("/api/catalog/admin/categories")
async def api_admin_list_categories(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "categories", limit=5000)]}


@router.get("/api/catalog/admin/brands")
async def api_admin_list_brands(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    data = []
    for brand in await _rows(session, "brands", limit=5000):
        row = serialize_record(brand)
        logo_url = public_brand_logo_url(row.get("logo_url") or row.get("logoUrl"))
        row["logo_url"] = logo_url
        row["logoUrl"] = logo_url
        data.append(row)
    return {"data": data}


@router.post("/api/catalog/admin/variant-skus")
async def api_admin_allocate_variant_skus(
    count: int = Query(1, ge=1, le=500),
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    await require_staff_permission(session, staff.id, roles, "products.create")
    codes = await session.scalars(text("SELECT next_product_variants_sku() FROM generate_series(1, :count)"), {"count": count})
    return {"data": codes.all()}


@router.get("/api/catalog/admin/products")
async def api_admin_list_products(staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, roles, "products.view")
    product_rows = await _rows(session, "products", limit=5000)
    # The inventory screen and the product screen must use one stock source.
    # Legacy data can contain a stale products.stock_quantity alongside a
    # current inventory_locations quantity. Reuse the canonical inventory
    # projection here so both admin views show the same number without
    # mutating production data during a read.
    canonical_inventory = await _canonical_inventory_payloads(session)
    inventory_quantity_by_product = {
        str(item.get("product_id")): _inventory_quantity(item.get("quantity"))
        for item in canonical_inventory
        if item.get("product_id")
    }
    data = []
    for row in product_rows:
        payload = serialize_record(row)
        product_id = str(payload.get("id") or "")
        if product_id in inventory_quantity_by_product:
            payload["stock_quantity"] = inventory_quantity_by_product[product_id]
        data.append(payload)
    return {"data": data}


@router.post("/api/catalog/admin/products/{product_id}/variants", status_code=201)
async def api_admin_create_product_variant(product_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, roles, "products.update")
    body = normalize_product_mutation_values(_normalize_catalog_mutation_input(await request.json()), partial=True)
    row = await _api_create(session, "product_variants", {**body, "product_id": product_id}, staff)
    await session.commit()
    return {"data": row}


@router.delete("/api/catalog/admin/variants/{variant_id}")
async def api_admin_delete_product_variant(variant_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, roles, "products.delete")
    return await _create_update_delete_resource("product_variants", request, session, staff, variant_id, "delete")


@router.get("/api/catalog/admin/currencies")
async def api_admin_list_currencies(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "currencies", limit=500)]}


@router.get("/api/admin/global-sites")
async def api_list_global_sites(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    rows = [serialize_record(row) for row in await _rows(session, "global_sites", limit=500)]
    return {"data": [_normalize_global_site_payload(row) for row in rows]}


@router.get("/api/admin/local-merchants")
async def api_list_local_merchants(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "local_merchants", limit=500)]}


@router.get("/api/admin/warehouses")
async def api_list_warehouses(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, set(await roles_for(session, staff.id)), "warehouses.view")
    return {"data": await _warehouse_summary_payloads(session)}


@router.get("/api/admin/couriers")
async def api_list_admin_couriers(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    courier_rows = await _rows(session, "couriers", limit=500)
    if not courier_rows:
        return {"data": []}
    assignment_model = MODEL_BY_TABLE["courier_assignments"]
    active_assignment_rows = list(
        (
            await session.execute(
                select(
                    assignment_model.id,
                    assignment_model.courier_id,
                    assignment_model.user_id,
                    assignment_model.extra_data,
                ).where(
                    assignment_model.deleted_at.is_(None),
                    assignment_model.status.in_(tuple(COURIER_ACTIVE_STATUSES)),
                )
            )
        ).all()
    )
    assignment_ids_by_key: dict[str, set[str]] = {}
    for assignment_id, courier_id, user_id, extra_data in active_assignment_rows:
        if isinstance(extra_data, dict) and extra_data.get("is_current") is False:
            continue
        for key in (courier_id, user_id):
            if key:
                assignment_ids_by_key.setdefault(str(key), set()).add(str(assignment_id))
    data = []
    for courier in courier_rows:
        payload = serialize_record(courier)
        status = str(payload.get("status") or "active").strip().lower()
        payload["is_active"] = bool(payload.get("is_active", status not in {"inactive", "disabled"}))
        courier_assignment_ids = set()
        for key in (courier.id, getattr(courier, "user_id", None)):
            if key:
                courier_assignment_ids.update(assignment_ids_by_key.get(str(key), set()))
        payload["active_assignments"] = len(courier_assignment_ids)
        payload["account_linked"] = bool(payload.get("user_id"))
        data.append(payload)
    return {"data": data}


@router.get("/api/suppliers")
async def api_list_suppliers(
    type: str | None = None,
    active: bool | None = None,
    user: User | None = Depends(optional_user),
    session: AsyncSession = Depends(get_session),
):
    roles = set(await roles_for(session, user.id)) if user else set()
    if roles.intersection({"admin", "manager", "finance", "logistics", "staff", "employee"}):
        rows = [serialize_record(row) for row in await _rows(session, "suppliers", limit=500)]
        return {"data": rows}
    requested_type = str(type or "").lower()
    if requested_type and requested_type not in {"merchant", "merchants", "partner", "partners"}:
        raise HTTPException(status_code=403, detail="public_supplier_scope_denied")
    storefront_model = MODEL_BY_TABLE["partner_storefronts"]
    product_model = MODEL_BY_TABLE["products"]
    count_result = await session.execute(
        select(product_model.partner_id, func.count(product_model.id))
        .where(*public_product_clauses(product_model))
        .group_by(product_model.partner_id)
    )
    product_counts = {
        partner_id: int(count or 0)
        for partner_id, count in count_result.all()
    }
    result = await session.execute(
        select(storefront_model)
        .where(storefront_model.deleted_at.is_(None), storefront_model.is_active.is_(True))
        .order_by(storefront_model.created_at.desc())
        .limit(500)
    )
    rows = []
    main_store_count = int(product_counts.get(None, 0) or 0)
    if main_store_count > 0 and active is not True:
        rows.append(public_main_storefront_response(products_count=main_store_count))
    for storefront in result.scalars():
        partner_values = [value for value in (storefront.partner_id, storefront.user_id) if value]
        products_count = sum(int(product_counts.get(value, 0) or 0) for value in partner_values)
        if products_count <= 0:
            continue
        rows.append(public_storefront_response(storefront, products_count=products_count))
    # A partner id without a real storefront record is not a customer-facing
    # store. Do not invent a UUID-based name for it in the public catalog.
    return {"data": rows}


@router.get("/api/marketing/coupons")
async def api_list_coupons(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "coupons", limit=500)]}


async def _record_content_interaction(session: AsyncSession, *, target: str, event: str, session_id: uuid.UUID, user_id: uuid.UUID | None = None, notification: bool = False) -> bool:
    day = "notification" if notification else datetime.now(timezone.utc).date().isoformat()
    record_id = uuid.uuid5(uuid.NAMESPACE_URL, f"luxury:{target}:{event}:{session_id}:{day}")
    model = MODEL_BY_TABLE["analytics_events"]
    statement = pg_insert(model).values(
        id=record_id, user_id=user_id, type=event, description=target,
        extra_data={"source": "notification" if notification else "website", "target_id": target},
    ).on_conflict_do_nothing(index_elements=[model.id]).returning(model.id)
    return (await session.execute(statement)).scalar_one_or_none() is not None


@router.post("/api/marketing/campaigns/{record_id}/interaction")
async def api_public_campaign_interaction(record_id: uuid.UUID, request: Request, session: AsyncSession = Depends(get_session)):
    body = await request.json()
    if not isinstance(body, dict) or body.get("event") not in {"opened", "clicked"}:
        raise HTTPException(422, "unsupported_campaign_event")
    session_id = _uuid(body.get("session_id"), "session_id")
    row = await session.get(MODEL_BY_TABLE["marketing_campaigns"], record_id)
    extra = dict(getattr(row, "extra_data", None) or {})
    now = datetime.now(timezone.utc)
    def within_schedule(value: Any, *, ending: bool) -> bool:
        if not value:
            return True
        try:
            instant = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=timezone.utc)
            return instant > now if ending else instant <= now
        except ValueError:
            return False
    if row is None or row.deleted_at is not None or row.status not in {"active", "published", "completed"} or extra.get("is_active") is False or not within_schedule(extra.get("starts_at") or extra.get("scheduled_at"), ending=False) or not within_schedule(extra.get("ends_at"), ending=True):
        raise HTTPException(404, "campaign_not_found")
    counted = await _record_content_interaction(session, target=str(record_id), event=f"campaign_{body['event']}", session_id=session_id)
    await session.commit()
    return {"counted": counted}


@router.post("/api/content/blog/{slug}/view")
async def api_blog_view(slug: str, request: Request, session: AsyncSession = Depends(get_session)):
    body = await request.json()
    session_id = _uuid(body.get("session_id") if isinstance(body, dict) else None, "session_id")
    row = next((item for item in await _blog_source_rows(session) if _blog_article_payload(item)["slug"] == slug and _blog_article_payload(item)["is_published"]), None)
    if row is None:
        raise HTTPException(404, "article_not_found")
    counted = await _record_content_interaction(session, target=str(row.id), event="blog_view", session_id=session_id)
    if counted:
        await session.refresh(row, with_for_update=True)
        row.extra_data = {**(row.extra_data or {}), "views_count": _blog_article_payload(row)["views_count"] + 1}
    views = _blog_article_payload(row)["views_count"]
    await session.commit()
    return {"counted": counted, "views_count": views}


@router.get("/api/marketing/campaigns/active")
async def api_public_active_campaigns(type: str | None = None, session: AsyncSession = Depends(get_session)):
    return await public_read_cache.get_or_set(
        cache_key("active-marketing-campaigns", campaign_type=type),
        lambda: _api_public_active_campaigns_uncached(type, session),
    )


async def _api_public_active_campaigns_uncached(type: str | None, session: AsyncSession) -> dict[str, Any]:
    model = MODEL_BY_TABLE["marketing_campaigns"]
    now_text = datetime.now(timezone.utc).isoformat()
    clauses = [
        model.deleted_at.is_(None),
        model.status.in_(("active", "published", "completed")),
    ]
    if type:
        clauses.append(or_(model.extra_data["campaign_type"].astext == type, model.extra_data["type"].astext == type))
    result = await session.execute(select(model).where(*clauses).order_by(model.created_at.desc()).limit(50))
    rows = []
    for row in result.scalars():
        extra = dict(row.extra_data or {})
        if extra.get("is_active") is False:
            continue
        starts_at = extra.get("starts_at") or extra.get("scheduled_at")
        ends_at = extra.get("ends_at")
        if starts_at and str(starts_at) > now_text:
            continue
        if ends_at and str(ends_at) < now_text:
            continue
        rows.append({
            **{key: extra[key] for key in ("title_en", "subtitle", "subtitle_en", "content_en", "coupon_code", "coupon_description", "coupon_description_en", "image_url", "link_url", "link_text", "link_text_en", "display_frequency", "display_duration", "priority", "bg_color", "text_color", "accent_color") if key in extra},
            "id": str(row.id),
            "campaign_type": extra.get("campaign_type") or extra.get("type") or "promo_notification",
            "title": row.title,
            "content": row.message,
            "message": row.message,
            "is_active": True,
            "starts_at": starts_at,
            "ends_at": ends_at,
            "settings": extra.get("settings") or {},
            "metrics": extra.get("metrics") or {},
        })
    return {"data": rows}


@router.get("/api/marketing/campaigns")
async def api_list_campaigns(
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return {"data": await CampaignService().list(session, roles=roles, limit=500)}


@router.get("/api/finance/employee-payments")
async def api_list_employee_payments(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "employee_payments", limit=500)]}


def _general_expense_payload(value: Any) -> dict[str, Any]:
    payload = serialize_record(value) if hasattr(value, "__table__") else dict(value or {})
    category = str(
        payload.get("expense_category")
        or payload.get("category")
        or payload.get("type")
        or "other"
    ).strip()[:64] or "other"
    payload["expense_category"] = category
    payload.setdefault("currency_code", "YER")
    payload.setdefault(
        "expense_date",
        payload.get("created_at") or datetime.now(timezone.utc).isoformat(),
    )
    payload.setdefault("description", "")
    payload["is_recurring"] = bool(payload.get("is_recurring", False))
    if not payload.get("voucher_number"):
        payload["voucher_number"] = f"EXP-{str(payload.get('id') or uuid.uuid4())[:8].upper()}"
    return payload


@router.get("/api/finance/expenses")
async def api_list_expenses(
    category: str | None = Query(None),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    model = MODEL_BY_TABLE["general_expenses"]
    statement = select(model).where(model.deleted_at.is_(None)).order_by(model.created_at.desc()).limit(500)
    normalized_category = str(category or "").strip()
    if normalized_category and "type" in model.__table__.c:
        statement = statement.where(
            or_(
                model.type == normalized_category,
                model.extra_data["expense_category"].astext == normalized_category,
            )
        )
    result = await session.execute(statement)
    return {"data": [_general_expense_payload(row) for row in result.scalars()]}


def _financial_voucher_payload(value: Any) -> dict[str, Any]:
    payload = serialize_record(value) if hasattr(value, "__table__") else dict(value or {})
    extra_data = payload.get("extra_data")
    if isinstance(extra_data, dict):
        payload = {**extra_data, **payload}
    raw_type = str(payload.get("voucher_type") or payload.get("type") or "receipt").strip().lower()
    voucher_type = raw_type if raw_type in {"receipt", "payment"} else "receipt"
    payload["voucher_type"] = voucher_type
    payload["type"] = voucher_type
    payload.setdefault("currency_code", "YER")
    payload.setdefault("issued_date", payload.get("created_at") or datetime.now(timezone.utc).isoformat())
    if not payload.get("voucher_number"):
        prefix = "RV" if voucher_type == "receipt" else "PV"
        date_part = str(payload.get("issued_date") or datetime.now(timezone.utc).isoformat())[:10].replace("-", "")
        payload["voucher_number"] = f"{prefix}-{date_part}-{str(payload.get('id') or uuid.uuid4())[:8].upper()}"
    return payload


async def _partner_payment_payloads(session: AsyncSession, rows: list[Any]) -> list[dict[str, Any]]:
    profile_names: dict[uuid.UUID, str] = {}
    partner_ids = {row.partner_id for row in rows if row.partner_id}
    if partner_ids:
        result = await session.execute(select(Profile.user_id, Profile.full_name).where(
            Profile.user_id.in_(partner_ids), Profile.deleted_at.is_(None),
        ))
        profile_names = dict(result.all())
    payments = []
    for row in rows:
        item = serialize_record(row)
        extra = row.extra_data or {}
        for field in ("partner_name", "currency_code", "payment_date", "payment_method", "description", "orders_settled", "voucher_number"):
            if item.get(field) in (None, "") and field in extra:
                item[field] = extra[field]
        item["partner_name"] = _first_text(item.get("partner_name"), profile_names.get(row.partner_id), default="التاجر")
        item["currency_code"] = item.get("currency_code") or "YER"
        item["payment_date"] = item.get("payment_date") or item.get("created_at")
        payments.append(item)
    return payments


async def _partner_settlement_vouchers(
    session: AsyncSession, *, payment_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    model = MODEL_BY_TABLE["partner_payments"]
    settlements = model.extra_data["orders_settled"].astext
    clauses = (model.status.in_(("paid", "confirmed", "approved", "completed")),
               settlements.is_not(None), settlements != "[]")
    if payment_id is not None:
        clauses += (model.id == payment_id,)
    rows = await _rows(session, "partner_payments", clauses=clauses, limit=1 if payment_id else 500)
    vouchers = []
    for payment in await _partner_payment_payloads(session, rows):
        if payment.get("voucher_id"):
            continue  # An issued document is stored in financial_vouchers.
        order_ids = payment.get("orders_settled")
        number = payment.get("voucher_number")
        if not isinstance(order_ids, list) or not order_ids or not number or not payment.get("partner_id"):
            continue
        vouchers.append(_financial_voucher_payload({
            "id": payment["id"],
            "voucher_type": "payment",
            "voucher_number": number,
            "reference_type": "partner_payment",
            "reference_id": payment["id"],
            "partner_id": payment["partner_id"],
            "amount": payment["amount"],
            "currency_code": payment["currency_code"],
            "beneficiary_name": payment["partner_name"],
            "payment_method": payment.get("payment_method"),
            "description": _first_text(payment.get("description"), default="تصفية مستحقات التاجر"),
            "notes": payment.get("notes"),
            "issued_date": payment["payment_date"],
            "created_at": payment["created_at"],
        }))
    return vouchers


@router.get("/api/finance/vouchers")
async def api_list_vouchers(
    voucher_type: str | None = Query(None, alias="type"),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    await require_staff_permission(session, staff.id, set(await roles_for(session, staff.id)), "vouchers.view")
    normalized_type = str(voucher_type or "").strip().lower()
    if normalized_type and normalized_type not in {"receipt", "payment"}:
        raise HTTPException(status_code=422, detail="invalid_voucher_type")
    model = MODEL_BY_TABLE["financial_vouchers"]
    clauses = ()
    if normalized_type:
        clauses = (
            or_(
                model.type == normalized_type,
                model.extra_data["voucher_type"].astext == normalized_type,
            ),
        )
    rows = await _rows(session, "financial_vouchers", clauses=clauses, limit=500)
    vouchers = [_financial_voucher_payload(row) for row in rows]
    if normalized_type != "receipt":
        issued_numbers = {row["voucher_number"] for row in vouchers if row["voucher_type"] == "payment"}
        vouchers.extend(row for row in await _partner_settlement_vouchers(session)
                        if row["voucher_number"] not in issued_numbers)
        vouchers.sort(key=lambda row: row.get("created_at") or "", reverse=True)
    return {"data": vouchers[:500]}


def _voucher_email_candidate(*values: Any) -> str:
    for value in values:
        candidate = str(value or "").strip()
        if candidate and re.fullmatch(r"[^@\s\r\n]+@[^@\s\r\n]+\.[^@\s\r\n]+", candidate):
            return candidate
    return ""


def _voucher_phone_candidates(*values: Any) -> tuple[str, ...]:
    candidates: list[str] = []
    for value in values:
        raw = str(value or "").strip()
        if not raw:
            continue
        compact = re.sub(r"[\s\-().]", "", raw)
        digits = compact[1:] if compact.startswith("+") else compact
        if not digits.isdigit() or not 8 <= len(digits) <= 15:
            continue
        for item in (raw, compact, digits, f"+{digits}"):
            if item and item not in candidates:
                candidates.append(item)
        if digits.startswith("967") and len(digits) == 12:
            local = digits[3:]
            for item in (local, f"+967{local}"):
                if item not in candidates:
                    candidates.append(item)
    return tuple(candidates)


async def _resolve_financial_voucher_recipient(
    session: AsyncSession,
    payload: dict[str, Any],
    *, settlement_partner_id: uuid.UUID | None = None,
) -> tuple[uuid.UUID | None, str, str]:
    if settlement_partner_id is not None:
        recipient = (await session.execute(select(User, Profile).outerjoin(
            Profile, and_(Profile.user_id == User.id, Profile.deleted_at.is_(None)),
        ).where(User.id == settlement_partner_id, User.is_active.is_(True), User.deleted_at.is_(None)))).first()
        if recipient is None:
            return None, "", ""
        user, profile = recipient
        return user.id, _voucher_email_candidate(user.email, getattr(profile, "email", None)), getattr(profile, "phone", "") or ""
    extra = payload.get("extra_data") if isinstance(payload.get("extra_data"), dict) else {}
    email = _voucher_email_candidate(
        payload.get("beneficiary_email"),
        extra.get("beneficiary_email"),
        payload.get("email"),
        extra.get("email"),
        payload.get("beneficiary_name"),
    )
    phone_values = _voucher_phone_candidates(
        payload.get("beneficiary_phone"),
        extra.get("beneficiary_phone"),
        payload.get("phone"),
        extra.get("phone"),
    )
    recipient_user: User | None = None
    recipient_profile: Profile | None = None
    if phone_values:
        result = await session.execute(
            select(User, Profile)
            .join(Profile, Profile.user_id == User.id)
            .where(
                User.is_active.is_(True),
                User.deleted_at.is_(None),
                Profile.deleted_at.is_(None),
                Profile.phone.in_(phone_values),
            )
            .limit(1)
        )
        match = result.first()
        if match:
            recipient_user, recipient_profile = match
    if recipient_user is None and email:
        result = await session.execute(
            select(User, Profile)
            .outerjoin(Profile, Profile.user_id == User.id)
            .where(
                User.is_active.is_(True),
                User.deleted_at.is_(None),
                or_(
                    func.lower(User.email) == email.lower(),
                    func.lower(Profile.email) == email.lower(),
                ),
            )
            .limit(1)
        )
        match = result.first()
        if match:
            recipient_user, recipient_profile = match
    if recipient_user is None:
        beneficiary_name = _first_text(payload.get("beneficiary_name"), extra.get("beneficiary_name"))
        if beneficiary_name:
            result = await session.execute(
                select(User, Profile)
                .join(Profile, Profile.user_id == User.id)
                .where(
                    User.is_active.is_(True),
                    User.deleted_at.is_(None),
                    Profile.deleted_at.is_(None),
                    func.lower(Profile.full_name) == beneficiary_name.lower(),
                )
                .limit(1)
            )
            match = result.first()
            if match:
                recipient_user, recipient_profile = match

    resolved_email = _voucher_email_candidate(
        email,
        getattr(recipient_user, "email", None),
        getattr(recipient_profile, "email", None),
    )
    resolved_phone = _first_text(
        payload.get("beneficiary_phone"),
        extra.get("beneficiary_phone"),
        payload.get("phone"),
        extra.get("phone"),
        getattr(recipient_profile, "phone", None),
    )
    return getattr(recipient_user, "id", None), resolved_email, resolved_phone


def _financial_voucher_delivery_message(payload: dict[str, Any]) -> str:
    voucher_type = str(payload.get("voucher_type") or payload.get("type") or "receipt").strip().lower()
    voucher_label = "سند قبض" if voucher_type == "receipt" else "سند صرف"
    payment_labels = {
        "cash": "نقداً",
        "bank_transfer": "تحويل بنكي",
        "wallet": "محفظة إلكترونية",
        "check": "شيك",
    }
    try:
        amount = f"{Decimal(str(payload.get('amount') or 0)):,.2f}"
    except (ArithmeticError, TypeError, ValueError):
        amount = "0.00"
    issued = _first_text(payload.get("issued_date"), payload.get("created_at"), default="-")
    try:
        issued = datetime.fromisoformat(issued.replace("Z", "+00:00")).strftime("%Y-%m-%d")
    except (AttributeError, TypeError, ValueError):
        issued = issued[:10]
    beneficiary = _first_text(payload.get("beneficiary_name"), default="عميلنا الكريم")
    voucher_number = _first_text(payload.get("voucher_number"), default="-")
    payment_method = payment_labels.get(
        str(payload.get("payment_method") or "cash").strip().lower(),
        _first_text(payload.get("payment_method"), default="غير محددة"),
    )
    description = _first_text(payload.get("description"))
    details = f"\nالبيان: {description}" if description else ""
    return (
        f"مرحباً {beneficiary}،\n\n"
        f"تم إصدار {voucher_label} رقم {voucher_number}.\n"
        f"المبلغ: {amount} {payload.get('currency_code') or 'YER'}\n"
        f"طريقة الدفع: {payment_method}\n"
        f"تاريخ الإصدار: {issued}{details}\n\n"
        "هذه رسالة آلية من رفاهية التسوق."
    )


def _voucher_delivery_override(body: Any, channel: str) -> str:
    """Validate an optional contact supplied for a one-off voucher delivery.

    Older vouchers may not contain a contact even though the voucher itself is
    valid.  The delivery action can therefore supply the missing contact while
    retaining the normal recipient lookup as the first choice.
    """
    if not isinstance(body, dict):
        return ""
    if channel == "email":
        raw_value = body.get("recipient_email") or body.get("email")
        if raw_value in (None, ""):
            return ""
        value = str(raw_value).strip()
        candidate = _voucher_email_candidate(value)
        if not candidate:
            raise HTTPException(status_code=422, detail="voucher_recipient_email_invalid")
        return candidate

    raw_value = body.get("recipient_phone") or body.get("phone")
    if raw_value in (None, ""):
        return ""
    value = str(raw_value).strip()
    candidates = _voucher_phone_candidates(value)
    if not candidates:
        raise HTTPException(status_code=422, detail="voucher_recipient_phone_invalid")
    return next((candidate for candidate in candidates if not re.search(r"[\s\-().]", candidate)), candidates[0])


async def _queue_financial_voucher_delivery(
    voucher_id: uuid.UUID,
    channel: str,
    staff: User,
    session: AsyncSession,
    delivery_override: str = "",
) -> dict[str, Any]:
    voucher_model = MODEL_BY_TABLE["financial_vouchers"]
    row = await session.get(voucher_model, voucher_id)
    settlement_partner_id = None
    if row is not None and getattr(row, "deleted_at", None) is None:
        payload = _financial_voucher_payload(row)
    else:
        vouchers = await _partner_settlement_vouchers(session, payment_id=voucher_id)
        if not vouchers:
            raise HTTPException(status_code=404, detail="voucher_not_found")
        payload = vouchers[0]
        settlement_partner_id = _uuid(payload["partner_id"], "partner_id")
    recipient_user_id, recipient_email, recipient_phone = await _resolve_financial_voucher_recipient(
        session, payload, settlement_partner_id=settlement_partner_id,
    )
    if channel == "email" and delivery_override:
        recipient_email = delivery_override
    if channel == "whatsapp" and delivery_override:
        recipient_phone = delivery_override
    if channel == "email" and not recipient_email:
        raise HTTPException(status_code=422, detail="voucher_recipient_email_required")
    if channel == "whatsapp" and not recipient_phone:
        raise HTTPException(status_code=422, detail="voucher_recipient_phone_required")

    target = recipient_email.lower() if channel == "email" else re.sub(r"\s+", "", recipient_phone)
    dedupe_key = f"financial-voucher:{voucher_id}:{channel}:{target}"
    outbox_table = "email_outbox" if channel == "email" else "whatsapp_outbox"
    outbox_model = MODEL_BY_TABLE[outbox_table]
    existing = (
        await session.execute(
            select(outbox_model)
            .where(
                outbox_model.extra_data["dedupe_key"].astext == dedupe_key,
                outbox_model.deleted_at.is_(None),
            )
            .order_by(outbox_model.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    active_statuses = {"pending", "queued", "processing", "failed_retryable", "provider_accepted", "sent", "delivered"}
    if existing is not None and str(getattr(existing, "status", "")).lower() in active_statuses:
        return {"queued": True, "duplicate": True, "channel": channel, "status": existing.status}

    owner_id = recipient_user_id or staff.id
    voucher_label = "سند قبض" if payload.get("voucher_type") == "receipt" else "سند صرف"
    values: dict[str, Any] = {
        "user_id": owner_id,
        "title": f"{voucher_label} رقم {_first_text(payload.get('voucher_number'), default='-')}",
        "status": "queued",
        "message": _financial_voucher_delivery_message(payload),
        "extra_data": {
            "category": "finance",
            "consent_required": False,
            "dedupe_key": dedupe_key,
            "template": "financial_voucher",
            "voucher_id": str(voucher_id),
            "voucher_number": payload.get("voucher_number"),
            "channel": channel,
        },
    }
    values["email" if channel == "email" else "phone"] = recipient_email if channel == "email" else recipient_phone
    if delivery_override:
        current_extra_data = getattr(row, "extra_data", None)
        if not isinstance(current_extra_data, dict):
            current_extra_data = {}
        contact_key = "beneficiary_email" if channel == "email" else "beneficiary_phone"
        row.extra_data = {**current_extra_data, contact_key: delivery_override}
    session.add(outbox_model(**values))
    await session.commit()
    return {"queued": True, "duplicate": False, "channel": channel, "status": "queued"}


@router.post("/api/finance/vouchers/{voucher_id}/email", status_code=202)
async def api_email_financial_voucher(
    voucher_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    try:
        body = await request.json()
    except ValueError:
        body = {}
    delivery_override = _voucher_delivery_override(body, "email")
    return await _queue_financial_voucher_delivery(voucher_id, "email", staff, session, delivery_override)


@router.post("/api/finance/vouchers/{voucher_id}/whatsapp", status_code=202)
async def api_whatsapp_financial_voucher(
    voucher_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    try:
        body = await request.json()
    except ValueError:
        body = {}
    delivery_override = _voucher_delivery_override(body, "whatsapp")
    return await _queue_financial_voucher_delivery(voucher_id, "whatsapp", staff, session, delivery_override)


@router.get("/support/tickets")
async def api_list_support_tickets(
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return {"data": await SupportWorkflowService().list(session, user=staff, roles=roles, limit=500)}


@router.post("/api/operations/operational/alerts/generate")
async def api_post_operational_alerts_generate(staff: User = Depends(require_staff)):
    return {"data": []}


@router.get("/api/operations/shipping/carriers")
async def api_list_shipping_carriers(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "shipping_carriers", limit=500)]}


@router.get("/api/operations/shipping/stages")
async def api_list_shipping_stages(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "shipping_stages", limit=500)]}


@router.get("/api/notifications/admin/recipients")
async def api_admin_notification_recipients(target: str = "all", staff: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    normalized = target.strip().lower()
    statement = (
        select(User, Profile)
        .outerjoin(Profile, Profile.user_id == User.id)
        .where(User.is_active.is_(True), User.deleted_at.is_(None))
        .limit(500)
    )
    rows = None
    role_map: dict[uuid.UUID, set[str]] = {}
    if normalized in {"customers", "customer", "with_orders"}:
        # Customer accounts created through the current flow have a customer
        # row in user_roles. Older/imported accounts can instead keep the role
        # in profile fields, so resolve both representations consistently.
        result = await session.execute(statement)
        rows = result.all()
        user_ids = [user_row.id for user_row, _ in rows]
        if user_ids:
            role_result = await session.execute(
                select(UserRole.user_id, UserRole.role).where(UserRole.user_id.in_(user_ids))
            )
            for user_id, role in role_result.all():
                normalized_role = _canonical_role(role)
                if normalized_role:
                    role_map.setdefault(user_id, set()).add(normalized_role)
        rows = [
            (user_row, profile_row)
            for user_row, profile_row in rows
            if _notification_recipient_is_customer(profile_row, role_map.get(user_row.id, set()))
        ]
    elif normalized in {"admins", "admin", "staff"}:
        statement = statement.where(
            User.id.in_(select(UserRole.user_id).where(UserRole.role.in_(("admin", "manager", "staff", "employee"))))
        )
    if rows is None:
        rows = (await session.execute(statement)).all()
    return {
        "data": [
            {
                "id": str(user_row.id),
                "user_id": str(user_row.id),
                "email": user_row.email,
                "phone": getattr(profile_row, "phone", None) if profile_row is not None else None,
                "full_name": getattr(profile_row, "full_name", None) if profile_row is not None else None,
            }
            for user_row, profile_row in rows
        ]
    }


def _marketer_payload(value: Any) -> dict[str, Any]:
    item = serialize_record(value) if hasattr(value, "__table__") else dict(value or {})
    extra = dict(getattr(value, "extra_data", None) or {}) if hasattr(value, "__table__") else dict(item.get("extra_data") or {})
    return {
        **item,
        "email": extra.get("email") or item.get("email") or "",
        "referral_code": extra.get("referral_code") or item.get("referral_code") or item.get("code") or "",
        "commission_rate": float(extra.get("commission_rate") or item.get("commission_rate") or 0),
        "total_sales": float(extra.get("total_sales") or item.get("total_sales") or 0),
        "total_commission": float(extra.get("total_commission") or item.get("total_commission") or 0),
        "pending_commission": float(extra.get("pending_commission") or item.get("pending_commission") or 0),
        "is_active": bool(extra.get("is_active", item.get("is_active", item.get("status") != "inactive"))),
        "notes": extra.get("notes") or item.get("notes") or "",
    }


def _normalize_marketer_body(body: Any, *, for_create: bool = False) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="marketer_payload_required")
    values = dict(body)
    name = _first_text(values.get("name"), values.get("full_name"))
    if for_create or "name" in values or "full_name" in values:
        if not name or len(name) < 2:
            raise HTTPException(status_code=422, detail="marketer_name_required")
        values["name"] = name
        values.pop("full_name", None)
    raw_user_id = values.get("user_id") or values.get("userId")
    if raw_user_id is not None:
        values["user_id"] = _uuid(raw_user_id, "user_id")
        values.pop("userId", None)
    elif for_create:
        raise HTTPException(status_code=422, detail="marketer_user_required")
    if for_create:
        values.setdefault("status", "active")
        if not _first_text(values.get("referral_code"), values.get("referralCode")):
            values["referral_code"] = f"MKT-{uuid.uuid4().hex[:10].upper()}"
    if "referralCode" in values and "referral_code" not in values:
        values["referral_code"] = values.pop("referralCode")
    if "commission_rate" in values or "commissionRate" in values:
        raw_rate = values.get("commission_rate", values.get("commissionRate"))
        try:
            rate = float(raw_rate)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="invalid_commission_rate") from exc
        if not 0 <= rate <= 100:
            raise HTTPException(status_code=422, detail="invalid_commission_rate")
        values["commission_rate"] = rate
        values.pop("commissionRate", None)
    if "is_active" in values:
        values["status"] = "active" if bool(values["is_active"]) else "inactive"
    return values


async def _resolve_marketer_user_reference(session: AsyncSession, body: Any) -> Any:
    """Allow the admin form to identify a registered account by email."""
    if not isinstance(body, dict):
        return body
    raw_user_id = body.get("user_id") or body.get("userId")
    candidates = (raw_user_id, body.get("email"))
    if raw_user_id not in (None, ""):
        try:
            uuid.UUID(str(raw_user_id))
            return body
        except (TypeError, ValueError):
            pass
    for candidate in candidates:
        email = _first_text(candidate)
        if not email or "@" not in email:
            continue
        result = await session.execute(
            select(User.id)
            .where(func.lower(User.email) == email.lower(), User.deleted_at.is_(None))
            .limit(1)
        )
        resolved_user_id = result.scalar_one_or_none()
        if resolved_user_id is not None:
            values = dict(body)
            values["user_id"] = resolved_user_id
            values.pop("userId", None)
            return values
    return body


@router.get("/api/marketing/marketers")
async def api_marketers(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    marketers = await _rows(session, "marketers", limit=500)
    totals = await marketer_commission_totals(session, [row.user_id for row in marketers if row.user_id])
    data = []
    for row in marketers:
        profile = _marketer_payload(row)
        if (balance := totals.get(row.user_id)) is not None:
            profile.update(
                total_sales=float(balance.total_sales),
                total_commission=float(balance.total_commission),
                pending_commission=float(balance.pending_commission),
            )
        data.append(profile)
    return {"data": data}


@router.get("/api/communication/referral/me")
async def api_my_referral(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["marketers"]
    row = await session.scalar(
        select(model)
        .where(model.user_id == user.id, model.deleted_at.is_(None), model.status == "active")
        .order_by(model.created_at.desc())
        .limit(1)
    )
    if row is None:
        return {"data": None}
    profile = _marketer_payload(row)
    referral_code = profile["referral_code"]
    if not referral_code:
        public_code = MODEL_BY_TABLE["public_marketer_codes"]
        referral_code = await session.scalar(
            select(public_code.code)
            .where(
                public_code.user_id == user.id,
                public_code.deleted_at.is_(None),
                public_code.status == "active",
                public_code.is_active.is_(True),
            )
            .order_by(public_code.created_at.desc())
            .limit(1)
        )
    balance = (await marketer_commission_totals(session, [user.id])).get(user.id)
    return {
        "data": {
            "referral_code": referral_code or "",
            "total_sales": balance.purchase_count if balance is not None else profile["total_sales"],
            "total_commission": float(balance.total_commission) if balance is not None else profile["total_commission"],
        }
    }


@router.get("/api/marketing/marketers/by-code/{code}")
async def api_marketer_by_referral_code(code: str, session: AsyncSession = Depends(get_session)):
    marketer = await active_marketer_for_code(session, code)
    if marketer is None:
        return {"data": None}
    return {"data": {"id": str(marketer.id), "name": marketer.name}}


@router.get("/api/marketing/users/options")
async def api_marketer_user_options(
    current_id: uuid.UUID | None = Query(None),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    """Return active login accounts for the marketer selector.

    The dashboard should never require staff to know or type an internal UUID.
    Keep the current marketer available while editing, but hide accounts that
    are already assigned to another active marketer.
    """
    marketer_model = MODEL_BY_TABLE["marketers"]
    assigned_ids = select(marketer_model.user_id).where(
        marketer_model.deleted_at.is_(None),
        marketer_model.user_id.is_not(None),
    )
    filters = [User.deleted_at.is_(None), User.is_active.is_(True)]
    if current_id is None:
        filters.append(User.id.not_in(assigned_ids))
    else:
        filters.append(or_(User.id.not_in(assigned_ids), User.id == current_id))
    rows = (
        await session.execute(
            select(User, Profile)
            .outerjoin(Profile, Profile.user_id == User.id)
            .where(*filters)
            .order_by(Profile.full_name.asc().nullslast(), User.email.asc())
            .limit(1000)
        )
    ).all()
    return {
        "data": [
            {
                "id": str(user.id),
                "user_id": str(user.id),
                "email": user.email,
                "full_name": getattr(profile, "full_name", None) or user.email,
                "phone": getattr(profile, "phone", None),
            }
            for user, profile in rows
        ]
    }


def _marketer_commission_payload(value: Any, marketers_by_user: dict[str, dict[str, Any]]) -> dict[str, Any]:
    item = serialize_record(value)
    extra = dict(getattr(value, "extra_data", {}) or {})
    marketer = marketers_by_user.get(str(item.get("user_id") or ""))
    return {
        **item,
        "marketer_id": marketer.get("id") if marketer else item.get("user_id"),
        "order_amount": float(extra.get("order_amount") or 0),
        "commission_rate": float(extra.get("commission_rate") or 0),
        "commission_amount": float(item.get("amount") or 0),
        "paid_at": extra.get("paid_at"),
        "marketer": {
            "name": marketer.get("name") or "مسوق",
            "phone": marketer.get("phone"),
            "email": marketer.get("email"),
        } if marketer else None,
    }


@router.get("/api/marketing/commissions")
async def api_marketer_commissions(
    marketer_id: uuid.UUID | None = Query(None, alias="marketerId"),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    marketer_model = MODEL_BY_TABLE["marketers"]
    marketers_by_user = {
        str(marketer.user_id): _marketer_payload(marketer)
        for marketer in list((await session.execute(select(marketer_model).where(marketer_model.deleted_at.is_(None)))).scalars())
    }
    clauses = ()
    if marketer_id is not None:
        marketer = await session.get(marketer_model, marketer_id)
        if marketer is None or marketer.deleted_at is not None:
            return {"data": []}
        clauses = (MODEL_BY_TABLE["marketer_commissions"].user_id == marketer.user_id,)
    data = [_marketer_commission_payload(row, marketers_by_user) for row in await _rows(session, "marketer_commissions", clauses=clauses, limit=500)]
    return {"data": data}


@router.get("/api/finance/orders")
async def api_finance_orders(
    date_from: str | None = Query(None, alias="dateFrom"),
    date_to: str | None = Query(None, alias="dateTo"),
    ascending: bool = Query(False),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    # The finance screen sends the selected period to this endpoint.  The
    # previous implementation ignored those query parameters, so its cards,
    # chart, and exported rows could describe a different period than the
    # accounting summary.
    start_dt, end_dt = _date_range(date_from, date_to)
    order_model = MODEL_BY_TABLE["orders"]
    clauses = tuple(
        clause
        for clause in (
            order_model.created_at >= start_dt if start_dt else None,
            order_model.created_at <= end_dt if end_dt else None,
        )
        if clause is not None
    )
    rows = await _rows(
        session,
        "orders",
        clauses=clauses,
        order_desc=not ascending,
        limit=500,
    )
    return {"data": await _serialize_orders_with_financials(session, rows)}


@router.get("/api/finance/partner-settlements")
@router.get("/api/finance/partner-settlements/pending")
async def api_partner_settlements(
    request: Request,
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    """Return raw settlements for reports and partner groups for the payment form.

    The accounting payment screen settles all outstanding rows for one partner
    at a time.  Returning the raw rows from the ``/pending`` endpoint made the
    partner selector empty because that screen consumes the grouped camelCase
    contract.  Keep the reporting endpoint backward-compatible and make the
    pending endpoint deterministic, filtered, and safe to settle in one action.
    """
    roles = set(await roles_for(session, staff.id))
    permissions = await effective_permissions(session, staff.id, roles)
    if permissions.isdisjoint({"finance.view", "accounting.view"}):
        raise HTTPException(status_code=403, detail="staff_permission_denied")

    is_pending = request.url.path.rstrip("/").endswith("/pending")
    settlement_model = MODEL_BY_TABLE["partner_settlements"]
    clauses = (
        (settlement_model.status.in_(("pending", "unpaid")),)
        if is_pending
        else ()
    )
    rows = await _rows(session, "partner_settlements", clauses=clauses, limit=500)
    serialized = [serialize_record(row) for row in rows]
    if not is_pending:
        return {"data": serialized}

    # Resolve a display name even for old settlements that predate the stored
    # partner_name extra field.  partner_id is normally the partner user id,
    # but legacy data can point at a storefront/profile record.
    partner_names: dict[str, str] = {}
    for table in ("partner_storefronts", "partner_profiles", "partner_applications"):
        for partner_row in await _rows(session, table, limit=1000):
            partner_item = serialize_record(partner_row)
            name = _first_text(
                partner_item.get("name"),
                partner_item.get("full_name"),
                partner_item.get("store_name"),
                partner_item.get("email"),
                default="شريك",
            )
            for key in (partner_item.get("id"), partner_item.get("user_id"), partner_item.get("partner_id")):
                if key:
                    partner_names.setdefault(str(key), name)

    def number(*values: Any) -> float:
        for value in values:
            try:
                if value is not None and str(value).strip() != "":
                    return float(value)
            except (TypeError, ValueError):
                continue
        return 0.0

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row, item in zip(rows, serialized):
        extra = dict(getattr(row, "extra_data", {}) or {})
        partner_id = _first_text(
            item.get("partner_id"),
            extra.get("partner_id"),
            default="",
        )
        if not partner_id:
            continue
        order_amount = number(
            item.get("order_amount"),
            extra.get("order_amount"),
            item.get("total_sales"),
        )
        commission_amount = number(
            item.get("commission_amount"),
            extra.get("commission_amount"),
            item.get("commission"),
        )
        partner_amount = float(money(row.amount))
        currency = str(extra.get("currency_code") or "YER").upper()
        commission_rate = number(item.get("commission_rate"), extra.get("commission_rate"))
        partner_share_rate = number(
            item.get("partner_share_rate"),
            extra.get("partner_share_rate"),
            100 - commission_rate if commission_rate else 0,
        )
        aggregate = grouped.setdefault(
            (partner_id, currency),
            {
                "partnerId": partner_id,
                "partnerName": _first_text(
                    item.get("partner_name"),
                    extra.get("partner_name"),
                    partner_names.get(partner_id),
                    default="شريك",
                ),
                "totalSales": 0.0,
                "commission": 0.0,
                "commissionRate": commission_rate,
                "partnerShareAmount": 0.0,
                "partnerShareRate": partner_share_rate,
                "settlementIds": [],
                "currencyCode": currency,
                "orders": [],
            },
        )
        aggregate["totalSales"] += order_amount
        aggregate["commission"] += commission_amount
        aggregate["partnerShareAmount"] = round(aggregate["partnerShareAmount"] + partner_amount, 2)
        aggregate["settlementIds"].append(str(row.id))
        aggregate["orders"].append({
            "settlementId": str(row.id), "orderId": extra.get("order_id"),
            "orderNumber": extra.get("order_number"), "amount": partner_amount,
        })

        # Prefer a calculated rate when multiple rows have different rates,
        # while preserving the explicit configured rate for zero-value rows.
        if aggregate["totalSales"] > 0:
            aggregate["partnerShareRate"] = round(
                aggregate["partnerShareAmount"] / aggregate["totalSales"] * 100,
                4,
            )
            aggregate["commissionRate"] = round(
                aggregate["commission"] / aggregate["totalSales"] * 100,
                4,
            )

    return {"data": list(grouped.values())}


@router.get("/api/finance/marketer-commissions/pending")
async def api_pending_marketer_commissions(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    marketer_model = MODEL_BY_TABLE["marketers"]
    marketers_by_user = {
        str(marketer.user_id): _marketer_payload(marketer)
        for marketer in list((await session.execute(select(marketer_model).where(marketer_model.deleted_at.is_(None)))).scalars())
    }
    rows = await _rows(
        session,
        "marketer_commissions",
        clauses=(MODEL_BY_TABLE["marketer_commissions"].status.in_(("pending", "earned", "approved", "unpaid")),),
        limit=500,
    )
    return {"data": [_marketer_commission_payload(row, marketers_by_user) for row in rows]}


@router.get("/api/finance/summary")
async def api_finance_summary(
    date_from: str | None = Query(None, alias="dateFrom"),
    date_to: str | None = Query(None, alias="dateTo"),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    revenue = await RevenueRecognitionService.summary(session, start=date_from, end=date_to)
    rates, target_code = await RevenueRecognitionService.currency_context(session)
    activity = await RevenueRecognitionService.order_activity_summary(
        session,
        start=date_from,
        end=date_to,
    )
    expense_tables = ("general_expenses", "employee_payments", "partner_payments", "marketer_payments")
    expense_start, expense_end = _date_range(date_from, date_to)

    def expense_date_clauses(table: str) -> tuple[Any, ...]:
        model = MODEL_BY_TABLE[table]
        return tuple(
            clause
            for clause in (
                model.created_at >= expense_start if expense_start else None,
                model.created_at <= expense_end if expense_end else None,
            )
            if clause is not None
        )

    total_expenses = Decimal("0")
    for table in expense_tables:
        total_expenses += await _sum_amount_converted(
            session, table, rates, target_code, *expense_date_clauses(table)
        )
    month_start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    monthly_income = Decimal(
        (await RevenueRecognitionService.summary(session, start=month_start))["net_revenue"]
    )
    monthly_expenses = Decimal("0")
    for table in expense_tables:
        monthly_expenses += await _sum_amount_converted(
            session,
            table,
            rates,
            target_code,
            MODEL_BY_TABLE[table].created_at >= month_start,
        )
    # The accounting card must reflect outstanding order balances and receipt
    # reviews.  Reading only ``payment_receipts`` made it show zero for orders
    # whose checkout ledger was still pending.
    pending_payments = await RevenueRecognitionService.pending_payment_amount(
        session,
        start=date_from,
        end=date_to,
    )
    net_income = Decimal(revenue["net_revenue"])
    recognized_gross_sales = Decimal(revenue["gross_revenue"])
    order_activity_value = Decimal(activity["order_value"])
    collected_income = Decimal(revenue["paid_amount"])
    return {
        "data": {
            # The legacy keys remain available to existing admin screens.
            "orders": float(net_income),
            "recognized_revenue": revenue,
            "payments": float(Decimal(revenue["paid_amount"])),
            "refunds": float(Decimal(revenue["refund_amount"])),
            # Gross sales include eligible orders even while their payment is
            # pending. Recognised/collected income remains separate below.
            "grossSales": float(order_activity_value),
            "recognizedGrossSales": float(recognized_gross_sales),
            "collectedIncome": float(collected_income),
            "recognizedIncome": float(net_income),
            "remainingReceivable": float(max(order_activity_value - collected_income, Decimal("0"))),
            "orderActivityValue": float(order_activity_value),
            "orderActivityCount": int(activity["order_count"]),
            "recognizedOrderCount": int(revenue["order_count"]),
            "currencyCode": revenue["currency_code"],
            "expenses": float(total_expenses),
            # These are the stable dashboard contract consumed by the web UI.
            "totalIncome": float(net_income),
            "totalExpenses": float(total_expenses),
            "netBalance": float(net_income - total_expenses),
            "pendingPayments": float(pending_payments),
            "monthlyIncome": float(monthly_income),
            "monthlyExpenses": float(monthly_expenses),
        }
    }


@router.get("/api/finance/today-stats")
async def api_finance_today_stats(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    revenue = await RevenueRecognitionService.summary(session, start=today)
    activity = await RevenueRecognitionService.order_activity_summary(session, start=today)
    order_model = MODEL_BY_TABLE["orders"]
    statement = (
        select(order_model)
        .where(order_model.deleted_at.is_(None), order_model.created_at >= today)
        .order_by(order_model.created_at.desc())
        .limit(500)
    )
    orders = await _serialize_orders_with_financials(
        session,
        list((await session.execute(statement)).scalars()),
    )
    regular_order_ids = {str(order.get("id")) for order in orders if order.get("id")}
    for row in await RevenueRecognitionService.order_rows(session, start=today):
        if str(row.order_id) in regular_order_ids:
            continue
        orders.append(
            {
                "id": str(row.order_id),
                "order_id": str(row.order_id),
                "order_number": row.order_number,
                "status": row.status,
                "payment_status": "paid",
                "currency_code": row.currency_code,
                "total": float(row.order_total),
                "paid_amount": float(row.payment_total),
                "refund_amount": float(row.refund_total),
                "remaining_balance": float(max(row.order_total - row.payment_total, Decimal("0"))),
            }
        )
    return {
        "data": {
            "orders": orders,
            "collected": float(Decimal(revenue["paid_amount"])),
            "salesValue": float(activity["order_value"]),
            "orderActivityCount": int(activity["order_count"]),
            "recognized_revenue": revenue,
        }
    }


@router.get("/api/finance/marketer-payments")
async def api_marketer_payments(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    rows = await _rows(session, "marketer_payments", limit=500)
    marketer_model = MODEL_BY_TABLE["marketers"]
    marketer_rows = list((await session.execute(select(marketer_model).where(marketer_model.deleted_at.is_(None)))).scalars())
    marketer_by_key = {
        key: _marketer_payload(marketer)
        for marketer in marketer_rows
        for key in (str(marketer.id), str(marketer.user_id))
        if getattr(marketer, "id", None) or getattr(marketer, "user_id", None)
    }
    data = []
    for row in rows:
        item = serialize_record(row)
        extra = dict(item.get("extra_data") or {})
        for field in ("currency_code", "payment_date", "payment_method", "period_from", "period_to", "description", "commissions_paid", "voucher_number"):
            if item.get(field) in (None, "") and field in extra:
                item[field] = extra[field]
        marketer = marketer_by_key.get(str(item.get("user_id") or ""))
        if marketer is not None:
            item["marketer_id"] = marketer.get("id")
            item["marketer"] = {
                "name": marketer.get("name") or "مسوق",
                "phone": marketer.get("phone"),
                "email": marketer.get("email"),
            }
        data.append(item)
    return {"data": data}


@router.get("/api/finance/partner-payments")
async def api_partner_payments(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    permissions = await effective_permissions(session, staff.id, set(await roles_for(session, staff.id)))
    if permissions.isdisjoint({"accounting.view", "finance.view"}):
        raise HTTPException(403, "staff_permission_denied")
    rows = await _rows(session, "partner_payments", limit=500)
    return {"data": await _partner_payment_payloads(session, rows)}


@router.get("/api/finance/reports")
async def api_finance_reports(
    date_from: str | None = Query(None, alias="dateFrom"),
    date_to: str | None = Query(None, alias="dateTo"),
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    ReportGenerationService.require_access(roles)
    await require_staff_permission(session, staff.id, roles, "reports.view")
    return {"data": await RevenueRecognitionService.report_source(session, start=date_from, end=date_to)}


@router.get("/api/operations/operational/days/today")
async def api_operational_day(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await OperationalDayService().today(session)


@router.get("/api/operations/operational/alerts")
async def api_operational_alerts(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "operational_alerts", limit=500)]}


@router.get("/api/operations/operational/blocked-actions")
async def api_operational_blocked(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "security_events", limit=20)]}


@router.get("/api/operations/operational/alert-counts")
async def api_operational_alert_counts(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": {"open": await _count(session, "operational_alerts"), "blocked": await _count(session, "security_events")}}


@router.get("/api/operations/operational/alerts/generate")
async def api_operational_alerts_generate(staff: User = Depends(require_staff)):
    return {"data": []}


@router.get("/api/dashboard/kpis")
async def api_dashboard_kpis(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    month = today.replace(day=1)
    yesterday = today - timedelta(days=1)
    last_month = (month - timedelta(days=1)).replace(day=1)
    order_model = MODEL_BY_TABLE["orders"]
    user_model = MODEL_BY_TABLE["users"]
    product_model = MODEL_BY_TABLE["products"]
    today_revenue_data = await RevenueRecognitionService.summary(session, start=today)
    yesterday_revenue_data = await RevenueRecognitionService.summary(
        session,
        start=yesterday,
        end=today - timedelta(microseconds=1),
    )
    month_revenue_data = await RevenueRecognitionService.summary(session, start=month)
    last_month_revenue_data = await RevenueRecognitionService.summary(
        session,
        start=last_month,
        end=month - timedelta(microseconds=1),
    )
    today_revenue = Decimal(today_revenue_data["net_revenue"])
    yesterday_revenue = Decimal(yesterday_revenue_data["net_revenue"])
    month_revenue = Decimal(month_revenue_data["net_revenue"])
    today_orders = await _count(session, "orders", order_model.created_at >= today)
    inventory_counts = _canonical_inventory_stock_counts(await _canonical_inventory_payloads(session))
    expense_tables = ("general_expenses", "employee_payments", "partner_payments", "marketer_payments")
    monthly_expenses = Decimal("0")
    for table in expense_tables:
        monthly_expenses += await _sum_amount(
            session,
            table,
            MODEL_BY_TABLE[table].created_at >= month,
        )
    weekly = []
    for offset in range(6, -1, -1):
        day_start = today - timedelta(days=offset)
        day_end = day_start + timedelta(days=1) - timedelta(microseconds=1)
        day_summary = await RevenueRecognitionService.summary(
            session,
            start=day_start,
            end=day_end,
        )
        weekly.append({
            "date": day_start.date().isoformat(),
            "revenue": float(Decimal(day_summary["net_revenue"])),
            "orders": int(day_summary["order_count"]),
        })
    gross_month_revenue = Decimal(month_revenue_data["gross_revenue"])
    collection_rate = (
        float((Decimal(month_revenue_data["paid_amount"]) / gross_month_revenue) * 100)
        if gross_month_revenue > 0
        else 0.0
    )
    receipts = MODEL_BY_TABLE["payment_receipts"]
    pending_receipts = receipts.status.in_(RECEIPT_PENDING_STATUSES)
    daily_collections = await confirmed_order_payment_totals(session, created_since=today)
    return {"data": {
        "revenue": {"today": float(today_revenue), "yesterday": float(yesterday_revenue), "thisMonth": float(month_revenue), "lastMonth": float(Decimal(last_month_revenue_data["net_revenue"])), "trend": float(today_revenue - yesterday_revenue)},
        "orders": {"today": today_orders, "pending": await _count(session, "orders", order_model.status.in_(("pending", "new"))), "processing": await _count(session, "orders", order_model.status == "processing"), "completed": await _count(session, "orders", order_model.status.in_(("delivered", "completed"))), "trend": 0},
        "customers": {"total": await _customer_count(session), "new_today": await _customer_count(session, user_model.created_at >= today), "new_this_month": await _customer_count(session, user_model.created_at >= month), "trend": 0},
        "products": {"total": await _count(session, "products"), "low_stock": inventory_counts["low_stock"], "out_of_stock": inventory_counts["out_of_stock"], "pending_approval": await _count(session, "products", product_model.approval_status.in_(("pending", "reviewing")))},
        "payments": {
            "pending_amount": float(await _sum_amount(session, "payment_receipts", pending_receipts)),
            "pending_count": await _count(session, "payment_receipts", pending_receipts),
            "collected_today": float(sum(daily_collections.values(), Decimal("0"))),
            "collection_rate": round(collection_rate, 2),
        },
        "expenses": {"today": float(await _sum_amount(session, "general_expenses", MODEL_BY_TABLE["general_expenses"].created_at >= today)), "thisMonth": float(monthly_expenses), "general": float(await _sum_amount(session, "general_expenses")), "employees": float(await _sum_amount(session, "employee_payments")), "partners": float(await _sum_amount(session, "partner_payments")), "marketers": float(await _sum_amount(session, "marketer_payments")), "netProfit": float(month_revenue - monthly_expenses)},
        "partners": {"total": await _count(session, "partner_storefronts"), "active": await _count(session, "partner_storefronts", MODEL_BY_TABLE["partner_storefronts"].status.in_(("active", "approved"))), "pending_settlements": await _count(session, "partner_settlements", MODEL_BY_TABLE["partner_settlements"].status.in_(("pending", "unpaid")))},
        "weekly": weekly,
    }}


@router.get("/api/analytics/activity/access")
async def api_activity_access(
    limit: int = Query(200, ge=1, le=500),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    existing_rows = await _rows(session, "data_access_logs", limit=limit)
    record_data_access(
        session,
        user_id=staff.id,
        table="data_access_logs",
        result=existing_rows,
        source="access_log_report",
    )
    await session.commit()

    access_rows = await _rows(session, "data_access_logs", limit=limit)
    user_ids = {getattr(row, "user_id", None) for row in access_rows}
    user_ids.discard(None)
    user_labels: dict[str, str] = {}
    user_roles: dict[str, list[str]] = {}
    if user_ids:
        profile_rows = (
            await session.execute(
                select(Profile.user_id, Profile.full_name, Profile.email)
                .where(Profile.user_id.in_(user_ids), Profile.deleted_at.is_(None))
            )
        ).all()
        for user_id, full_name, email in profile_rows:
            user_labels[str(user_id)] = _first_text(full_name, email)
        user_rows = (
            await session.execute(
                select(User.id, User.email)
                .where(User.id.in_(user_ids), User.deleted_at.is_(None))
            )
        ).all()
        for user_id, email in user_rows:
            user_labels.setdefault(str(user_id), str(email or ""))
        role_rows = (await session.execute(select(UserRole.user_id, UserRole.role).where(UserRole.user_id.in_(user_ids)))).all()
        for user_id, role in role_rows:
            user_roles.setdefault(str(user_id), []).append(str(role))

    data = []
    for row in access_rows:
        payload = serialize_record(row)
        request_metadata = _audit_extra_data(row)
        user_id = str(payload.get("user_id") or "")
        action_type = _first_text(payload.get("action_type"), payload.get("type"), default="view").lower()
        if action_type in {"select", "read", "list"}:
            action_type = "view"
        try:
            record_count = max(0, int(payload.get("record_count") or 0))
        except (TypeError, ValueError):
            record_count = 0
        accessed_at = payload.get("accessed_at") or payload.get("created_at")
        data.append(
            {
                "id": str(payload.get("id") or ""),
                "user_id": user_id or None,
                "user_name": user_labels.get(user_id) or _first_text(payload.get("user_name"), default="مستخدم غير معروف"),
                "user_roles": user_roles.get(user_id, []),
                "action_type": action_type,
                "table_name": _first_text(payload.get("table_name"), default="unknown"),
                "data_category": _first_text(payload.get("data_category"), default="general"),
                "record_count": record_count,
                "search_query": _first_text(payload.get("search_query")) or None,
                "accessed_at": accessed_at,
                "ip_address": _first_text(request_metadata.get("ip_address")) or None,
                "client_label": _first_text(request_metadata.get("client_label")) or None,
                "request_id": _first_text(request_metadata.get("request_id")) or None,
                "request_path": _first_text(request_metadata.get("request_path")) or None,
                "request_method": _first_text(request_metadata.get("request_method")) or None,
            }
        )
    return {"data": data}


@router.get("/api/analytics/activity/audit")
async def api_activity_audit(
    limit: int = Query(500, ge=1, le=2000),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    """Return the audit trail in the shape used by the activity-log page.

    Older Flutter clients sent ``action``, ``table_name`` and ``details``.
    The compatibility resource API stores those fields in ``extra_data``;
    newer backend code stores the canonical values in ``type`` and
    ``description``.  Both formats must remain visible in one report.
    """
    audit_rows = await _rows(session, "audit_logs", limit=limit)
    user_ids = {getattr(row, "user_id", None) for row in audit_rows}
    user_ids.discard(None)
    user_labels: dict[str, str] = {}
    user_roles: dict[str, list[str]] = {}
    if user_ids:
        profile_rows = (
            await session.execute(
                select(Profile.user_id, Profile.full_name, Profile.email)
                .where(Profile.user_id.in_(user_ids), Profile.deleted_at.is_(None))
            )
        ).all()
        for user_id, full_name, email in profile_rows:
            user_labels[str(user_id)] = _first_text(full_name, email)
        user_rows = (await session.execute(select(User.id, User.email).where(User.id.in_(user_ids), User.deleted_at.is_(None)))).all()
        for user_id, email in user_rows:
            user_labels.setdefault(str(user_id), str(email or ""))
        role_rows = (await session.execute(select(UserRole.user_id, UserRole.role).where(UserRole.user_id.in_(user_ids)))).all()
        for user_id, role in role_rows:
            user_roles.setdefault(str(user_id), []).append(str(role))
    return {"data": [
        _activity_audit_payload(
            row,
            user_name=user_labels.get(str(getattr(row, "user_id", ""))) or "مستخدم غير معروف",
            user_roles=user_roles.get(str(getattr(row, "user_id", "")), []),
        )
        for row in audit_rows
    ]}


@router.get("/api/reviews/store/public")
async def api_store_reviews_public(session: AsyncSession = Depends(get_session)):
    return await public_read_cache.get_or_set(
        cache_key("store-reviews-public"),
        lambda: _api_store_reviews_public_uncached(session),
    )


async def _api_store_reviews_public_uncached(session: AsyncSession) -> dict[str, Any]:
    return {"data": await fetch_public_store_reviews(session)}


@router.get("/api/reviews/store/mine")
async def api_store_reviews_mine(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    return {"data": await fetch_user_store_review(session, user.id)}


@router.get("/api/reviews/store/eligibility")
async def api_store_reviews_eligibility(
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    existing = await fetch_user_store_review(session, user.id)
    if existing and existing.get("id"):
        return {
            "data": {
                "can_review": False,
                "reason": "already_reviewed",
                "has_order": True,
            }
        }
    _reason, has_order = await _customer_store_review_eligibility(session, user.id)
    return {
        "data": {
            "can_review": True,
            "reason": "eligible",
            "has_order": has_order,
        }
    }


@router.get("/api/reviews/store/admin")
async def api_store_reviews_admin(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": await fetch_admin_store_reviews(session)}


def _build_sales_forecast_points(
    daily_revenue: dict[date, Decimal],
    daily_orders: dict[date, int],
    *,
    history_end: date,
    forecast_start: date,
    history_days: int = 30,
    forecast_days: int = 14,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build a deterministic forecast from complete historical business days."""

    history_start = history_end - timedelta(days=history_days - 1)
    history_dates = [history_start + timedelta(days=offset) for offset in range(history_days)]
    revenue_values = [Decimal(str(daily_revenue.get(day, 0))) for day in history_dates]
    order_values = [int(daily_orders.get(day, 0)) for day in history_dates]
    historical_revenue = sum(revenue_values, Decimal("0"))
    historical_orders = sum(order_values)
    active_days = sum(1 for orders in order_values if orders > 0)
    average_daily_revenue = historical_revenue / Decimal(history_days)
    average_daily_orders = Decimal(historical_orders) / Decimal(history_days)

    recent_revenue = sum(revenue_values[-7:], Decimal("0"))
    previous_revenue = sum(revenue_values[-14:-7], Decimal("0"))
    recent_orders = sum(order_values[-7:])
    previous_orders = sum(order_values[-14:-7])

    def clamp(value: Decimal, minimum: Decimal, maximum: Decimal) -> Decimal:
        return max(minimum, min(maximum, value))

    revenue_trend = (
        clamp(recent_revenue / previous_revenue, Decimal("0.80"), Decimal("1.20"))
        if previous_revenue > 0 and recent_revenue > 0
        else Decimal("1")
    )
    order_trend = (
        clamp(Decimal(recent_orders) / Decimal(previous_orders), Decimal("0.80"), Decimal("1.20"))
        if previous_orders > 0 and recent_orders > 0
        else Decimal("1")
    )

    def weekday_factor(values: list[Decimal], baseline: Decimal, target_weekday: int) -> Decimal:
        if baseline <= 0:
            return Decimal("1")
        samples = [value for day, value in zip(history_dates, values) if day.weekday() == target_weekday]
        weekday_average = sum(samples, Decimal("0")) / Decimal(len(samples) or 1)
        return clamp(weekday_average / baseline, Decimal("0.75"), Decimal("1.25"))

    order_decimals = [Decimal(value) for value in order_values]
    revenue_mean = float(average_daily_revenue)
    if revenue_mean > 0:
        variance = sum((float(value) - revenue_mean) ** 2 for value in revenue_values) / history_days
        volatility = (variance**0.5) / revenue_mean
    else:
        volatility = 0.0
    if historical_orders == 0:
        confidence = 20
    else:
        volume_score = min(historical_orders / 30, 1) * 25
        coverage_score = min(active_days / 20, 1) * 20
        recent_score = min(recent_orders / 7, 1) * 10
        volatility_penalty = min(volatility * 10, 25)
        confidence = max(35, min(90, round(40 + volume_score + coverage_score + recent_score - volatility_penalty)))

    points: list[dict[str, Any]] = []
    for offset in range(forecast_days):
        forecast_date = forecast_start + timedelta(days=offset)
        trend_progress = Decimal(min(offset + 1, 7)) / Decimal("7")
        revenue_trend_factor = Decimal("1") + ((revenue_trend - Decimal("1")) * trend_progress)
        order_trend_factor = Decimal("1") + ((order_trend - Decimal("1")) * trend_progress)
        revenue_weekday_factor = weekday_factor(revenue_values, average_daily_revenue, forecast_date.weekday())
        order_weekday_factor = weekday_factor(order_decimals, average_daily_orders, forecast_date.weekday())
        predicted_revenue = (
            average_daily_revenue * revenue_weekday_factor * revenue_trend_factor
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        predicted_orders = int(
            (average_daily_orders * order_weekday_factor * order_trend_factor).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        points.append(
            {
                "forecast_date": forecast_date,
                "predicted_revenue": max(Decimal("0"), predicted_revenue),
                "predicted_orders": max(0, predicted_orders),
                "revenue_weekday_factor": float(revenue_weekday_factor),
                "revenue_trend_factor": float(revenue_trend_factor),
            }
        )

    metadata = {
        "method": "30_day_baseline_weekday_recent_trend",
        "historical_days": history_days,
        "forecast_days": forecast_days,
        "history_start": history_start.isoformat(),
        "history_end": history_end.isoformat(),
        "historical_revenue": float(historical_revenue),
        "historical_orders": historical_orders,
        "active_days": active_days,
        "average_daily_revenue": float(average_daily_revenue),
        "average_daily_orders": float(average_daily_orders),
        "recent_7_day_revenue": float(recent_revenue),
        "previous_7_day_revenue": float(previous_revenue),
        "revenue_trend": float(revenue_trend),
        "order_trend": float(order_trend),
        "revenue_volatility": round(volatility, 4),
        "confidence_basis": "volume_coverage_recency_volatility",
        "confidence_score": confidence,
    }
    return points, metadata


@router.get("/api/dashboard/sales-forecasts")
async def api_sales_forecasts(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    rows = [serialize_record(row) for row in await _rows(session, "sales_forecasts", limit=500)]
    return {"data": sorted(rows, key=lambda row: str(row.get("forecast_date") or ""))}


@router.post("/api/dashboard/sales-forecasts/generate")
async def api_generate_sales_forecasts(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    """Generate a small, persisted sales forecast from recent order history.

    The resource schema stores the forecast-specific fields in ``extra_data`` so
    this endpoint remains compatible with installations that use the generic
    resource table definitions.
    """
    forecast_model = MODEL_BY_TABLE["sales_forecasts"]
    business_timezone = timezone(timedelta(hours=3))
    business_today = datetime.now(business_timezone).date()
    history_end = business_today - timedelta(days=1)
    history_start = history_end - timedelta(days=29)
    history_start_dt = datetime(
        history_start.year, history_start.month, history_start.day, tzinfo=business_timezone
    ).astimezone(timezone.utc)
    history_end_dt = (
        datetime(
            business_today.year, business_today.month, business_today.day, tzinfo=business_timezone
        ).astimezone(timezone.utc)
        - timedelta(microseconds=1)
    )
    daily_revenue: dict[date, Decimal] = {}
    daily_orders: dict[date, int] = {}
    for order in await RevenueRecognitionService.eligible_orders(
        session, start=history_start_dt, end=history_end_dt
    ):
        order_status = str(order.status or "").strip().lower()
        payment_status = str(order.payment_status or "").strip().lower()
        if order_status in {"refunded", "returned"} or payment_status in {"cancelled", "canceled", "refunded"}:
            continue
        created_at = order.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        order_date = created_at.astimezone(business_timezone).date()
        daily_revenue[order_date] = daily_revenue.get(order_date, Decimal("0")) + money(order.total or 0)
        daily_orders[order_date] = daily_orders.get(order_date, 0) + 1

    points, metadata = _build_sales_forecast_points(
        daily_revenue,
        daily_orders,
        history_end=history_end,
        forecast_start=business_today + timedelta(days=1),
    )
    confidence = int(metadata["confidence_score"])

    # A regenerate action replaces only generated forecast rows. It does not
    # touch orders, payments, products, or any user-visible business data.
    await session.execute(
        delete(forecast_model).where(
            forecast_model.type == "sales_forecast",
            forecast_model.status == "generated",
        )
    )

    generated: list[Any] = []
    for point in points:
        predicted_revenue = point["predicted_revenue"]
        predicted_orders = point["predicted_orders"]
        row = forecast_model(
            status="generated",
            type="sales_forecast",
            amount=predicted_revenue,
            description="توقع مبني على 30 يومًا مكتملًا ونمط أيام الأسبوع والاتجاه الحديث",
            extra_data={
                "forecast_date": point["forecast_date"].isoformat(),
                "predicted_revenue": float(predicted_revenue),
                "predicted_orders": predicted_orders,
                "confidence_score": confidence,
                "model_version": "seasonal-trend-v2",
                "metadata": {
                    **metadata,
                    "revenue_weekday_factor": point["revenue_weekday_factor"],
                    "revenue_trend_factor": point["revenue_trend_factor"],
                },
            },
        )
        session.add(row)
        generated.append(row)

    await session.commit()
    return {"data": [serialize_record(row) for row in generated]}


_SECURITY_AUDIT_TABLE_LABELS = (
    ("payment_receipt", "السندات المالية"),
    ("payment_method", "طرق الدفع"),
    ("shipping", "الشحن"),
    ("inventory", "المخزون"),
    ("warehouse", "المستودعات"),
    ("international_order", "الطلبات الدولية"),
    ("local_shopping", "التسوق المحلي"),
    ("order", "الطلبات"),
    ("product", "المنتجات"),
    ("category", "الأقسام"),
    ("brand", "الماركات"),
    ("supplier", "الموردون"),
    ("merchant", "التجار"),
    ("partner", "الشركاء"),
    ("courier", "مناديب التوصيل"),
    ("customer", "العملاء"),
    ("profile", "الملفات الشخصية"),
    ("user", "المستخدمون"),
    ("loyalty", "برنامج الولاء"),
    ("theme", "التصميم والمظهر"),
    ("setting", "الإعدادات"),
    ("banner", "البنرات"),
    ("campaign", "الحملات التسويقية"),
    ("file", "الملفات"),
)


def _security_audit_table_label(type_value: Any, description: Any) -> str:
    searchable = f"{type_value or ''} {description or ''}".strip().lower()
    for token, label in _SECURITY_AUDIT_TABLE_LABELS:
        if token in searchable:
            return label
    return "النظام"


def _audit_extra_data(row: Any) -> dict[str, Any]:
    value = getattr(row, "extra_data", None)
    return dict(value) if isinstance(value, dict) else {}


def _first_audit_value(values: list[Any]) -> Any:
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def _audit_event_values(row: Any) -> tuple[Any, Any, str, Any, dict[str, Any]]:
    extra_data = _audit_extra_data(row)
    type_value = _first_audit_value([
        getattr(row, "type", None),
        extra_data.get("action"),
        extra_data.get("action_type"),
        extra_data.get("operation"),
        extra_data.get("event_type"),
    ])
    table_value = _first_audit_value([
        extra_data.get("table_name"),
        extra_data.get("table"),
        extra_data.get("resource"),
        extra_data.get("entity_type"),
    ])
    description = str(
        _first_audit_value([
            getattr(row, "description", None),
            extra_data.get("description"),
        ])
        or ""
    ).strip()
    record_id = _first_audit_value([
        extra_data.get("record_id"),
        extra_data.get("recordId"),
        extra_data.get("entity_id"),
    ])
    return type_value, table_value, description, record_id, extra_data


def _security_audit_action(
    type_value: Any,
    description: Any,
    extra_data: dict[str, Any] | None = None,
) -> str:
    extra_data = extra_data or {}
    searchable = f"{type_value or ''} {description or ''} {extra_data.get('action') or ''} {extra_data.get('operation') or ''}".strip().lower()
    if any(token in searchable for token in ("delete", "deleted", "remove", "removed", "حذف", "إزالة")):
        return "delete"
    if any(
        token in searchable
        for token in (
            "status",
            "activate",
            "deactivate",
            "disable",
            "enable",
            "approve",
            "reject",
            "حالة",
            "تفعيل",
            "تعطيل",
            "اعتماد",
            "رفض",
        )
    ):
        return "status_change"
    return "update"


def _security_audit_changed_fields(row: Any) -> dict[str, bool]:
    extra_data = _audit_extra_data(row)
    candidates: list[Any] = [extra_data]
    details = extra_data.get("details")
    if isinstance(details, dict):
        candidates.insert(0, details)
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        for key in ("changed_fields", "changedFields", "fields"):
            value = candidate.get(key)
            if isinstance(value, dict):
                return {str(field): True for field in value}
            if isinstance(value, list):
                return {str(field): True for field in value if str(field).strip()}
    return {}


def _activity_audit_payload(
    row: Any,
    *,
    user_name: str = "مستخدم غير معروف",
    user_roles: list[str] | None = None,
) -> dict[str, Any]:
    type_value, table_value, description, record_id, extra_data = _audit_event_values(row)
    action = str(
        _first_audit_value([
            extra_data.get("action"),
            extra_data.get("operation"),
            type_value,
        ])
        or "activity"
    )
    details = extra_data.get("details")
    if not isinstance(details, dict):
        details = _security_audit_changed_fields(row)
    created_at = getattr(row, "created_at", None)
    ip_address = str(extra_data.get("ip_address") or "").strip() or None
    client_label = str(extra_data.get("client_label") or "").strip() or None
    return {
        "id": str(getattr(row, "id", "")),
        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
        "table_name": str(table_value or _security_audit_table_label(type_value, description)),
        "action": action,
        "details": details,
        "description": description,
        "record_id": str(record_id) if record_id is not None else None,
        "user_id": str(getattr(row, "user_id", "") or "") or None,
        "user_name": user_name,
        "user_roles": user_roles or [],
        "ip_address": ip_address,
        "client_label": client_label,
        "request_id": str(extra_data.get("request_id") or "").strip() or None,
        "request_path": str(extra_data.get("request_path") or "").strip() or None,
        "request_method": str(extra_data.get("request_method") or "").strip() or None,
        "result": str(extra_data.get("result") or "نجحت"),
    }


def _security_audit_payload(row: Any, *, include_description: bool = True) -> dict[str, Any]:
    type_value, table_value, description, record_id, extra_data = _audit_event_values(row)
    created_at = getattr(row, "created_at", None)
    return {
        "id": str(getattr(row, "id", "")),
        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
        "table_name": _security_audit_table_label(table_value or type_value, description),
        "action": _security_audit_action(type_value, description, extra_data),
        "changed_fields": _security_audit_changed_fields(row),
        "description": description if include_description else "",
        "record_id": str(record_id) if record_id is not None else None,
    }


@router.get("/api/dashboard/sensitive-data-changes")
async def api_sensitive_data_changes(
    limit: int = Query(500, ge=1, le=2000),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    # This page is an audit trail. The previous implementation returned raw
    # rate-limit events, which do not contain the fields expected by the UI
    # and produced hundreds of timestamp-only rows.
    audit_rows = await _rows(session, "audit_logs", limit=limit)
    data = [_security_audit_payload(row) for row in audit_rows]

    # Keep blocked security events visible when there is no audit trail, while
    # excluding successful API rate-limit noise and sensitive raw metadata.
    if not data:
        security_rows = await _rows(session, "security_events", limit=100)
        data = [
            _security_audit_payload(row, include_description=False)
            for row in security_rows
            if not (
                str(getattr(row, "type", "") or "").strip().lower() == "api_rate_limit"
                and str(getattr(row, "status", "") or "").strip().lower() in {"allowed", "ok", "success"}
            )
        ][:limit]
    return {"data": data}


@router.get("/api/suppliers/counts/products")
async def api_supplier_product_counts(session: AsyncSession = Depends(get_session)):
    product_model = MODEL_BY_TABLE["products"]
    counts: dict[str, int] = {"main-store": 0}
    result = await session.execute(
        select(product_model.supplier_id, product_model.partner_id, func.count(product_model.id))
        .where(*public_product_clauses(product_model))
        .group_by(product_model.supplier_id, product_model.partner_id)
    )
    for supplier_id, partner_id, count in result.all():
        safe_count = int(count or 0)
        if supplier_id:
            counts[str(supplier_id)] = counts.get(str(supplier_id), 0) + safe_count
        if partner_id:
            counts[str(partner_id)] = counts.get(str(partner_id), 0) + safe_count
        if supplier_id is None and partner_id is None:
            counts["main-store"] += safe_count
    return {"data": counts}


@router.get("/api/suppliers/counts/orders")
async def api_supplier_order_counts(staff: User = Depends(require_staff)):
    return {"data": {}}


def _analytics_event_payload(row: Any) -> dict[str, Any]:
    """Expose the analytics contract from the compatibility table.

    The deployed schema stores the event name in ``type`` and the rest of the
    event payload in ``extra_data``. Older clients queried the logical names
    ``event_type``, ``page_path``, ``metadata`` and ``session_id`` directly,
    which made a valid row look empty to the dashboard.
    """
    payload = serialize_record(row)
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    event_type = _first_text(
        payload.get("event_type"),
        payload.get("type"),
        payload.get("event"),
        default="event",
    )
    page_path = _first_text(
        payload.get("page_path"),
        payload.get("path"),
        metadata.get("page_path"),
        payload.get("description") if str(payload.get("description") or "").startswith("/") else None,
        default="/",
    )
    session_id = _first_text(payload.get("session_id"), metadata.get("session_id")) or None
    visitor_id = _first_text(payload.get("visitor_id"), metadata.get("visitor_id")) or None
    if session_id is None and event_type in {
        "page_view",
        "product_view",
        "add_to_cart",
        "cart_add",
        "checkout",
        "checkout_start",
        "checkout_shipping",
        "checkout_payment",
        "purchase",
        "order_placed",
        "search",
        "time_on_page",
        "scroll_depth",
    }:
        session_id = _first_text(payload.get("user_id")) or None
    payload["event_type"] = event_type
    payload["page_path"] = page_path
    payload["metadata"] = metadata
    payload["session_id"] = session_id
    payload["visitor_id"] = visitor_id
    return payload


def _analytics_event_datetime(value: Any) -> datetime | None:
    if value is None or not str(value).strip():
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _analytics_event_type(payload: dict[str, Any]) -> str:
    raw_type = _first_text(
        payload.get("event_type"),
        payload.get("type"),
        payload.get("event"),
    ).lower()
    return {
        "add_to_cart": "cart_add",
        "checkout": "checkout_start",
        "purchase": "order_placed",
    }.get(raw_type, raw_type)


def _analytics_user_id(payload: dict[str, Any]) -> str:
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    return _first_text(payload.get("user_id"), metadata.get("user_id"))


def _analytics_visitor_id(payload: dict[str, Any]) -> str:
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    return _first_text(payload.get("visitor_id"), metadata.get("visitor_id"))


def _analytics_visitor_key(payload: dict[str, Any], visitor_user_aliases: dict[str, str]) -> str:
    user_id = _analytics_user_id(payload)
    visitor_id = _analytics_visitor_id(payload)
    session_id = _first_text(payload.get("session_id"))
    if user_id:
        return f"user:{user_id}"
    if visitor_id and visitor_id in visitor_user_aliases:
        return f"user:{visitor_user_aliases[visitor_id]}"
    if visitor_id:
        return f"visitor:{visitor_id}"
    if session_id:
        return f"session:{session_id}"
    return ""


@router.post("/api/analytics/events", status_code=202)
async def api_create_analytics_events(
    request: Request,
    user: User | None = Depends(optional_user),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    payloads = body if isinstance(body, list) else [body]
    analytics_model = MODEL_BY_TABLE["analytics_events"]
    columns = analytics_model.__table__.c
    created = 0
    for payload in payloads[:50]:
        if not isinstance(payload, dict):
            continue
        event_type = _first_text(
            payload.get("event_type"),
            payload.get("type"),
            payload.get("event"),
            default="event",
        )[:120]
        page_path = _first_text(
            payload.get("page_path"),
            payload.get("path"),
            payload.get("url"),
            default="/",
        )[:500]
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        extra = dict(payload.get("extra_data") or {}) if isinstance(payload.get("extra_data"), dict) else {}
        for key, value in payload.items():
            if key not in {"id", "user_id", "created_at", "updated_at", "deleted_at", "extra_data", "type", "description"}:
                extra[key] = _jsonable(value)
        extra.update(
            {
                "event_type": event_type,
                "page_path": page_path,
                "metadata": _jsonable(metadata),
                "session_id": _first_text(payload.get("session_id"))[:120] or None,
                "visitor_id": _first_text(payload.get("visitor_id"), metadata.get("visitor_id"))[:120] or None,
            }
        )
        values: dict[str, Any] = {
            "type": event_type[:64],
            "description": _first_text(payload.get("description"), page_path),
            "extra_data": extra,
        }
        if "user_id" in columns:
            values["user_id"] = user.id if user else None
        if "created_at" in columns:
            values["created_at"] = _analytics_event_datetime(payload.get("created_at")) or datetime.now(timezone.utc)
        row = analytics_model(**{key: value for key, value in values.items() if key in columns})
        session.add(row)
        created += 1
    if created:
        await session.commit()
    return {"accepted": created}


@router.get("/api/analytics/events")
async def api_analytics_events(
    from_date: str | None = Query(None, alias="from"),
    to_date: str | None = Query(None, alias="to"),
    limit: int = Query(10000, ge=1, le=10000),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    analytics_model = MODEL_BY_TABLE["analytics_events"]
    clauses: list[Any] = [analytics_model.deleted_at.is_(None)]
    start = _analytics_event_datetime(from_date)
    end = _analytics_event_datetime(to_date)
    if start is not None:
        clauses.append(analytics_model.created_at >= start)
    if end is not None:
        clauses.append(analytics_model.created_at <= end)
    result = await session.execute(
        select(analytics_model)
        .where(*clauses)
        .order_by(analytics_model.created_at.asc())
        .limit(limit)
    )
    event_payloads = [_analytics_event_payload(row) for row in result.scalars()]
    # A completed order is a reliable conversion signal even when the
    # storefront event queue was disabled in an older web build. Expose it as
    # a compatibility event so the existing dashboard can show sales without
    # counting an order twice when a purchase event already carries its id.
    known_order_ids = {
        _first_text((event.get("metadata") or {}).get("order_id"))
        for event in event_payloads
        if isinstance(event.get("metadata"), dict)
    }
    for order in await RevenueRecognitionService.eligible_orders(session, start=start, end=end):
        order_id = str(order.id)
        if order_id in known_order_ids:
            continue
        event_payloads.append(
            {
                "id": f"order:{order_id}",
                "event_type": "purchase",
                "page_path": "/checkout",
                "metadata": {"source": "order_record", "order_id": order_id},
                "session_id": str(order.user_id) if order.user_id else None,
                "user_id": str(order.user_id) if order.user_id else None,
                "created_at": order.created_at.isoformat(),
            }
        )
    event_payloads.sort(key=lambda event: str(event.get("created_at") or ""))
    return {"data": event_payloads[:limit]}


@router.get("/api/analytics/summary")
async def api_analytics_summary(
    from_date: str | None = Query(None, alias="from"),
    to_date: str | None = Query(None, alias="to"),
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    now = datetime.now(timezone.utc)
    end = _analytics_event_datetime(to_date) or now
    start = _analytics_event_datetime(from_date) or end - timedelta(days=7)
    if start > end:
        start, end = end, start
    analytics_model = MODEL_BY_TABLE["analytics_events"]
    event_result = await session.execute(
        select(analytics_model)
        .where(
            analytics_model.deleted_at.is_(None),
            analytics_model.created_at >= start,
            analytics_model.created_at <= end,
        )
        .order_by(analytics_model.created_at.asc())
        .limit(10000)
    )
    events = [_analytics_event_payload(row) for row in event_result.scalars()]
    sessions: set[str] = set()
    visitors: set[str] = set()
    page_counts: dict[str, int] = {}
    search_counts: dict[str, int] = {}
    daily_visitors: dict[str, set[str]] = {}
    funnel_sessions = {key: set() for key in ("page_view", "product_view", "cart_add", "checkout_start", "checkout_shipping", "checkout_payment", "order_placed")}
    total_page_views = 0
    total_time = 0
    time_samples = 0
    visitor_devices: dict[str, str] = {}
    visitor_user_aliases = {
        visitor_id: user_id
        for event in events
        if (visitor_id := _analytics_visitor_id(event))
        and (user_id := _analytics_user_id(event))
    }
    for event in events:
        event_type = _analytics_event_type(event)
        session_id = _first_text(event.get("session_id"))
        visitor_key = _analytics_visitor_key(event, visitor_user_aliases)
        metadata = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
        if session_id:
            sessions.add(session_id)
            if event_type in funnel_sessions:
                funnel_sessions[event_type].add(session_id)
        if event_type == "page_view":
            total_page_views += 1
            if visitor_key:
                visitors.add(visitor_key)
                if metadata.get("is_mobile") is True:
                    visitor_devices[visitor_key] = "mobile"
                elif metadata.get("is_mobile") is False:
                    visitor_devices[visitor_key] = "desktop"
            page = _first_text(event.get("page_path"), default="/")
            page_counts[page] = page_counts.get(page, 0) + 1
            date_key = str(event.get("created_at") or "").split("T", 1)[0]
            if date_key and visitor_key:
                daily_visitors.setdefault(date_key, set()).add(visitor_key)
        elif event_type == "search":
            query = _first_text(metadata.get("query"))
            if query:
                search_counts[query] = search_counts.get(query, 0) + 1
        elif event_type == "time_on_page":
            try:
                duration = float(metadata.get("duration_seconds") or 0)
            except (TypeError, ValueError):
                duration = 0
            if duration > 0:
                total_time += duration
                time_samples += 1

    orders = await RevenueRecognitionService.eligible_orders(session, start=start, end=end)
    total_orders = len(orders)
    funnel_sessions["order_placed"].update(str(order.user_id) for order in orders if order.user_id)
    conversion_base = len(visitors)
    mobile_devices = sum(device == "mobile" for device in visitor_devices.values())
    desktop_devices = sum(device == "desktop" for device in visitor_devices.values())
    top_pages = [
        {"page": page, "views": count}
        for page, count in sorted(page_counts.items(), key=lambda item: (-item[1], item[0]))[:10]
    ]
    top_searches = [
        {"query": query, "count": count}
        for query, count in sorted(search_counts.items(), key=lambda item: (-item[1], item[0]))[:10]
    ]
    funnel_keys = ("page_view", "product_view", "cart_add", "checkout_start", "checkout_shipping", "checkout_payment", "order_placed")
    funnel = []
    for index, key in enumerate(funnel_keys):
        count = len(funnel_sessions[key])
        previous = len(funnel_sessions[funnel_keys[index - 1]]) if index else count
        funnel.append(
            {
                "step": key,
                "label": {"page_view": "زيارة الموقع", "product_view": "مشاهدة منتج", "cart_add": "إضافة للسلة", "checkout_start": "بدء الدفع", "checkout_shipping": "بيانات الشحن", "checkout_payment": "اختيار الدفع", "order_placed": "إتمام الطلب"}[key],
                "count": count,
                "conversionRate": (count / previous * 100) if previous else 0,
                "dropoffRate": ((previous - count) / previous * 100) if previous else 0,
            }
        )
    return {
        "data": {
            "totalVisitors": total_page_views,
            "uniqueVisitors": len(visitors),
            "totalOrders": total_orders,
            "conversionRate": (total_orders / conversion_base * 100) if conversion_base else 0,
            "avgTimeOnSite": (total_time / time_samples) if time_samples else 0,
            "topPages": top_pages,
            "topSearches": top_searches,
            "deviceBreakdown": {"mobile": mobile_devices, "desktop": desktop_devices},
            "funnel": funnel,
            "dailyVisitors": [
                {"date": date_key, "count": len(visitor_ids)}
                for date_key, visitor_ids in sorted(daily_visitors.items())
            ],
        }
    }


def _normalize_loyalty_tier_admin_body(body: Any, *, partial: bool) -> dict[str, Any]:
    """Keep the admin loyalty form and the JSONB-backed tier contract aligned."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="loyalty_tier_payload_required")

    values = dict(body)
    for source, target in {
        "nameEn": "name_en",
        "minPoints": "min_points",
        "discountPercentage": "discount_percentage",
        "sortOrder": "sort_order",
        "isActive": "is_active",
    }.items():
        if source in values and target not in values:
            values[target] = values.pop(source)

    allowed = {
        "name",
        "name_en",
        "min_points",
        "discount_percentage",
        "benefits",
        "sort_order",
        "status",
        "is_active",
        "amount",
        "color",
    }
    values = {key: value for key, value in values.items() if key in allowed}

    if not partial or "name" in values:
        name = str(values.get("name") or "").strip()
        if len(name) < 2:
            raise HTTPException(status_code=422, detail="loyalty_tier_name_required")
        values["name"] = name
    if "name_en" in values and values["name_en"] is not None:
        values["name_en"] = str(values["name_en"]).strip() or None

    def normalize_number(field: str, *, integer: bool = False, maximum: Decimal | None = None) -> None:
        if field not in values or values[field] is None or values[field] == "":
            return
        try:
            number = Decimal(str(values[field]).strip())
        except (ArithmeticError, TypeError, ValueError) as error:
            raise HTTPException(status_code=422, detail=f"invalid_loyalty_{field}") from error
        if not number.is_finite() or number < 0 or (maximum is not None and number > maximum):
            raise HTTPException(status_code=422, detail=f"invalid_loyalty_{field}")
        if integer:
            if number != number.to_integral_value():
                raise HTTPException(status_code=422, detail=f"invalid_loyalty_{field}")
            values[field] = int(number)
        else:
            values[field] = float(number)

    normalize_number("min_points", integer=True)
    normalize_number("discount_percentage", maximum=Decimal("100"))
    normalize_number("sort_order", integer=True)

    if "benefits" in values:
        benefits = values["benefits"]
        if benefits is None:
            values["benefits"] = []
        elif isinstance(benefits, str):
            values["benefits"] = [item.strip() for item in benefits.splitlines() if item.strip()]
        elif isinstance(benefits, list):
            values["benefits"] = [str(item).strip() for item in benefits if str(item).strip()]
        else:
            raise HTTPException(status_code=422, detail="invalid_loyalty_benefits")

    return values


@router.patch("/api/loyalty/admin/tiers/{tier_id}")
async def api_loyalty_admin_update_tier(tier_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = _normalize_loyalty_tier_admin_body(await request.json(), partial=True)
    if not body:
        raise HTTPException(status_code=422, detail="loyalty_tier_update_empty")
    row = await _api_update(session, "loyalty_tiers", tier_id, body, staff, notify_customer=False)
    await session.commit()
    return {"data": row}


@router.delete("/api/loyalty/admin/tiers/{tier_id}")
async def api_loyalty_admin_delete_tier(tier_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await _api_delete(session, "loyalty_tiers", tier_id, staff.id)
    await session.commit()
    return {"ok": True}


@router.post("/api/loyalty/admin/tiers", status_code=201)
async def api_loyalty_admin_create_tier(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = _normalize_loyalty_tier_admin_body(await request.json(), partial=False)
    body = {
        **body,
        "status": "active",
        "is_active": True,
    }
    row = await _api_create(session, "loyalty_tiers", body, staff)
    await session.commit()
    return {"data": row}


@router.patch("/api/loyalty/admin/settings")
async def api_loyalty_admin_update_settings(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    model = MODEL_BY_TABLE["loyalty_settings"]
    rows = await _rows(session, "loyalty_settings", clauses=(model.name == "default",), limit=1)
    row = rows[0] if rows else model(name="default", status="active", is_active=True, extra_data={})
    if not rows:
        session.add(row)
    raw_active = body.get("is_active", body.get("loyalty_active"))
    if isinstance(raw_active, bool):
        row.is_active = raw_active
        row.status = "active" if raw_active else "inactive"
    row.extra_data = _jsonable(body)
    await session.commit()
    return {"data": _loyalty_settings_payload(row)}


@router.post("/api/loyalty/admin/points", status_code=201)
async def api_loyalty_admin_points(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    user_id = uuid.UUID(str(body.get("user_id") or body.get("userId")))
    points = Decimal(str(body.get("points") or body.get("amount") or 0))
    loyalty_model = MODEL_BY_TABLE["user_loyalty"]
    rows = await _rows(session, "user_loyalty", clauses=(loyalty_model.user_id == user_id,), limit=1)
    loyalty = rows[0] if rows else loyalty_model(user_id=user_id, status="active", balance=0, extra_data={})
    if not rows:
        session.add(loyalty)
        await session.flush()
    loyalty.balance = Decimal(str(loyalty.balance or 0)) + points
    row = await _api_create(session, "points_transactions", {
        "user_id": user_id,
        "amount": points,
        "type": body.get("type") or "adjustment",
        "description": body.get("description") or "",
    }, staff)
    await session.commit()
    return {"data": row}


def _public_product_review_filters(product_id: uuid.UUID):
    review_model = MODEL_BY_TABLE["product_reviews"]
    columns = review_model.__table__.c
    clauses = [columns.product_id == product_id]
    if "deleted_at" in columns:
        clauses.append(columns.deleted_at.is_(None))
    if "status" in columns:
        # Product reviews are published immediately after the verified
        # purchase check. Keep only explicit moderation outcomes hidden so
        # legacy pending rows become visible after this workflow change.
        clauses.append(
            ~func.lower(func.coalesce(columns.status, "")).in_(
                REVIEW_HIDDEN_STATUSES
            )
        )
    return review_model, columns, clauses


REVIEW_APPROVED_STATUSES = ("approved", "active", "published", "visible", "live", "accepted", "approve", "accept")
REVIEW_HIDDEN_STATUSES = ("rejected", "declined", "denied", "hidden", "blocked", "inactive", "disabled", "deleted")
REVIEW_ORDER_STATUSES = (
    "delivered",
    "completed",
    "received",
    "customer_received",
    "fulfilled",
)
STORE_REVIEW_EXCLUDED_ORDER_STATUSES = (
    "cancelled",
    "canceled",
    "rejected",
    "declined",
    "refunded",
    "deleted",
)
MAX_REVIEW_IMAGES = 5
MAX_REVIEW_COMMENT_LENGTH = 1000


def _normalize_store_review_status_payload(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid_review_status_payload")
    values = dict(body)
    if "is_approved" in values or "is_rejected" in values:
        approved = values.get("is_approved") is True or str(values.get("is_approved") or "").strip().lower() in {"true", "1", "yes"}
        rejected = values.get("is_rejected") is True or str(values.get("is_rejected") or "").strip().lower() in {"true", "1", "yes"}
        values["status"] = "rejected" if rejected else "approved" if approved else "pending"
    return values


def _review_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value).strip()


def _review_bool(value: Any, *, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() not in {"", "0", "false", "no", "off"}


async def _has_customer_store_order(
    session: AsyncSession,
    user_id: uuid.UUID,
) -> bool:
    """Return whether the customer has received/completed at least one order."""
    reason, _ = await _customer_store_review_eligibility(session, user_id)
    return reason == "eligible"


def _store_review_order_is_delivered(status: Any, extra_data: Any) -> bool:
    normalized_status = str(status or "").strip().lower().replace("-", "_")
    if normalized_status in REVIEW_ORDER_STATUSES:
        return True
    if not isinstance(extra_data, dict):
        return False
    for key in (
        "customer_received_at",
        "customerReceivedAt",
        "received_at",
        "receivedAt",
    ):
        value = extra_data.get(key)
        if value not in (None, "", False):
            return True
    return False


async def _customer_store_review_eligibility(
    session: AsyncSession,
    user_id: uuid.UUID,
) -> tuple[str, bool]:
    """Return a precise review gate reason and whether any order exists.

    A pending or processing order is not enough to review the app. It is kept
    as ``has_order`` so the client can explain that the customer must wait for
    delivery instead of incorrectly saying that no order exists.
    """
    has_order = False
    for table in ("orders", "local_shopping_requests", "international_orders"):
        model = MODEL_BY_TABLE.get(table)
        if model is None or not all(
            hasattr(model, field)
            for field in ("id", "user_id", "status", "deleted_at", "extra_data")
        ):
            continue
        result = await session.execute(
            select(model.status, model.extra_data)
            .where(
                model.user_id == user_id,
                func.lower(func.coalesce(model.status, "")).notin_(
                    STORE_REVIEW_EXCLUDED_ORDER_STATUSES
                ),
                model.deleted_at.is_(None),
            )
        )
        for status, extra_data in result.all():
            has_order = True
            if _store_review_order_is_delivered(status, extra_data):
                return "eligible", True
    return ("not_delivered" if has_order else "not_purchased"), has_order


async def _review_account_name(session: AsyncSession, user: User) -> str:
    result = await session.execute(
        select(Profile.full_name)
        .where(Profile.user_id == user.id, Profile.deleted_at.is_(None))
        .limit(1)
    )
    profile_name = _review_text(result.scalar_one_or_none())
    return profile_name or "عميل رفاهية التسوق"


def _normalize_review_images(value: Any, request: Request | None = None) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise HTTPException(status_code=422, detail="review_images_must_be_a_list")
    if len(value) > MAX_REVIEW_IMAGES:
        raise HTTPException(status_code=422, detail="review_images_limit_exceeded")

    settings = get_settings()
    allowed_origins = {
        str(settings.api_base_url).rstrip("/").lower(),
        str(settings.r2_public_base_url).rstrip("/").lower(),
    }
    if request is not None:
        allowed_origins.add(str(request.base_url).rstrip("/").lower())

    normalized: list[str] = []
    for raw in value:
        if not isinstance(raw, str):
            raise HTTPException(status_code=422, detail="invalid_review_image")
        candidate = raw.strip()
        if not candidate or len(candidate) > 1000:
            raise HTTPException(status_code=422, detail="invalid_review_image")
        if candidate.lower().startswith(("data:", "blob:", "file:", "javascript:")):
            raise HTTPException(status_code=422, detail="invalid_review_image")
        if candidate.startswith("uploads/"):
            candidate = f"/{candidate}"
        if candidate.startswith("/uploads/"):
            if not FileStorage.is_public_relative_path(candidate[len("/uploads/") :]):
                raise HTTPException(status_code=422, detail="invalid_review_image")
        elif candidate.startswith("http://") or candidate.startswith("https://"):
            parsed = urlparse(candidate)
            origin = f"{parsed.scheme}://{parsed.netloc}".lower()
            is_allowed_api_url = origin in allowed_origins and parsed.path.startswith("/uploads/")
            is_allowed_r2_url = (
                bool(str(settings.r2_public_base_url).strip())
                and origin == str(settings.r2_public_base_url).rstrip("/").lower()
            )
            if not (is_allowed_api_url or is_allowed_r2_url) or parsed.query or parsed.fragment:
                raise HTTPException(status_code=422, detail="invalid_review_image")
        else:
            raise HTTPException(status_code=422, detail="invalid_review_image")
        if candidate not in normalized:
            normalized.append(candidate)
    return normalized


def _notification_recipient_is_customer(profile: Profile | None, explicit_roles: set[str]) -> bool:
    """Use the same customer role fallback as authentication for legacy accounts."""
    if explicit_roles:
        return "customer" in explicit_roles
    if profile is None:
        return False
    profile_roles = _roles_from_any(profile.classification)
    profile_roles.update(_roles_from_any(profile.extra_data))
    return "customer" in profile_roles


def _review_input_values(body: Any, request: Request) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="review_payload_must_be_an_object")
    raw_rating = body.get("rating")
    if isinstance(raw_rating, bool):
        raise HTTPException(status_code=422, detail="rating_must_be_between_1_and_5")
    try:
        rating = int(raw_rating)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="rating_must_be_between_1_and_5")
    if rating < 1 or rating > 5:
        raise HTTPException(status_code=422, detail="rating_must_be_between_1_and_5")
    comment = _review_text(body.get("comment", body.get("body", "")))
    if len(comment) > MAX_REVIEW_COMMENT_LENGTH:
        raise HTTPException(status_code=422, detail="review_comment_limit_exceeded")
    images = _normalize_review_images(body.get("review_images", body.get("reviewImages", [])), request)
    return {"rating": rating, "comment": comment, "review_images": images}


async def _public_review_product(session: AsyncSession, product_id: uuid.UUID) -> Product:
    result = await session.execute(
        select(Product).where(Product.id == product_id, *public_product_clauses(Product))
    )
    return validate_public_product_or_404(result.scalar_one_or_none())


async def _eligible_review_order_id(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    product_id: uuid.UUID,
) -> uuid.UUID | None:
    # Delivery is the review gate. Payment status stays independent because
    # cash-on-delivery and legacy orders can remain pending after fulfillment.
    # Read the receipt marker as a fallback for legacy orders whose status was
    # not migrated even though the customer confirmed delivery.
    result = await session.execute(
        select(Order.id, Order.status, Order.extra_data)
        .join(OrderItem, OrderItem.order_id == Order.id)
        .where(
            Order.user_id == user_id,
            OrderItem.product_id == product_id,
            Order.deleted_at.is_(None),
        )
        .order_by(Order.created_at.desc())
        .limit(50)
    )
    for order_id, status, extra_data in result.all():
        normalized_status = str(status or "").strip().lower()
        if normalized_status in REVIEW_ORDER_STATUSES:
            return order_id
        if isinstance(extra_data, dict) and any(
            str(extra_data.get(key) or "").strip()
            for key in ("customer_received_at", "customerReceivedAt")
        ):
            return order_id
    return None


async def _review_eligibility(
    session: AsyncSession,
    *,
    user: User,
    product_id: uuid.UUID,
) -> dict[str, Any]:
    await _public_review_product(session, product_id)
    review_model, columns, _ = _public_product_review_filters(product_id)
    existing_id = (
        await session.execute(
            select(review_model.id)
            .where(
                columns.user_id == user.id,
                columns.product_id == product_id,
                columns.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing_id:
        return {
            "can_review": False,
            "reason": "already_reviewed",
            "message": "لديك تقييم سابق لهذا المنتج.",
            "order_id": None,
            "review_id": str(existing_id),
            "has_review": True,
        }

    eligible_order_id = await _eligible_review_order_id(
        session, user_id=user.id, product_id=product_id
    )
    if eligible_order_id:
        return {
            "can_review": True,
            "reason": "eligible",
            "message": "يمكنك الآن تقييم المنتج بعد استلام طلبك.",
            "order_id": str(eligible_order_id),
            "eligible_order_id": str(eligible_order_id),
            "has_review": False,
        }

    any_order = (
        await session.execute(
            select(Order.id)
            .join(OrderItem, OrderItem.order_id == Order.id)
            .where(
                Order.user_id == user.id,
                OrderItem.product_id == product_id,
                Order.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if any_order:
        return {
            "can_review": False,
            "reason": "not_delivered",
            "message": "سيظهر التقييم بعد استلام الطلب.",
            "order_id": None,
            "has_review": False,
        }
    return {
        "can_review": False,
        "reason": "not_purchased",
        "message": "يمكنك تقييم المنتج بعد شرائه واستلامه.",
        "order_id": None,
        "has_review": False,
    }


async def _product_review_response(session: AsyncSession, row: Any) -> dict[str, Any]:
    raw = serialize_record(row)
    status = str(raw.get("status") or "").lower()
    is_hidden = status in REVIEW_HIDDEN_STATUSES
    profile = (
        await session.execute(
            select(Profile)
            .where(Profile.user_id == getattr(row, "user_id", None), Profile.deleted_at.is_(None))
            .limit(1)
        )
    ).scalar_one_or_none()
    stored_images = getattr(row, "review_images", None)
    images = [item for item in stored_images if isinstance(item, str)] if isinstance(stored_images, list) else []
    return {
        "id": str(row.id),
        "product_id": str(row.product_id),
        "rating": int(getattr(row, "rating", 0) or 0),
        "comment": _review_text(getattr(row, "comment", None) or getattr(row, "body", None)) or None,
        "review_images": images,
        "is_approved": not is_hidden,
        "is_verified_purchase": bool(getattr(row, "is_verified_purchase", False)),
        "created_at": raw.get("created_at"),
        "updated_at": raw.get("updated_at"),
        "reviewer_name": getattr(profile, "full_name", None) or "عميل",
        "reviewer_avatar_url": getattr(profile, "avatar_url", None),
    }


@router.get("/api/reviews/products/{product_id}")
async def api_public_product_reviews(
    product_id: uuid.UUID,
    limit: int = Query(20, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
):
    review_model, columns, clauses = _public_product_review_filters(product_id)
    statement = select(review_model).where(*clauses)
    if "created_at" in columns:
        statement = statement.order_by(columns.created_at.desc())
    result = await session.execute(statement.limit(limit))
    return {"data": [await _product_review_response(session, row) for row in result.scalars()]}


@router.get("/api/reviews/products/{product_id}/stats")
async def api_public_product_review_stats(product_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    review_model, columns, clauses = _public_product_review_filters(product_id)
    if "rating" not in columns:
        return {"average": 0, "count": 0, "distribution": [0, 0, 0, 0, 0]}
    rating = columns.rating
    aggregate = await session.execute(
        select(func.avg(rating), func.count(rating)).select_from(review_model).where(*clauses)
    )
    average, count = aggregate.one()
    grouped = await session.execute(
        select(rating, func.count(rating)).select_from(review_model).where(*clauses).group_by(rating)
    )
    distribution = [0, 0, 0, 0, 0]
    for raw_rating, raw_count in grouped.all():
        try:
            index = int(raw_rating) - 1
        except (TypeError, ValueError):
            continue
        if 0 <= index < len(distribution):
            distribution[index] = int(raw_count or 0)
    return {"average": round(float(average or 0), 2), "count": int(count or 0), "distribution": distribution}


@router.get("/api/reviews/products/{product_id}/eligibility")
async def api_product_review_eligibility(
    product_id: uuid.UUID,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    return await _review_eligibility(session, user=user, product_id=product_id)


@router.get("/api/reviews/products/{product_id}/mine")
async def api_my_product_review(
    product_id: uuid.UUID,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    await _public_review_product(session, product_id)
    review_model, columns, _ = _public_product_review_filters(product_id)
    result = await session.execute(
        select(review_model)
        .where(
            columns.product_id == product_id,
            columns.user_id == user.id,
            columns.deleted_at.is_(None),
        )
        .order_by(columns.created_at.desc())
        .limit(1)
    )
    row = result.scalar_one_or_none()
    return {"data": await _product_review_response(session, row) if row else None}


@router.post("/api/reviews/products/{product_id}", status_code=201)
async def api_create_product_review(
    product_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    await _public_review_product(session, product_id)
    values = _review_input_values(await request.json(), request)
    eligibility = await _review_eligibility(session, user=user, product_id=product_id)
    if not eligibility["can_review"]:
        raise HTTPException(status_code=403, detail=eligibility["reason"])

    review_model = MODEL_BY_TABLE["product_reviews"]
    row = review_model(
        user_id=user.id,
        product_id=product_id,
        order_id=uuid.UUID(str(eligibility["order_id"])),
        status="approved",
        title="Product review",
        body=values["comment"],
        rating=values["rating"],
        comment=values["comment"],
        review_images=values["review_images"],
        is_verified_purchase=True,
        is_approved=True,
        extra_data={},
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    payload = await _product_review_response(session, row)
    await session.commit()
    return {"data": payload}


@router.patch("/api/reviews/{review_id}")
async def api_update_product_review(
    review_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    review_model = MODEL_BY_TABLE["product_reviews"]
    columns = review_model.__table__.c
    result = await session.execute(
        select(review_model).where(
            columns.id == review_id,
            columns.user_id == user.id,
            columns.deleted_at.is_(None),
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="review_not_found")
    values = _review_input_values(await request.json(), request)
    row.rating = values["rating"]
    row.comment = values["comment"]
    row.body = values["comment"]
    row.review_images = values["review_images"]
    row.status = "approved"
    row.is_approved = True
    await session.flush()
    await session.refresh(row)
    payload = await _product_review_response(session, row)
    await session.commit()
    return {"data": payload}


@router.delete("/api/reviews/{review_id}")
async def api_delete_product_review(
    review_id: uuid.UUID,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    review_model = MODEL_BY_TABLE["product_reviews"]
    columns = review_model.__table__.c
    result = await session.execute(
        select(review_model).where(
            columns.id == review_id,
            columns.user_id == user.id,
            columns.deleted_at.is_(None),
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="review_not_found")
    product_id = str(row.product_id)
    review_images = list(getattr(row, "review_images", None) or [])
    row.deleted_at = datetime.now(timezone.utc)
    row.status = "deleted"
    await session.commit()
    return {"data": {"deleted": True, "product_id": product_id, "review_images": review_images}}


@router.patch("/api/reviews/products/{review_id}/status")
async def api_update_product_review_status(
    review_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    """Moderate a product review through the server-owned staff workflow."""
    body = _normalize_store_review_status_payload(await request.json())
    requested_status = str(body.get("status") or "").strip().lower()
    is_rejected = requested_status in {
        "rejected",
        "declined",
        "denied",
        "hidden",
        "blocked",
        "inactive",
        "disabled",
    }
    is_approved = requested_status in REVIEW_APPROVED_STATUSES
    if not is_approved and not is_rejected:
        raise HTTPException(status_code=422, detail="invalid_product_review_status")

    review_model = MODEL_BY_TABLE["product_reviews"]
    row = await session.get(review_model, review_id, with_for_update=True)
    if row is None or getattr(row, "deleted_at", None) is not None:
        raise HTTPException(status_code=404, detail="review_not_found")

    canonical_status = "approved" if is_approved else "rejected"
    row.status = canonical_status
    row.is_approved = is_approved
    metadata = dict(getattr(row, "extra_data", None) or {})
    metadata.update(
        {
            "reviewed_by": str(staff.id),
            "reviewed_at": datetime.now(timezone.utc).isoformat(),
            "moderation_status": canonical_status,
        }
    )
    admin_notes = _review_text(body.get("admin_notes"))
    if admin_notes:
        metadata["admin_notes"] = admin_notes
    row.extra_data = metadata

    if is_approved:
        await NotificationService(session).create_notification(
            NotificationPayload(
                user_id=row.user_id,
                title="تم قبول تقييمك للمنتج",
                body="شكرًا لمشاركتك تجربتك. تمت الموافقة على تقييمك وسيظهر للعملاء.",
                notification_type="product_review_approved",
                category="system",
                action_url=f"/products/{row.product_id}",
                deduplication_key=f"product-review-approved:{review_id}",
                delivery_channels=("in_app", "mobile_push", "web_push"),
            )
        )
    await session.commit()
    return {"data": await _product_review_response(session, row)}


@router.post("/api/reviews/store", status_code=201)
async def api_create_store_review(request: Request, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    values = _review_input_values(body, request)
    if not values["comment"]:
        raise HTTPException(status_code=422, detail="review_comment_required")

    existing = await fetch_user_store_review(session, user.id)
    if existing and existing.get("id"):
        raise HTTPException(status_code=409, detail="review_already_submitted")
    account_name = await _review_account_name(session, user)
    show_name = _review_bool(
        body.get("show_name", body.get("showName")),
        default=True,
    )
    display_name = account_name if show_name else mask_store_review_name(account_name)

    row = await create_handover_store_review(
        session,
        user_id=user.id,
        rating=values["rating"],
        comment=values["comment"],
        customer_name=display_name,
    )
    if row == {}:
        raise HTTPException(status_code=409, detail="review_already_submitted")
    if row is None:
        row = await _api_create(
            session,
            "store_reviews",
            {
                "user_id": user.id,
                "title": account_name,
                "body": values["comment"],
                "rating": values["rating"],
                "comment": values["comment"],
                "customer_name": account_name,
                "show_name": show_name,
                "status": "pending",
            },
            user,
        )
    await session.commit()
    return {"data": row}


@router.patch("/api/reviews/store/{review_id}/status")
async def api_update_store_review_status(review_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = _normalize_store_review_status_payload(await request.json())
    status = str(body.get("status") or "pending").strip().lower()
    is_rejected = status in {"rejected", "declined", "denied", "hidden", "blocked", "inactive", "disabled"}
    is_approved = not is_rejected and status in REVIEW_APPROVED_STATUSES
    row = await update_handover_store_review_status(
        session,
        review_id=review_id,
        status=status,
        is_approved=is_approved,
        is_rejected=is_rejected,
        admin_notes=_review_text(body.get("admin_notes")) or None,
    )
    if row == {}:
        raise HTTPException(status_code=404, detail="review_not_found")
    if row is None:
        row = await _api_update(session, "store_reviews", review_id, body, staff)
    await session.commit()
    if row.get("user_id") and (row.get("is_approved") is True or row.get("status") in {"approved", "active", "published"}):
        try:
            await NotificationService(session).create_notification(NotificationPayload(
                user_id=uuid.UUID(str(row["user_id"])), title="تم قبول تقييمك",
                body="شكرًا لمشاركتنا تجربتك. تمت الموافقة على تقييمك في رفاهية التسوق.",
                notification_type="store_review_approved", category="system", action_url="/",
                deduplication_key=f"store-review-approved:{review_id}",
                delivery_channels=("in_app", "mobile_push", "web_push"),
            ))
            await session.commit()
        except SQLAlchemyError:
            await session.rollback()
            logger.warning("Store-review approval saved, but its notification could not be created", exc_info=True)
    return {"data": row}


@router.delete("/api/reviews/store/{review_id}")
async def api_delete_store_review(review_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("store_reviews", request, session, staff, review_id, "delete")


@router.post("/api/partnership/apply", status_code=201)
async def api_public_create_partner_application(
    request: Request,
    user: User | None = Depends(optional_user),
    session: AsyncSession = Depends(get_session),
):
    """Accept the public merchant application form.

    The management endpoint below remains staff-only.  Keeping this public
    submission route separate prevents a storefront customer from being
    evaluated by the staff authorization dependency.
    """
    body = await request.json()
    business_name = str(body.get("businessName") or body.get("name") or "").strip()
    email = str(body.get("email") or "").strip().lower()
    phone_digits = re.sub(r"\D", "", str(body.get("phone") or ""))
    phone = phone_digits[3:] if phone_digits.startswith("967") and len(phone_digits) == 12 else phone_digits
    business_type = str(body.get("businessType") or "").strip()
    description = str(body.get("description") or "").strip()

    if len(business_name) < 2:
        raise HTTPException(
            status_code=422,
            detail={"code": "partner_business_name_invalid", "message": "اسم النشاط التجاري يجب أن يكون حرفين على الأقل."},
        )
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(
            status_code=422,
            detail={"code": "partner_email_invalid", "message": "يرجى إدخال بريد إلكتروني صحيح."},
        )
    if not re.fullmatch(r"7\d{8}", phone):
        raise HTTPException(
            status_code=422,
            detail={"code": "partner_phone_invalid", "message": "رقم الهاتف اليمني يجب أن يكون 9 أرقام ويبدأ بالرقم 7."},
        )

    application_model = MODEL_BY_TABLE["partner_applications"]
    duplicate_matchers = [
        func.lower(application_model.email) == email,
        application_model.phone == phone,
    ]
    if user is not None:
        duplicate_matchers.append(application_model.user_id == user.id)
    duplicate_clauses = [
        application_model.deleted_at.is_(None),
        func.lower(application_model.status).in_(
            MERCHANT_APPLICATION_REVIEW_STATUSES
            + MERCHANT_APPLICATION_ACTIVE_STATUSES
        ),
        or_(*duplicate_matchers),
    ]
    duplicate = (
        await session.execute(
            select(application_model)
            .where(*duplicate_clauses)
            .order_by(application_model.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if duplicate is not None:
        duplicate_email = str(getattr(duplicate, "email", "") or "").strip().lower() == email
        duplicate_phone = str(getattr(duplicate, "phone", "") or "").strip() == phone
        if user is not None and getattr(duplicate, "user_id", None) == user.id:
            code = "partner_application_exists"
            message = "لديك طلب تسجيل كتاجر قيد المراجعة أو تم اعتماده مسبقًا."
        elif duplicate_email:
            code = "partner_application_email_exists"
            message = "يوجد طلب مرتبط بهذا البريد الإلكتروني مسبقًا."
        elif duplicate_phone:
            code = "partner_application_phone_exists"
            message = "يوجد طلب مرتبط برقم الهاتف هذا مسبقًا."
        else:
            code = "partner_application_exists"
            message = "يوجد طلب تاجر مشابه قيد المراجعة مسبقًا."
        raise HTTPException(status_code=409, detail={"code": code, "message": message})

    application_user = user
    if application_user is None:
        existing_user = (
            await session.execute(select(User).where(func.lower(User.email) == email))
        ).scalar_one_or_none()
        if existing_user is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "partner_application_login_required",
                    "message": "هذا البريد مسجل مسبقًا. سجل الدخول ثم أرسل طلب الانضمام كتاجر.",
                },
            )
        application_user = await create_user(
            session,
            email=email,
            password=f"Partner-{uuid.uuid4()}-9A",
            full_name=business_name,
            phone=phone,
            city=body.get("city"),
            role="customer",
        )

    row = await _create_resource_row(
        session,
        "partner_applications",
        {
            "user_id": application_user.id,
            "name": business_name,
            "email": email,
            "phone": phone,
            "status": "pending",
            "description": description,
            "business_type": business_type or None,
        },
    )
    await session.commit()
    return {"data": row}


@router.post("/api/partnership/applications", status_code=201)
async def api_create_partner_application(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    user_id = body.get("user_id") or body.get("userId")
    if not user_id:
        user = await create_user(
            session,
            email=str(body.get("email") or f"partner-{uuid.uuid4()}@example.com"),
            password=f"Partner-{uuid.uuid4()}-9A",
            full_name=str(body.get("businessName") or body.get("name") or "Partner applicant"),
            phone=body.get("phone"),
            city=body.get("city"),
            role="customer",
        )
        user_id = user.id
    row = await _api_create(session, "partner_applications", {
        **body,
        "user_id": uuid.UUID(str(user_id)),
        "name": body.get("name") or body.get("businessName") or "Partner applicant",
        "status": body.get("status") or "pending",
    }, staff)
    await session.commit()
    return {"data": row}


@router.patch("/api/partnership/applications/{application_id}/status")
async def api_partner_application_status(application_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("partner_applications", request, session, staff, application_id, "update")


@router.patch("/api/partnership/applications/{application_id}/reject")
async def api_reject_partner_application(application_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    model = MODEL_BY_TABLE["partner_applications"]
    row = await session.get(model, application_id)
    if row is None:
        raise HTTPException(status_code=404, detail="application_not_found")
    row.status = "rejected"
    row.extra_data = {**(row.extra_data or {}), **_jsonable(body)}
    if row.user_id:
        reason = str(body.get("reason") or body.get("rejectionReason") or "").strip()
        await NotificationService(session).create_notification(
            NotificationPayload(
                user_id=row.user_id,
                title="تم رفض طلب التاجر",
                body=f"سبب الرفض: {reason}" if reason else "تم رفض طلب التاجر. راجع البيانات ثم تواصل مع الدعم.",
                notification_type="partner_application_rejected",
                category="partner",
                priority="high",
                action_url="/partner/applications",
                entity_type="partner_applications",
                entity_id=str(row.id),
                payload={
                    "title_en": "Your merchant application was rejected",
                    "body_en": f"Reason for rejection: {reason}" if reason else "Please review your merchant application and contact support if needed.",
                    "deep_link": "/partner/applications",
                    **({"rejectionReason": reason} if reason else {}),
                },
                created_by=staff.id,
                deduplication_key=f"partner-application-review:{row.id}:rejected",
            )
        )
    await session.commit()
    return {"data": serialize_record(row)}


@router.post("/api/partnership/applications/{application_id}/approve")
async def api_approve_partner_application(application_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    result = await execute_function(
        "approve_partner_application",
        {**body, "application_id": str(application_id)},
        staff,
        session,
        request,
    )
    await session.commit()
    application = result.get("application") or {}
    return {
        "data": {
            "applicationId": application.get("id"),
            "userId": application.get("user_id"),
            "application": application,
        }
    }


async def _ensure_partner_account(
    session: AsyncSession,
    body: dict[str, Any],
    staff: User,
    request: Request,
) -> tuple[User, Profile, Any, Any, bool]:
    raw_user_id = body.get("userId") or body.get("user_id") or body.get("partner_id")
    created = False
    if raw_user_id:
        try:
            user_id = uuid.UUID(str(raw_user_id))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="invalid_partner_user")
        partner_user = await session.get(User, user_id, with_for_update=True)
        if partner_user is None or partner_user.deleted_at is not None:
            raise HTTPException(status_code=404, detail="partner_user_not_found")
    else:
        email = _first_text(body.get("email")).lower()
        password = str(body.get("password") or "")
        full_name = _first_text(body.get("fullName"), body.get("full_name"), body.get("name"))
        if not email:
            raise HTTPException(status_code=422, detail="partner_email_required")
        if not full_name:
            raise HTTPException(status_code=422, detail="partner_name_required")
        if not password:
            raise HTTPException(status_code=422, detail="partner_password_required")
        partner_user = await create_user(
            session,
            email=email,
            password=password,
            full_name=full_name,
            phone=_first_text(body.get("phone")) or None,
            city=_first_text(body.get("city")) or None,
            extra_data={
                key: value
                for key, value in {
                    "address": body.get("address"),
                    "governorate": body.get("governorate"),
                    "notes": body.get("notes"),
                }.items()
                if value not in (None, "")
            },
            role="customer",
        )
        created = True

    security = await account_security_for(session, partner_user.id, for_update=True)
    was_inactive = not bool(partner_user.is_active) or security.account_status != "active"
    partner_user.is_active = True
    security.account_status = "active"
    security.disabled_at = None
    if was_inactive:
        await bump_security_version(session, partner_user, reason="partner_account_enabled", request=request)

    role = await session.get(UserRole, {"user_id": partner_user.id, "role": "partner"})
    if role is None:
        session.add(UserRole(user_id=partner_user.id, role="partner"))

    profile_result = await session.execute(
        select(Profile).where(Profile.user_id == partner_user.id).with_for_update()
    )
    profile = profile_result.scalars().first()
    if profile is None:
        profile = Profile(
            id=partner_user.id,
            user_id=partner_user.id,
            email=partner_user.email,
            full_name=_first_text(body.get("fullName"), body.get("full_name"), body.get("name"), default="تاجر"),
            phone=_first_text(body.get("phone")) or None,
            city=_first_text(body.get("city")) or None,
            extra_data={},
        )
        session.add(profile)
    profile.deleted_at = None
    profile.email = profile.email or partner_user.email
    profile.full_name = profile.full_name or _first_text(body.get("fullName"), body.get("full_name"), body.get("name"), default="تاجر")
    profile.phone = profile.phone or _first_text(body.get("phone")) or None
    profile.city = profile.city or _first_text(body.get("city")) or None
    profile_extra = dict(profile.extra_data or {})
    for key in ("address", "governorate", "notes"):
        if body.get(key) not in (None, ""):
            profile_extra[key] = _jsonable(body[key])
    profile.extra_data = profile_extra

    storefront_model = MODEL_BY_TABLE["partner_storefronts"]
    storefront_result = await session.execute(
        select(storefront_model)
        .where(or_(storefront_model.user_id == partner_user.id, storefront_model.partner_id == partner_user.id))
        .order_by(storefront_model.created_at.asc())
        .with_for_update()
    )
    storefront = storefront_result.scalars().first()
    if storefront is None:
        storefront = storefront_model(
            user_id=partner_user.id,
            partner_id=partner_user.id,
            # A merchant storefront must never be initialized from the
            # account owner's personal name. Use an explicit store name or a
            # neutral storefront placeholder until the merchant supplies one.
            name=_first_text(body.get("storeName"), body.get("store_name"), default="متجر التاجر"),
            email=partner_user.email,
            phone=profile.phone,
            status="active",
            is_active=True,
        )
        session.add(storefront)
    else:
        storefront.user_id = storefront.user_id or partner_user.id
        storefront.partner_id = storefront.partner_id or partner_user.id
        storefront.name = storefront.name or _first_text(body.get("storeName"), body.get("store_name"), default="متجر التاجر")
        storefront.email = storefront.email or partner_user.email
        storefront.phone = storefront.phone or profile.phone
        storefront.status = "active"
        storefront.is_active = True
        storefront.deleted_at = None

    contract_model = MODEL_BY_TABLE["partner_contracts"]
    contract = await _latest_partner_contract(session, partner_user.id, for_update=True)
    if contract is None:
        contract = contract_model(
            partner_id=partner_user.id,
            status="active",
            is_active=True,
            extra_data={
                "subscription_status": "pending_payment",
                "subscription_plan": "monthly",
                "subscription_amount": str(get_settings().partner_subscription_amount_yer),
                "subscription_currency": "YER",
                "subscription_period_days": get_settings().partner_subscription_period_days,
            },
        )
        session.add(contract)
    old_share = contract_share(contract)
    rate = _partner_rate(body.get("commissionRate", body.get("commission_rate", body.get("rate", old_share))))
    contract.status = "active"
    contract.is_active = True
    contract.extra_data = {
        **(contract.extra_data or {}),
        "rate": rate,
        "commissionRate": rate,
        **({"notes": _jsonable(body["notes"])} if body.get("notes") not in (None, "") else {}),
    }
    await session.flush()
    if contract_share(contract) != old_share:
        await reprice_merchant_catalog(session, partner_user.id, contract_share(contract))
    return partner_user, profile, storefront, contract, created


@router.post("/api/partnership/partners", status_code=201)
async def api_create_partner_contract(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="partner_payload_required")
    partner_user, profile, storefront, contract, created = await _ensure_partner_account(session, body, staff, request)
    await session.commit()
    return {
        "data": {
            "id": str(partner_user.id),
            "userId": str(partner_user.id),
            "partnerId": str(partner_user.id),
            "created": created,
            "name": profile.full_name or storefront.name,
            "email": partner_user.email,
            "storefront": serialize_record(storefront),
            "contract": serialize_record(contract),
        }
    }


@router.patch("/api/partnership/partners/{partner_id}/commission")
async def api_update_partner_commission(partner_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["partner_contracts"]
    row = await _latest_partner_contract(session, partner_id, for_update=True)
    if row is None:
        row = model(partner_id=partner_id, status="active", is_active=True, extra_data={})
        session.add(row)
    old_share = contract_share(row)
    body = await request.json()
    rate = _partner_rate(body.get("commissionRate", body.get("rate", body.get("partner_commission_rate", old_share))))
    row.extra_data = {**(row.extra_data or {}), **_jsonable(body), "rate": rate, "commissionRate": rate}
    if contract_share(row) != old_share:
        await reprice_merchant_catalog(session, partner_id, contract_share(row))
    await session.commit()
    return {"data": serialize_record(row)}


@router.delete("/api/partnership/partners/{partner_id}")
async def api_delete_partner_contract(
    partner_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    """Remove a merchant from active listings without leaving a ghost row.

    The old handler deleted only the contract, while the admin list is backed
    by partner_storefronts.  Soft-deleting both records makes the result
    durable after a refresh and keeps an auditable history.  Product removal
    is opt-in and uses the same image-asset cleanup as the normal product
    deletion endpoint.
    """
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="partner_delete_payload_required")
    delete_products = body.get("deactivateProducts", body.get("deactivate_products", False))
    if not isinstance(delete_products, bool):
        raise HTTPException(status_code=422, detail="deactivate_products_must_be_boolean")

    now = datetime.now(timezone.utc)
    removed_storefronts = 0
    removed_contracts = 0
    storefront_model = MODEL_BY_TABLE["partner_storefronts"]
    storefront_rows = await _rows(
        session,
        "partner_storefronts",
        clauses=(or_(storefront_model.partner_id == partner_id, storefront_model.user_id == partner_id),),
        limit=50,
    )
    for storefront in storefront_rows:
        storefront.deleted_at = now
        storefront.is_active = False
        storefront.status = "inactive"
        removed_storefronts += 1

    contract_model = MODEL_BY_TABLE["partner_contracts"]
    contract_rows = await _rows(session, "partner_contracts", clauses=(contract_model.partner_id == partner_id,), limit=50)
    for contract in contract_rows:
        contract.deleted_at = now
        contract.is_active = False
        contract.status = "inactive"
        removed_contracts += 1

    local_merchant_model = MODEL_BY_TABLE.get("local_merchants")
    removed_local_merchants = 0
    if local_merchant_model is not None:
        local_rows = await _rows(session, "local_merchants", clauses=(local_merchant_model.user_id == partner_id,), limit=50)
        for merchant in local_rows:
            merchant.deleted_at = now
            merchant.is_active = False
            merchant.status = "inactive"
            removed_local_merchants += 1

    removed_products = 0
    removed_variants = 0
    removed_assets = 0
    if delete_products:
        product_rows = list(
            (
                await session.execute(
                    select(Product)
                    .where(Product.partner_id == partner_id, Product.deleted_at.is_(None))
                    .with_for_update()
                )
            ).scalars()
        )
        for product in product_rows:
            variants = list(
                (
                    await session.execute(
                        select(ProductVariant)
                        .where(ProductVariant.product_id == product.id, ProductVariant.deleted_at.is_(None))
                        .with_for_update()
                    )
                ).scalars()
            )
            removed_assets += await _delete_product_file_assets(
                session,
                product=product,
                variants=variants,
                actor=staff,
            )
            product.is_active = False
            product.is_featured = False
            product.approval_status = "inactive"
            product.deleted_at = now
            removed_products += 1
            for variant in variants:
                variant.is_active = False
                variant.deleted_at = now
                removed_variants += 1

    await session.commit()
    return {
        "ok": True,
        "removed_storefronts": removed_storefronts,
        "removed_contracts": removed_contracts,
        "removed_local_merchants": removed_local_merchants,
        "removed_products": removed_products,
        "removed_variants": removed_variants,
        "removed_assets": removed_assets,
    }


@router.post("/api/marketing/marketers", status_code=201)
async def api_create_marketer(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = _normalize_marketer_body(
        await _resolve_marketer_user_reference(session, await request.json()),
        for_create=True,
    )
    if await session.get(User, body["user_id"]) is None:
        raise HTTPException(status_code=404, detail="marketer_user_not_found")
    marketer_model = MODEL_BY_TABLE["marketers"]
    duplicate = await session.execute(
        select(marketer_model.id)
        .where(
            marketer_model.user_id == body["user_id"],
            marketer_model.deleted_at.is_(None),
        )
        .limit(1)
    )
    if duplicate.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="marketer_user_already_assigned")
    row = await _api_create(session, "marketers", body, staff)
    if await session.get(UserRole, {"user_id": body["user_id"], "role": "marketer"}) is None:
        session.add(UserRole(user_id=body["user_id"], role="marketer"))
    await session.commit()
    return {"data": _marketer_payload(row)}


@router.patch("/api/marketing/marketers/{marketer_id}")
async def api_update_marketer(marketer_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    marketer_model = MODEL_BY_TABLE["marketers"]
    existing_row = await session.get(marketer_model, marketer_id, with_for_update=True)
    if existing_row is None or existing_row.deleted_at is not None:
        raise HTTPException(status_code=404, detail="marketer_not_found")
    body = _normalize_marketer_body(
        await _resolve_marketer_user_reference(session, await request.json())
    )
    if "user_id" in body and await session.get(User, body["user_id"]) is None:
        raise HTTPException(status_code=404, detail="marketer_user_not_found")
    next_user_id = body.get("user_id", existing_row.user_id)
    duplicate = await session.execute(
        select(marketer_model.id)
        .where(
            marketer_model.user_id == next_user_id,
            marketer_model.id != marketer_id,
            marketer_model.deleted_at.is_(None),
        )
        .limit(1)
    )
    if duplicate.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="marketer_user_already_assigned")
    row = await _api_update(session, "marketers", marketer_id, body, staff)
    if await session.get(UserRole, {"user_id": next_user_id, "role": "marketer"}) is None:
        session.add(UserRole(user_id=next_user_id, role="marketer"))
    await session.commit()
    return {"data": _marketer_payload(row)}


@router.delete("/api/marketing/marketers/{marketer_id}")
async def api_delete_marketer(marketer_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("marketers", request, session, staff, marketer_id, "delete")


@router.post("/api/marketing/commissions/pay")
async def api_pay_marketer_commission(
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    body = await request.json()
    raw_ids = body.get("ids") or body.get("commission_ids") or body.get("commissionIds")
    if not raw_ids:
        raw_id = body.get("commission_id") or body.get("commissionId")
        raw_ids = [raw_id] if raw_id else []
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(status_code=422, detail="commission_ids_required")
    commission_ids = [_uuid(value, "commission_id") for value in raw_ids]
    model = MODEL_BY_TABLE["marketer_commissions"]
    commissions = list(
        (
            await session.execute(
                select(model)
                .where(model.id.in_(commission_ids), model.deleted_at.is_(None))
                .order_by(model.id)
                .with_for_update()
            )
        ).scalars()
    )
    if not commissions:
        raise HTTPException(status_code=404, detail="commission_not_found")
    if len(commissions) != len(set(commission_ids)):
        raise HTTPException(status_code=404, detail="commission_not_found")
    if any(str(commission.status or "").lower() not in PAYABLE_COMMISSION_STATUSES for commission in commissions):
        raise HTTPException(status_code=409, detail="commission_already_paid")
    grouped: dict[uuid.UUID, list[Any]] = {}
    paid_at = datetime.now(timezone.utc).isoformat()
    for commission in commissions:
        commission.status = "paid"
        commission.extra_data = {**(commission.extra_data or {}), "paid_at": paid_at}
        grouped.setdefault(commission.user_id, []).append(commission)
    rows = []
    for user_id, user_commissions in grouped.items():
        rows.append(
            await _api_create(
                session,
                "marketer_payments",
                {
                    "user_id": user_id,
                    "amount": sum((money(item.amount or 0) for item in user_commissions), money(0)),
                    "status": "paid",
                    "currency_code": "YER",
                    "payment_date": paid_at,
                    "notes": body.get("notes") or "",
                    "commissions_paid": [str(item.id) for item in user_commissions],
                },
                staff,
            )
        )
    await session.commit()
    return {"data": rows, "count": len(commissions)}


@router.get("/api/operations/refunds")
async def api_list_refunds(
    orderId: uuid.UUID | None = None,
    userId: uuid.UUID | None = None,
    status: str | None = None,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    aliases = {"pending": ("pending", "requires_manual_action"), "approved": ("approved", "manual_processing")}
    statuses = aliases.get(status, (status,)) if status else ()
    rows = await ReportGenerationService(session).refund_rows(order_id=orderId, user_id=userId, statuses=statuses)
    return {"data": rows}


@router.post("/api/operations/refunds", status_code=201)
async def api_create_refund(
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    order_id = _uuid(body.get("order_id") or body.get("orderId"), "order_id")
    key = str(idempotency_key or body.get("idempotencyKey") or body.get("idempotency_key") or "").strip()
    if not key:
        key = f"operations-refund-{uuid.uuid4().hex}"
    endpoint = "/api/operations/refunds"
    digest = request_hash(body)
    await advisory_xact_lock(session, f"idempotency:{endpoint}:{key}")
    existing = await find_idempotent_refund(
        session,
        actor_id=user.id,
        endpoint=endpoint,
        key=key,
        request_digest=digest,
    )
    if existing is not None:
        response.status_code = 200
        payload = financial_response_row(existing)
        payload["idempotency_replayed"] = True
        return {"data": payload}
    row = await create_refund_request(
        session,
        order_id=order_id,
        body=body,
        staff=user,
        roles=roles,
        idempotency_key=key,
        request_digest=digest,
        endpoint=endpoint,
    )
    return {"data": row}


@router.patch("/api/operations/refunds/{refund_id}/status")
async def api_update_refund_status(
    refund_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    row = await update_refund_workflow_status(
        session,
        refund_id=refund_id,
        body=await request.json(),
        staff=staff,
        roles=roles,
    )
    # A finance completion closes the linked customer return automatically so
    # the customer sees the final state without a second manual transition.
    refund_model = MODEL_BY_TABLE["refunds"]
    refund_record = await session.get(refund_model, refund_id)
    return_id = (getattr(refund_record, "extra_data", {}) or {}).get("return_id") if refund_record is not None else None
    completed = str((getattr(refund_record, "status", None) or "")).lower() in {"completed", "succeeded", "provider_succeeded", "manual_completed"}
    if return_id and completed:
        return_model = MODEL_BY_TABLE["returns"]
        return_record = await session.get(return_model, uuid.UUID(str(return_id)), with_for_update=True)
        if return_record is not None and str(return_record.status or "") != "refunded":
            extra = dict(return_record.extra_data or {})
            extra["history"] = [*(extra.get("history") or []), {"status": "refunded", "at": datetime.now(timezone.utc).isoformat(), "actor": str(staff.id), "refund_id": str(refund_id)}]
            extra["refund_completed_at"] = datetime.now(timezone.utc).isoformat()
            return_record.status = "refunded"
            return_record.extra_data = extra
            return_item_model = MODEL_BY_TABLE["return_items"]
            return_item_rows = list(
                (
                    await session.execute(
                        select(return_item_model).where(
                            return_item_model.return_id == return_record.id,
                            return_item_model.deleted_at.is_(None),
                        )
                    )
                ).scalars()
            )
            for return_item in return_item_rows:
                return_item.status = "refunded"
            order = await session.get(Order, return_record.order_id)
            if order is not None:
                await NotificationService(session).create_notification(
                    NotificationPayload(
                        user_id=order.user_id,
                        title="تم رد مبلغ الإرجاع",
                        body=f"تم رد مبلغ طلب الإرجاع للطلب {order.order_number}.",
                        notification_type="order_return_update",
                        category="order",
                        priority="high",
                        action_type="open_resource",
                        action_url=f"/orders/{order.id}",
                        entity_type="return",
                        entity_id=str(return_record.id),
                        order_id=order.id,
                        payload={"return_id": str(return_record.id), "order_id": str(order.id), "return_status": "refunded"},
                        created_by=staff.id,
                        deduplication_key=f"return-status:{return_record.id}:refunded",
                    )
                )
            await session.commit()
    return {"data": row}


@router.patch("/api/operations/shipping/orders/{order_id}")
async def api_assign_order_shipping(order_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    model = MODEL_BY_TABLE["order_shipping"]
    rows = await _rows(session, "order_shipping", clauses=(model.order_id == order_id,), limit=1)
    row = rows[0] if rows else model(order_id=order_id, status="assigned", fee=0, description="", extra_data={})
    if not rows:
        session.add(row)
        await session.flush()
    row.status = "assigned"
    row.extra_data = {**(row.extra_data or {}), "carrier_id": str(body.get("carrierId") or body.get("carrier_id") or ""), "tracking_number": body.get("trackingNumber") or body.get("tracking_number")}
    await session.commit()
    return {"data": serialize_record(row)}


@router.post("/api/operations/shipping/orders/{order_id}/stage", status_code=201)
async def api_add_order_shipping_stage(order_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    row = await _api_create(session, "shipping_history", {"order_id": order_id, "status": "stage", "notes": body.get("notes") or "", "stage_id": str(body.get("stageId") or body.get("stage_id") or ""), "location": body.get("location")}, staff)
    await session.commit()
    return {"data": row}


@router.get("/api/operations/shipping/shipments/{shipment_id}/history")
async def api_order_shipping_history(shipment_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["shipping_history"]
    rows = await _rows(session, "shipping_history", clauses=(model.extra_data["order_shipping_id"].astext == str(shipment_id),), limit=100)
    if not rows:
        shipping = await session.get(MODEL_BY_TABLE["order_shipping"], shipment_id)
        if shipping is not None:
            rows = await _rows(session, "shipping_history", clauses=(model.order_id == shipping.order_id,), limit=100)
    return {"data": [serialize_record(row) for row in rows]}


@router.post("/api/operations/operational/days/open")
@router.post("/api/operations/operational/days/validate")
@router.post("/api/operations/operational/days/close")
async def api_operational_day_action(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    action = request.url.path.rsplit("/", 1)[-1]
    return await OperationalDayService().action(session, actor=staff, action=action, raw_date=body.get("date"))


@router.patch("/api/operations/operational/alerts/{alert_id}/resolve")
async def api_resolve_operational_alert(alert_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("operational_alerts", request, session, staff, alert_id, "update")


def _international_purchase_link_id(row: Any) -> str | None:
    if isinstance(row, dict):
        nested = row.get("extra_data") or row.get("extraData")
        extra = nested if isinstance(nested, dict) else row
    else:
        extra = dict(getattr(row, "extra_data", None) or {})
    return _canonical_order_link_id(_first_text(extra.get("purchase_id"), extra.get("purchaseId")))


async def _international_order_payloads(session: AsyncSession, rows: list[Any]) -> list[dict[str, Any]]:
    payloads = await RevenueRecognitionService.international_order_financial_payloads(session, rows)
    user_ids = {row.user_id for row in rows if getattr(row, "user_id", None) is not None}
    profiles_by_user: dict[str, dict[str, Any]] = {}
    if user_ids:
        profile_result = await session.execute(
            select(Profile).where(Profile.user_id.in_(user_ids), Profile.deleted_at.is_(None))
        )
        profiles_by_user = {
            str(profile.user_id): serialize_record(profile)
            for profile in profile_result.scalars()
        }
    for row, payload in zip(rows, payloads):
        if not _first_text(payload.get("order_number")):
            payload["order_number"] = _international_order_number_value(
                getattr(row, "id", None),
                getattr(row, "created_at", None),
            )
        profile = profiles_by_user.get(str(row.user_id)) if getattr(row, "user_id", None) else None
        payload["profiles"] = profile
        linked_purchase_id = _international_purchase_link_id(row)
        if linked_purchase_id:
            payload["purchase_id"] = linked_purchase_id
            payload["purchaseId"] = linked_purchase_id
    return payloads


@router.post("/api/admin-shopping/purchases", status_code=201)
async def api_create_international_purchase(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="purchase_payload_required")
    source_site = _first_text(body.get("source_site"), body.get("sourceSite"))
    if not source_site:
        raise HTTPException(status_code=422, detail="source_site_required")
    purchase_number = _first_text(
        body.get("purchase_number"),
        body.get("purchaseNumber"),
        default=f"PUR-{uuid.uuid4().hex[:8].upper()}",
    )
    payload = {
        **body,
        "user_id": staff.id,
        "status": body.get("status") or "draft",
        "amount": body.get("amount") or 0,
        "description": body.get("notes") or body.get("source_url") or source_site,
        "purchase_number": purchase_number,
        "source_site": source_site,
    }
    row = await _api_create(session, "international_purchases", payload, staff)
    await session.commit()
    return {"data": row}


@router.patch("/api/admin-shopping/purchases/{purchase_id}/status")
async def api_update_international_purchase_status(purchase_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("international_purchases", request, session, staff, purchase_id, "update")


@router.get("/api/admin-shopping/international-orders/{order_id}/context")
async def api_international_order_context(order_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await session.get(MODEL_BY_TABLE["international_orders"], order_id)
    if row is None or row.deleted_at is not None:
        raise HTTPException(status_code=404, detail="international_order_not_found")
    profile_result = await session.execute(
        select(Profile)
        .where(Profile.user_id == row.user_id, Profile.deleted_at.is_(None))
        .limit(1)
    )
    payload = (await RevenueRecognitionService.international_order_financial_payloads(session, [row]))[0]
    linked_purchase_id = _international_purchase_link_id(row)
    if linked_purchase_id:
        payload["purchase_id"] = linked_purchase_id
        payload["purchaseId"] = linked_purchase_id
    profile = profile_result.scalar_one_or_none()
    payload["customerProfile"] = serialize_record(profile) if profile is not None else None
    purchases = await _rows(session, "international_purchases", limit=500)
    purchase_payloads = [serialize_record(purchase) for purchase in purchases]
    payload["availablePurchases"] = purchase_payloads
    payload["linkedPurchase"] = next(
        (purchase for purchase in purchase_payloads if _canonical_order_link_id(purchase.get("id")) == linked_purchase_id),
        None,
    )
    return {"data": payload}


async def _create_international_order_status_notification(
    session: AsyncSession,
    *,
    order: Any,
    previous_status: str,
    next_status: str,
    created_by: uuid.UUID,
) -> None:
    ar_status, en_status = _resource_order_status_labels(next_status)
    await NotificationService(session).create_notification(
        NotificationPayload(
            user_id=order.user_id,
            title="تم تحديث حالة طلبك الدولي",
            body=f"حالة طلبك الدولي الآن: {ar_status}.",
            notification_type="order_status",
            category="order",
            priority="high",
            action_type="open_resource",
            action_url=f"/international-orders/{order.id}",
            entity_type="international_orders",
            entity_id=str(order.id),
            order_id=order.id,
            payload={
                "orderId": str(order.id),
                "status": next_status,
                "order_status": next_status,
                "title_en": "Your international order status was updated",
                "body_en": f"Your international order status is now {en_status}.",
                "deep_link": f"/international-orders/{order.id}",
            },
            created_by=created_by,
            source="international_order_status",
            deduplication_key=f"international-order-status:{order.id}:{previous_status}:{next_status}",
        )
    )


@router.patch("/api/admin-shopping/international-orders/{order_id}/status")
@router.patch("/api/admin-shopping/international-orders/{order_id}/assignment")
async def api_patch_international_order(order_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    if not request.url.path.endswith("/status"):
        return await _create_update_delete_resource("international_orders", request, session, staff, order_id, "update")

    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="international_order_status_payload_required")

    model = MODEL_BY_TABLE["international_orders"]
    current = await session.get(model, order_id)
    if current is None or current.deleted_at is not None:
        raise HTTPException(status_code=404, detail="international_order_not_found")

    previous_status = str(current.status or "").strip().lower()
    row = await _api_update(
        session,
        "international_orders",
        order_id,
        body,
        staff,
        notify_customer=False,
    )
    next_status = str(current.status or "").strip().lower()
    notification_created = False
    if "status" in body and current.user_id and previous_status != next_status:
        await _create_international_order_status_notification(
            session,
            order=current,
            previous_status=previous_status,
            next_status=next_status,
            created_by=staff.id,
        )
        notification_created = True

    await session.commit()
    return {
        "data": row,
        "notification": {"in_app": notification_created},
    }


@router.post("/api/admin-shopping/international-orders/{order_id}/pricing")
async def api_price_international_order(order_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="pricing_payload_required")

    model = MODEL_BY_TABLE["international_orders"]
    row = await session.get(model, order_id, with_for_update=True)
    if row is None or row.deleted_at is not None:
        raise HTTPException(status_code=404, detail="international_order_not_found")
    if row.user_id is None:
        raise HTTPException(status_code=422, detail="international_order_customer_required")

    raw_item_prices = body.get("itemPrices")
    if raw_item_prices is None:
        raw_item_prices = body.get("item_prices")
    if not isinstance(raw_item_prices, list) or not raw_item_prices:
        raise HTTPException(status_code=422, detail="item_prices_required")

    normalized_item_prices: list[dict[str, Any]] = []
    items_total = Decimal("0")
    for raw_item in raw_item_prices:
        if not isinstance(raw_item, dict):
            raise HTTPException(status_code=422, detail="invalid_item_price")
        price = _money_from_payload(raw_item.get("price", raw_item.get("unit_price", raw_item.get("final_price"))))
        try:
            quantity = int(raw_item.get("quantity") or 1)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="invalid_quantity")
        if quantity < 1 or quantity > 1000:
            raise HTTPException(status_code=422, detail="invalid_quantity")
        normalized_item_prices.append({"price": format(price, "f"), "quantity": quantity})
        items_total += price * quantity

    shipping_cost = _money_from_payload(body.get("shippingCost", body.get("shipping_cost", 0)))
    service_fee = _money_from_payload(body.get("serviceFee", body.get("service_fee", 0)))
    customs_cost = _money_from_payload(body.get("customsCost", body.get("customs_cost", 0)))
    grand_total = items_total + shipping_cost + service_fee + customs_cost
    if grand_total <= 0:
        raise HTTPException(status_code=422, detail="pricing_total_required")

    currency_code = _first_text(
        body.get("currencyCode"),
        body.get("currency_code"),
        (row.extra_data or {}).get("currency_code"),
        default="YER",
    ).upper()
    if not re.fullmatch(r"[A-Z0-9_-]{2,8}", currency_code):
        raise HTTPException(status_code=422, detail="invalid_currency_code")

    extra = dict(row.extra_data or {})
    existing_items = extra.get("items")
    updated_items = existing_items
    if isinstance(existing_items, list):
        updated_items = []
        for index, existing_item in enumerate(existing_items):
            if not isinstance(existing_item, dict):
                updated_items.append(existing_item)
                continue
            updated_item = dict(existing_item)
            if index < len(normalized_item_prices):
                item_price = Decimal(normalized_item_prices[index]["price"])
                item_quantity = normalized_item_prices[index]["quantity"]
                item_total = item_price * item_quantity
                updated_item.update(
                    {
                        "quantity": item_quantity,
                        "unit_price": format(item_price, "f"),
                        "final_price": format(item_price, "f"),
                        "subtotal": format(item_total, "f"),
                        "line_total": format(item_total, "f"),
                    }
                )
            updated_items.append(updated_item)

    pricing_updated_at = datetime.now(timezone.utc)
    current_status = str(row.status or "").lower()
    if current_status not in {"confirmed", "processing", "processed", "shipping", "shipped", "delivering", "delivered", "cancelled"}:
        row.status = "reviewing"
    row.amount = grand_total
    extra.update(
        {
            "items": _jsonable(updated_items),
            "item_prices": _jsonable(normalized_item_prices),
            "itemPrices": _jsonable(normalized_item_prices),
            "shipping_cost": format(shipping_cost, "f"),
            "shippingCost": format(shipping_cost, "f"),
            "service_fee": format(service_fee, "f"),
            "serviceFee": format(service_fee, "f"),
            "customs_cost": format(customs_cost, "f"),
            "customsCost": format(customs_cost, "f"),
            "currency_code": currency_code,
            "currencyCode": currency_code,
            "final_cost": format(grand_total, "f"),
            "pricing_updated_at": pricing_updated_at.isoformat(),
            "pricing_updated_by": str(staff.id),
        }
    )
    row.extra_data = extra

    custom_message = _first_text(body.get("message"), body.get("notificationMessage"), body.get("notification_message"))
    notification_message = custom_message or (
        f"تم تحديث تسعير طلب الشراء الدولي إلى {format(grand_total, 'f')} {currency_code}. "
        "يرجى مراجعة الطلب وتأكيده للمتابعة."
    )
    if custom_message and f"{format(grand_total, 'f')} {currency_code}" not in custom_message:
        notification_message = f"{custom_message}\n\nالإجمالي الجديد: {format(grand_total, 'f')} {currency_code}"

    notification_created = False
    if row.user_id:
        await NotificationService(session).create_notification(
            NotificationPayload(
                user_id=row.user_id,
                title="تم تحديث تسعير طلبك الدولي",
                body=notification_message,
                notification_type="order_update",
                category="order",
                priority="high",
                action_type="open_order",
                action_url=f"/international-orders/{order_id}",
                entity_type="international_orders",
                entity_id=str(order_id),
                order_id=order_id,
                payload={
                    "orderId": str(order_id),
                    "status": row.status,
                    "order_status": row.status,
                    "finalCost": float(grand_total),
                    "currencyCode": currency_code,
                    "deep_link": f"/international-orders/{order_id}",
                    "title_en": "Your international order pricing was updated",
                    "body_en": f"Your international order pricing was updated. New total: {format(grand_total, 'f')} {currency_code}. Please review the order.",
                },
                created_by=staff.id,
                deduplication_key=f"international-order-pricing:{order_id}:{pricing_updated_at.isoformat()}",
            )
        )
        notification_created = True

    event_payload = {
        "orderId": str(order_id),
        "status": row.status,
        "finalCost": float(grand_total),
        "estimatedCost": float(grand_total),
        "currencyCode": currency_code,
    }
    await _record_and_publish_realtime(
        session,
        channel=f"user:{row.user_id}",
        event="international-order.status_changed",
        payload=event_payload,
        dedupe_key=f"international-order.status_changed:{order_id}:{pricing_updated_at.isoformat()}",
        user_id=row.user_id,
    )

    notify_by_whatsapp = bool(body.get("notifyByWhatsApp", body.get("notify_by_whatsapp", False)))
    whatsapp_queued = False
    whatsapp_phone = _first_text(body.get("customerPhone"), body.get("customer_phone"), (extra.get("phone")))
    if notify_by_whatsapp:
        profile_result = await session.execute(
            select(Profile)
            .where(Profile.user_id == row.user_id, Profile.deleted_at.is_(None))
            .limit(1)
        )
        profile = profile_result.scalar_one_or_none()
        whatsapp_phone = _first_text(whatsapp_phone, getattr(profile, "phone", None))
        if whatsapp_phone:
            whatsapp_model = MODEL_BY_TABLE["whatsapp_outbox"]
            session.add(
                whatsapp_model(
                    user_id=row.user_id,
                    title="تحديث تسعير طلبك الدولي",
                    status="queued",
                    phone=whatsapp_phone,
                    message=notification_message,
                    extra_data={
                        "order_id": str(order_id),
                        "category": "order",
                        "template": "international_order_pricing",
                        "pricing_updated_at": pricing_updated_at.isoformat(),
                    },
                )
            )
            whatsapp_queued = True

    await session.commit()
    return {
        "data": serialize_record(row),
        "notification": {
            "in_app": notification_created,
            "whatsapp_queued": whatsapp_queued,
            "whatsapp_phone_available": bool(whatsapp_phone),
        },
    }


@router.post("/api/admin-shopping/international-orders/{order_id}/payment-status")
async def api_international_order_payment_status(order_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    model = MODEL_BY_TABLE["international_orders"]
    row = await session.get(model, order_id)
    if row is None:
        raise HTTPException(status_code=404, detail="international_order_not_found")
    extra = dict(row.extra_data or {})
    previous_status = str(extra.get("payment_status") or "pending").strip().lower()
    next_status = str(body.get("status") or "paid").strip().lower()
    extra["payment_status"] = next_status
    row.extra_data = extra
    if row.user_id and next_status != previous_status:
        await create_payment_status_notification(
            session,
            user_id=row.user_id,
            status=next_status,
            international=True,
            entity_type="international_orders",
            entity_id=str(row.id),
            action_url=f"/international-orders/{row.id}",
            created_by=staff.id,
            source="international_order_payment",
            deduplication_key=f"international-payment-status:{row.id}:{previous_status}:{next_status}",
        )
    await session.commit()
    return {"data": serialize_record(row), "notification": {"in_app": bool(row.user_id and next_status != previous_status)}}


@router.post("/api/admin-shopping/international-orders/{order_id}/link-purchase")
async def api_link_international_purchase(order_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="purchase_link_payload_required")
    purchase_id = _uuid(body.get("purchaseId") or body.get("purchase_id"), "purchaseId")
    purchase_model = MODEL_BY_TABLE["international_purchases"]
    purchase = await session.get(purchase_model, purchase_id)
    if purchase is None or purchase.deleted_at is not None:
        raise HTTPException(status_code=404, detail="international_purchase_not_found")

    model = MODEL_BY_TABLE["international_orders"]
    row = await session.get(model, order_id)
    if row is None or row.deleted_at is not None:
        raise HTTPException(status_code=404, detail="international_order_not_found")
    current_purchase_id = _international_purchase_link_id(row)
    if current_purchase_id and current_purchase_id != str(purchase_id):
        raise HTTPException(status_code=409, detail="ORDER_ALREADY_LINKED_TO_PURCHASE")
    extra = dict(row.extra_data or {})
    extra["purchase_id"] = str(purchase_id)
    extra["purchaseId"] = str(purchase_id)
    row.extra_data = extra
    await session.commit()
    payload = serialize_record(row)
    payload["purchase_id"] = str(purchase_id)
    payload["purchaseId"] = str(purchase_id)
    return {"data": payload}


@router.delete("/api/admin-shopping/international-orders/{order_id}/link-purchase")
async def api_unlink_international_purchase(order_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["international_orders"]
    row = await session.get(model, order_id)
    if row is None:
        raise HTTPException(status_code=404, detail="international_order_not_found")
    extra = dict(row.extra_data or {})
    extra.pop("purchaseId", None)
    extra.pop("purchase_id", None)
    row.extra_data = extra
    await session.commit()
    return {"data": serialize_record(row)}


@router.post("/api/admin-shopping/order-links")
async def api_link_local_international_order(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="order_link_payload_required")
    order_id = _uuid(body.get("localOrderId") or body.get("local_order_id"), "localOrderId")
    intl_uuid = _uuid(body.get("internationalOrderId") or body.get("international_order_id"), "internationalOrderId")
    intl_id = str(intl_uuid)
    model = MODEL_BY_TABLE["orders"]
    row = await session.get(model, order_id)
    if row is None or row.deleted_at is not None:
        raise HTTPException(status_code=404, detail="order_not_found")
    international_model = MODEL_BY_TABLE["international_orders"]
    international_order = await session.get(international_model, intl_uuid)
    if international_order is None or international_order.deleted_at is not None:
        raise HTTPException(status_code=404, detail="international_order_not_found")

    local_extra = dict(row.extra_data or {})
    existing_local_link = _order_link_value(row, ORDER_LINK_INTERNATIONAL_KEYS)
    if existing_local_link and existing_local_link != intl_id:
        raise HTTPException(status_code=409, detail="LOCAL_ALREADY_LINKED")
    existing_intl_link = _order_link_value(international_order, ORDER_LINK_LOCAL_KEYS)
    if existing_intl_link and existing_intl_link != str(order_id):
        raise HTTPException(status_code=409, detail="INTERNATIONAL_ALREADY_LINKED")
    for linked_row in await _rows(session, "orders", limit=1000):
        if linked_row.id == row.id:
            continue
        linked_id = _order_link_value(linked_row, ORDER_LINK_INTERNATIONAL_KEYS)
        if linked_id == intl_id:
            raise HTTPException(status_code=409, detail="INTERNATIONAL_ALREADY_LINKED")

    row.extra_data = {
        **local_extra,
        "order_linking_candidate": True,
        "linked_international_order_id": intl_id,
        "linkedInternationalOrderId": intl_id,
    }
    international_extra = dict(international_order.extra_data or {})
    international_order.extra_data = {
        **international_extra,
        "linked_local_order_id": str(order_id),
        "linkedLocalOrderId": str(order_id),
    }
    await session.commit()
    local_payload = serialize_record(row)
    international_payload = serialize_record(international_order)
    local_payload["linked_international_order_id"] = intl_id
    international_payload["linked_local_order_id"] = str(order_id)
    return {"data": {"local_order": local_payload, "international_order": international_payload}}


@router.delete("/api/admin-shopping/order-links/{order_id}")
async def api_unlink_local_international_order(order_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["orders"]
    row = await session.get(model, order_id)
    if row is None:
        raise HTTPException(status_code=404, detail="order_not_found")
    extra = dict(row.extra_data or {})
    linked_international_id = _order_link_value(row, ORDER_LINK_INTERNATIONAL_KEYS)
    extra.pop("linked_international_order_id", None)
    extra.pop("linkedInternationalOrderId", None)
    row.extra_data = extra
    international_rows = await _rows(session, "international_orders", limit=1000)
    for international_order in international_rows:
        reverse_local_id = _order_link_value(international_order, ORDER_LINK_LOCAL_KEYS)
        if (linked_international_id and str(international_order.id) == linked_international_id) or reverse_local_id == str(order_id):
            international_extra = dict(international_order.extra_data or {})
            international_extra.pop("linked_local_order_id", None)
            international_extra.pop("linkedLocalOrderId", None)
            international_order.extra_data = international_extra
    await session.commit()
    return {"data": {"local_order": serialize_record(row)}}


@router.patch("/api/admin-shopping/local-requests/{request_id}")
async def api_patch_local_shopping_request(request_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["local_shopping_requests"]
    local_request = await session.get(model, request_id)
    if local_request is None:
        raise HTTPException(status_code=404, detail="record_not_found")
    body = await request.json()
    previous_status = _local_request_status_key(local_request.status)
    row = await _api_update(session, "local_shopping_requests", request_id, body, staff)
    next_status = _local_request_status_key(body.get("status")) if isinstance(body, dict) and "status" in body else previous_status
    if next_status != previous_status:
        await _create_local_request_notification(
            session,
            user_id=local_request.user_id,
            request_id=str(request_id),
            status=next_status,
            created_by=staff.id,
        )
    await session.commit()
    return {"data": row}


@router.get("/api/payments/local/{request_id}")
async def api_list_local_payments(
    request_id: uuid.UUID,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    model = MODEL_BY_TABLE["order_payments"]
    result = await session.execute(
        select(model)
        .where(
            model.deleted_at.is_(None),
            model.extra_data["local_request_id"].astext == str(request_id),
        )
        .order_by(model.created_at.desc())
    )
    return {"data": [serialize_record(row) for row in result.scalars()]}


@router.post("/api/payments/local/{request_id}", status_code=201)
async def api_create_local_payment(
    request_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    local_request = await session.get(MODEL_BY_TABLE["local_shopping_requests"], request_id)
    if local_request is None:
        raise HTTPException(status_code=404, detail="local_request_not_found")
    body = await request.json()
    _validate_payment_record_body(body)
    payload = {
        **body,
        "order_id": None,
        "type": body.get("payment_method") or "local",
        "amount": body.get("amount") or 0,
        "status": body.get("status") or "pending",
        "local_request_id": str(request_id),
    }
    row = await _api_create(session, "order_payments", payload, staff)
    payment_status = str(payload["status"] or "pending").strip().lower()
    if payment_status in LOCAL_PAYMENT_SUCCESS_STATUSES:
        await create_payment_status_notification(
            session,
            user_id=local_request.user_id,
            status=payment_status,
            international=False,
            entity_type="local_shopping_requests",
            entity_id=str(request_id),
            action_url="/local-shopping",
            created_by=staff.id,
            source="local_shopping_payment",
            deduplication_key=f"local-payment-created:{row.get('id')}:{payment_status}",
        )
    await session.commit()
    return {"data": row}


@router.post("/api/payments/local/{request_id}/receipt", status_code=201)
async def api_upload_local_payment_receipt(
    request_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    local_request = await session.get(MODEL_BY_TABLE["local_shopping_requests"], request_id)
    if local_request is None:
        raise HTTPException(status_code=404, detail="local_request_not_found")
    return {
        "data": await _secure_upload_from_request(
            request,
            user=user,
            roles=roles,
            session=session,
            forced_policy="payment_receipt",
            entity_type="local_payment_request",
            entity_id=request_id,
        )
    }


@router.patch("/api/payments/local/records/{payment_id}")
async def api_update_local_payment(
    payment_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    body = await request.json()
    _validate_payment_record_body(body)
    row = await _api_update(session, "order_payments", payment_id, body, staff)
    await session.commit()
    return {"data": row}


@router.delete("/api/payments/local/records/{payment_id}")
async def api_delete_local_payment(
    payment_id: uuid.UUID,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    await _api_delete(session, "order_payments", payment_id, staff.id)
    await session.commit()
    return {"ok": True}


@router.post("/api/finance/marketer-payments", status_code=201)
async def api_create_marketer_payment(request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    require_finance_actor(roles)
    body = await request.json()
    _validate_payment_record_body(body)
    user_id: uuid.UUID | None = None
    raw_marketer_id = body.get("marketer_id") or body.get("marketerId")
    if raw_marketer_id:
        marketer_model = MODEL_BY_TABLE["marketers"]
        marketer = await session.get(marketer_model, _uuid(raw_marketer_id, "marketer_id"))
        if marketer is not None:
            user_id = marketer.user_id
    if user_id is None:
        raw_user_id = body.get("user_id") or body.get("userId")
        if raw_user_id:
            user_id = _uuid(raw_user_id, "user_id")
    if user_id is None:
        raise HTTPException(status_code=422, detail="marketer_user_required")
    if await session.get(User, user_id) is None:
        raise HTTPException(status_code=404, detail="marketer_user_not_found")
    row = await _api_create(
        session,
        "marketer_payments",
        {"user_id": user_id, "amount": body.get("amount") or 0, "status": body.get("status") or "pending", "notes": body.get("notes") or "", **body},
        staff,
    )
    await session.commit()
    return {"data": row}


@router.post("/api/finance/partner-payments", status_code=201)
async def api_create_partner_payment(request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    require_finance_actor(roles)
    await require_staff_permission(session, staff.id, roles, "finance.update")
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(422, "invalid_partner_settlement")
    _validate_payment_record_body(body)
    if body.get("status") not in ("paid", "confirmed", "approved"):
        raise HTTPException(422, "invalid_payment_status")
    try:
        payment = await pay_partner(session, body, staff.id)
        result = serialize_record(payment)
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return {"data": result}


async def _validate_international_receipt_refs(session: AsyncSession, body: dict[str, Any], order_id: uuid.UUID) -> None:
    refs = body.get("receipt_urls", [])
    if not isinstance(refs, list) or len(refs) > 10 or any(not isinstance(ref, str) for ref in refs):
        raise HTTPException(422, "invalid_receipt_references")
    primary = body.get("receipt_url") or ""
    refs = list(dict.fromkeys(ref.strip() for ref in [primary, *refs] if ref.strip()))
    if len(refs) > 10:
        raise HTTPException(422, "payment_receipt_file_limit_exceeded")
    for ref in refs:
        try:
            asset_id = uuid.UUID(ref[5:]) if ref.startswith("file:") else None
        except ValueError:
            asset_id = None
        asset = await session.get(FileAsset, asset_id) if asset_id else None
        if (asset is None or asset.deleted_at is not None or asset.policy_key != "payment_receipt"
            or asset.entity_type != "international_payment_order" or asset.entity_id != order_id
            or asset.status != "available" or asset.scan_status not in {"clean", "not_required"}):
            raise HTTPException(422, "invalid_receipt_reference")
    if refs:
        body["receipt_url"] = refs[0]
        body["receipt_urls"] = refs


@router.post("/api/finance/international-orders/{order_id}/payments", status_code=201)
async def api_create_international_payment(order_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    require_finance_actor(roles)
    international_order = await session.get(MODEL_BY_TABLE["international_orders"], order_id)
    if international_order is None:
        raise HTTPException(status_code=404, detail="international_order_not_found")
    body = await request.json()
    _validate_payment_record_body(body)
    _validate_international_payment_details(body)
    await _validate_international_receipt_refs(session, body, order_id)
    payload = {
        **body,
        "order_id": order_id,
        "amount": body.get("amount") or 0,
        "status": body.get("status") or "pending",
    }
    row = await _api_create(session, "international_order_payments", payload, staff)
    await session.commit()
    return {"data": row}


@router.get("/api/finance/international-orders/{order_id}/payments")
async def api_list_international_payments(
    order_id: uuid.UUID,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    model = MODEL_BY_TABLE["international_order_payments"]
    result = await session.execute(
        select(model)
        .where(model.deleted_at.is_(None), model.order_id == order_id)
        .order_by(model.created_at.desc())
    )
    return {"data": [serialize_record(row) for row in result.scalars()]}


@router.post("/api/finance/international-orders/{order_id}/receipt", status_code=201)
async def api_upload_international_payment_receipt(
    order_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    international_order = await session.get(MODEL_BY_TABLE["international_orders"], order_id)
    if international_order is None:
        raise HTTPException(status_code=404, detail="international_order_not_found")
    files, _ = await _parse_required_receipt_form(request)
    uploaded = []
    for file in files:
        uploaded.append(await _secure_upload_from_request(
            request, user=user, roles=roles, session=session,
            forced_policy="payment_receipt", entity_type="international_payment_order",
            entity_id=order_id, commit=False, uploaded_file=file,
        ))
    await session.commit()
    return {"data": {**uploaded[0], "receipt_urls": [item["storage_ref"] for item in uploaded]}}



@router.patch("/api/finance/international-order-payments/{payment_id}")
async def api_update_international_payment(payment_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    require_finance_actor(roles)
    body = await request.json()
    _validate_payment_record_body(body)
    existing = await session.get(MODEL_BY_TABLE["international_order_payments"], payment_id)
    if existing is None:
        raise HTTPException(404, "payment_not_found")
    if "receipt_url" in body or "receipt_urls" in body:
        await _validate_international_receipt_refs(session, body, existing.order_id)
    row = await _api_update(session, "international_order_payments", payment_id, body, staff)
    await session.commit()
    return {"data": row}


@router.delete("/api/finance/international-order-payments/{payment_id}")
async def api_delete_international_payment(payment_id: uuid.UUID, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    require_finance_actor(roles)
    await _api_delete(session, "international_order_payments", payment_id, staff.id)
    await session.commit()
    return {"ok": True}


@router.post("/api/finance/international-orders/{order_id}/expenses", status_code=201)
async def api_create_international_expense(order_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    row = await _api_create(session, "general_expenses", {"amount": body.get("amount") or 0, "type": body.get("category") or "international", "description": body.get("description") or "", "status": "pending", "international_order_id": str(order_id), **body}, staff)
    await session.commit()
    return {"data": _general_expense_payload(row)}


@router.patch("/api/finance/international-order-expenses/{expense_id}")
async def api_update_international_expense(expense_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("general_expenses", request, session, staff, expense_id, "update")


@router.delete("/api/finance/international-order-expenses/{expense_id}")
async def api_delete_international_expense(expense_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("general_expenses", request, session, staff, expense_id, "delete")


@router.post("/api/admin-data/import/products")
async def api_import_products(request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, roles, "products.import")
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail={"code": "import_payload_required", "message": "بيانات الاستيراد مطلوبة."})
    products = body.get("products") or body.get("data") or []
    if not isinstance(products, list) or not products:
        raise HTTPException(status_code=422, detail={"code": "import_products_required", "message": "الملف يجب أن يحتوي على قائمة منتجات."})
    product_model = MODEL_BY_TABLE["products"]
    success = 0
    failed = 0
    errors: list[str] = []
    for index, item in enumerate(products[:5000], start=1):
        savepoint = await session.begin_nested()
        try:
            if not isinstance(item, dict):
                raise HTTPException(status_code=422, detail="بيانات المنتج غير صحيحة")
            values = _normalize_catalog_mutation_input(dict(item))
            for field in ("id", "short_code", "created_at", "updated_at", "deleted_at", "approved_by", "approved_at"):
                values.pop(field, None)
            for field in ("is_active", "is_featured", "track_inventory"):
                if isinstance(values.get(field), str):
                    values[field] = values[field].strip().lower() not in {"false", "0", "no", "inactive"}
            for field in ("price", "original_price"):
                if values.get(field) == "":
                    values[field] = "0" if field == "price" else None
            for field in ("stock_quantity", "min_stock_quantity"):
                if values.get(field) == "":
                    values.pop(field, None)
            for field in ("images", "tags"):
                if isinstance(values.get(field), str):
                    raw = values[field].strip()
                    if not raw:
                        values[field] = []
                    else:
                        try:
                            parsed = json.loads(raw)
                        except json.JSONDecodeError:
                            parsed = [raw]
                        values[field] = parsed if isinstance(parsed, list) else [parsed]
            for field in ("category_id", "brand_id", "supplier_id", "partner_id"):
                if values.get(field) in (None, ""):
                    values[field] = None
                else:
                    values[field] = _uuid(values[field], field)
            values.setdefault("approval_status", "approved")
            values = normalize_product_mutation_values(values, partial=False)
            values.setdefault("is_active", True)
            if str(values.get("approval_status") or "").lower() in {"approved", "active", "published"}:
                values.setdefault("approved_by", staff.id)
                values.setdefault("approved_at", datetime.now(timezone.utc))
            name = str(values["name"]).strip()
            duplicate_clauses = [func.lower(product_model.name) == name.lower()]
            if values.get("sku"):
                duplicate_clauses.extend((product_model.sku == values["sku"], product_model.previous_auto_sku == values["sku"]))
            existing = await _rows(
                session,
                "products",
                clauses=(or_(*duplicate_clauses),),
                limit=1,
            )
            if existing:
                raise HTTPException(status_code=409, detail="المنتج موجود مسبقاً بالاسم أو الرمز.")
            await _create_resource_row(session, "products", values)
            await savepoint.commit()
            success += 1
        except Exception as exc:
            await savepoint.rollback()
            failed += 1
            if isinstance(exc, HTTPException):
                detail = exc.detail
                if isinstance(detail, dict):
                    message = str(detail.get("message") or detail.get("code") or "بيانات غير صحيحة")
                else:
                    message = str(detail)
            else:
                message = "تعذر حفظ المنتج؛ تحقق من المراجع والقيم المكررة."
            errors.append(f"السطر {index}: {message}")
    await session.commit()
    return JSONResponse(
        status_code=200,
        content={"data": {"success": success, "failed": failed, "errors": errors[:200], "truncated": len(products) > 5000}},
    )


@router.get("/api/engagement/products/{product_id}/likes")
async def api_product_likes(product_id: uuid.UUID, user: User = Depends(optional_user), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["product_likes"]
    try:
        count = await _count(session, "product_likes", model.product_id == product_id)
        liked = False
        if user is not None:
            liked = bool((await session.execute(select(model.id).where(model.product_id == product_id, model.user_id == user.id).limit(1))).scalar_one_or_none())
    except Exception:
        await session.rollback()
        count = 0
        liked = False
    return {"count": count, "liked": liked}


@router.get("/api/engagement/liked-products")
async def api_liked_products(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["product_likes"]
    try:
        result = await session.execute(select(model).where(model.user_id == user.id).order_by(model.created_at.desc()))
        likes = list(result.scalars())
        product_ids = [like.product_id for like in likes if like.product_id]
        products_by_id: dict[uuid.UUID, dict[str, Any]] = {}
        if product_ids:
            product_result = await session.execute(select(Product).where(Product.id.in_(product_ids)))
            product_rows = await build_public_product_rows(
                session,
                list(product_result.scalars()),
                include_variants=True,
            )
            products_by_id = {uuid.UUID(str(row["id"])): row for row in product_rows if row.get("id")}
        return {
            "data": [
                {
                    **serialize_record(like),
                    # Match the relation shape the wishlist page consumes while
                    # keeping saved likes for products that are no longer public.
                    "products": products_by_id.get(like.product_id),
                }
                for like in likes
            ]
        }
    except Exception:
        await session.rollback()
        return {"data": []}


@router.put("/api/engagement/products/{product_id}/like")
async def api_set_product_like(product_id: uuid.UUID, request: Request, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    product = (
        await session.execute(
            select(Product).where(Product.id == product_id, *public_product_clauses(Product))
        )
    ).scalar_one_or_none()
    validate_public_product_or_404(product)
    model = MODEL_BY_TABLE["product_likes"]
    body = await request.json()
    liked = bool(body.get("liked", True))
    existing = (await session.execute(select(model).where(model.product_id == product_id, model.user_id == user.id).limit(1))).scalar_one_or_none()
    if liked and existing is None:
        session.add(model(user_id=user.id, product_id=product_id))
    if not liked and existing is not None:
        await session.delete(existing)
    await session.commit()
    return await api_product_likes(product_id, user, session)


@router.post("/api/catalog/admin/categories", status_code=201)
async def api_admin_create_category(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await create_category_record(session, await request.json())
    await session.commit()
    return {"data": row}


@router.patch("/api/catalog/admin/categories/{category_id}")
async def api_admin_update_category(category_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await update_category_record(session, category_id, await request.json())
    await session.commit()
    return {"data": row}


@router.delete("/api/catalog/admin/categories/{category_id}")
async def api_admin_delete_category(category_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await soft_delete_category_record(session, category_id)
    _add_audit_log(
        session,
        staff.id,
        "categories.delete",
        f"Deleted categories record {category_id}",
        table_name="categories",
        record_id=category_id,
    )
    await session.commit()
    return {"ok": True}


@router.post("/api/catalog/admin/brands", status_code=201)
async def api_admin_create_brand(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await _create_resource_row(session, "brands", await request.json())
    await session.commit()
    return {"data": row}


@router.patch("/api/catalog/admin/brands/{brand_id}")
async def api_admin_update_brand(brand_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await session.get(MODEL_BY_TABLE["brands"], brand_id)
    if row is None:
        raise HTTPException(status_code=404, detail="brand_not_found")
    body = await request.json()
    for key, value in body.items():
        if key in row.__table__.c and key not in {"id", "created_at"}:
            setattr(row, key, value)
    await session.commit()
    return {"data": serialize_record(row)}


@router.delete("/api/catalog/admin/brands/{brand_id}")
async def api_admin_delete_brand(brand_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    brand_model = MODEL_BY_TABLE["brands"]
    brand = await session.get(brand_model, brand_id)
    await session.execute(delete(brand_model).where(brand_model.id == brand_id))
    if brand is not None:
        _add_audit_log(
            session,
            staff.id,
            "brands.delete",
            f"Deleted brands record {brand_id}",
            table_name="brands",
            record_id=brand_id,
        )
    await session.commit()
    return {"ok": True}


def _normalize_catalog_mutation_input(body: dict[str, Any]) -> dict[str, Any]:
    values = dict(body)
    aliases = {
        "nameEn": "name_en",
        "richDescription": "rich_description",
        "originalPrice": "original_price",
        "currencyCode": "currency_code",
        "stockQuantity": "stock_quantity",
        "minStockQuantity": "min_stock_quantity",
        "imageUrl": "image_url",
        "categoryId": "category_id",
        "brandId": "brand_id",
        "supplierId": "supplier_id",
        "partnerId": "partner_id",
        "isActive": "is_active",
        "isFeatured": "is_featured",
        "approvalStatus": "approval_status",
        "colorHex": "color_hex",
        "sortOrder": "sort_order",
        "productId": "product_id",
    }
    for source, target in aliases.items():
        if source in values and target not in values:
            values[target] = values.pop(source)
    return values


@router.post("/api/admin/products", status_code=201)
async def api_admin_create_product(request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, roles, "products.create")
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail={"code": "product_payload_required", "message": "بيانات المنتج مطلوبة."})
    product_payload = dict(body.get("product") or body)
    variants_payload = body.get("variants")
    if variants_payload is None:
        variants_payload = product_payload.pop("variants", [])
    else:
        product_payload.pop("variants", None)
    if not isinstance(variants_payload, list):
        raise HTTPException(status_code=422, detail={"code": "invalid_variants", "message": "صيغة خيارات المنتج غير صحيحة."})
    product_body = _normalize_catalog_mutation_input(product_payload)
    if product_body.get("partner_id") not in (None, ""):
        partner_id = _uuid(product_body["partner_id"], "partner_id")
        partner_user = await session.get(User, partner_id)
        if partner_user is None or partner_user.deleted_at is not None:
            raise HTTPException(status_code=422, detail={"code": "invalid_partner", "message": "التاجر المحدد غير موجود أو غير متاح."})
        partner_role = await session.get(UserRole, {"user_id": partner_id, "role": "partner"})
        storefront_model = MODEL_BY_TABLE["partner_storefronts"]
        storefront_result = await session.execute(
            select(storefront_model.id)
            .where(
                or_(storefront_model.user_id == partner_id, storefront_model.partner_id == partner_id),
                storefront_model.deleted_at.is_(None),
                storefront_model.is_active.is_(True),
            )
            .limit(1)
        )
        if partner_role is None and storefront_result.scalar_one_or_none() is None:
            raise HTTPException(status_code=422, detail={"code": "invalid_partner", "message": "التاجر المحدد غير مفعّل."})
        product_body["partner_id"] = partner_id
    product_body.setdefault("approval_status", "approved")
    product_body = normalize_product_mutation_values(product_body, partial=False)
    product_body.setdefault("is_active", True)
    if str(product_body.get("approval_status") or "").lower() in {"approved", "active", "published"}:
        product_body.setdefault("approved_by", staff.id)
        product_body.setdefault("approved_at", datetime.now(timezone.utc))
    product = await _create_resource_row(session, "products", product_body)
    variants = []
    for variant_body in variants_payload:
        if not isinstance(variant_body, dict):
            raise HTTPException(status_code=422, detail={"code": "invalid_variant", "message": "بيانات أحد خيارات المنتج غير صحيحة."})
        variant = _normalize_catalog_mutation_input(dict(variant_body))
        variant["product_id"] = product["id"]
        variant = normalize_product_mutation_values(variant, partial=True)
        variants.append(await _create_resource_row(session, "product_variants", variant))
    await session.commit()
    return {"data": {**product, "variants": variants}}


@router.patch("/api/admin/products/{product_id}")
async def api_admin_update_product(product_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, roles, "products.update")
    row = await session.get(MODEL_BY_TABLE["products"], product_id)
    if row is None:
        raise HTTPException(status_code=404, detail="product_not_found")
    body = normalize_product_mutation_values(_normalize_catalog_mutation_input(await request.json()), partial=True)
    for key, value in body.items():
        if key in row.__table__.c and key not in {"id", "created_at"}:
            setattr(row, key, value)
    await session.commit()
    return {"data": serialize_record(row)}


@router.patch("/api/admin/products/{product_id}/approval")
async def api_admin_product_approval(product_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, roles, "products.activate")
    row = await session.get(MODEL_BY_TABLE["products"], product_id)
    if row is None:
        raise HTTPException(status_code=404, detail="product_not_found")
    body = await request.json()
    next_status = str(body.get("status") or row.approval_status or "approved").lower()
    if next_status not in {"approved", "active", "published", "pending", "reviewing", "rejected"}:
        raise HTTPException(status_code=422, detail={"code": "invalid_approval_status", "message": "Invalid product approval status"})
    reason = str(
        body.get("reason")
        or body.get("rejectionReason")
        or body.get("approvalNotes")
        or ""
    ).strip()
    if next_status == "rejected" and not reason:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "product_rejection_reason_required",
                "message": "اكتب سبب رفض المنتج قبل الحفظ.",
            },
        )
    row.approval_status = next_status
    if next_status in {"approved", "active", "published"}:
        row.approved_by = staff.id
        row.approved_at = datetime.now(timezone.utc)
        row.is_active = True
        row.approval_notes = None
    else:
        row.approved_by = None
        row.approved_at = None
        if next_status in {"pending", "reviewing", "rejected"}:
            row.is_active = False
        if next_status == "rejected":
            row.approval_notes = reason
        elif next_status in {"pending", "reviewing"}:
            row.approval_notes = None
    if row.partner_id:
        approved = next_status in {"approved", "active", "published"}
        rejected = next_status == "rejected"
        title = (
            "مبروك تم الموافقة على عرض منتجك"
            if approved
            else "تم رفض عرض منتجك"
            if rejected
            else "منتجك قيد المراجعة"
        )
        message = (
            f"تمت الموافقة على عرض المنتج {row.name} ويمكن للعملاء رؤيته الآن."
            if approved
            else f"سبب الرفض: {reason}"
            if rejected
            else f"تم إبقاء المنتج {row.name} قيد المراجعة والتوثيق."
        )
        await NotificationService(session).create_notification(
            NotificationPayload(
                user_id=row.partner_id,
                title=title,
                body=message,
                notification_type=(
                    "product_approved"
                    if approved
                    else "product_rejected"
                    if rejected
                    else "product_submitted_for_review"
                ),
                category="system",
                priority="high",
                action_type="open_product",
                action_url="/partner/products",
                entity_type="products",
                entity_id=str(row.id),
                payload={
                    "productId": str(row.id),
                    "approvalStatus": next_status,
                    "deep_link": "/partner/products",
                    "title_en": (
                        "Your product was approved"
                        if approved
                        else "Your product was rejected"
                        if rejected
                        else "Your product is under review"
                    ),
                    "body_en": (
                        "Your product was approved and is now visible to customers."
                        if approved
                        else f"Reason for rejection: {reason}"
                        if rejected and reason
                        else "Your product was rejected. Please review its details."
                        if rejected
                        else "Your product is being reviewed by the administration."
                    ),
                    **({"rejectionReason": reason} if rejected else {}),
                },
                created_by=staff.id,
                deduplication_key=f"product-review:{row.id}:{next_status}:{row.approved_at or reason}",
            )
        )
    await session.commit()
    return {"data": serialize_record(row)}


@router.patch("/api/catalog/admin/variants/{variant_id}")
async def api_admin_update_variant(variant_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, roles, "products.update")
    row = await session.get(MODEL_BY_TABLE["product_variants"], variant_id)
    if row is None:
        raise HTTPException(status_code=404, detail="variant_not_found")
    body = normalize_product_mutation_values(_normalize_catalog_mutation_input(await request.json()), partial=True)
    if "product_id" in body:
        try:
            requested_product_id = uuid.UUID(str(body["product_id"]))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail={"code": "invalid_product_id", "message": "Invalid product reference"})
        if requested_product_id != row.product_id:
            raise HTTPException(status_code=403, detail="variant_product_mismatch")
    for key, value in body.items():
        if key in row.__table__.c and key not in {"id", "created_at", "product_id"}:
            setattr(row, key, value)
    await session.commit()
    return {"data": serialize_record(row)}


@router.delete("/api/admin/products/{product_id}")
async def api_admin_delete_product(product_id: uuid.UUID, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, roles, "products.delete")
    row = await session.get(MODEL_BY_TABLE["products"], product_id)
    if row is None:
        raise HTTPException(status_code=404, detail="product_not_found")
    now = datetime.now(timezone.utc)
    row.is_active = False
    if hasattr(row, "is_featured"):
        row.is_featured = False
    if hasattr(row, "approval_status"):
        row.approval_status = "deleted"
    if hasattr(row, "deleted_at"):
        row.deleted_at = now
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
        product=row,
        variants=variants,
        actor=staff,
    )
    _add_audit_log(
        session,
        staff.id,
        "products.delete",
        f"Deleted products record {product_id}",
        table_name="products",
        record_id=product_id,
    )
    await session.commit()
    return {"ok": True, "removed_assets": removed_assets, "data": serialize_record(row)}


def _normalize_admin_body(
    table: str,
    body: dict[str, Any],
    actor: User | None = None,
    *,
    for_create: bool = False,
) -> dict[str, Any]:
    values = dict(body)
    if table == "international_orders" and for_create:
        # International requests use the same customer-facing order-number
        # contract as checkout orders. Generate it on the server so every
        # request is searchable and traceable from its first insert.
        values["order_number"] = _international_order_number_value(
            uuid.uuid4(),
            datetime.now(timezone.utc),
        )
        values.pop("orderNumber", None)
    if table in {"suppliers", "local_merchants"}:
        # Supplier/merchant forms are shared by the web dashboard and the
        # Flutter dashboard. Keep both naming conventions in one backend
        # contract and persist fields that are not physical columns in the
        # resource's JSON extra_data through _create_resource_row/_api_update.
        aliases = {
            "business_name": "name",
            "nameEn": "name_en",
            "whatsappNumber": "whatsapp_number",
            "supplierType": "supplier_type",
            "isActive": "is_active",
            "logoUrl": "logo_url",
        }
        for source, target in aliases.items():
            if source in values and target not in values:
                values[target] = values.pop(source)
        if for_create:
            name = str(values.get("name") or "").strip()
            if len(name) < 2:
                raise HTTPException(status_code=422, detail="supplier_name_required")
            values["name"] = name
            values.setdefault("supplier_type", "merchant" if table == "local_merchants" else "supplier")
            values.setdefault("status", "active" if values.get("is_active", True) else "inactive")
        elif "is_active" in values and "status" not in values:
            values["status"] = "active" if values["is_active"] else "inactive"
        supplier_type = values.get("supplier_type")
        if supplier_type is not None:
            supplier_type = str(supplier_type).strip().lower()
            if supplier_type not in {"supplier", "merchant", "both"}:
                raise HTTPException(status_code=422, detail="invalid_supplier_type")
            values["supplier_type"] = supplier_type
        images = values.get("images")
        if isinstance(images, str):
            values["images"] = [images.strip()] if images.strip() else []
        elif images is not None:
            values["images"] = [str(item).strip() for item in images if str(item).strip()] if isinstance(images, list) else []
    if table == "couriers":
        aliases = {
            "full_name": "name",
            "isActive": "is_active",
            "vehicleType": "vehicle_type",
            "coverageArea": "coverage_area",
        }
        for source, target in aliases.items():
            if source in values and target not in values:
                values[target] = values.pop(source)
        if for_create or "name" in values:
            name = str(values.get("name") or "").strip()
            if len(name) < 2:
                raise HTTPException(status_code=422, detail="courier_name_required")
            values["name"] = name
        if for_create:
            values.setdefault(
                "status",
                "active" if values.get("is_active", True) else "inactive",
            )
        elif "is_active" in values and "status" not in values:
            values["status"] = "active" if values["is_active"] else "inactive"
    if table == "shipping_carriers":
        if "base_cost" in values and "fee" not in values:
            values["fee"] = values["base_cost"]
        values.setdefault("status", "active" if values.get("is_active", True) else "inactive")
    if table == "shipping_stages":
        if "stage_name" in values and "name" not in values:
            values["name"] = values["stage_name"]
        if "stage_code" in values and "code" not in values:
            values["code"] = values["stage_code"]
        values.setdefault("status", "active")
    if table == "form_settings":
        if "form_key" in values and "name" not in values:
            values["name"] = values["form_key"]
        if "form_name" in values and "type" not in values:
            values["type"] = values["form_name"]
        settings = values.get("settings")
        if isinstance(settings, dict):
            values["settings"] = {
                **settings,
                "displayLocation": settings.get("displayLocation") or "contact",
            }
        elif for_create:
            values["settings"] = {"displayLocation": "contact"}
        values.setdefault("status", "active")
    if table == "banners":
        if "link_url" in values and "url" not in values:
            values["url"] = values["link_url"]
        if for_create or "is_active" in values:
            active = values.get("is_active", True)
            if isinstance(active, str):
                active = active.strip().lower() not in {"false", "0", "no", "inactive"}
            values.setdefault("status", "active" if active else "inactive")
    if table == "shipping_zones":
        if "governorate" in values and "name" not in values:
            values["name"] = values["governorate"]
        values.setdefault("status", "active")
    if table == "blog_articles":
        if "content" in values and "body" not in values:
            values["body"] = values["content"]
        values.setdefault("status", "draft")
    if table == "static_pages":
        if "content" in values and "body" not in values:
            values["body"] = values["content"]
        if "is_published" in values and "is_active" not in values:
            values["is_active"] = values["is_published"]
        if for_create or "is_published" in values or "is_active" in values:
            active = values.get("is_active", False)
            if isinstance(active, str):
                active = active.strip().lower() not in {"false", "0", "no", "draft", "inactive"}
            values.setdefault("status", "active" if active else "draft")
    if table == "page_sections":
        if "section_name" in values and "title" not in values:
            values["title"] = values["section_name"]
        if "content" in values and "body" not in values:
            values["body"] = values["content"]
        if "is_visible" in values and "is_active" not in values:
            values["is_active"] = values["is_visible"]
        if for_create or "is_visible" in values or "is_active" in values:
            active = values.get("is_active", True)
            if isinstance(active, str):
                active = active.strip().lower() not in {"false", "0", "no", "inactive"}
            values.setdefault("status", "active" if active else "inactive")
    if table == "custom_elements":
        title = str(values.get("title") or values.get("name") or "").strip()
        if title and "name" not in values:
            values["name"] = title
        elif for_create and "name" not in values:
            values["name"] = "custom_element"
        element_type = str(values.get("element_type") or values.get("type") or "").strip()
        if element_type and "type" not in values:
            values["type"] = element_type
        elif for_create and "type" not in values:
            values["type"] = "custom_html"
        if "content" in values and "body" not in values:
            values["body"] = values["content"]
        if "is_visible" in values and "is_active" not in values:
            values["is_active"] = values["is_visible"]
        if for_create or "is_visible" in values or "is_active" in values:
            active = values.get("is_active", True)
            if isinstance(active, str):
                active = active.strip().lower() not in {"false", "0", "no", "inactive"}
            values.setdefault("status", "active" if active else "inactive")
    if table == "coupons":
        if "discount_value" in values and "amount" not in values:
            values["amount"] = values["discount_value"]
        values.setdefault("title", str(values.get("code") or "Coupon"))
        values.setdefault("status", "active" if values.get("is_active", True) else "inactive")
    if table == "marketing_campaigns":
        values.setdefault("status", "active" if values.get("is_active", True) else "draft")
        if actor is not None:
            values.setdefault("created_by", actor.id)
    if table in {"employee_payments", "cash_transactions", "financial_vouchers", "general_expenses", "risk_alerts"}:
        if actor is not None:
            values.setdefault("user_id", actor.id)
        if "payment_type" in values and "type" not in values:
            values["type"] = values["payment_type"]
        if "transaction_type" in values and "type" not in values:
            values["type"] = values["transaction_type"]
        if "voucher_type" in values and "type" not in values:
            values["type"] = values["voucher_type"]
        if "expense_category" in values and "type" not in values:
            values["type"] = values["expense_category"]
        if "alert_type" in values and "type" not in values:
            values["type"] = values["alert_type"]
        values.setdefault("status", "pending")
    return values


async def _api_create(session: AsyncSession, table: str, body: dict[str, Any], actor: User | None = None) -> dict[str, Any]:
    return await _create_resource_row(session, table, _normalize_admin_body(table, body, actor, for_create=True))


async def _api_update(
    session: AsyncSession,
    table: str,
    record_id: uuid.UUID,
    body: dict[str, Any],
    actor: User | None = None,
    *,
    notify_customer: bool = True,
) -> dict[str, Any]:
    if table == "categories":
        return await update_category_record(session, record_id, _normalize_admin_body(table, body, actor))
    model = MODEL_BY_TABLE[table]
    row = await session.get(model, record_id)
    if row is None:
        raise HTTPException(status_code=404, detail="record_not_found")
    values = _normalize_admin_body(table, body, actor)
    payment_orders = await _lock_payment_orders(session, table, [getattr(row, "order_id", None), values.get("order_id")])
    previous = {
        "status": getattr(row, "status", None),
        "approval_status": getattr(row, "approval_status", None),
        "classification": getattr(row, "classification", None),
        "amount": getattr(row, "amount", None),
        "extra_data": dict(getattr(row, "extra_data", None) or {}),
    }
    extra = dict(getattr(row, "extra_data", {}) or {})
    for key, value in values.items():
        if key in model.__table__.c and key not in {"id", "created_at"}:
            setattr(row, key, value)
        else:
            extra[key] = _jsonable(value)
    if "extra_data" in model.__table__.c:
        row.extra_data = extra
    if notify_customer:
        await _notify_customer_resource_update(
            session,
            table,
            row,
            previous,
            values,
            actor.id if actor is not None else None,
        )
    await session.flush()
    if payment_orders:
        await _validate_order_payment_receipt(session, table, row)
    await _sync_payment_orders(session, payment_orders)
    return serialize_record(row)


async def _api_delete(
    session: AsyncSession,
    table: str,
    record_id: uuid.UUID,
    actor_id: uuid.UUID | None = None,
) -> None:
    if table == "categories":
        await soft_delete_category_record(session, record_id)
        if actor_id is not None:
            _add_audit_log(
                session,
                actor_id,
                f"admin.{table}.delete",
                f"Deleted {table} record {record_id}",
                table_name=table,
                record_id=record_id,
            )
        return
    model = MODEL_BY_TABLE[table]
    if table == "loyalty_tiers":
        row = await session.get(model, record_id)
        if row is None:
            raise HTTPException(status_code=404, detail="record_not_found")
        row.is_active = False
        row.status = "deleted"
        row.deleted_at = datetime.now(timezone.utc)
        await session.flush()
        if actor_id is not None:
            _add_audit_log(
                session,
                actor_id,
                f"admin.{table}.delete",
                f"Deleted {table} record {record_id}",
                table_name=table,
                record_id=record_id,
            )
        return
    row = await session.get(model, record_id)
    if row is None:
        return
    payment_orders = await _lock_payment_orders(session, table, [getattr(row, "order_id", None)])
    await session.execute(delete(model).where(model.id == record_id))
    await session.flush()
    await _sync_payment_orders(session, payment_orders)
    if actor_id is not None:
        _add_audit_log(
            session,
            actor_id,
            f"admin.{table}.delete",
            f"Deleted {table} record {record_id}",
            table_name=table,
            record_id=record_id,
        )


def _validate_payment_record_body(body: dict[str, Any], *, allow_status: bool = True) -> None:
    for field in DIRECT_RECEIPT_INPUT_FIELDS:
        value = body.get(field)
        if field in {"receipt_url", "receiptUrl"} and value is not None and str(value).strip().startswith(("file:", "receipt:")):
            continue
        if value is not None and str(value).strip():
            raise HTTPException(status_code=422, detail="payment_receipts_must_use_order_endpoint")
    if allow_status and "status" in body:
        status_value = str(body.get("status") or "").strip().lower()
        if status_value and status_value not in PAYMENT_RECORD_STATUSES:
            raise HTTPException(status_code=422, detail="invalid_payment_status")
        body["status"] = status_value or "pending"
    for untrusted in ("user_id", "userId", "payment_status", "paymentStatus", "refund_status", "refundStatus"):
        if untrusted in body:
            raise HTTPException(status_code=422, detail=f"untrusted_financial_field:{untrusted}")


def _validate_international_payment_details(body: dict[str, Any]) -> None:
    method = str(body.get("payment_method") or body.get("paymentMethod") or "").strip().lower()
    if method not in {"bank_transfer", "wallet", "wallet_transfer"}:
        return

    provider_name = str(
        body.get("payment_provider_name")
        or body.get("bank_name")
        or body.get("wallet_name")
        or ""
    ).strip()
    transfer_reference = str(
        body.get("transfer_reference")
        or body.get("reference_number")
        or ""
    ).strip()
    if not provider_name:
        raise HTTPException(
            status_code=422,
            detail="bank_name_required" if method == "bank_transfer" else "wallet_name_required",
        )
    if not transfer_reference:
        raise HTTPException(status_code=422, detail="transfer_reference_required")
    if len(provider_name) > 120 or len(transfer_reference) > 80:
        raise HTTPException(status_code=422, detail="payment_transfer_details_too_long")

    body["payment_method"] = "wallet" if method == "wallet_transfer" else method
    body["payment_provider_name"] = provider_name
    body["transfer_reference"] = transfer_reference
    if method == "bank_transfer":
        body["bank_name"] = provider_name
    else:
        body["wallet_name"] = provider_name


@router.post("/api/catalog/admin/currencies", status_code=201)
async def api_admin_create_currency(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await _api_create(session, "currencies", await request.json(), staff)
    await session.commit()
    return {"data": row}


@router.patch("/api/catalog/admin/currencies/{record_id}")
async def api_admin_update_currency(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await _api_update(session, "currencies", record_id, await request.json(), staff)
    await session.commit()
    return {"data": row}


@router.delete("/api/catalog/admin/currencies/{record_id}")
async def api_admin_delete_currency(record_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await _api_delete(session, "currencies", record_id, staff.id)
    await session.commit()
    return {"ok": True}


@router.post("/api/catalog/admin/banners", status_code=201)
async def api_admin_create_banner(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await _api_create(session, "banners", await request.json(), staff)
    if "banner_history" in MODEL_BY_TABLE:
        session.add(MODEL_BY_TABLE["banner_history"](title=row.get("title"), image_url=row.get("image_url"), status="created", created_by=staff.id, extra_data={"banner_id": row.get("id")}))
    await session.commit()
    return {"data": row}


@router.patch("/api/catalog/admin/banners/{record_id}")
async def api_admin_update_banner(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await _api_update(session, "banners", record_id, await request.json(), staff)
    if "banner_history" in MODEL_BY_TABLE:
        session.add(MODEL_BY_TABLE["banner_history"](title=row.get("title"), image_url=row.get("image_url"), status="updated", created_by=staff.id, extra_data={"banner_id": str(record_id)}))
    await session.commit()
    return {"data": row}


@router.get("/api/catalog/admin/banners/{record_id}/history")
async def api_admin_banner_history(record_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["banner_history"]
    result = await session.execute(select(model).where(model.extra_data["banner_id"].astext == str(record_id)).order_by(model.created_at.desc()))
    return {"data": [serialize_record(row) for row in result.scalars()]}


@router.delete("/api/catalog/admin/banners/{record_id}")
async def api_admin_delete_banner(record_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await _api_delete(session, "banners", record_id, staff.id)
    await session.commit()
    return {"ok": True}


async def _create_update_delete_resource(table: str, request: Request, session: AsyncSession, staff: User, record_id: uuid.UUID | None = None, action: str = "create"):
    if action == "create":
        row = await _api_create(session, table, await request.json(), staff)
        await session.commit()
        return {"data": row}
    if action == "update" and record_id is not None:
        row = await _api_update(session, table, record_id, await request.json(), staff)
        await session.commit()
        return {"data": row}
    if action == "delete" and record_id is not None:
        await _api_delete(session, table, record_id, staff.id)
        await session.commit()
        return {"ok": True}
    raise HTTPException(status_code=400, detail="invalid_resource_action")


@router.get("/api/catalog/banners")
async def api_catalog_banners(position: str | None = None, session: AsyncSession = Depends(get_session)):
    return await public_read_cache.get_or_set(
        cache_key("catalog-banners", position=position),
        lambda: _api_catalog_banners_uncached(position, session),
    )


async def _api_catalog_banners_uncached(position: str | None, session: AsyncSession) -> dict[str, Any]:
    rows = await _resource_data(session, "banners")
    if position:
        rows = [row for row in rows if not row.get("position") or row.get("position") == position or (row.get("extra_data") or {}).get("position") == position]
    return {"data": rows}


@router.post("/api/catalog/banners/{banner_id}/events")
async def api_catalog_banner_event(banner_id: uuid.UUID, body: dict[str, Any], session: AsyncSession = Depends(get_session)):
    if body.get("type") not in ("view", "click"):
        raise HTTPException(422, "unsupported_banner_event")
    event_type = body["type"]
    event_key = body.get("eventKey", "")
    if not isinstance(event_key, str) or len(event_key) > 240:
        raise HTTPException(422, "invalid_banner_event_key")

    banner_model = MODEL_BY_TABLE["banners"]
    banner = (
        await session.execute(
            select(banner_model).where(
                banner_model.id == banner_id,
                banner_model.deleted_at.is_(None),
                banner_model.is_active.is_(True),
            ).with_for_update()
        )
    ).scalar_one_or_none()
    if banner is None:
        raise HTTPException(404, "banner_not_found")

    analytics_model = MODEL_BY_TABLE["analytics_events"]
    event_id = (
        uuid.uuid5(uuid.NAMESPACE_URL, f"luxury:banner:{banner_id}:{event_type}:{event_key}")
        if event_key
        else uuid.uuid4()
    )
    event = (
        pg_insert(analytics_model)
        .values(
            id=event_id,
            type=f"banner_{event_type}",
            description=str(banner_id),
            extra_data={"entity_id": str(banner_id), "source": "website"},
        )
        .on_conflict_do_nothing(index_elements=[analytics_model.id])
        .returning(analytics_model.id)
    )
    if (await session.execute(event)).scalar_one_or_none() is not None:
        counter = f"{event_type}_count"
        extra = dict(banner.extra_data or {})
        try:
            count = max(int(extra.get(counter) or 0), 0)
        except (TypeError, ValueError, OverflowError):
            count = 0
        banner.extra_data = {**extra, counter: count + 1}
    await session.commit()
    return {"tracked": True}


@router.post("/api/admin/global-sites", status_code=201)
async def api_create_global_site(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("global_sites", request, session, staff)


@router.patch("/api/admin/global-sites/{record_id}")
async def api_update_global_site(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("global_sites", request, session, staff, record_id, "update")


@router.delete("/api/admin/global-sites/{record_id}")
async def api_delete_global_site(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("global_sites", request, session, staff, record_id, "delete")


@router.post("/api/admin/local-merchants", status_code=201)
async def api_create_local_merchant(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("local_merchants", request, session, staff)


@router.patch("/api/admin/local-merchants/{record_id}")
async def api_update_local_merchant(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("local_merchants", request, session, staff, record_id, "update")


@router.delete("/api/admin/local-merchants/{record_id}")
async def api_delete_local_merchant(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("local_merchants", request, session, staff, record_id, "delete")


@router.post("/api/admin/warehouses", status_code=201)
async def api_create_warehouse(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, set(await roles_for(session, staff.id)), "warehouses.create")
    return await _create_update_delete_resource("warehouses", request, session, staff)


@router.patch("/api/admin/warehouses/{record_id}")
async def api_update_warehouse(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, set(await roles_for(session, staff.id)), "warehouses.update")
    return await _create_update_delete_resource("warehouses", request, session, staff, record_id, "update")


@router.delete("/api/admin/warehouses/{record_id}")
async def api_delete_warehouse(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, set(await roles_for(session, staff.id)), "warehouses.delete")
    return await _create_update_delete_resource("warehouses", request, session, staff, record_id, "delete")


@router.post("/api/admin/couriers", status_code=201)
async def api_create_admin_courier(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("couriers", request, session, staff)


@router.get("/api/admin/courier-users/options")
async def api_courier_user_options(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    courier_user_ids = select(UserRole.user_id).where(UserRole.role.in_(("courier", "delivery")))
    rows = (
        await session.execute(
            select(User, Profile)
            .outerjoin(Profile, Profile.user_id == User.id)
            .where(
                User.deleted_at.is_(None),
                User.is_active.is_(True),
                User.id.in_(courier_user_ids),
            )
            .order_by(Profile.full_name.asc().nullslast(), User.email.asc())
        )
    ).all()
    return {"data": [
        {
            "id": str(user.id),
            "user_id": str(user.id),
            "email": user.email,
            "full_name": profile.full_name if profile else user.email,
        }
        for user, profile in rows
    ]}


@router.patch("/api/admin/couriers/{record_id}/account")
async def api_link_admin_courier_account(
    record_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    if not isinstance(body, dict) or ("user_id" not in body and "userId" not in body):
        raise HTTPException(status_code=422, detail="courier_account_required")
    raw_user_id = body.get("user_id") if "user_id" in body else body.get("userId")
    user_id = None if raw_user_id in (None, "", "null", "unassigned") else _uuid(raw_user_id, "user_id")
    courier_model = MODEL_BY_TABLE["couriers"]
    courier = await session.get(courier_model, record_id, with_for_update=True)
    if courier is None or courier.deleted_at is not None:
        raise HTTPException(status_code=404, detail="courier_not_found")
    if user_id is not None:
        user = await session.get(User, user_id)
        if user is None or user.deleted_at is not None or user.is_active is False:
            raise HTTPException(status_code=404, detail="courier_account_not_found")
        role_exists = (
            await session.execute(
                select(UserRole.user_id).where(
                    UserRole.user_id == user_id,
                    UserRole.role.in_(("courier", "delivery")),
                ).limit(1)
            )
        ).scalar_one_or_none()
        if role_exists is None:
            raise HTTPException(status_code=409, detail="courier_account_role_required")
        already_linked = (
            await session.execute(
                select(courier_model.id).where(
                    courier_model.user_id == user_id,
                    courier_model.id != record_id,
                    courier_model.deleted_at.is_(None),
                ).limit(1)
            )
        ).scalar_one_or_none()
        if already_linked is not None:
            raise HTTPException(status_code=409, detail="courier_account_already_linked")
    courier.user_id = user_id
    assignment_model = MODEL_BY_TABLE["courier_assignments"]
    current_assignments = list(
        (
            await session.execute(
                select(assignment_model).where(
                    assignment_model.courier_id == record_id,
                    assignment_model.deleted_at.is_(None),
                )
            )
        ).scalars()
    )
    for assignment in current_assignments:
        if _assignment_is_current(assignment):
            assignment.user_id = user_id
    await session.commit()
    return {"data": serialize_record(courier), "account_linked": user_id is not None}


@router.patch("/api/admin/couriers/{record_id}")
async def api_update_admin_courier(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("couriers", request, session, staff, record_id, "update")


@router.delete("/api/admin/couriers/{record_id}")
async def api_delete_admin_courier(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    assignment_model = MODEL_BY_TABLE["courier_assignments"]
    active_assignment = await session.execute(
        select(assignment_model.id).where(
            or_(assignment_model.courier_id == record_id, assignment_model.user_id == record_id),
            assignment_model.deleted_at.is_(None),
            assignment_model.status.in_(("active", "assigned", "accepted", "picked_up", "out_for_delivery")),
        ).limit(1)
    )
    if active_assignment.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="courier_has_active_assignments")
    return await _create_update_delete_resource("couriers", request, session, staff, record_id, "delete")


@router.post("/api/suppliers", status_code=201)
async def api_create_supplier(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("suppliers", request, session, staff)


@router.patch("/api/suppliers/{record_id}")
async def api_update_supplier(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("suppliers", request, session, staff, record_id, "update")


@router.delete("/api/suppliers/{record_id}")
async def api_delete_supplier(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("suppliers", request, session, staff, record_id, "delete")


@router.get("/api/content/settings/public/{setting_key}")
async def api_content_public_setting(setting_key: str, session: AsyncSession = Depends(get_session)):
    return _public_setting_payload(await _resource_data(session, "site_settings"), setting_key)


@router.get("/api/content/settings/admin")
async def api_content_admin_settings(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": await _resource_data(session, "site_settings")}


@router.patch("/api/content/settings/{setting_key}")
async def api_content_update_setting(setting_key: str, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="setting_payload_required")
    model = MODEL_BY_TABLE["site_settings"]
    columns = model.__table__.c
    clauses = []
    if "name" in columns:
        clauses.append(columns.name == setting_key)
    if "setting_key" in columns:
        clauses.append(columns.setting_key == setting_key)
    if "extra_data" in columns:
        clauses.append(columns.extra_data["setting_key"].astext == setting_key)
    order_by = []
    if "name" in columns:
        order_by.append((columns.name == setting_key).desc())
    if "updated_at" in columns:
        order_by.append(columns.updated_at.desc())
    rows = await _rows(
        session,
        "site_settings",
        clauses=(or_(*clauses),) if clauses else (),
        limit=50,
        order_by=tuple(order_by),
    )
    row = next((item for item in rows if getattr(item, "name", None) == setting_key), rows[0] if rows else None)
    row = row or model(name=setting_key, status="active", is_active=True)
    if not rows:
        session.add(row)
    if "name" in columns:
        row.name = setting_key
    if "status" in columns:
        row.status = "active"
    if "is_active" in columns:
        row.is_active = True
    if "extra_data" in columns:
        row.extra_data = body.get("value") if isinstance(body.get("value"), dict) else body
    await session.commit()
    return {"data": serialize_record(row)}


@router.put("/api/content/sections/reorder")
async def api_content_reorder_sections(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    model = MODEL_BY_TABLE["page_sections"]
    updated = []
    for item in body.get("sections", []):
        row = await session.get(model, uuid.UUID(str(item.get("id"))))
        if row is not None:
            row.sort_order = int(item.get("sort_order") or row.sort_order or 0)
            updated.append(serialize_record(row))
    await session.commit()
    return {"data": updated}


@router.patch("/api/content/sections/{record_id}")
async def api_content_patch_section_alias(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await api_content_update_section("sections", record_id, request, staff, set(), session)


@router.patch("/api/content/theme/{setting_key}")
async def api_content_patch_theme_setting(
    setting_key: str,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return {"data": await ThemeAdminService().save(session, actor=staff, roles=roles, body=await request.json(), setting_key=setting_key, publish=True)}


@router.get("/api/content/theme/history")
async def api_content_theme_history(
    limit: int = Query(default=50, ge=1, le=200),
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    """Return the saved theme versions used by the design-control history tab."""
    ThemeAdminService.require_access(roles)
    model = MODEL_BY_TABLE["theme_settings"]
    rows = await _rows(session, "theme_settings", clauses=(model.status == "history",), limit=limit)
    history: list[dict[str, Any]] = []
    for row in rows:
        extra = dict(row.extra_data or {})
        changed_at = getattr(row, "updated_at", None) or getattr(row, "created_at", None)
        history.append(
            {
                "id": str(row.id),
                "setting_key": str(extra.get("setting_key") or "default"),
                "old_value": _jsonable(extra.get("old_value")),
                "new_value": _jsonable(extra.get("new_value")),
                "changed_by": str(extra.get("changed_by") or extra.get("updated_by") or ""),
                "changed_at": changed_at.isoformat() if changed_at else None,
                "description": str(extra.get("description") or ""),
            }
        )
    return {"data": history}


@router.post("/api/content/theme/history", status_code=201)
async def api_content_create_theme_history(request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    ThemeAdminService.require_access(roles)
    body = await request.json()
    setting_key = str(body.get("setting_key") or "").strip()
    new_value = _jsonable(body.get("new_value"))
    model = MODEL_BY_TABLE["theme_settings"]
    recent_history = await _rows(
        session,
        "theme_settings",
        clauses=(model.status == "history",),
        limit=20,
    )
    for existing in recent_history:
        extra = dict(existing.extra_data or {})
        if (
            setting_key
            and str(extra.get("setting_key") or "") == setting_key
            and _jsonable(extra.get("new_value")) == new_value
            and str(extra.get("updated_by") or extra.get("changed_by") or "") == str(staff.id)
        ):
            description = str(body.get("description") or "").strip()
            if description:
                existing.extra_data = {**extra, "description": description}
            await session.commit()
            return {"data": serialize_record(existing)}
    row = await _api_create(session, "theme_settings", {
        "name": f"history:{setting_key or uuid.uuid4()}",
        "status": "history",
        "is_active": False,
        "description": body.get("description") or "",
        **body,
    }, staff)
    await session.commit()
    return {"data": row}


@router.post("/api/content/theme/history/{history_id}/revert")
async def api_content_revert_theme_history(history_id: uuid.UUID, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    ThemeAdminService.require_access(roles)
    model = MODEL_BY_TABLE["theme_settings"]
    history = await session.get(model, history_id)
    if history is None:
        raise HTTPException(status_code=404, detail="history_not_found")
    extra = dict(history.extra_data or {})
    key = extra.get("setting_key")
    if key:
        old_value = extra.get("old_value", {})
        _validate_theme_setting_value(str(key), old_value)
        rows = await _rows(session, "theme_settings", clauses=(model.name == str(key),), limit=1)
        row = rows[0] if rows else model(name=str(key), status="active", is_active=True, extra_data={})
        if not rows:
            session.add(row)
        row.extra_data = {"key": str(key), "value": _jsonable(old_value)}
    await session.commit()
    return {"data": serialize_record(history)}


@router.get("/api/content/theme/templates")
async def api_content_theme_templates(
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    """List persisted design templates without mixing them with live settings."""
    ThemeAdminService.require_access(roles)
    model = MODEL_BY_TABLE["theme_settings"]
    rows = await _rows(
        session,
        "theme_settings",
        clauses=(or_(model.status == "template", model.name.like("template:%")),),
        limit=100,
    )
    templates: list[dict[str, Any]] = []
    for row in rows:
        record = serialize_record(row)
        extra = dict(row.extra_data or {})
        settings = extra.get("settings") if isinstance(extra.get("settings"), dict) else extra
        raw_name = str(extra.get("name") or record.get("name") or "")
        templates.append(
            {
                "id": str(row.id),
                "name": raw_name.removeprefix("template:") or "قالب تصميم",
                "name_en": extra.get("name_en"),
                "description": extra.get("description") or record.get("description"),
                "preview_image": extra.get("preview_image") or extra.get("previewImage"),
                "settings": _jsonable(settings),
                "is_active": bool(record.get("is_active") is not False),
                "is_default": bool(extra.get("is_default") or extra.get("isDefault")),
                "sort_order": int(extra.get("sort_order") or record.get("sort_order") or 0),
                "created_at": record.get("created_at"),
            }
        )
    templates.sort(key=lambda item: (item["sort_order"], item["name"]))
    if not templates:
        # Keep the admin design panel usable on a fresh database. These are
        # read-only built-ins; applying one still persists the selected theme
        # through the normal authenticated update path.
        templates = [
            {
                "id": "builtin-luxury-light",
                "name": "الفخامة الهادئة",
                "name_en": "Quiet Luxury",
                "description": "واجهة فاتحة راقية تبرز المنتجات والعروض بوضوح وتوازن.",
                "preview_image": None,
                "settings": {
                    "colors": {"primary": "43 85% 50%", "background": "0 0% 100%", "foreground": "220 14% 10%", "card": "0 0% 100%", "gold": "43 85% 50%", "goldLight": "45 88% 66%", "goldDark": "43 82% 32%"},
                    "typography": {"fontFamily": "Cairo", "headingSize": "1.5", "bodySize": "1"},
                    "layout": {"containerWidth": "1400px", "sectionPadding": "6rem", "borderRadius": "0.75rem"},
                    "components": {"cardRadius": "1rem", "cardShadow": "elegant", "cardHover": True},
                    "animations": {"enabled": True, "duration": "0.3s", "type": "fade"},
                },
                "is_active": True,
                "is_default": True,
                "sort_order": 1,
                "created_at": "2026-01-01T00:00:00+00:00",
            },
            {
                "id": "builtin-midnight-luxury",
                "name": "ليالي الرفاهية",
                "name_en": "Midnight Luxury",
                "description": "ثيم داكن سينمائي يمنح المتجر حضوراً فاخراً مع تباين مريح.",
                "preview_image": None,
                "settings": {
                    "colors": {"primary": "43 85% 50%", "background": "220 14% 8%", "foreground": "0 0% 96%", "card": "220 13% 13%", "gold": "43 85% 50%", "goldLight": "45 88% 66%", "goldDark": "43 82% 32%"},
                    "typography": {"fontFamily": "Cairo", "headingSize": "1.55", "bodySize": "1"},
                    "layout": {"containerWidth": "1400px", "sectionPadding": "6rem", "borderRadius": "0.75rem"},
                    "components": {"cardRadius": "1rem", "cardShadow": "dramatic", "cardHover": True},
                    "animations": {"enabled": True, "duration": "0.35s", "type": "fade"},
                },
                "is_active": True,
                "is_default": False,
                "sort_order": 2,
                "created_at": "2026-01-01T00:00:00+00:00",
            },
            {
                "id": "builtin-ramadan-gold",
                "name": "رمضان الذهبي",
                "name_en": "Ramadan Gold",
                "description": "ثيم موسمي دافئ للمناسبات، مع لمسة ذهبية ورسالة ترحيبية واضحة.",
                "preview_image": None,
                "settings": {
                    "colors": {"primary": "43 85% 50%", "background": "270 25% 10%", "foreground": "0 0% 96%", "card": "270 20% 16%", "gold": "43 85% 50%", "goldLight": "45 88% 66%", "goldDark": "43 82% 32%"},
                    "typography": {"fontFamily": "Cairo", "headingSize": "1.5", "bodySize": "1"},
                    "layout": {"containerWidth": "1400px", "sectionPadding": "6rem", "borderRadius": "1rem"},
                    "components": {"cardRadius": "1rem", "cardShadow": "elegant", "cardHover": True},
                    "animations": {"enabled": True, "duration": "0.4s", "type": "spring"},
                    "seasonal": {"event": "ramadan", "greeting": "رمضان كريم"},
                },
                "is_active": True,
                "is_default": False,
                "sort_order": 3,
                "created_at": "2026-01-01T00:00:00+00:00",
            },
        ]
    return {"data": templates}


@router.post("/api/content/theme/templates", status_code=201)
async def api_content_create_theme_template(
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    """Persist a named snapshot of the current design settings."""
    ThemeAdminService.require_access(roles)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="template_payload_required")

    name = str(body.get("name") or "").strip()
    if len(name) < 2:
        raise HTTPException(status_code=422, detail="template_name_required")
    settings = body.get("settings")
    if not isinstance(settings, dict) or not settings:
        raise HTTPException(status_code=422, detail="template_settings_required")
    if not _theme_payload_safe(body):
        raise HTTPException(status_code=422, detail="invalid_theme_payload")
    _validate_theme_settings_collection(settings)

    model = MODEL_BY_TABLE["theme_settings"]
    existing = await _rows(
        session,
        "theme_settings",
        clauses=(model.status == "template",),
        limit=100,
    )
    normalized_name = name.casefold()
    if any(
        str((row.extra_data or {}).get("name") or "").strip().casefold() == normalized_name
        for row in existing
    ):
        raise HTTPException(status_code=409, detail="template_name_exists")

    next_order = max(
        [int((row.extra_data or {}).get("sort_order") or 0) for row in existing] or [0]
    ) + 1
    row = model(
        name=f"template:{uuid.uuid4()}",
        status="template",
        is_active=True,
        extra_data={
            "name": name,
            "name_en": str(body.get("name_en") or "").strip() or None,
            "description": str(body.get("description") or "").strip() or None,
            "preview_image": body.get("preview_image") or body.get("previewImage"),
            "settings": _jsonable(settings),
            "is_default": False,
            "sort_order": next_order,
            "created_by": str(staff.id),
        },
    )
    session.add(row)
    add_audit_log(
        session,
        user_id=staff.id,
        action="theme.template.create",
        description=f"Created theme template {name}",
        extra_data={
            "action": "create",
            "table_name": "theme_templates",
            "record_id": str(row.id),
            "source": "theme_admin",
        },
    )
    await session.commit()
    return {
        "data": {
            "id": str(row.id),
            "name": name,
            "name_en": row.extra_data.get("name_en"),
            "description": row.extra_data.get("description"),
            "preview_image": row.extra_data.get("preview_image"),
            "settings": _jsonable(settings),
            "is_active": True,
            "is_default": False,
            "sort_order": next_order,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
    }


@router.delete("/api/content/theme/templates/{template_id}")
async def api_content_delete_theme_template(
    template_id: uuid.UUID,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    """Soft-delete only a saved template; leave built-ins and live theme untouched."""
    ThemeAdminService.require_access(roles)
    model = MODEL_BY_TABLE["theme_settings"]
    template = await session.get(model, template_id)
    if (
        template is None
        or template.deleted_at is not None
        or (template.status != "template" and not str(template.name or "").startswith("template:"))
    ):
        raise HTTPException(status_code=404, detail="template_not_found")
    template.deleted_at = datetime.now(timezone.utc)
    add_audit_log(
        session,
        user_id=staff.id,
        action="theme.template.delete",
        description=f"Deleted theme template {str((template.extra_data or {}).get('name') or template.id)}",
        extra_data={
            "action": "delete",
            "table_name": "theme_templates",
            "record_id": str(template.id),
            "source": "theme_admin",
        },
    )
    await session.commit()
    return {"ok": True}


@router.post("/api/content/theme/templates/{template_id}/apply")
async def api_content_apply_theme_template(template_id: uuid.UUID, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    ThemeAdminService.require_access(roles)
    model = MODEL_BY_TABLE["theme_settings"]
    template = await session.get(model, template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="template_not_found")
    template_extra = dict(template.extra_data or {})
    template_settings = template_extra.get("settings") if isinstance(template_extra.get("settings"), dict) else template_extra
    if isinstance(template_settings, dict) and isinstance(template_settings.get("settings"), dict):
        template_settings = template_settings["settings"]
    updates: dict[str, Any] = {}
    if isinstance(template_settings, dict):
        components = template_settings.get("components")
        if isinstance(components, dict):
            card_value = {
                target: components[source]
                for source, target in (
                    ("cardRadius", "borderRadius"),
                    ("cardShadow", "shadow"),
                    ("cardHover", "hoverEffect"),
                )
                if source in components
            }
            button_value = {
                target: components[source]
                for source, target in (
                    ("buttonRadius", "borderRadius"),
                    ("buttonSize", "size"),
                )
                if source in components
            }
            input_value = (
                {"borderRadius": components["inputRadius"]}
                if "inputRadius" in components
                else {}
            )
            if card_value:
                updates["cards"] = card_value
            if button_value:
                updates["buttons"] = button_value
            if input_value:
                updates["inputs"] = input_value
        for setting_key in (
            "colors",
            "typography",
            "layout",
            "cards",
            "buttons",
            "inputs",
            "animations",
            "hero",
        ):
            value = template_settings.get(setting_key)
            if value is not None:
                # Explicit template sections override their legacy combined
                # component values when both formats are present.
                updates[setting_key] = value
    if not updates:
        raise HTTPException(status_code=422, detail="template_has_no_theme_settings")
    for setting_key, value in updates.items():
        _validate_theme_setting_value(setting_key, value)
    theme_service = ThemeAdminService()
    try:
        for setting_key, value in updates.items():
            # Apply the complete template in one transaction. A failure in one
            # section must not publish a half-old, half-new storefront theme.
            await theme_service.save(
                session,
                actor=staff,
                roles=roles,
                body={"value": _jsonable(value)},
                setting_key=setting_key,
                publish=True,
                commit=False,
            )
        rows = await _rows(session, "theme_settings", clauses=(model.name == "active_template",), limit=1)
        row = rows[0] if rows else model(name="active_template", status="active", is_active=True, extra_data={})
        if not rows:
            session.add(row)
        row.extra_data = {
            "template_id": str(template_id),
            "settings": _jsonable(updates),
            "applied_at": datetime.now(timezone.utc).isoformat(),
            "updated_by": str(staff.id),
        }
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return {"data": serialize_record(row)}


@router.post("/api/content/theme/preview")
async def api_content_theme_preview(
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return await ThemeAdminService().preview(session, actor=staff, roles=roles, body=await request.json())


@router.get("/api/content/theme/preview/{token}")
async def api_content_theme_preview_token(token: str, session: AsyncSession = Depends(get_session)):
    return {"data": await ThemeAdminService().public_preview(session, token=token)}


@router.get("/api/content/pages/{page_id}/versions")
async def api_content_page_versions(page_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["page_versions"]
    rows = await _rows(session, "page_versions", clauses=(model.extra_data["page_id"].astext == str(page_id),), limit=100)
    return {"data": [serialize_record(row) for row in rows]}


@router.post("/api/content/pages/{page_id}/restore")
async def api_content_restore_page(page_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    version = body.get("version") if isinstance(body.get("version"), dict) else body
    model = MODEL_BY_TABLE["static_pages"]
    row = await session.get(model, page_id)
    if row is None:
        raise HTTPException(status_code=404, detail="page_not_found")
    if version.get("title"):
        row.title = str(version["title"])
    if version.get("content") or version.get("body"):
        row.body = str(version.get("content") or version.get("body"))
    await session.commit()
    return {"data": serialize_record(row)}


@router.get("/api/content/blog/{slug}")
async def api_content_blog_article(slug: str, session: AsyncSession = Depends(get_session)):
    articles = [_blog_article_payload(row) for row in await _blog_source_rows(session)]
    article = next((row for row in articles if row.get("slug") == slug and row.get("is_published") is True), None)
    if article is None:
        raise HTTPException(status_code=404, detail="article_not_found")
    return {"data": article}


@router.patch("/api/content/site/{content_key}")
async def api_content_update_site(
    content_key: str,
    request: Request,
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    """Update one editable site-content block by its stable key."""
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="site_content_payload_required")

    key = str(content_key or "").strip()
    if not key:
        raise HTTPException(status_code=422, detail="site_content_key_required")

    model = MODEL_BY_TABLE["site_content"]
    rows = await _rows(session, "site_content", clauses=(model.name == key,), limit=1)
    row = rows[0] if rows else model(name=key, status="active")
    if not rows:
        session.add(row)

    extra = dict(getattr(row, "extra_data", None) or {})
    for field, value in body.items():
        if field in {"key", "name"}:
            continue
        if field in {"content", "body"}:
            row.body = _jsonable(value)
        elif field == "title":
            row.title = _jsonable(value)
        elif field in {"image_url", "imageUrl"}:
            extra["image_url"] = _jsonable(value)
        elif field in {"metadata", "meta"}:
            extra["metadata"] = _jsonable(value)
        elif field == "status":
            row.status = str(value or "active")
        else:
            extra[field] = _jsonable(value)

    row.status = str(getattr(row, "status", None) or "active")
    row.extra_data = extra
    await session.commit()
    return {"data": _site_content_payload(row)}


@router.get("/api/content/{section_key}")
async def api_content_section(section_key: str, page: str | None = None, key: str | None = None, category: str | None = None, admin: bool = False, user: User | None = Depends(public_optional_user), session: AsyncSession = Depends(get_session)):
    table = CONTENT_TABLES.get(section_key)
    if table is None:
        raise HTTPException(status_code=404, detail="content_section_not_found")
    staff_reader = False
    if section_key == "custom-elements" and user is not None:
        role_rows = await session.execute(select(UserRole.role).where(UserRole.user_id == user.id))
        staff_reader = bool(set(role_rows.scalars()).intersection({"admin", "manager", "staff", "employee"}))
    if admin:
        if user is None:
            raise HTTPException(status_code=401, detail="authentication_required")
        role_rows = await session.execute(select(UserRole.role).where(UserRole.user_id == user.id))
        if not set(role_rows.scalars()).intersection({"admin", "manager", "staff", "employee"}):
            raise HTTPException(status_code=403, detail="insufficient_permissions")
        if section_key == "sections" and (page or "home") == "home":
            await _ensure_home_page_sections(session)
    rows = await _resource_data(session, table)
    if section_key == "theme" and admin:
        # The design editor reads this collection as the current theme. Audit
        # history, preview tokens, and saved templates are separate resources;
        # returning them here lets an older client treat their metadata as a
        # live setting and overwrite the value it just saved.
        rows = [
            row
            for row in rows
            if str(row.get("status") or "").strip().lower() in {"active", "draft"}
            and str(row.get("name") or "") != "active_template"
            and not str(row.get("name") or "").startswith(("history:", "preview:", "template:"))
        ]
        # Older content edits stored the hero image in site_content under
        # hero_banner. Hydrate the canonical theme hero from that value when
        # the theme row is missing, so the design editor does not show a blank
        # uploader for an already-published image.
        legacy_hero = next(
            (
                payload
                for payload in (_site_content_payload(row) for row in await _public_rows(session, "site_content", limit=100))
                if str(payload.get("key") or payload.get("name") or "") == "hero_banner"
            ),
            None,
        )
        if legacy_hero:
            theme_hero = next(
                (row for row in rows if str(row.get("key") or row.get("name") or "") == "hero"),
                None,
            )
            legacy_value = {
                "title": legacy_hero.get("title") or "",
                "subtitle": legacy_hero.get("content") or "",
                "imageUrl": legacy_hero.get("image_url") or legacy_hero.get("imageUrl") or "",
                **(legacy_hero.get("metadata") if isinstance(legacy_hero.get("metadata"), dict) else {}),
            }
            if theme_hero is None:
                rows.append({
                    "key": "hero",
                    "name": "hero",
                    "status": "active",
                    "is_active": True,
                    "value": legacy_value,
                })
            else:
                current_value = theme_hero.get("value") if isinstance(theme_hero.get("value"), dict) else {}
                if not current_value.get("imageUrl") and not current_value.get("image_url"):
                    theme_hero["value"] = {**legacy_value, **current_value}
    if section_key == "blog":
        rows = [_blog_article_payload(row) for row in await _blog_source_rows(session)]
        if not admin:
            rows = [row for row in rows if row.get("is_published") is True]
        if category and category != "all":
            rows = [row for row in rows if row.get("category") == category]
        return {"data": rows}
    if not admin and not staff_reader:
        rows = _public_content_rows(rows)
        if section_key == "theme":
            rows = [
                row
                for row in rows
                if not str(row.get("name") or "").startswith(("history:", "preview:"))
            ]
    if page:
        rows = [row for row in rows if row.get("page") == page or (row.get("extra_data") or {}).get("page") == page]
    if section_key == "sections":
        rows = sorted(rows, key=lambda row: (int(row.get("sort_order") or 0), str(row.get("section_name") or row.get("title") or "")))
    if key:
        rows = [row for row in rows if row.get("name") == key or row.get("form_key") == key or (row.get("extra_data") or {}).get("form_key") == key]
        if section_key == "forms":
            return {"data": rows[0] if rows else None}
    return {"data": rows}


@router.post("/api/content/{section_key}", status_code=201)
async def api_content_create_section(section_key: str, request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    table = CONTENT_TABLES.get(section_key)
    if table is None:
        raise HTTPException(status_code=404, detail="content_section_not_found")
    body = await request.json()
    if section_key == "blog":
        values, extra = _normalize_blog_body(body, for_create=True, table="blog_articles")
        row = MODEL_BY_TABLE["blog_articles"](**values, extra_data=extra)
        session.add(row)
        await session.commit()
        return {"data": _blog_article_payload(row)}
    body = _normalize_admin_body(table, body, staff, for_create=True)
    if table == "form_settings":
        FormSettingsPersistenceService.validate(body)
        body = {**body, "name": str(body.get("form_key") or body.get("formKey") or body.get("name")), "status": "active"}
    result = await _create_resource_row(session, table, body)
    await session.commit()
    return {"data": result}


@router.patch("/api/content/{section_key}/{record_id}")
async def api_content_update_section(section_key: str, record_id: str, request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    table = CONTENT_TABLES.get(section_key)
    if table is None:
        raise HTTPException(status_code=404, detail="content_section_not_found")
    if section_key == "blog":
        try:
            parsed_id = uuid.UUID(str(record_id))
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid_uuid:record_id")
        row = await session.get(MODEL_BY_TABLE["blog_articles"], parsed_id)
        if row is None:
            row = await session.get(MODEL_BY_TABLE["site_content"], parsed_id)
        if row is None or row.deleted_at is not None:
            raise HTTPException(status_code=404, detail="record_not_found")
        values, extra = _normalize_blog_body(await request.json(), existing=row, table=row.__table__.name)
        for key, value in values.items():
            setattr(row, key, value)
        row.extra_data = extra
        await session.commit()
        return {"data": _blog_article_payload(row)}
    model = MODEL_BY_TABLE[table]
    row = None
    try:
        row = await session.get(model, uuid.UUID(str(record_id)))
    except ValueError:
        if table == "form_settings":
            row = (
                await session.execute(
                    select(model)
                    .where(
                        model.deleted_at.is_(None),
                        or_(model.name == record_id, model.extra_data["form_key"].astext == record_id, model.extra_data["formKey"].astext == record_id),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="record_not_found")
    body = _normalize_admin_body(table, await request.json(), staff, for_create=False)
    if table == "form_settings":
        FormSettingsPersistenceService.validate(body, form_key=getattr(row, "name", None))
        active = body.get("is_active", getattr(row, "is_active", True))
        if isinstance(active, str):
            active = active.strip().lower() not in {"false", "0", "no", "inactive"}
        body = {**body, "name": getattr(row, "name", None) or str(body.get("form_key") or body.get("formKey") or record_id), "status": "active" if active else "inactive"}
    extra = dict(getattr(row, "extra_data", {}) or {})
    for key, value in body.items():
        if key in model.__table__.c and key not in {"id", "created_at"}:
            setattr(row, key, value)
        else:
            extra[key] = value
    if "extra_data" in model.__table__.c:
        row.extra_data = extra
    await session.commit()
    return {"data": serialize_record(row)}


@router.delete("/api/content/{section_key}/{record_id}")
async def api_content_delete_section(section_key: str, record_id: uuid.UUID, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    table = CONTENT_TABLES.get(section_key)
    if table is None:
        raise HTTPException(status_code=404, detail="content_section_not_found")
    if section_key == "blog":
        row = await session.get(MODEL_BY_TABLE["blog_articles"], record_id)
        if row is None:
            row = await session.get(MODEL_BY_TABLE["site_content"], record_id)
        if row is None or row.deleted_at is not None:
            raise HTTPException(status_code=404, detail="record_not_found")
        row.deleted_at = datetime.now(timezone.utc)
        await session.commit()
        return {"ok": True, "data": _blog_article_payload(row)}
    result = await ResourceRepository(session, table, staff.id, roles).delete({
        "filters": [{"column": "id", "operator": "eq", "value": str(record_id)}],
    })
    await session.commit()
    return {"ok": True, "data": result}


@router.get("/admin/sections/{section_key}/records")
async def admin_section_records(section_key: str, limit: int = 500, admin: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    table = SECTION_TABLES.get(section_key, section_key.replace("-", "_"))
    if table not in RESOURCE_TABLES:
        raise HTTPException(status_code=404, detail="section_not_found")
    repository = ResourceRepository(session, table, admin.id, roles)
    repository.ensure_access("select")
    return [serialize_record(row) for row in await _rows(session, table, limit=limit)]


@router.post("/admin/sections/{section_key}/records")
async def create_admin_section(section_key: str, request: Request, admin: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    table = SECTION_TABLES.get(section_key, section_key.replace("-", "_"))
    if table not in RESOURCE_TABLES:
        raise HTTPException(status_code=404, detail="section_not_found")
    ResourceRepository(session, table, admin.id, roles).ensure_access("insert")
    body = await request.json()
    if table == "categories":
        row_data = await create_category_record(session, body)
        _add_audit_log(session, admin.id, f"admin.{table}.create", f"Created {table} record")
        await session.commit()
        return row_data
    if table in {"suppliers", "local_merchants"}:
        row_data = await _api_create(session, table, body, admin)
        _add_audit_log(session, admin.id, f"admin.{table}.create", f"Created {table} record")
        await session.commit()
        return row_data
    model = MODEL_BY_TABLE[table]
    values = {key: value for key, value in body.items() if key in model.__table__.c and key not in {"id", "created_at", "updated_at", "deleted_at", "extra_data"}}
    extra = {key: value for key, value in body.items() if key not in model.__table__.c}
    row = model(**values, extra_data=extra) if "extra_data" in model.__table__.c else model(**values)
    session.add(row)
    _add_audit_log(session, admin.id, f"admin.{table}.create", f"Created {table} record")
    await session.commit()
    return serialize_record(row)


@router.patch("/admin/sections/{section_key}/records/{record_id}")
async def update_admin_section(section_key: str, record_id: uuid.UUID, request: Request, admin: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    table = SECTION_TABLES.get(section_key, section_key.replace("-", "_"))
    if table not in RESOURCE_TABLES:
        raise HTTPException(status_code=404, detail="section_not_found")
    ResourceRepository(session, table, admin.id, roles).ensure_access("update")
    if table == "categories":
        row_data = await update_category_record(session, record_id, await request.json())
        _add_audit_log(session, admin.id, f"admin.{table}.update", f"Updated {table} record {record_id}")
        await session.commit()
        return row_data
    if table in {"suppliers", "local_merchants"}:
        row_data = await _api_update(session, table, record_id, await request.json(), admin)
        _add_audit_log(session, admin.id, f"admin.{table}.update", f"Updated {table} record {record_id}")
        await session.commit()
        return row_data
    model = MODEL_BY_TABLE[table]
    row = await session.get(model, record_id)
    if row is None:
        raise HTTPException(status_code=404, detail="record_not_found")
    body = await request.json()
    extra = dict(getattr(row, "extra_data", {}) or {})
    for key, value in body.items():
        if key in model.__table__.c and key not in {"id", "created_at"}:
            setattr(row, key, value)
        else:
            extra[key] = value
    if hasattr(row, "extra_data"):
        row.extra_data = extra
    _add_audit_log(session, admin.id, f"admin.{table}.update", f"Updated {table} record {record_id}")
    await session.commit()
    return serialize_record(row)


@router.post("/admin/sections/{section_key}/records/{record_id}/disable")
async def disable_admin_section(section_key: str, record_id: uuid.UUID, admin: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    table = SECTION_TABLES.get(section_key, section_key.replace("-", "_"))
    if table not in RESOURCE_TABLES:
        raise HTTPException(status_code=404, detail="section_not_found")
    ResourceRepository(session, table, admin.id, roles).ensure_access("update")
    model = MODEL_BY_TABLE.get(table)
    row = await session.get(model, record_id) if model else None
    if row is None:
        raise HTTPException(status_code=404, detail="record_not_found")
    if hasattr(row, "is_active"):
        row.is_active = False
    if hasattr(row, "status"):
        row.status = "disabled"
    _add_audit_log(session, admin.id, f"admin.{table}.disable", f"Disabled {table} record {record_id}")
    await session.commit()
    return serialize_record(row)


@router.get("/marketing/campaigns")
async def campaigns(
    limit: int = 100,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return await CampaignService().list(session, roles=roles, limit=limit)


@router.post("/marketing/campaigns", status_code=201)
@router.post("/api/marketing/campaigns", status_code=201)
async def create_campaign(
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return {"data": await CampaignService().create(session, actor=staff, roles=roles, body=await request.json())}


@router.post("/api/marketing/coupons", status_code=201)
async def api_create_coupon(request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, roles, "coupons.create")
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(422, "invalid_coupon_payload")
    code = str(body.get("code") or "").strip().upper()
    if not code or len(code) > 100:
        raise HTTPException(422, "invalid_coupon_code")
    body = {**body, "code": code}
    discount_type = body.get("discount_type")
    try:
        amount = Decimal(str(body.get("discount_value", body.get("amount", 0))))
        if not amount.is_finite() or (discount_type != "free_shipping" and amount <= 0) or (discount_type == "percentage" and amount > 100):
            raise ValueError()
    except (ValueError, ArithmeticError):
        raise HTTPException(422, "invalid_coupon_discount") from None
    if discount_type not in {"percentage", "fixed", "free_shipping"}:
        raise HTTPException(422, "invalid_coupon_discount_type")
    for field in ("max_uses", "uses_per_user"):
        value = body.get(field)
        if value is not None:
            try:
                if isinstance(value, bool) or int(value) <= 0 or Decimal(str(value)) != int(value):
                    raise ValueError()
            except (ValueError, TypeError, ArithmeticError):
                raise HTTPException(422, f"invalid_coupon_{field}") from None
    await _assert_coupon_code_available(session, code)
    if body.get("valid_until"):
        try:
            end = datetime.fromisoformat(str(body["valid_until"]).replace("Z", "+00:00"))
            start = datetime.fromisoformat(str(body.get("valid_from") or datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00"))
            if (end.replace(tzinfo=end.tzinfo or timezone.utc) <= start.replace(tzinfo=start.tzinfo or timezone.utc)):
                raise ValueError()
        except ValueError:
            raise HTTPException(422, "invalid_coupon_dates") from None
        body["expires_at"] = end
    row = await _api_create(session, "coupons", body, staff)
    await session.commit()
    return {"data": row}


@router.patch("/api/marketing/coupons/{record_id}")
async def api_update_coupon(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await _api_update(session, "coupons", record_id, await request.json(), staff)
    await session.commit()
    return {"data": row}


@router.delete("/api/marketing/coupons/{record_id}")
async def api_delete_coupon(record_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await _api_delete(session, "coupons", record_id, staff.id)
    await session.commit()
    return {"ok": True}


@router.patch("/api/marketing/campaigns/{record_id}")
async def api_update_campaign(
    record_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return {"data": await CampaignService().update(session, campaign_id=record_id, actor=staff, roles=roles, body=await request.json())}


@router.post("/api/marketing/campaigns/{record_id}/schedule")
async def api_schedule_campaign(
    record_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return {"data": await CampaignService().schedule(session, campaign_id=record_id, actor=staff, roles=roles, body=await request.json())}


@router.get("/api/marketing/campaigns/{record_id}/preview")
async def api_preview_campaign(
    record_id: uuid.UUID,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return await CampaignService().preview(session, campaign_id=record_id, roles=roles)


@router.post("/api/marketing/campaigns/process-due")
async def api_process_due_campaigns(staff: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    result = await CampaignService().process_due(session)
    await session.commit()
    return {"data": result}


@router.post("/api/marketing/campaigns/{record_id}/event")
async def api_campaign_event(
    record_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return await CampaignService().record_event(session, campaign_id=record_id, actor=staff, roles=roles, body=await request.json())


@router.delete("/api/marketing/campaigns/{record_id}")
async def api_delete_campaign(record_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await _api_delete(session, "marketing_campaigns", record_id, staff.id)
    await session.commit()
    return {"ok": True}


@router.post("/api/operations/shipping/carriers", status_code=201)
async def api_create_shipping_carrier(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("shipping_carriers", request, session, staff)


@router.patch("/api/operations/shipping/carriers/{record_id}")
async def api_update_shipping_carrier(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("shipping_carriers", request, session, staff, record_id, "update")


@router.delete("/api/operations/shipping/carriers/{record_id}")
async def api_delete_shipping_carrier(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("shipping_carriers", request, session, staff, record_id, "delete")


@router.post("/api/operations/shipping/stages", status_code=201)
async def api_create_shipping_stage(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("shipping_stages", request, session, staff)


@router.patch("/api/operations/shipping/stages/{record_id}")
async def api_update_shipping_stage(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("shipping_stages", request, session, staff, record_id, "update")


@router.delete("/api/operations/shipping/stages/{record_id}")
async def api_delete_shipping_stage(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("shipping_stages", request, session, staff, record_id, "delete")


@router.get("/couriers")
async def couriers(limit: int = 200, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return [serialize_record(row) for row in await _rows(session, "couriers", limit=limit)]


@router.post("/couriers")
async def create_courier(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    model = MODEL_BY_TABLE["couriers"]
    row = model(name=str(body.get("name") or "مندوب"), phone=body.get("phone"), status=str(body.get("status") or "active"), user_id=_uuid(body["userId"]) if body.get("userId") else None, extra_data=body)
    session.add(row)
    await session.commit()
    return serialize_record(row)


@router.post("/api/admin/orders/manual", status_code=201)
async def api_create_manual_order(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, set(await roles_for(session, staff.id)), "orders.create")
    body = await request.json()
    items = body.get("items") if isinstance(body, dict) else None
    if not isinstance(items, list) or not items or any(not isinstance(item, dict) for item in items):
        raise HTTPException(422, "order_items_required")
    # Lock catalog rows in a stable order, even when two operators enter lines
    # in different orders. Free-text items have no inventory to deduct.
    product_ids = {_uuid(item["product_id"], "product_id") for item in items if item.get("product_id")}
    variant_ids = {_uuid(item["variant_id"], "variant_id") for item in items if item.get("variant_id")}
    async with session.begin_nested():
        products = {p.id: p for p in (await session.scalars(
            select(Product).where(Product.id.in_(product_ids)).order_by(Product.id).with_for_update()
            .execution_options(populate_existing=True)
        )).all()} if product_ids else {}
        variants = {v.id: v for v in (await session.scalars(
            select(ProductVariant).where(ProductVariant.id.in_(variant_ids)).order_by(ProductVariant.id)
            .with_for_update().execution_options(populate_existing=True)
        )).all()} if variant_ids else {}
        order = Order(
            user_id=staff.id, created_by=staff.id, status="pending", payment_status="pending",
            payment_method=body.get("payment_method"), shipping_total=money(body.get("shipping_cost") or 0),
            notes=body.get("notes"), currency_code="YER",
            shipping_address=body.get("customer") if isinstance(body.get("customer"), dict) else {},
            extra_data={key: value for key, value in body.items() if key != "items"},
        )
        session.add(order)
        await session.flush()
        subtotal = Decimal("0.00")
        for item in items:
            quantity = parse_strict_quantity(item.get("quantity", 1))
            unit_price = money(item.get("unit_price", item.get("price")))
            name = str(item.get("product_name") or "").strip()
            if not name or not unit_price.is_finite() or unit_price <= 0:
                raise HTTPException(422, "invalid_order_item")
            product_id = _uuid(item["product_id"], "product_id") if item.get("product_id") else None
            variant_id = _uuid(item["variant_id"], "variant_id") if item.get("variant_id") else None
            product, variant = products.get(product_id), variants.get(variant_id)
            if product_id or variant_id:
                line = await eligible_line(session, product=product, variant=variant,
                                           variant_id=variant_id, quantity=quantity)
                name = line.product.name
            total_price = unit_price * quantity
            subtotal += total_price
            order_item = OrderItem(
                id=uuid.uuid4(), order_id=order.id, product_id=product_id, variant_id=variant_id,
                partner_id=product.partner_id if product is not None else None,
                product_name=name, product_image=product.image_url if product else item.get("product_image"),
                quantity=quantity, unit_price=unit_price, total_price=total_price,
                extra_data={"pricing_snapshot": {"unit_price": str(unit_price), "quantity": quantity}},
            )
            session.add(order_item)
            if product is not None:
                await deduct_order_inventory(session, product=product, variant=variant, item=order_item)
        order.subtotal = subtotal
        order.total = subtotal + money(order.shipping_total)
    await session.commit()
    public_read_cache.clear()
    return {"data": serialize_record(order)}


@router.patch("/api/admin/orders/{order_id}/assignee")
async def api_assign_order(order_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, set(await roles_for(session, staff.id)), "orders.update")
    row = await session.get(Order, order_id)
    if row is None or row.deleted_at is not None:
        raise HTTPException(status_code=404, detail="order_not_found")
    body = await request.json()
    raw_id = body.get("user_id")
    assigned_id = _uuid(raw_id, "user_id") if raw_id else None
    if assigned_id is not None:
        eligible = (await session.execute(select(User.id).join(UserRole, UserRole.user_id == User.id).where(
            User.id == assigned_id, User.is_active.is_(True), User.deleted_at.is_(None),
            UserRole.role.in_(("admin", "manager", "staff", "employee", "finance", "logistics")),
        ).limit(1))).scalar_one_or_none()
        if eligible is None:
            raise HTTPException(status_code=422, detail="active_staff_required")
    assigned = str(assigned_id) if assigned_id else None
    row.extra_data = {**(row.extra_data or {}), "assigned_to": assigned, "assignee_id": assigned}
    await session.commit()
    return {"data": serialize_record(row)}


def _assignment_is_current(row: Any) -> bool:
    extra_data = getattr(row, "extra_data", None)
    return not isinstance(extra_data, dict) or extra_data.get("is_current") is not False


async def _admin_order_courier_assignment(
    session: AsyncSession,
    order_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> tuple[Any | None, Any | None]:
    assignment_model = MODEL_BY_TABLE["courier_assignments"]
    statement = select(assignment_model).where(
        assignment_model.order_id == order_id,
        assignment_model.deleted_at.is_(None),
    )
    if for_update:
        statement = statement.with_for_update()
    rows = list((await session.execute(statement)).scalars())
    candidates = [
        row
        for row in rows
        if _assignment_is_current(row)
        and str(getattr(row, "status", "") or "").strip().lower()
        not in {"cancelled", "failed"}
    ]
    assignment = max(
        candidates,
        key=lambda row: str(getattr(row, "created_at", "") or ""),
        default=None,
    )
    if assignment is None:
        return None, None
    courier_model = MODEL_BY_TABLE["couriers"]
    courier = (
        await session.execute(
            select(courier_model).where(
                or_(
                    courier_model.id == assignment.courier_id,
                    courier_model.user_id == assignment.courier_id,
                    courier_model.id == assignment.user_id,
                    courier_model.user_id == assignment.user_id,
                ),
                courier_model.deleted_at.is_(None),
            ).limit(1)
        )
    ).scalar_one_or_none()
    return assignment, courier


@router.get("/api/admin/orders/{order_id}/courier-assignment")
async def api_get_order_courier_assignment(
    order_id: uuid.UUID,
    staff: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    await require_staff_permission(session, staff.id, roles, "orders.view")
    order = await session.get(Order, order_id)
    if order is None or order.deleted_at is not None:
        raise HTTPException(status_code=404, detail="order_not_found")
    assignment, courier = await _admin_order_courier_assignment(session, order_id)
    courier_map = {}
    if courier is not None:
        courier_map = {str(courier.id): courier}
        if getattr(courier, "user_id", None):
            courier_map[str(courier.user_id)] = courier
    data = _courier_assignment_payload(assignment, courier_map) if assignment is not None else None
    return {"data": data, "courier_linked": bool(data and data.get("courier_linked"))}


@router.patch("/api/admin/orders/{order_id}/courier-assignment")
async def api_set_order_courier_assignment(
    order_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    await require_staff_permission(session, staff.id, set(await roles_for(session, staff.id)), "orders.update")
    order = await session.get(Order, order_id, with_for_update=True)
    if order is None or order.deleted_at is not None:
        raise HTTPException(status_code=404, detail="order_not_found")
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="courier_assignment_payload_required")
    raw_courier_id = body.get("courier_id") or body.get("courierId")
    requested_id = None if raw_courier_id in (None, "", "unassigned", "null") else _uuid(raw_courier_id, "courier_id")
    order_status = str(getattr(order, "status", "") or "").strip().lower()
    if requested_id is None and order_status in {"delivered", "completed"}:
        raise HTTPException(status_code=409, detail="courier_assignment_required_for_delivered_order")
    assignment_model = MODEL_BY_TABLE["courier_assignments"]
    current_rows = list(
        (
            await session.execute(
                select(assignment_model)
                .where(
                    assignment_model.order_id == order_id,
                    assignment_model.deleted_at.is_(None),
                )
                .with_for_update()
            )
        ).scalars()
    )
    courier = None
    if requested_id is not None:
        courier_model = MODEL_BY_TABLE["couriers"]
        courier = (
            await session.execute(
                select(courier_model).where(
                    or_(courier_model.id == requested_id, courier_model.user_id == requested_id),
                    courier_model.deleted_at.is_(None),
                ).limit(1)
            )
        ).scalar_one_or_none()
        if courier is None:
            raise HTTPException(status_code=404, detail="courier_not_found")
        courier_status = str(getattr(courier, "status", "active") or "active").strip().lower()
        if courier_status in {"inactive", "disabled", "deleted"} or getattr(courier, "is_active", True) is False:
            raise HTTPException(status_code=409, detail="courier_inactive")
    for old_assignment in current_rows:
        if not _assignment_is_current(old_assignment):
            continue
        old_extra = dict(getattr(old_assignment, "extra_data", None) or {})
        old_extra.update({"is_current": False, "unassigned_by": str(staff.id)})
        old_assignment.extra_data = old_extra
        old_status = str(getattr(old_assignment, "status", "") or "").strip().lower()
        if old_status in set(COURIER_ACTIVE_STATUSES):
            old_assignment.status = "cancelled"

    assignment = None
    if courier is not None:
        assignment = assignment_model(
            courier_id=courier.id,
            user_id=courier.user_id,
            order_id=order_id,
            status="assigned",
            extra_data={
                "is_current": True,
                "assigned_by": str(staff.id),
                "source": "admin_order_workflow",
            },
        )
        session.add(assignment)
        await session.flush()
    await session.commit()
    courier_map = {}
    if courier is not None:
        courier_map = {str(courier.id): courier}
        if getattr(courier, "user_id", None):
            courier_map[str(courier.user_id)] = courier
    data = _courier_assignment_payload(assignment, courier_map) if assignment is not None else None
    return {"data": data, "courier_linked": bool(data and data.get("courier_linked"))}


@router.post("/api/admin/orders/{order_id}/invoice-email", status_code=202)
async def api_order_invoice_email(order_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await session.get(Order, order_id)
    if row is None:
        raise HTTPException(status_code=404, detail="order_not_found")
    recipient = await session.get(User, row.user_id)
    if recipient is None:
        raise HTTPException(status_code=404, detail="recipient_not_found")
    dedupe_key = f"order-invoice-email:{order_id}:{row.user_id}"
    await _queue_email_push_mirror(
        session,
        user_id=row.user_id,
        title="فاتورة طلبك جاهزة",
        body=f"فاتورة الطلب رقم {row.order_number} جاهزة للمراجعة.",
        notification_type="order_invoice_ready",
        category="order",
        created_by=staff.id,
        deduplication_key=dedupe_key,
    )
    outbox_model = MODEL_BY_TABLE["email_outbox"]
    existing = (
        await session.execute(
            select(outbox_model)
            .where(
                outbox_model.user_id == row.user_id,
                outbox_model.extra_data["dedupe_key"].astext == dedupe_key,
                outbox_model.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is None:
        session.add(
            outbox_model(
                user_id=row.user_id,
                title="Order invoice",
                status="queued",
                email=recipient.email,
                message=f"Order {row.order_number} invoice is ready.",
                extra_data={"order_id": str(order_id), "category": "order", "dedupe_key": dedupe_key, "template": "order_invoice", "app_popup_created": True},
            )
        )
    await session.commit()
    return {"queued": True}


@router.post("/api/orders/{order_id}/communications/resend-confirmation", status_code=202)
async def resend_order_confirmation(order_id: uuid.UUID, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    order = await session.get(Order, order_id)
    if order is None or order.user_id != user.id or order.deleted_at is not None:
        raise HTTPException(status_code=404, detail="order_not_found")
    dedupe_key = f"order-confirmation-email:{order.id}:{user.id}"
    await _queue_email_push_mirror(
        session,
        user_id=user.id,
        title="تم استلام طلبك",
        body=f"تم استلام طلبك رقم {order.order_number} بنجاح.",
        notification_type="order_confirmation_resent",
        category="order",
        created_by=user.id,
        deduplication_key=dedupe_key,
    )
    outbox_model = MODEL_BY_TABLE["email_outbox"]
    existing = (
        await session.execute(
            select(outbox_model)
            .where(
                outbox_model.user_id == user.id,
                outbox_model.extra_data["dedupe_key"].astext == dedupe_key,
                outbox_model.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is None:
        session.add(
            outbox_model(
                user_id=user.id,
                title="Order confirmation",
                status="queued",
                email=user.email,
                message=f"Your order {order.order_number} was received.",
                extra_data={"order_id": str(order.id), "category": "order", "dedupe_key": dedupe_key, "template": "order_confirmation", "app_popup_created": True},
            )
        )
    await session.commit()
    return {"queued": True, "status": "queued"}


@router.get("/api/payments/orders/{order_id}")
async def api_list_order_payments(
    order_id: uuid.UUID,
    staff: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    await require_staff_permission(session, staff.id, roles, "orders.view")
    payment_rows = []
    for table_name in ("order_payments", "payments"):
        payment_model = MODEL_BY_TABLE[table_name]
        result = await session.execute(
            select(payment_model)
            .where(payment_model.order_id == order_id, payment_model.deleted_at.is_(None))
            .order_by(payment_model.created_at.desc())
        )
        payment_rows.extend(result.scalars().all())
    payment_rows.sort(key=lambda row: getattr(row, "created_at", None) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    payment_payloads = [serialize_record(row) for row in payment_rows]

    # Customer-submitted receipts live in ``payment_receipts`` until finance
    # reviews them. The admin payment panel reads ``order_payments`` though,
    # so attach each unlinked receipt to the visible payment row. This keeps
    # the receipt available for inspection without copying file bytes or
    # exposing a public URL.
    receipt_model = MODEL_BY_TABLE["payment_receipts"]
    receipt_result = await session.execute(
        select(receipt_model)
        .where(receipt_model.order_id == order_id, receipt_model.deleted_at.is_(None))
        .order_by(receipt_model.created_at.desc())
    )
    receipt_rows = list(receipt_result.scalars())
    used_receipt_ids: set[str] = set()
    for payment in payment_payloads:
        receipt_ref = str(payment.get("receipt_url") or payment.get("receiptPath") or "").strip()
        if receipt_ref.lower().startswith("receipt:"):
            used_receipt_ids.add(receipt_ref.split(":", 1)[1])

    for payment in payment_payloads:
        if str(payment.get("receipt_url") or payment.get("receiptPath") or "").strip():
            continue
        receipt = next((item for item in receipt_rows if str(item.id) not in used_receipt_ids), None)
        if receipt is None:
            break
        receipt_ref = f"receipt:{receipt.id}"
        payment.update(
            {
                "receipt_url": receipt_ref,
                "receiptPath": receipt_ref,
                "payment_receipt_id": str(receipt.id),
                "payment_receipt_status": str(receipt.status or "pending_review"),
                "payment_receipt_created_at": receipt.created_at.isoformat() if receipt.created_at else None,
            }
        )
        used_receipt_ids.add(str(receipt.id))

    receipts_by_id = {str(receipt.id): receipt for receipt in receipt_rows}
    for payment in payment_payloads:
        reference = str(payment.get("receipt_url") or payment.get("receiptPath") or "")
        receipt = receipts_by_id.get(reference.removeprefix("receipt:"))
        if receipt is not None:
            payment["receipt_urls"] = receipt_references(receipt)

    return {"data": payment_payloads}


@router.post("/api/payments/orders/{order_id}", status_code=201)
async def api_create_order_payment(
    order_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    body = await request.json()
    _validate_payment_record_body(body)
    receipt_ref = str(body.get("receipt_url") or body.get("receiptUrl") or "").strip()
    payment_type = str(body.get("payment_method") or body.get("type") or "cash").strip().lower()
    if payment_type != "cash" and not receipt_ref:
        raise HTTPException(status_code=422, detail="payment_receipt_required_for_non_cash")
    if receipt_ref:
        if not receipt_ref.lower().startswith("receipt:"):
            raise HTTPException(status_code=422, detail="payment_receipt_reference_required")
        try:
            receipt_id = uuid.UUID(receipt_ref.split(":", 1)[1])
        except (ValueError, IndexError) as exc:
            raise HTTPException(status_code=422, detail="payment_receipt_reference_invalid") from exc
        receipt_model = MODEL_BY_TABLE["payment_receipts"]
        receipt = (
            await session.execute(
                select(receipt_model)
                .where(
                    receipt_model.id == receipt_id,
                    receipt_model.order_id == order_id,
                    receipt_model.deleted_at.is_(None),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if receipt is None:
            raise HTTPException(status_code=422, detail="payment_receipt_order_mismatch")
        body["receipt_url"] = f"receipt:{receipt.id}"
    body["order_id"] = order_id
    body["type"] = payment_type
    row = await _api_create(session, "order_payments", body, staff)
    await session.commit()
    return {"data": row}


@router.patch("/api/payments/orders/records/{payment_id}")
async def api_update_order_payment(
    payment_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    body = await request.json()
    _validate_payment_record_body(body)
    row = await _api_update(session, "order_payments", payment_id, body, staff)
    await session.commit()
    return {"data": row}


@router.delete("/api/payments/orders/records/{payment_id}")
async def api_delete_order_payment(
    payment_id: uuid.UUID,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    await _api_delete(session, "order_payments", payment_id, staff.id)
    await session.commit()
    return {"ok": True}


def _validated_public_contact_message(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise HTTPException(
            status_code=422,
            detail={"code": "contact_payload_invalid", "message": "بيانات الرسالة غير صالحة."},
        )
    name = str(body.get("name") or "").strip()
    email = str(body.get("email") or "").strip().lower()
    phone = str(body.get("phone") or "").strip()
    subject = str(body.get("subject") or "").strip()
    message = str(body.get("message") or "").strip()
    if len(name) < 2:
        raise HTTPException(
            status_code=422,
            detail={"code": "contact_name_required", "message": "الاسم الكامل يجب أن يحتوي على حرفين على الأقل."},
        )
    if not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", email):
        raise HTTPException(
            status_code=422,
            detail={"code": "contact_email_invalid", "message": "يرجى إدخال بريد إلكتروني صحيح."},
        )
    if len(subject) < 3:
        raise HTTPException(
            status_code=422,
            detail={"code": "contact_subject_required", "message": "موضوع الرسالة يجب أن يحتوي على 3 أحرف على الأقل."},
        )
    if not message:
        raise HTTPException(
            status_code=422,
            detail={"code": "contact_message_required", "message": "اكتب رسالتك."},
        )
    if len(message) < 10:
        raise HTTPException(
            status_code=422,
            detail={"code": "contact_message_too_short", "message": "رسالتك قصيرة. اكتب 10 أحرف على الأقل حتى نعرف كيف نساعدك."},
        )
    if len(message) > 2000:
        raise HTTPException(
            status_code=422,
            detail={"code": "contact_message_too_long", "message": "الرسالة طويلة جدًا. اختصرها إلى 2000 حرف أو أقل."},
        )
    return {
        "name": name,
        "email": email,
        "phone": phone or None,
        "subject": subject,
        "message": message,
        "status": "new",
    }


@router.post("/api/communication/client-errors", status_code=202)
async def log_client_error(body: dict[str, Any]):
    message = body.get("message")
    if not isinstance(message, str) or not message.strip():
        raise HTTPException(status_code=422, detail="Missing error message")
    kind = "react_boundary" if body.get("error_type") == "react_boundary" else "runtime"
    # Group recurring reports without writing browser URLs or customer data to logs.
    signature = hashlib.sha256(message[:500].encode("utf-8", errors="replace")).hexdigest()[:16]
    logger.warning("Storefront client error type=%s signature=%s", kind, signature)
    return {"accepted": True}


@router.post("/api/communication/contact", status_code=201)
async def api_create_contact_message(
    request: Request,
    user: User | None = Depends(optional_user),
    session: AsyncSession = Depends(get_session),
):
    # Contact remains available to guests, but a signed-in customer must be
    # attached server-side so an admin reply can always create the customer's
    # in-app/mobile notification without relying on a manually typed email.
    payload = _validated_public_contact_message(await request.json())
    if user is not None:
        payload["user_id"] = user.id
    row = await _api_create(
        session,
        "contact_messages",
        payload,
    )
    await session.commit()
    return {"data": row}


@router.patch("/api/admin/contact-messages/{record_id}/read")
async def api_read_contact_message(record_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await session.get(MODEL_BY_TABLE["contact_messages"], record_id)
    if row is None:
        raise HTTPException(status_code=404, detail="message_not_found")
    row.status = "read"
    await session.commit()
    payload = serialize_record(row)
    payload["is_read"] = True
    return {"data": payload}


@router.delete("/api/admin/contact-messages/{record_id}")
async def api_delete_contact_message(record_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    await _api_delete(session, "contact_messages", record_id, staff.id)
    await session.commit()
    return {"ok": True}


@router.post("/api/admin/contact-messages/{record_id}/reply", status_code=202)
async def api_reply_contact_message(
    record_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    """Queue an admin reply through the durable email outbox."""
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="reply_payload_required")
    message_model = MODEL_BY_TABLE["contact_messages"]
    contact = await session.get(message_model, record_id)
    if contact is None:
        raise HTTPException(status_code=404, detail="message_not_found")
    subject = str(body.get("subject") or "").strip()
    message = str(body.get("message") or "").strip()
    recipient = str(getattr(contact, "email", None) or "").strip()
    if not subject or len(subject) > 300 or "\r" in subject or "\n" in subject:
        raise HTTPException(status_code=422, detail="reply_subject_invalid")
    if not message or len(message) > 20000:
        raise HTTPException(status_code=422, detail="reply_message_invalid")
    if not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", recipient):
        raise HTTPException(status_code=422, detail="contact_email_invalid")
    recipient_user_id = getattr(contact, "user_id", None)
    if recipient_user_id is None:
        recipient_user_id = (
            await session.execute(
                select(User.id).where(func.lower(User.email) == recipient.lower(), User.deleted_at.is_(None)).limit(1)
            )
        ).scalar_one_or_none()
    if recipient_user_id is not None:
        reply_dedupe_key = "contact-reply:{}:{}".format(
            record_id,
            hashlib.sha256(f"{subject}\n{message}".encode("utf-8")).hexdigest(),
        )
        await _queue_email_push_mirror(
            session,
            user_id=recipient_user_id,
            title=subject,
            body=message,
            notification_type="support_reply",
            category="support",
            created_by=staff.id,
            deduplication_key=reply_dedupe_key,
        )
    outbox = await _api_create(session, "email_outbox", {
        # Use the customer as the queue owner so support-email preferences are
        # evaluated for the recipient rather than the administrator replying.
        # Anonymous contact messages keep a null owner and are still delivered
        # by the contact-reply exception in the outbox worker.
        "user_id": recipient_user_id,
        "title": subject,
        "status": "queued",
        "email": recipient,
        "message": message,
        "category": "support",
        "consent_required": False,
        "contact_message_id": str(record_id),
        "reply_to": recipient,
        "app_popup_created": recipient_user_id is not None,
    }, staff)
    contact.status = "replied"
    await session.commit()
    return {"queued": True, "data": outbox}


@router.get("/api/admin/contact-messages/{record_id}/reply-delivery")
async def contact_reply_delivery(record_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    contact = await session.get(MODEL_BY_TABLE["contact_messages"], record_id)
    if contact is None or contact.deleted_at is not None:
        raise HTTPException(404, "message_not_found")
    model = MODEL_BY_TABLE["email_outbox"]
    row = (await session.execute(select(model).where(model.deleted_at.is_(None), model.extra_data["contact_message_id"].astext == str(record_id))
        .order_by(model.created_at.desc()).limit(1))).scalar_one_or_none()
    return {"data": {"status": row.status, "error_code": (row.extra_data or {}).get("last_error_code")} if row else None}


@router.get("/api/support/tickets")
async def api_support_tickets(
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return {"data": await SupportWorkflowService().list(session, user=user, roles=roles, limit=500)}


@router.get("/api/support/tickets/{ticket_id}")
async def api_support_ticket(
    ticket_id: uuid.UUID,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    row = await SupportWorkflowService().get(session, ticket_id=ticket_id, user=user, roles=roles)
    return {"data": serialize_record(row)}


@router.get("/api/support/tickets/{ticket_id}/messages")
async def api_support_ticket_messages(
    ticket_id: uuid.UUID,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    await SupportWorkflowService().get(session, ticket_id=ticket_id, user=user, roles=roles)
    model = MODEL_BY_TABLE["ticket_messages"]
    result = await session.execute(
        select(model)
        .where(model.ticket_id == ticket_id, model.deleted_at.is_(None))
        .order_by(model.created_at.asc())
        .limit(500)
    )
    return {"data": [serialize_record(row) for row in result.scalars()]}


@router.post("/api/support/tickets", status_code=201)
async def api_create_support_ticket(
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return {"data": await SupportWorkflowService().create(session, user=user, roles=roles, body=await request.json())}


@router.post("/api/support/tickets/{ticket_id}/messages", status_code=201)
async def api_create_ticket_message(
    ticket_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return {"data": await SupportWorkflowService().add_message(session, ticket_id=ticket_id, user=user, roles=roles, body=await request.json())}


@router.patch("/api/support/tickets/{ticket_id}/status")
async def api_update_ticket_status(
    ticket_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return {"data": await SupportWorkflowService().update_status(session, ticket_id=ticket_id, user=staff, roles=roles, body=await request.json())}


@router.delete("/api/support/tickets")
async def api_delete_support_tickets_bulk(
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    raw_ticket_ids = body.get("ticket_ids") if isinstance(body, dict) else None
    if not isinstance(raw_ticket_ids, list) or not raw_ticket_ids:
        raise HTTPException(status_code=422, detail="support_ticket_ids_required")
    try:
        ticket_ids = [uuid.UUID(str(ticket_id)) for ticket_id in raw_ticket_ids]
    except (TypeError, ValueError, AttributeError):
        raise HTTPException(status_code=422, detail="invalid_support_ticket_id")
    return await SupportWorkflowService().delete_many(
        session,
        ticket_ids=ticket_ids,
        user=staff,
        roles=roles,
    )


@router.delete("/api/support/tickets/{ticket_id}")
async def api_delete_support_ticket(
    ticket_id: uuid.UUID,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return await SupportWorkflowService().delete(session, ticket_id=ticket_id, user=staff, roles=roles)


@router.post("/api/finance/employee-payments", status_code=201)
async def api_create_employee_payment(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("employee_payments", request, session, staff)


@router.patch("/api/finance/employee-payments/{record_id}/status")
async def api_update_employee_payment_status(record_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("employee_payments", request, session, staff, record_id, "update")


@router.post("/api/finance/expenses", status_code=201)
async def api_create_expense(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="expense_payload_required")

    raw_amount = body.get("amount")
    try:
        amount = Decimal(str(raw_amount).strip())
    except (ArithmeticError, TypeError, ValueError):
        raise HTTPException(status_code=422, detail="expense_amount_invalid")
    if not amount.is_finite() or amount <= 0:
        raise HTTPException(status_code=422, detail="expense_amount_invalid")

    description = str(body.get("description") or "").strip()
    if not description:
        raise HTTPException(status_code=422, detail="expense_description_required")

    category = str(
        body.get("expense_category") or body.get("category") or body.get("type") or "other"
    ).strip()[:64] or "other"
    payload = {
        "type": category,
        "amount": amount,
        "description": description,
        "status": "pending",
        "expense_category": category,
        "currency_code": str(body.get("currency_code") or "YER").strip().upper()[:12],
        "expense_date": str(body.get("expense_date") or datetime.now(timezone.utc).isoformat()),
        "vendor_name": str(body.get("vendor_name") or "").strip() or None,
        "vendor_phone": str(body.get("vendor_phone") or "").strip() or None,
        "notes": str(body.get("notes") or "").strip() or None,
        "receipt_url": str(body.get("receipt_url") or "").strip() or None,
        "is_recurring": bool(body.get("is_recurring", False)),
        "recurring_period": str(body.get("recurring_period") or "").strip() or None,
    }
    row = await _api_create(session, "general_expenses", payload, staff)
    await session.commit()
    return {"data": _general_expense_payload(row)}


@router.post("/api/finance/cash-transactions", status_code=201)
async def api_create_cash_transaction(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("cash_transactions", request, session, staff)


@router.post("/api/finance/vouchers", status_code=201)
async def api_create_financial_voucher(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="invalid_voucher_payload")
    raw_type = str(body.get("voucher_type") or body.get("type") or "").strip().lower()
    if raw_type not in {"receipt", "payment"}:
        raise HTTPException(status_code=422, detail="invalid_voucher_type")
    try:
        amount = Decimal(str(body.get("amount")))
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise HTTPException(status_code=422, detail="voucher_amount_invalid") from exc
    if amount <= 0:
        raise HTTPException(status_code=422, detail="voucher_amount_must_be_positive")
    beneficiary_name = str(body.get("beneficiary_name") or body.get("beneficiaryName") or "").strip()
    if not beneficiary_name:
        raise HTTPException(status_code=422, detail="voucher_beneficiary_required")
    payment_method = str(body.get("payment_method") or body.get("paymentMethod") or "cash").strip().lower()
    if not payment_method:
        raise HTTPException(status_code=422, detail="voucher_payment_method_required")
    payload = {
        **body,
        "voucher_type": raw_type,
        "type": raw_type,
        "amount": amount,
        "currency_code": str(body.get("currency_code") or "YER").strip().upper(),
        "beneficiary_name": beneficiary_name,
        "payment_method": payment_method,
        "issued_date": body.get("issued_date") or datetime.now(timezone.utc).isoformat(),
        "status": str(body.get("status") or "pending").strip().lower(),
    }
    row = await _api_create(session, "financial_vouchers", payload, staff)
    await session.commit()
    return {"data": _financial_voucher_payload(row)}


@router.post("/api/dashboard/risk-alerts", status_code=201)
async def api_create_risk_alert(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return await _create_update_delete_resource("risk_alerts", request, session, staff)


@router.get("/api/dashboard/risk-alerts")
async def api_list_risk_alerts(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": []}


@router.patch("/api/dashboard/risk-alerts/{record_id}/acknowledge")
async def api_ack_risk_alert(record_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await session.get(MODEL_BY_TABLE["risk_alerts"], record_id)
    if row is None:
        raise HTTPException(status_code=404, detail="risk_alert_not_found")
    row.is_acknowledged = True
    await session.commit()
    return {"data": serialize_record(row)}


@router.get("/api/admin-data/export/products")
async def api_export_products(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    return {"data": [serialize_record(row) for row in await _rows(session, "products", limit=5000)]}


ADMIN_EXPORT_DATASETS = {
    "orders": "orders",
    "customers": "profiles",
    "categories": "categories",
    "brands": "brands",
    "partners": "user_roles",
}


# These are the real sections rendered by the public home page.  They are
# persisted only when an administrator opens the sections control, so an
# empty page_sections table does not make the design screen appear broken.
# Existing rows are preserved and only missing system keys are added.
DEFAULT_HOME_PAGE_SECTIONS: tuple[tuple[str, str], ...] = (
    ("hero", "البانر الرئيسي"),
    ("flash_deals", "العروض السريعة"),
    ("featured_products", "المنتجات المميزة"),
    ("trust_guarantees", "ضمانات التسوق"),
    ("international", "التسوق الدولي"),
    ("local_shopping", "التسوق المحلي"),
    ("partners", "شركاؤنا"),
    ("loyalty_partner", "برنامج الولاء"),
    ("store_reviews", "آراء العملاء"),
    ("services", "خدماتنا"),
)


async def _ensure_home_page_sections(session: AsyncSession) -> None:
    """Materialize missing home-page controls without creating demo content."""
    model = MODEL_BY_TABLE["page_sections"]
    rows = await _rows(session, "page_sections", limit=500)
    existing_keys = {
        str((row.extra_data or {}).get("section_key") or "").strip()
        for row in rows
        if str((row.extra_data or {}).get("page") or "").strip() == "home"
    }
    missing = [item for item in DEFAULT_HOME_PAGE_SECTIONS if item[0] not in existing_keys]
    if not missing:
        return
    current_max = max(
        [int(getattr(row, "sort_order", 0) or 0) for row in rows if str((row.extra_data or {}).get("page") or "").strip() == "home"]
        or [0]
    )
    for offset, (section_key, section_name) in enumerate(missing, start=1):
        session.add(
            model(
                title=section_name,
                status="active",
                sort_order=current_max + offset,
                is_active=True,
                extra_data={
                    "page": "home",
                    "section_key": section_key,
                    "section_name": section_name,
                    "is_visible": True,
                    "settings": {},
                    "source": "system_default",
                },
            )
        )
    await session.commit()


@router.get("/api/admin-data/export/{dataset}")
async def api_export_admin_dataset(dataset: str, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    """Export the datasets exposed by the admin data screen.

    The frontend has always advertised these exports, but the backend only
    implemented the products route. Keep the response shape stable and use
    the same server-side serializers as the admin screens.
    """
    table = ADMIN_EXPORT_DATASETS.get(str(dataset or "").strip().lower())
    if table is None:
        raise HTTPException(status_code=404, detail="admin_export_dataset_not_found")
    if table == "orders":
        rows = await _rows(session, table, limit=5000)
        return {"data": await _serialize_orders_with_financials(session, rows)}
    if table == "profiles":
        result = await session.execute(
            select(Profile)
            .join(UserRole, UserRole.user_id == Profile.user_id)
            .where(Profile.deleted_at.is_(None), UserRole.role == "customer")
            .order_by(Profile.created_at.desc())
            .limit(5000)
        )
        return {"data": [serialize_record(row) for row in result.scalars()]}
    if table == "user_roles":
        rows = await _rows(session, table, limit=5000)
        return {"data": [serialize_record(row) for row in rows if str(getattr(row, "role", "") or "").lower() == "partner"]}
    return {"data": [serialize_record(row) for row in await _rows(session, table, limit=5000)]}


@router.post("/api/admin-data/backup", status_code=201)
async def api_reject_or_create_backup(request: Request, staff: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    tables = [str(item) for item in body.get("tables") or []]
    coordinator = BackupCoordinator()
    row = (
        await coordinator.create_backup(session, actor=staff, selected_tables=tables)
        if get_settings().app_env == "test"
        else await coordinator.queue_backup(session, actor=staff, selected_tables=tables)
    )
    await session.commit()
    return {"data": {**row, "url": row.get("download_url")}}


@router.get("/api/admin-data/backup/{backup_id}")
async def api_download_backup(backup_id: uuid.UUID, staff: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    return await BackupCoordinator().download(session, backup_id)


async def _local_courier_rows(session: AsyncSession, request_id: uuid.UUID, *, lock: bool = False):
    model = MODEL_BY_TABLE["courier_assignments"]
    query = select(model).where(model.deleted_at.is_(None), model.extra_data["local_request_id"].astext == str(request_id)).order_by(model.created_at.desc())
    if lock:
        query = query.with_for_update()
    return list((await session.execute(query)).scalars())


@router.get("/api/admin/local-requests/{request_id}/courier-assignment")
async def local_courier_assignment(request_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    request = await session.get(MODEL_BY_TABLE["local_shopping_requests"], request_id)
    if request is None or request.deleted_at is not None:
        raise HTTPException(404, "local_shopping_request_not_found")
    current = next((row for row in await _local_courier_rows(session, request_id) if _assignment_is_current(row)), None)
    return {"data": serialize_record(current) if current else None}


@router.patch("/api/admin/local-requests/{request_id}/courier-assignment")
async def set_local_courier_assignment(request_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await session.get(MODEL_BY_TABLE["local_shopping_requests"], request_id, with_for_update=True)
    if row is None or row.deleted_at is not None:
        raise HTTPException(404, "local_shopping_request_not_found")
    if str(row.status or "").lower() in {"delivered", "cancelled", "rejected"}:
        raise HTTPException(409, "local_request_delivery_closed")
    body = await request.json()
    raw_id = body.get("courier_id")
    requested_id = _uuid(raw_id, "courier_id") if raw_id else None
    courier = None
    if requested_id:
        courier = await session.get(MODEL_BY_TABLE["couriers"], requested_id)
        if courier is None or courier.deleted_at is not None or (courier.extra_data or {}).get("is_active") is False or str(courier.status or "active").lower() in {"inactive", "disabled"}:
            raise HTTPException(422, "active_courier_required")
    current_rows = await _local_courier_rows(session, request_id, lock=True)
    for previous in current_rows:
        if not _assignment_is_current(previous):
            continue
        if courier and previous.courier_id == courier.id and previous.status in COURIER_ACTIVE_STATUSES:
            return {"data": serialize_record(previous)}
        previous.extra_data = {**(previous.extra_data or {}), "is_current": False, "unassigned_by": str(staff.id)}
        if previous.status in COURIER_ACTIVE_STATUSES:
            previous.status = "cancelled"
    assignment = None
    if courier:
        assignment = MODEL_BY_TABLE["courier_assignments"](courier_id=courier.id, user_id=courier.user_id, status="assigned",
            extra_data={"is_current": True, "local_request_id": str(request_id), "assigned_by": str(staff.id), "source": "local_request_workflow"})
        session.add(assignment)
        await session.flush()
    row.extra_data = {**(row.extra_data or {}), "courier_assignment_id": str(assignment.id) if assignment else None}
    await session.commit()
    return {"data": serialize_record(assignment) if assignment else None}


@router.get("/delivery/assignments")
async def delivery_assignments(user: User = Depends(require_courier), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["courier_assignments"]
    result = await session.execute(select(model).where(model.deleted_at.is_(None), or_(model.user_id == user.id, model.courier_id == user.id)).order_by(model.created_at.desc()).limit(200))
    payloads = []
    for assignment in result.scalars():
        if not _assignment_is_current(assignment):
            continue
        data = serialize_record(assignment)
        local_id = (assignment.extra_data or {}).get("local_request_id")
        target = await session.get(MODEL_BY_TABLE["local_shopping_requests"], _uuid(local_id, "local_request_id")) if local_id else await session.get(Order, assignment.order_id) if assignment.order_id else None
        if target is None or target.deleted_at is not None:
            continue
        payload = serialize_record(target)
        if not local_id:
            assignment_status = str(assignment.status or "assigned").lower()
            effective_status = effective_courier_assignment_status(assignment_status, target.status)
            if effective_status != assignment_status:
                data["status"] = effective_status
        profile = (await session.execute(select(Profile).where(Profile.user_id == target.user_id).limit(1))).scalar_one_or_none()
        customer = serialize_record(profile) if profile else {}
        data["orders"] = {"order_number": payload.get("order_number") or f"LS-{str(target.id)[:8].upper()}", "status": target.status,
            "total": str(local_request_total(payload)) if local_id else str(target.total), "currency_code": payload.get("currency_code") or "YER",
            "created_at": payload.get("created_at"), "shipping_address": payload.get("shipping_address") or {key: customer.get(key) for key in ("city", "governorate", "street", "address")}, "notes": payload.get("notes")}
        data.update(order_type="local" if local_id else "order", order_number=payload.get("order_number") or f"LS-{str(target.id)[:8].upper()}",
            description=payload.get("product_description") or payload.get("description") or "طلب توصيل",
            customer_name=customer.get("full_name"), customer_phone=customer.get("phone"),
            delivery_address=payload.get("shipping_address") or {key: customer.get(key) for key in ("city", "governorate", "street", "address")})
        payloads.append(data)
    return payloads


@router.patch("/delivery/assignments/{assignment_id}/status")
async def delivery_assignment_status(assignment_id: uuid.UUID, request: Request, user: User = Depends(require_courier), session: AsyncSession = Depends(get_session)):
    return await CourierLocationService().update_status(session, user=user, assignment_id=assignment_id, body=await request.json())


@router.post("/delivery/location")
async def delivery_location(request: Request, user: User = Depends(require_courier), session: AsyncSession = Depends(get_session)):
    return await CourierLocationService().record(session, user=user, body=await request.json())


@router.get("/marketer/dashboard")
async def marketer_dashboard(user: User = Depends(require_marketer), session: AsyncSession = Depends(get_session)):
    marketer_model = MODEL_BY_TABLE["marketers"]
    campaign_model = MODEL_BY_TABLE["marketing_campaigns"]
    commissions_model = MODEL_BY_TABLE["marketer_commissions"]
    payments_model = MODEL_BY_TABLE["marketer_payments"]
    profile = (
        await session.execute(
            select(marketer_model)
            .where(marketer_model.user_id == user.id, marketer_model.deleted_at.is_(None))
            .order_by(marketer_model.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    campaigns = (
        await session.execute(
            select(campaign_model)
            .where(campaign_model.deleted_at.is_(None), campaign_model.status.in_(["active", "published"]))
            .order_by(campaign_model.created_at.desc())
            .limit(20)
        )
    ).scalars().all()
    commissions = (
        await session.execute(
            select(commissions_model)
            .where(commissions_model.user_id == user.id, commissions_model.deleted_at.is_(None))
            .order_by(commissions_model.created_at.desc())
            .limit(50)
        )
    ).scalars().all()
    payments = (
        await session.execute(
            select(payments_model)
            .where(payments_model.user_id == user.id, payments_model.deleted_at.is_(None))
            .order_by(payments_model.created_at.desc())
            .limit(50)
        )
    ).scalars().all()
    pending = sum(money(getattr(row, "amount", 0)) for row in commissions if getattr(row, "status", "") in {"pending", "earned", "approved"})
    paid = sum(money(getattr(row, "amount", 0)) for row in payments if getattr(row, "status", "") in {"paid", "completed", "approved"})
    return {
        "profile": serialize_record(profile) if profile is not None else {"user_id": str(user.id)},
        "campaigns": [serialize_record(row) for row in campaigns],
        "commissions": [serialize_record(row) for row in commissions],
        "payments": [serialize_record(row) for row in payments],
        "pendingAmount": str(pending),
        "paidAmount": str(paid),
    }


def _page_window(page: int, page_size: int | None, limit: int | None, *, default_page_size: int, max_page_size: int) -> tuple[int, int, int]:
    resolved_page = max(int(page or 1), 1)
    requested_size = page_size if page_size is not None else limit
    resolved_size = min(max(int(requested_size or default_page_size), 1), max_page_size)
    return resolved_page, resolved_size, (resolved_page - 1) * resolved_size


def _notification_visible_clause(model: Any, user_id: uuid.UUID) -> Any:
    clauses = [
        or_(model.user_id == user_id, model.recipient_id == user_id),
        model.deleted_at.is_(None),
    ]
    if "expires_at" in model.__table__.c:
        clauses.append(or_(model.expires_at.is_(None), model.expires_at > datetime.now(timezone.utc)))
    return and_(*clauses)


def _paginated_payload(items: list[dict[str, Any]], total: int, page: int, page_size: int, *, unread: int | None = None, queue: dict[str, Any] | None = None) -> dict[str, Any]:
    total_pages = (total + page_size - 1) // page_size if page_size else 0
    payload: dict[str, Any] = {
        "items": items,
        "data": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "has_next": page < total_pages,
        "has_previous": page > 1,
    }
    if unread is not None:
        payload["unread"] = unread
        payload["unread_count"] = unread
    if queue is not None:
        payload["queue"] = queue
    return payload


async def _notification_queue_summary(session: AsyncSession, user_id: uuid.UUID | None = None) -> dict[str, int]:
    model = MODEL_BY_TABLE["notification_outbox"]
    clauses = [model.deleted_at.is_(None)]
    if user_id is not None:
        clauses.append(model.user_id == user_id)
    rows = (
        await session.execute(
            select(model.status, func.count())
            .where(and_(*clauses))
            .group_by(model.status)
        )
    ).all()
    summary = {
        "queued": 0,
        "pending": 0,
        "processing": 0,
        "processed": 0,
        "failed_retryable": 0,
        "dead_letter": 0,
        "blocked_configuration": 0,
    }
    for status, count in rows:
        key = str(status or "unknown")
        summary[key] = int(count or 0)
    summary["visible_backlog"] = summary.get("queued", 0) + summary.get("pending", 0) + summary.get("failed_retryable", 0)
    return summary


@router.get("/notifications")
@router.get("/api/notifications")
async def notifications(
    request: Request,
    limit: int | None = None,
    page: int = 1,
    page_size: int | None = None,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    model = MODEL_BY_TABLE["notifications"]
    try:
        resolved_page, resolved_page_size, offset = _page_window(
            page,
            page_size,
            limit,
            default_page_size=100,
            max_page_size=500,
        )
        where_clause = and_(_notification_visible_clause(model, user.id), customer_notification_visible_clause(model, user.id))
        total = int(
            (
                await session.execute(
                    select(func.count()).select_from(model).where(where_clause)
                )
            ).scalar_one()
            or 0
        )
        result = await session.execute(
            select(model)
            .where(where_clause)
            .order_by(model.created_at.desc())
            .offset(offset)
            .limit(resolved_page_size)
        )
        items = [serialize_record(row) for row in result.scalars()]
        if request.url.path == "/notifications":
            return items
        unread = await NotificationService(session).get_unread_count(user.id)
        queue = await _notification_queue_summary(session, user.id)
        return _paginated_payload(items, total, resolved_page, resolved_page_size, unread=unread, queue=queue)
    except Exception:
        await session.rollback()
        if request.url.path == "/notifications":
            return []
        return _paginated_payload([], 0, 1, page_size or limit or 100, unread=0, queue={"queued": 0, "failed_retryable": 0, "dead_letter": 0, "processing": 0})


@router.get("/notifications/unread-count")
@router.get("/api/notifications/unread-count")
async def unread_notifications_count(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    try:
        unread = await NotificationService(session).get_unread_count(user.id)
    except Exception:
        await session.rollback()
        unread = 0
    return {"unread": unread}


@router.get("/api/partner/notifications")
async def partner_notifications(
    limit: int = Query(100, ge=1, le=500),
    user: User = Depends(require_partner),
    session: AsyncSession = Depends(get_session),
):
    """Return customer-order and merchant-workflow alerts for this merchant."""
    model = MODEL_BY_TABLE["notifications"]
    partner_order_ids = select(OrderItem.order_id).where(OrderItem.partner_id == user.id)
    merchant_event = or_(
        func.lower(func.trim(func.coalesce(model.type, ""))).in_(
            PARTNER_NOTIFICATION_TYPES
        ),
        model.entity_type.in_(PARTNER_NOTIFICATION_ENTITY_TYPES),
    )
    where_clause = and_(
        _notification_visible_clause(model, user.id),
        or_(model.order_id.in_(partner_order_ids), merchant_event),
    )
    try:
        result = await session.execute(
            select(model)
            .where(where_clause)
            .order_by(model.created_at.desc())
            .limit(limit)
        )
        return {"data": [serialize_record(row) for row in result.scalars()]}
    except Exception:
        await session.rollback()
        return {"data": []}


@router.patch("/notifications/{notification_id}/read")
@router.patch("/api/notifications/{notification_id}/read")
async def read_notification(notification_id: uuid.UUID, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    row = await NotificationService(session).mark_notification_read(notification_id, user.id)
    if row is None:
        raise HTTPException(status_code=404, detail="notification_not_found")
    await session.commit()
    return serialize_record(row)


@router.post("/api/notifications/{notification_id}/interaction")
async def notification_interaction(notification_id: uuid.UUID, request: Request, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    if not isinstance(body, dict) or body.get("event") not in {"opened", "clicked"}:
        raise HTTPException(422, "unsupported_campaign_event")
    model = MODEL_BY_TABLE["notifications"]
    row = (await session.execute(select(model).where(model.id == notification_id, _notification_visible_clause(model, user.id)).limit(1))).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "notification_not_found")
    payload = dict(row.payload or {})
    campaign_id = payload.get("campaign_id") or (row.extra_data or {}).get("campaign_id")
    if not campaign_id:
        return {"counted": False}
    campaign = await session.get(MODEL_BY_TABLE["marketing_campaigns"], _uuid(campaign_id, "campaign_id"))
    if campaign is None or campaign.deleted_at is not None:
        return {"counted": False}
    counted = await _record_content_interaction(session, target=str(campaign.id), event=f"campaign_{body['event']}", session_id=uuid.uuid5(notification_id, str(user.id)), user_id=user.id, notification=True)
    await session.commit()
    return {"counted": counted}


@router.patch("/notifications/read-all")
@router.post("/api/notifications/read-all")
@router.patch("/api/notifications/read-all")
async def read_all_notifications(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    updated = await NotificationService(session).mark_all_notifications_read(user.id)
    await session.commit()
    return {"ok": True, "updated": updated}


@router.delete("/notifications/{notification_id}")
@router.delete("/api/notifications/{notification_id}")
async def delete_user_notification(notification_id: uuid.UUID, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["notifications"]
    row = (
        await session.execute(
            select(model)
            .where(model.id == notification_id, _notification_visible_clause(model, user.id))
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="notification_not_found")
    row.deleted_at = datetime.now(timezone.utc)
    await session.commit()
    return {"ok": True}


async def _admin_notifications_table_ready(session: AsyncSession) -> bool:
    try:
        result = await session.execute(select(func.to_regclass("public.admin_notifications")))
        return result.scalar_one_or_none() is not None
    except Exception:
        await session.rollback()
        return False


def _admin_notification_scope(model: Any, staff: User) -> Any:
    return and_(
        model.deleted_at.is_(None),
        or_(model.recipient_id == staff.id, model.user_id == staff.id),
    )


async def _get_scoped_admin_notification(session: AsyncSession, notification_id: uuid.UUID, staff: User) -> Any:
    model = MODEL_BY_TABLE["admin_notifications"]
    row = (
        await session.execute(
            select(model)
            .where(model.id == notification_id, _admin_notification_scope(model, staff))
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="notification_recipient_mismatch")
    return row


@router.get("/admin-notifications")
async def admin_notifications_legacy(limit: int = 500, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    if not await _admin_notifications_table_ready(session):
        return []
    model = MODEL_BY_TABLE["admin_notifications"]
    try:
        result = await session.execute(
            select(model)
            .where(_admin_notification_scope(model, staff))
            .order_by(model.created_at.desc())
            .limit(min(limit, 500))
        )
        return [serialize_record(row) for row in result.scalars()]
    except Exception:
        await session.rollback()
        return []


@router.get("/api/notifications/admin")
async def admin_notifications_api(
    limit: int | None = None,
    page: int = 1,
    page_size: int | None = None,
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    if not await _admin_notifications_table_ready(session):
        return _paginated_payload([], 0, 1, page_size or limit or 100, unread=0, queue={"queued": 0, "failed_retryable": 0, "dead_letter": 0, "processing": 0})
    model = MODEL_BY_TABLE["admin_notifications"]
    try:
        resolved_page, resolved_page_size, offset = _page_window(
            page,
            page_size,
            limit,
            default_page_size=100,
            max_page_size=500,
        )
        scope = _admin_notification_scope(model, staff)
        total = int(
            (
                await session.execute(
                    select(func.count()).select_from(model).where(scope)
                )
            ).scalar_one()
            or 0
        )
        unread = int(
            (
                await session.execute(
                    select(func.count()).select_from(model).where(scope, model.is_read.is_(False))
                )
            ).scalar_one()
            or 0
        )
        result = await session.execute(
            select(model)
            .where(scope)
            .order_by(model.created_at.desc())
            .offset(offset)
            .limit(resolved_page_size)
        )
        rows = [serialize_record(row) for row in result.scalars()]
        return _paginated_payload(rows, total, resolved_page, resolved_page_size, unread=unread, queue=await _notification_queue_summary(session))
    except Exception:
        await session.rollback()
        return _paginated_payload([], 0, 1, page_size or limit or 100, unread=0, queue={"queued": 0, "failed_retryable": 0, "dead_letter": 0, "processing": 0})


@router.patch("/admin-notifications/{notification_id}/read")
@router.patch("/api/notifications/admin/{notification_id}/read")
async def read_admin_notification(notification_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await _get_scoped_admin_notification(session, notification_id, staff)
    try:
        body = await request.json()
    except Exception:
        body = {}
    read = bool(body.get("isRead", body.get("is_read", True)))
    row.is_read = read
    row.read_at = datetime.now(timezone.utc) if read else None
    await _record_and_publish_realtime(
        session,
        channel=f"user:{staff.id}",
        event="admin.notification.read",
        payload={"id": str(row.id), "is_read": read},
        dedupe_key=f"admin.notification.read:{row.id}:{row.read_at.isoformat() if row.read_at else 'unread'}",
        user_id=staff.id,
    )
    await session.commit()
    return serialize_record(row)


@router.patch("/admin-notifications/read-all")
@router.post("/api/notifications/admin/read-all")
@router.patch("/api/notifications/admin/read-all")
async def read_all_admin_notifications(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["admin_notifications"]
    rows = (
        await session.execute(
            select(model).where(_admin_notification_scope(model, staff), model.is_read.is_(False)).limit(5000)
        )
    ).scalars().all()
    for row in rows:
        row.is_read = True
        row.read_at = datetime.now(timezone.utc)
    await _record_and_publish_realtime(
        session,
        channel=f"user:{staff.id}",
        event="admin.notifications.read_all",
        payload={"updated": len(rows)},
        dedupe_key=f"admin.notifications.read_all:{staff.id}:{datetime.now(timezone.utc).isoformat()}",
        user_id=staff.id,
    )
    await session.commit()
    return {"ok": True, "updated": len(rows)}


@router.delete("/admin-notifications/{notification_id}")
@router.delete("/api/notifications/admin/{notification_id}")
async def delete_admin_notification(notification_id: uuid.UUID, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await _get_scoped_admin_notification(session, notification_id, staff)
    row.deleted_at = datetime.now(timezone.utc)
    await session.commit()
    return {"ok": True}


@router.post("/admin-notifications/bulk-delete")
@router.post("/api/notifications/admin/bulk-delete")
async def bulk_delete_admin_notifications(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    ids = [_uuid(item) for item in body.get("ids", [])]
    model = MODEL_BY_TABLE["admin_notifications"]
    scoped_rows = (
        await session.execute(
            select(model).where(model.id.in_(ids), _admin_notification_scope(model, staff)).with_for_update()
        )
    ).scalars().all()
    for row in scoped_rows:
        row.deleted_at = datetime.now(timezone.utc)
    await session.commit()
    return {"ok": True, "deleted": len(scoped_rows)}


@router.patch("/admin-notifications/{notification_id}/type")
@router.patch("/api/notifications/admin/{notification_id}/type")
async def update_admin_notification_type(notification_id: uuid.UUID, request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = await _get_scoped_admin_notification(session, notification_id, staff)
    body = await request.json()
    row.type = str(body.get("type") or row.type)
    await session.commit()
    return serialize_record(row)


async def _send_notifications(session: AsyncSession, body: dict[str, Any], actor: User, roles: set[str]) -> int:
    if not roles.intersection(ADMIN_NOTIFICATION_ROLES):
        raise HTTPException(status_code=403, detail="communication_permission_denied")
    recipients = body.get("userIds") or body.get("user_ids") or body.get("recipients") or []
    audience = str(body.get("audience") or "").strip()
    confirm_audience = bool(body.get("confirmAudience") or body.get("confirm_audience"))
    preview_confirmed = bool(body.get("previewConfirmed") or body.get("preview_confirmed"))
    if not recipients:
        if audience != "all_active_users":
            raise HTTPException(status_code=422, detail="recipients_required")
        if not (confirm_audience and preview_confirmed):
            raise HTTPException(status_code=409, detail="audience_confirmation_required")
        result = await session.execute(select(User.id).where(User.is_active.is_(True), User.deleted_at.is_(None)))
        recipients = list(result.scalars())
    limit = get_settings().message_bulk_recipient_limit
    if len(recipients) > limit:
        raise HTTPException(status_code=413, detail="recipient_limit_exceeded")
    if not str(body.get("title") or "").strip() or not str(body.get("message") or body.get("body") or "").strip():
        raise HTTPException(status_code=422, detail="template_not_allowed")
    service = NotificationService(session)
    delivery_key = str(body.get("deduplicationKey") or body.get("deduplication_key") or uuid.uuid4().hex)
    count = 0
    seen: set[uuid.UUID] = set()
    for raw_user_id in recipients:
        user_id = _uuid(raw_user_id)
        if user_id in seen:
            continue
        seen.add(user_id)
        await service.create_notification(NotificationPayload(
            user_id=user_id,
            title=str(body.get("title") or "Notification"),
            body=str(body.get("message") or body.get("body") or ""),
            notification_type=str(body.get("type") or body.get("notification_type") or "message"),
            category=str(body.get("category") or "system"),
            priority=str(body.get("priority") or "normal"),
            action_url=body.get("actionUrl") or body.get("url") or body.get("deep_link"),
            entity_type=body.get("entityType") or body.get("entity_type"),
            entity_id=str(body.get("entityId") or body.get("entity_id") or "") or None,
            payload=body.get("payload") if isinstance(body.get("payload"), dict) else {"audience": audience or "explicit_recipients"},
            created_by=actor.id,
            source="admin",
            delivery_channels=("in_app", "mobile_push", "web_push"),
            deduplication_key=f"admin-broadcast:{actor.id}:{user_id}:{hashlib.sha256(delivery_key.encode('utf-8')).hexdigest()[:24]}",
        ))
        count += 1
    await session.flush()
    return count


@router.post("/notifications/send")
@router.post("/notifications/fanout")
@router.post("/api/notifications/admin/broadcast", status_code=201)
async def send_notifications(request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    count = await _send_notifications(session, await request.json(), staff, roles)
    await session.commit()
    return {"ok": True, "sent": count, "count": count}


@router.post("/admin-notifications/send")
@router.post("/api/notifications/admin/log", status_code=201)
async def send_admin_notification(
    request: Request,
    response: Response,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    raw_recipients = body.get("staffIds") or body.get("staff_ids") or body.get("recipients")
    if raw_recipients is not None:
        if not roles.intersection(ADMIN_NOTIFICATION_ROLES):
            raise HTTPException(status_code=403, detail="communication_permission_denied")
        if not raw_recipients:
            raise HTTPException(status_code=422, detail="recipients_required")
        recipients = [_uuid(item) for item in raw_recipients]
    else:
        recipients = [staff.id]
    model = MODEL_BY_TABLE["admin_notifications"]
    created = []
    for recipient_id in dict.fromkeys(recipients):
        row = model(
            user_id=recipient_id,
            recipient_id=recipient_id,
            title=str(body.get("title") or "Admin notification"),
            body=str(body.get("message") or body.get("body") or ""),
            message=str(body.get("message") or body.get("body") or ""),
            type=str(body.get("type") or "message"),
            notification_type=str(body.get("type") or "message"),
            category=str(body.get("category") or "system"),
            priority=str(body.get("priority") or "normal"),
            status="new",
            is_read=False,
            created_by=staff.id,
            source="admin",
            payload=body.get("payload") if isinstance(body.get("payload"), dict) else {},
            extra_data={"created_by_staff": str(staff.id), "recipient_id": str(recipient_id)},
        )
        session.add(row)
        await session.flush()
        created.append(row)
        await _record_and_publish_realtime(
            session,
            channel=f"user:{recipient_id}",
            event="admin.notification.created",
            payload=serialize_record(row),
            dedupe_key=f"admin.notification.created:{row.id}",
            user_id=recipient_id,
        )
    await session.commit()
    payload = serialize_record(created[0]) if len(created) == 1 else [serialize_record(row) for row in created]
    if request.url.path == "/admin-notifications/send":
        response.status_code = 200
        return payload
    return {"data": payload}


@router.post("/notifications/device-token")
@router.post("/api/notifications/push-token")
async def register_notification_device(request: Request, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    try:
        result = await NotificationService(session).register_device_token(user.id, await request.json())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    await session.commit()
    return {"ok": True, "device": result}


@router.delete("/notifications/device-token")
@router.post("/notifications/device-token/unregister")
async def unregister_notification_device(request: Request, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    token = str(body.get("token") or body.get("deviceToken") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="token_required")
    removed = await NotificationService(session).unregister_device_token(user.id, token)
    await session.commit()
    return {"ok": True, "removed": removed}


@router.post("/notifications/web-push-subscription")
@router.post("/api/notifications/web-push-subscription")
async def register_web_push_subscription(request: Request, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    try:
        result = await NotificationService(session).register_web_push_subscription(user.id, await request.json())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    settings = get_settings()
    await session.commit()
    return {"ok": True, "subscription": result, "vapidConfigured": bool(settings.vapid_public_key and settings.vapid_private_key)}


@router.get("/api/notifications/push-config")
async def notification_push_config(user: User = Depends(current_user)):
    settings = get_settings()
    configured = bool(settings.vapid_public_key and settings.vapid_private_key and settings.vapid_subject)
    return {"configured": configured, "publicKey": settings.vapid_public_key if configured else None}


@router.get("/notifications/preferences")
@router.get("/api/notifications/preferences")
async def get_notification_preferences(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    row = await NotificationService(session).preferences_for(user.id)
    await session.commit()
    return serialize_record(row)


@router.put("/notifications/preferences")
@router.patch("/notifications/preferences")
@router.put("/api/notifications/preferences")
@router.patch("/api/notifications/preferences")
async def save_notification_preferences(request: Request, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    result = await NotificationService(session).update_preferences(user.id, await request.json())
    await session.commit()
    return result


@router.get("/notifications/outbox")
@router.get("/api/notifications/outbox")
async def notification_outbox(
    request: Request,
    limit: int | None = None,
    page: int = 1,
    page_size: int | None = None,
    status: str | None = None,
    staff: User = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    model = MODEL_BY_TABLE["notification_outbox"]
    resolved_page, resolved_page_size, offset = _page_window(
        page,
        page_size,
        limit,
        default_page_size=100,
        max_page_size=500,
    )
    clauses = [model.deleted_at.is_(None)]
    if status:
        clauses.append(model.status == status)
    where_clause = and_(*clauses)
    total = int(
        (
            await session.execute(
                select(func.count()).select_from(model).where(where_clause)
            )
        ).scalar_one()
        or 0
    )
    rows = (
        await session.execute(
            select(model)
            .where(where_clause)
            .order_by(model.created_at.desc())
            .offset(offset)
            .limit(resolved_page_size)
        )
    ).scalars().all()
    items = [serialize_record(row) for row in rows]
    if request.url.path == "/notifications/outbox":
        return items
    return _paginated_payload(items, total, resolved_page, resolved_page_size, queue=await _notification_queue_summary(session))


@router.get("/api/internal/messaging/health")
async def messaging_worker_health(admin: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    metrics: dict[str, Any] = {}
    for table_name in ("notification_outbox", "email_outbox", "whatsapp_outbox"):
        model = MODEL_BY_TABLE[table_name]
        rows = (
            await session.execute(
                select(model.status, func.count())
                .where(model.deleted_at.is_(None))
                .group_by(model.status)
            )
        ).all()
        metrics[table_name] = {str(status or "unknown"): int(count) for status, count in rows}
    heartbeat_model = MODEL_BY_TABLE["operational_alerts"]
    heartbeat = (
        await session.execute(
            select(heartbeat_model)
            .where(
                heartbeat_model.type == "message_worker_heartbeat",
                heartbeat_model.status == "active",
                heartbeat_model.deleted_at.is_(None),
            )
            .order_by(heartbeat_model.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return {
        "status": "ok",
        "queues": metrics,
        "worker_last_heartbeat": serialize_record(heartbeat).get("updated_at") if heartbeat is not None else None,
        "worker_last_heartbeat_data": heartbeat.extra_data if heartbeat is not None and isinstance(heartbeat.extra_data, dict) else {},
    }


@router.get("/api/internal/messaging/device-status")
async def messaging_device_status(admin: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    """Return non-secret delivery registration diagnostics for the admin user."""
    token_model = MODEL_BY_TABLE["push_tokens"]
    attempt_model = MODEL_BY_TABLE["notification_delivery_attempts"]
    rows = (
        await session.execute(
            select(token_model)
            .where(
                token_model.user_id == admin.id,
                token_model.deleted_at.is_(None),
            )
            .order_by(token_model.updated_at.desc())
            .limit(20)
        )
    ).scalars().all()
    attempts = (
        await session.execute(
            select(attempt_model)
            .where(
                attempt_model.user_id == admin.id,
                attempt_model.deleted_at.is_(None),
            )
            .order_by(attempt_model.created_at.desc())
            .limit(20)
        )
    ).scalars().all()
    return {
        "status": "ok",
        "user_id": str(admin.id),
        "firebase": firebase_admin_configuration_status(),
        "tokens": [
            {
                "platform": row.platform,
                "environment": row.environment,
                "status": row.status,
                "is_active": bool(row.is_active),
                "last_seen_at": row.last_seen_at.isoformat() if row.last_seen_at else None,
                "app_version": row.app_version,
            }
            for row in rows
        ],
        "recent_delivery_attempts": [
            {
                "notification_id": str(row.notification_id) if row.notification_id else None,
                "channel": row.channel,
                "provider": row.provider,
                "status": row.status,
                "response_code": row.response_code,
                "error_code": row.error_code,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in attempts
        ],
    }


@router.post("/notifications/outbox/process")
async def process_notification_outbox(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    raise HTTPException(status_code=410, detail="manual_worker_invocation_disabled")

@router.get("/email/outbox")
@router.get("/whatsapp/outbox")
async def outbox(request: Request, limit: int = 500, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    table = "notification_outbox" if request.url.path.startswith("/notifications") else "email_outbox" if request.url.path.startswith("/email") else "whatsapp_outbox"
    return [serialize_record(row) for row in await _rows(session, table, limit=limit)]


@router.post("/email/send")
@router.post("/whatsapp/send")
async def queue_external_message(request: Request, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    raise HTTPException(status_code=410, detail="typed_communication_endpoint_required")


@router.post("/email/process")
async def process_email_queue(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    raise HTTPException(status_code=410, detail="manual_worker_invocation_disabled")


@router.post("/whatsapp/process")
async def process_whatsapp_queue(staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    raise HTTPException(status_code=410, detail="manual_worker_invocation_disabled")


@router.post("/support-tickets", status_code=201, operation_id="create_support_ticket_legacy")
@router.post("/support/tickets", status_code=201, operation_id="create_support_ticket")
async def create_support_ticket(
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return await SupportWorkflowService().create(session, user=user, roles=roles, body=await request.json())


_PARTNER_SALES_PERIODS = {
    "week": 7,
    "month": 30,
    "all": None,
}
_PARTNER_SALES_EXCLUDED_STATUSES = frozenset(
    {"cancelled", "canceled", "rejected", "failed", "void", "draft", "refunded"}
)
_PARTNER_SALES_PENDING_STATUSES = frozenset(
    {
        "pending",
        "confirmed",
        "accepted",
        "processing",
        "preparing",
        "ready_for_shipment",
        "shipped",
        "out_for_delivery",
        "postponed",
    }
)


def _partner_sales_window(period: str) -> tuple[str, datetime | None, datetime]:
    normalized = str(period or "month").strip().lower()
    if normalized not in _PARTNER_SALES_PERIODS:
        raise HTTPException(status_code=422, detail="invalid_partner_sales_period")
    end = datetime.now(timezone.utc)
    days = _PARTNER_SALES_PERIODS[normalized]
    if days is None:
        return normalized, None, end
    start_of_today = datetime(end.year, end.month, end.day, tzinfo=timezone.utc)
    return normalized, start_of_today - timedelta(days=days - 1), end


async def _partner_sales_analytics(
    session: AsyncSession,
    *,
    partner_id: uuid.UUID,
    period: str,
) -> dict[str, Any]:
    normalized_period, start, end = _partner_sales_window(period)
    clauses = [Order.deleted_at.is_(None), OrderItem.partner_id == partner_id]
    if start is not None:
        clauses.append(Order.created_at >= start)
    clauses.append(Order.created_at <= end)
    result = await session.execute(
        select(
            Order.id.label("order_id"),
            Order.status.label("status"),
            Order.order_number.label("order_number"),
            Order.payment_status.label("payment_status"),
            Order.created_at.label("created_at"),
            Order.user_id.label("customer_id"),
            Order.total.label("ledger_total"),
            Order.subtotal.label("order_subtotal"),
            Order.discount_total.label("order_discount_total"),
            OrderItem.product_name.label("product_name"),
            OrderItem.quantity.label("quantity"),
            OrderItem.total_price.label("total_price"),
        )
        .join(OrderItem, OrderItem.order_id == Order.id)
        .where(*clauses)
        .order_by(Order.created_at.asc())
    )

    orders: dict[uuid.UUID, dict[str, Any]] = {}
    status_totals: dict[str, dict[str, Any]] = {}
    product_totals: dict[str, dict[str, Any]] = {}
    for row in result.mappings():
        order_id = row["order_id"]
        status = str(row["status"] or "pending").strip().lower() or "pending"
        payment_status = str(row["payment_status"] or "unpaid").strip().lower()
        if payment_status == "refunded":
            status = "refunded"
        created_at = row["created_at"]
        amount = money(row["total_price"] or 0)
        product_name = str(row["product_name"] or "منتج بدون اسم").strip() or "منتج بدون اسم"
        quantity = int(row["quantity"] or 0)
        order = orders.setdefault(
            order_id,
            {
                "status": status,
                "order_number": str(row["order_number"] or ""),
                "payment_status": payment_status,
                "created_at": created_at,
                "customer_id": row["customer_id"],
                "ledger_total": row["ledger_total"],
                "subtotal": money(row["order_subtotal"] or 0),
                "discount_total": money(row["order_discount_total"] or 0),
                "total": Decimal("0.00"),
                "product_names": [],
                "quantity": 0,
            },
        )
        order["total"] = money(order["total"] + amount)
        if product_name not in order["product_names"]:
            order["product_names"].append(product_name)
        order["quantity"] += quantity

        status_total = status_totals.setdefault(
            status,
            {"orders": set(), "revenue": Decimal("0.00")},
        )
        status_total["orders"].add(order_id)
        status_total["revenue"] = money(status_total["revenue"] + amount)

        if status in _PARTNER_SALES_EXCLUDED_STATUSES:
            continue
        product_total = product_totals.setdefault(
            product_name,
            {"quantity": 0, "revenue": Decimal("0.00")},
        )
        product_total["quantity"] += quantity
        product_total["revenue"] = money(product_total["revenue"] + amount)

    sale_orders = [
        row
        for row in orders.values()
        if row["status"] not in _PARTNER_SALES_EXCLUDED_STATUSES
    ]
    gross_revenue = money(sum((row["total"] for row in sale_orders), Decimal("0.00")))
    orders_count = len(sale_orders)
    contract = await _latest_partner_contract(session, partner_id)
    partner_share_rate = contract_share(contract)
    ledger = await confirmed_order_payment_totals(session, list(orders))
    settlement_model = MODEL_BY_TABLE["partner_settlements"]
    shares = {}
    paid_partner_earnings = Decimal("0.00")
    if orders:
        # Use the accrued share for each sale in the chosen period. A subsequent
        # contract edit must not recalculate an already issued voucher.
        snapshots = (await session.execute(
            select(settlement_model).where(
                settlement_model.partner_id == partner_id,
                settlement_model.deleted_at.is_(None),
                settlement_model.status.in_(("pending", "unpaid", "paid")),
                settlement_model.extra_data["order_id"].astext.in_([str(key) for key in orders]),
            ).order_by(settlement_model.created_at)
        )).scalars()
        for entry in snapshots:
            key = entry.extra_data["order_id"]
            shares[key] = money(entry.amount)
            if entry.status == "paid":
                paid_partner_earnings += money(entry.amount)
    for key, sale in orders.items():
        sale["partner_amount"] = shares.get(str(key), money(sale["total"] * partner_share_rate / Decimal(100)))
        sale["payment_status"] = store_payment_status(sale["ledger_total"], ledger.get(key), sale["payment_status"])
    platform_commission_rate = Decimal("100.00") - partner_share_rate
    expected_partner_earnings = money(sum((sale["partner_amount"] for sale in sale_orders), Decimal("0.00")))
    expected_platform_commission = money(gross_revenue - expected_partner_earnings)
    pending = sum(1 for row in sale_orders if row["status"] in _PARTNER_SALES_PENDING_STATUSES)
    completed = sum(1 for row in sale_orders if row["status"] == "delivered")
    average_order = money(gross_revenue / orders_count) if orders_count else Decimal("0.00")
    allocated_discounts = Decimal("0.00")
    customer_orders: dict[uuid.UUID, int] = {}
    for row in sale_orders:
        subtotal = money(row["subtotal"])
        order_discount = money(row["discount_total"])
        if subtotal > 0 and order_discount > 0:
            share = min(Decimal("1.00"), money(row["total"]) / subtotal)
            allocated_discounts = money(allocated_discounts + (order_discount * share))
        customer_id = row["customer_id"]
        if isinstance(customer_id, uuid.UUID):
            customer_orders[customer_id] = customer_orders.get(customer_id, 0) + 1
    allocated_discounts = money(allocated_discounts)
    customers_count = len(customer_orders)
    returning_customers = sum(1 for count in customer_orders.values() if count > 1)

    sales_series: dict[str, dict[str, Any]] = {}
    for row in sale_orders:
        created_at = row["created_at"]
        if not isinstance(created_at, datetime):
            continue
        bucket = (
            created_at.strftime("%Y-%m")
            if normalized_period == "all"
            else created_at.strftime("%Y-%m-%d")
        )
        point = sales_series.setdefault(
            bucket,
            {"date": f"{bucket}-01" if normalized_period == "all" else bucket, "orders": 0, "revenue": Decimal("0.00")},
        )
        point["orders"] += 1
        point["revenue"] = money(point["revenue"] + row["total"])
    if normalized_period != "all" and start is not None:
        cursor = start
        while cursor.date() <= end.date():
            bucket = cursor.strftime("%Y-%m-%d")
            sales_series.setdefault(
                bucket,
                {"date": bucket, "orders": 0, "revenue": Decimal("0.00")},
            )
            cursor += timedelta(days=1)
    ordered_series = sorted(sales_series.values(), key=lambda point: point["date"])
    if normalized_period == "all":
        ordered_series = ordered_series[-12:]

    recognized = await RevenueRecognitionService.summary(
        session,
        start=start,
        end=end,
        partner_id=partner_id,
    )
    settlement_model = MODEL_BY_TABLE["partner_settlements"]
    due_amount, due_rows = (
        await session.execute(
            select(
                func.coalesce(func.sum(settlement_model.amount), 0),
                func.count(settlement_model.id),
            ).where(
                settlement_model.partner_id == partner_id,
                settlement_model.deleted_at.is_(None),
                func.lower(settlement_model.status).in_(("pending", "unpaid")),
            )
        )
    ).one()
    recorded_due = money(due_amount or 0)
    paid_partner_earnings = money(paid_partner_earnings)
    pending_partner_earnings = money(max(Decimal("0.00"), expected_partner_earnings - paid_partner_earnings))
    settlement_rows = list(
        (
            await session.execute(
                select(settlement_model)
                .where(
                    settlement_model.partner_id == partner_id,
                    settlement_model.deleted_at.is_(None),
                )
                .order_by(settlement_model.created_at.desc())
                .limit(10)
            )
        ).scalars()
    )
    settlement_payloads = [serialize_record(row) for row in settlement_rows]
    missing_paid_dates = {
        str(row["id"])
        for row in settlement_payloads
        if str(row.get("status", "")).lower() == "paid" and not row.get("paid_at")
    }
    if missing_paid_dates:
        payment_model = MODEL_BY_TABLE["partner_payments"]
        payments = (
            await session.execute(
                select(payment_model)
                .where(
                    payment_model.partner_id == partner_id,
                    payment_model.deleted_at.is_(None),
                    payment_model.status.in_(("paid", "confirmed", "approved")),
                    or_(*(
                        payment_model.extra_data["orders_settled"].contains([settlement_id])
                        for settlement_id in sorted(missing_paid_dates)
                    )),
                )
                .order_by(payment_model.created_at, payment_model.id)
            )
        ).scalars()
        paid_dates = {}
        for payment in payments:
            payout = serialize_record(payment)
            paid_at = payout.get("payment_date") or payout.get("created_at")
            payout_settlements = payout.get("orders_settled")
            if not paid_at or not isinstance(payout_settlements, list):
                continue
            for settlement_id in payout_settlements:
                if isinstance(settlement_id, str) and settlement_id in missing_paid_dates:
                    paid_dates.setdefault(settlement_id, paid_at)
        for settlement in settlement_payloads:
            if str(settlement["id"]) in paid_dates:
                settlement["paid_at"] = paid_dates[str(settlement["id"])]
    return {
        "period": normalized_period,
        "range": {
            "start": start.isoformat() if start is not None else None,
            "end": end.isoformat(),
            "series_unit": "month" if normalized_period == "all" else "day",
        },
        "orders": orders_count,
        "ordersCount": orders_count,
        "revenue": recognized["net_revenue"],
        "totalRevenue": recognized["net_revenue"],
        "merchantRevenue": recognized["net_revenue"],
        "grossRevenue": format(gross_revenue, "f"),
        "partnerShareRate": float(partner_share_rate),
        "platformCommissionRate": float(platform_commission_rate),
        "expectedPartnerEarnings": format(expected_partner_earnings, "f"),
        "expectedPlatformCommission": format(expected_platform_commission, "f"),
        "paidPartnerEarnings": format(paid_partner_earnings, "f"),
        "pendingPartnerEarnings": format(pending_partner_earnings, "f"),
        "discountsAmount": format(allocated_discounts, "f"),
        "averageOrder": format(average_order, "f"),
        "pending": pending,
        "completed": completed,
        "salesSeries": [
            {
                "date": point["date"],
                "orders": point["orders"],
                "revenue": format(point["revenue"], "f"),
            }
            for point in ordered_series
        ],
        "statusBreakdown": [
            {
                "status": status,
                "orders": len(value["orders"]),
                "revenue": format(value["revenue"], "f"),
            }
            for status, value in sorted(
                status_totals.items(),
                key=lambda item: (-len(item[1]["orders"]), item[0]),
            )
        ],
        "topProducts": [
            {
                "name": name,
                "quantity": value["quantity"],
                "revenue": format(value["revenue"], "f"),
            }
            for name, value in sorted(
                product_totals.items(),
                key=lambda item: (-item[1]["revenue"], item[0]),
            )[:5]
        ],
        "recentOrders": [
            {
                "id": str(order_id),
                "order_id": str(order_id),
                "order_amount": format(row["total"], "f"),
                "partner_amount": format(
                    row["partner_amount"],
                    "f",
                ),
                "commission_amount": format(
                    money(row["total"] - row["partner_amount"]),
                    "f",
                ),
                "status": row["status"],
                "created_at": row["created_at"].isoformat() if isinstance(row["created_at"], datetime) else None,
                "order": {
                    "order_number": row["order_number"],
                    "payment_status": row["payment_status"],
                },
                "product": {"name": "، ".join(row["product_names"])},
                "order_item": {
                    "product_name": "، ".join(row["product_names"]),
                    "quantity": row["quantity"],
                },
            }
            for order_id, row in sorted(
                ((order_id, row) for order_id, row in orders.items() if row["status"] not in _PARTNER_SALES_EXCLUDED_STATUSES),
                key=lambda item: item[1]["created_at"] or datetime.min.replace(tzinfo=timezone.utc),
                reverse=True,
            )[:10]
        ],
        "settlements": settlement_payloads,
        "customerSummary": {
            "uniqueCustomers": customers_count,
            "returningCustomers": returning_customers,
            "oneTimeCustomers": max(0, customers_count - returning_customers),
            "averageOrdersPerCustomer": format(
                money(Decimal(orders_count) / customers_count)
                if customers_count
                else Decimal("0.00"),
                "f",
            ),
        },
        "aggregation": "own_order_items_successful_payments_minus_refunds",
        "recognizedRevenue": recognized,
        "dues": {
            "recorded_due": format(recorded_due, "f"),
            "recorded_due_count": int(due_rows or 0),
            "currency_code": recognized["currency_code"],
            "scope": "all_recorded_unpaid_settlements",
            "access": "read_only",
            "managed_by": "finance_team",
        },
    }


@router.get("/reports/summary")
@router.get("/admin/reports/summary")
@router.get("/partner/reports/summary")
async def reports_summary(
    request: Request,
    period: str = "month",
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    statement = select(Order).where(Order.deleted_at.is_(None))
    report_path = request.url.path.removeprefix("/api/operations").removeprefix("/api")
    if report_path.startswith("/partner/"):
        if "partner" not in roles:
            raise HTTPException(status_code=403, detail="partner_required")
        payload = await _partner_sales_analytics(
            session,
            partner_id=user.id,
            period=period,
        )
        products_count = int(
            (
                await session.execute(
                    select(func.count()).select_from(Product).where(Product.deleted_at.is_(None), Product.partner_id == user.id)
                )
            ).scalar_one()
            or 0
        )
        return {**payload, "productsCount": products_count, "appPending": 0}
    elif report_path.startswith("/admin/") and not roles.intersection({"admin", "manager", "finance", "staff"}):
        raise HTTPException(status_code=403, detail="staff_required")
    elif not report_path.startswith("/admin/"):
        statement = statement.where(Order.user_id == user.id)
    orders = list((await session.execute(statement)).scalars())
    recognized = await RevenueRecognitionService.summary(session)
    return {"orders": len(orders), "revenue": str(recognized["net_revenue"]), "recognizedRevenue": recognized, "pending": sum(1 for row in orders if row.status in {"pending", "processing"}), "completed": sum(1 for row in orders if row.status == "delivered")}


@router.get("/reports/sales")
@router.get("/reports/orders")
@router.get("/reports/products")
async def report_rows(request: Request, limit: int = 500, staff: User = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    table = "products" if request.url.path.endswith("products") else "orders"
    return [serialize_record(row) for row in await _rows(session, table, limit=limit)]


@router.post("/reports/export")
async def export_report(
    request: Request,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return await ReportGenerationService(session).generate_export(
        request,
        actor=staff,
        roles=roles,
        body=await request.json(),
        idempotency_key=idempotency_key,
    )


@router.get("/reports/exports")
async def report_exports(
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return await ReportGenerationService(session).list_exports(request, actor=staff, roles=roles, limit=500)


@router.get("/reports/exports/{export_id}/download")
async def download_report_export(
    export_id: uuid.UUID,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return await ReportGenerationService(session).download(export_id, actor=staff, roles=roles)


@router.post("/api/shipping/quote")
@router.post("/shipping/quote")
async def shipping_quote(request: Request, session: AsyncSession = Depends(get_session)):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="invalid_shipping_request")
    fee, source, policy = await _shipping_total(session, body, subtotal=money(body.get("subtotal", 0)))
    zone_id = policy["shipping_zone_id"]
    data = {
        "fee": str(fee), "shippingCost": str(fee), "currencyCode": "YER",
        "label": "شحن مجاني" if fee == 0 else "رسوم الشحن",
        "freeShippingThreshold": policy["free_shipping_threshold"],
        "isEstimated": zone_id is None, "source": source,
    }
    if zone_id:
        row = await session.get(MODEL_BY_TABLE["shipping_zones"], uuid.UUID(zone_id))
        zone = serialize_record(row)
        label = zone.get("city") or zone.get("name") or zone.get("governorate") or "منطقة التوصيل"
        data.update({
            "zoneId": zone_id, "shippingZoneId": zone_id, "zone": zone, "matchedZone": label,
            "label": f"شحن مجاني إلى {label}" if fee == 0 else f"الشحن إلى {label}",
        })
    return data


@router.post("/coupons/validate")
async def validate_coupon(request: Request, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    code = str(body.get("code") or "").upper().strip()
    if not code:
        raise HTTPException(status_code=404, detail="coupon_invalid")
    lines, subtotal, product_discount = await _validated_cart_lines(
        session, user.id, buy_now_item=_checkout_buy_now_item(body)
    )
    merchandise_total = money(subtotal - product_discount)
    discount, coupon_id, metadata = await _coupon_discount(
        session,
        code=code,
        subtotal=merchandise_total,
        user_id=user.id,
        coupon_lines=[(product, item.quantity, unit) for item, product, _variant, unit in lines],
    )
    return {
        "valid": True,
        "coupon_id": coupon_id,
        "code": metadata.get("code", code),
        "discount_type": metadata.get("discount_type", "fixed"),
        "discount_value": metadata.get("discount_value", "0"),
        "discount_amount": str(discount),
        "free_shipping": metadata.get("free_shipping") is True,
    }


@router.post("/loyalty/initialize", status_code=201)
async def initialize_loyalty(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["user_loyalty"]
    result = await session.execute(select(model).where(model.user_id == user.id).limit(1))
    row = result.scalar_one_or_none()
    if row is None:
        row = model(user_id=user.id, status="active", balance=Decimal("0.00"), extra_data={"joined": True})
        session.add(row)
        await session.commit()
    return {"data": serialize_record(row)}


@router.get("/loyalty/me")
async def loyalty_me(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    settings = await loyalty_program_settings(session)
    awarded = await reconcile_loyalty_for_user(session, user.id)
    if awarded:
        await session.commit()

    model = MODEL_BY_TABLE["user_loyalty"]
    result = await session.execute(select(model).where(model.user_id == user.id).limit(1))
    row = result.scalar_one_or_none()
    transactions_model = MODEL_BY_TABLE["points_transactions"]
    tx = await session.execute(
        select(transactions_model)
        .where(
            transactions_model.user_id == user.id,
            transactions_model.deleted_at.is_(None),
        )
        .order_by(transactions_model.created_at.desc())
        .limit(100)
    )
    transactions = list(tx.scalars())
    available_points = int(money(row.balance or 0)) if row else 0
    credited_types = {"earned", "opening_balance", "adjustment", "refund_reversal"}
    total_earned = sum(
        (
            max(Decimal("0"), Decimal(str(item.amount or 0)))
            for item in transactions
            if str(item.type or "").strip().lower() in credited_types
        ),
        Decimal("0"),
    )
    total_points = max(available_points, int(total_earned))
    tiers = await loyalty_tier_catalog(session)
    current_tier = loyalty_tier_for_points(tiers, total_points)
    next_tier_min_points = loyalty_next_tier_min_points(tiers, total_points)
    return {
        "user_id": str(user.id),
        "points": available_points,
        "availablePoints": available_points,
        "totalPoints": total_points,
        "pointsPerCurrency": settings.points_per_currency,
        "pointValueYer": settings.point_value_yer,
        "minRedeemPoints": settings.min_redeem_points,
        "maxRedeemPercentage": settings.max_redeem_percentage,
        "isActive": settings.is_active,
        "awardedPoints": awarded,
        "tierName": current_tier["name"],
        "tierNameEn": current_tier.get("name_en") or None,
        "tierDiscountPercentage": current_tier.get("discount_percentage", 0),
        "currentTierBenefits": current_tier.get("benefits", []),
        "nextTierMinPoints": next_tier_min_points,
        "tiers": tiers,
        "transactions": [serialize_record(item) for item in transactions],
    }


@router.get("/me/store-credit")
async def me_store_credit(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    refunds_model = MODEL_BY_TABLE["refunds"]
    rows = (
        await session.execute(
            select(refunds_model).where(
                refunds_model.user_id == user.id,
                refunds_model.deleted_at.is_(None),
                refunds_model.status.in_(["completed", "succeeded", "provider_succeeded", "manual_completed"]),
            )
        )
    ).scalars()
    total = Decimal("0.00")
    for row in rows:
        extra = dict(getattr(row, "extra_data", {}) or {})
        method = str(extra.get("refund_method") or extra.get("method") or "").strip().lower()
        if method == "store_credit":
            total += money(getattr(row, "amount", 0))
    return {"store_credit": str(money(total)), "currency_code": "YER"}


@router.get("/local-shopping-requests", operation_id="list_local_shopping_requests")
@router.get("/local_shopping_requests", operation_id="list_local_shopping_requests_legacy")
async def local_shopping_requests(user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["local_shopping_requests"]
    statement = select(model)
    if not roles.intersection({"admin", "manager", "staff"}):
        statement = statement.where(model.user_id == user.id)
    result = await session.execute(statement.order_by(model.created_at.desc()))
    return [serialize_record(row) for row in result.scalars()]


@router.get("/payments/review")
async def payments_review(
    limit: int = Query(500, ge=1, le=1000),
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    require_finance_actor(roles)
    return await list_payment_receipts_for_review(session, limit=limit)


@router.post("/orders/{order_id}/payment-receipt", status_code=201)
async def payment_receipt(order_id: uuid.UUID, request: Request, user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    return await create_payment_receipt(
        session,
        order_id=order_id,
        request=request,
        user=user,
        roles=roles,
        storage=storage,
    )


@router.post("/payments/{payment_id}/review")
async def review_payment(
    payment_id: uuid.UUID,
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return await review_payment_receipt(
        session,
        payment_id=payment_id,
        body=await request.json(),
        staff=staff,
        roles=roles,
    )


@router.post("/orders/{order_id}/refund", status_code=201)
async def create_refund(
    order_id: uuid.UUID,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    key = str(idempotency_key or body.get("idempotencyKey") or "").strip()
    if not key:
        key = f"order-refund-{uuid.uuid4().hex}"
    digest = request_hash(body)
    endpoint = f"/orders/{order_id}/refund"
    await advisory_xact_lock(session, f"idempotency:{endpoint}:{key}")
    existing = await find_idempotent_refund(
        session,
        actor_id=staff.id,
        endpoint=endpoint,
        key=key,
        request_digest=digest,
    )
    if existing is not None:
        # An idempotent replay must also repair the derived payment state.
        # This matters when the original completion was committed before a
        # receipt review or another financial mutation finished.
        order = await session.get(Order, order_id)
        if order is not None:
            await sync_order_payment_status(session, order)
            await session.commit()
        response.status_code = 200
        payload = financial_response_row(existing)
        if order is not None:
            payload["order_payment_status"] = order.payment_status
        payload["idempotency_replayed"] = True
        return payload
    return await create_refund_request(
        session,
        order_id=order_id,
        body=body,
        staff=staff,
        roles=roles,
        idempotency_key=key,
        request_digest=digest,
        endpoint=endpoint,
    )


@router.post("/api/receipts/signed-url")
@router.post("/receipts/signed-url")
async def receipt_url(
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    receipt_ref = str(body.get("receiptId") or body.get("receipt_id") or body.get("receiptPath") or "")
    if not receipt_ref.strip():
        raise HTTPException(status_code=422, detail="receipt_reference_required")
    expires_in_raw = body.get("expires_in")
    if expires_in_raw is None:
        expires_in_raw = body.get("expiresIn")
    return await issue_signed_receipt_url(
        session,
        request=request,
        receipt_ref=receipt_ref,
        user=user,
        roles=roles,
        storage=storage,
        expires_in=expires_in_raw,
    )


@router.get("/api/receipts/access")
@router.get("/receipts/access")
async def receipt_access(token: str, session: AsyncSession = Depends(get_session)):
    return await signed_receipt_file_response(session, token=token, storage=storage)


@router.get("/settings/theme")
async def theme_settings(session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["theme_settings"]
    rows = await _rows(
        session,
        "theme_settings",
        clauses=(
            model.deleted_at.is_(None),
            model.status == "active",
            model.is_active.is_(True),
            model.name != "active_template",
            ~model.name.like("history:%"),
            ~model.name.like("preview:%"),
            ~model.name.like("template:%"),
        ),
        order_by=(model.updated_at.desc(), model.created_at.desc()),
        limit=1,
    )
    return serialize_record(rows[0]) if rows else {}


@router.put("/settings/theme")
async def save_theme(
    request: Request,
    staff: User = Depends(require_staff),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return await ThemeAdminService().save(session, actor=staff, roles=roles, body=await request.json(), setting_key="default", publish=True)


@router.get("/storage/policies")
async def storage_policies(staff: User = Depends(require_staff)):
    return StoragePolicyRegistry.as_dict()


@router.post("/storage/import-product-image", status_code=201)
async def import_product_image(request: Request, staff: User = Depends(require_staff), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    await require_staff_permission(session, staff.id, roles, "products.import")
    body = await request.json()
    if not isinstance(body, dict) or set(body) != {"url"}:
        raise HTTPException(422, "image_url_required")
    policy = StoragePolicyRegistry.resolve("product_image")
    data, mime = await download_product_image(body["url"], min(policy.max_bytes, get_settings().max_upload_bytes))
    extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}[mime]
    uploaded = UploadFile(filename=f"product-import.{extension}", file=BytesIO(data), headers=Headers({"content-type": mime}))
    return await _secure_upload_from_request(request, user=staff, roles=roles, session=session, forced_policy="product_image", uploaded_file=uploaded)


@router.post("/storage/upload", status_code=201)
async def storage_upload(
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    return await _secure_upload_from_request(request, user=user, roles=roles, session=session)


@router.post("/storage/presign", status_code=201)
async def storage_presign(
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    if not isinstance(body, dict) or UPLOAD_FORBIDDEN_CLIENT_FIELDS.intersection(body.keys()):
        raise HTTPException(status_code=422, detail="invalid_presign_request")
    purpose = str(body.get("purpose") or body.get("category") or "").strip()
    policy = StoragePolicyRegistry.resolve(purpose)
    if policy.visibility != "public":
        raise HTTPException(status_code=422, detail="presigned_upload_public_only")
    presigned = storage.create_presigned_upload(
        policy_key=policy.key,
        file_name=str(body.get("fileName") or body.get("file_name") or "upload.webp"),
        content_type=str(body.get("contentType") or body.get("content_type") or ""),
        size_bytes=body.get("sizeBytes") or body.get("size_bytes") or 0,
        sha256=str(body.get("sha256") or ""),
        roles=roles,
        expires_in=int(body.get("expiresIn") or 900),
    )
    entity_type = str(body.get("entityType") or body.get("entity_type") or "").strip() or None
    entity_id_raw = str(body.get("entityId") or body.get("entity_id") or "").strip()
    entity_id = _uuid(entity_id_raw, "entity_id") if entity_id_raw else None
    asset = FileAsset(
        owner_user_id=user.id,
        created_by=user.id,
        policy_key=policy.key,
        visibility=policy.visibility,
        storage_provider="cloudflare_r2",
        storage_bucket=str(get_settings().r2_bucket),
        storage_key=presigned["storage_key"],
        original_filename=presigned["original_filename"],
        content_type=presigned["content_type"],
        size_bytes=presigned["size_bytes"],
        checksum_sha256=presigned["sha256"],
        status="pending_upload",
        scan_status="not_required",
        scan_provider="presigned-upload-verifier",
        entity_type=entity_type,
        entity_id=entity_id,
        extra_data={
            "upload_mode": "presigned",
            "presign_expires_in": presigned["expires_in"],
            "public_url": presigned["public_url"],
        },
    )
    session.add(asset)
    await session.commit()
    response = _file_asset_response(asset, public_url=presigned["public_url"])
    response.update(
        {
            "upload_url": presigned["upload_url"],
            "headers": presigned["headers"],
            "expires_in": presigned["expires_in"],
            "storage_key": presigned["storage_key"],
            "upload_mode": "presigned",
        }
    )
    return response


@router.post("/storage/complete")
async def storage_complete(
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    file_id = str(body.get("fileId") or body.get("file_id") or "").strip() if isinstance(body, dict) else ""
    if not file_id:
        raise HTTPException(status_code=422, detail="file_id_required")
    asset = await session.get(FileAsset, _uuid(file_id, "file_id"))
    if asset is None or asset.deleted_at is not None or not _roles_can_access_file(asset, user, roles):
        raise HTTPException(status_code=404, detail="file_not_found")
    if asset.storage_provider != "cloudflare_r2" or asset.status not in {"pending_upload", "available"}:
        raise HTTPException(status_code=409, detail="file_not_pending_upload")
    if asset.status == "available":
        return _file_asset_response(asset, public_url=_asset_public_url(request, asset))
    try:
        verified = storage.verify_presigned_upload(
            storage_key=asset.storage_key,
            expected_size=asset.size_bytes,
            expected_content_type=asset.content_type,
            expected_sha256=asset.checksum_sha256,
            policy_key=asset.policy_key,
        )
    except HTTPException as exc:
        asset.status = "failed"
        extra_data = dict(asset.extra_data or {})
        extra_data["verification_error"] = str(exc.detail)
        asset.extra_data = extra_data
        await session.commit()
        raise
    asset.status = "available"
    asset.scan_status = verified["scan_status"]
    asset.scan_provider = verified["scan_provider"]
    asset.size_bytes = verified["size_bytes"]
    asset.content_type = verified["content_type"]
    asset.checksum_sha256 = verified["sha256"]
    extra_data = dict(asset.extra_data or {})
    extra_data["verified_at"] = datetime.now(timezone.utc).isoformat()
    asset.extra_data = extra_data
    await session.commit()
    return _file_asset_response(asset, public_url=_asset_public_url(request, asset))


@router.post("/storage/migrate-render-to-r2")
async def storage_migrate_render_to_r2(
    request: Request,
    staff: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json() if request.headers.get("content-type", "").lower().startswith("application/json") else {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="invalid_migration_request")
    apply = bool(body.get("apply", False))
    retention_days = int(body.get("retentionDays") or body.get("retention_days") or 7)
    limit = int(body.get("limit") or 500)
    requested_tables = body.get("tables")
    reference_tables = (
        {str(value).strip() for value in requested_tables if str(value).strip()}
        if isinstance(requested_tables, list)
        else None
    )
    try:
        report = await R2MigrationService(storage).migrate(
            session,
            apply=apply,
            retention_days=retention_days,
            limit=limit,
            actor_id=staff.id,
            reference_tables=reference_tables,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    report["requested_by"] = str(staff.id)
    report["render_files_deleted"] = 0
    return report


@router.post("/storage/remove")
async def storage_remove(request: Request, user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    if UPLOAD_FORBIDDEN_CLIENT_FIELDS.intersection(body.keys()):
        raise HTTPException(status_code=422, detail="raw_path_delete_forbidden")
    file_id = str(body.get("fileId") or body.get("file_id") or "").strip()
    if not file_id:
        raise HTTPException(status_code=422, detail="file_id_required")
    asset = await session.get(FileAsset, _uuid(file_id, "file_id"))
    if asset is None or asset.deleted_at is not None:
        raise HTTPException(status_code=404, detail="file_not_found")
    if not _roles_can_access_file(asset, user, roles):
        raise HTTPException(status_code=404, detail="file_not_found")
    removed = storage.delete_relative(asset.storage_key, storage_provider=asset.storage_provider)
    asset.deleted_at = datetime.now(timezone.utc)
    asset.deleted_by = user.id
    asset.status = "deleted"
    add_audit_log(
        session,
        user_id=user.id,
        action="file.deleted",
        description=f"Deleted file {asset.id}",
        extra_data={
            "action": "delete",
            "table_name": "file_assets",
            "record_id": str(asset.id),
            "file_id": str(asset.id),
            "policy_key": asset.policy_key,
            "storage_removed": removed,
        },
    )
    await session.commit()
    return {"ok": True, "file_id": str(asset.id), "removed": int(removed)}


@router.post("/manage/product-image", status_code=201)
async def product_image(request: Request, user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    if not roles.intersection({"admin", "manager", "partner"}):
        raise HTTPException(status_code=403, detail="insufficient_permissions")
    payload = await _secure_upload_from_request(
        request,
        user=user,
        roles=roles,
        session=session,
        forced_policy="product_image",
    )
    payload["imageUrl"] = payload["url"]
    return payload


@router.post("/me/avatar")
async def avatar(request: Request, user: User = Depends(current_user), roles: set[str] = Depends(user_roles), session: AsyncSession = Depends(get_session)):
    payload = await _secure_upload_from_request(
        request,
        user=user,
        roles=roles,
        session=session,
        forced_policy="avatar",
        commit=False,
    )
    result = await session.execute(select(Profile).where(Profile.user_id == user.id).with_for_update())
    profile = result.scalar_one()
    profile.avatar_url = payload["url"]
    await session.commit()
    return {"avatarUrl": payload["url"], "fileId": payload["file_id"], "profile": serialize_record(profile)}


FUNCTION_MAP = {
    "has_role", "is_staff", "approve_partner_application", "can_use_coupon",
    "check_login_rate_limit", "check_password_reset_rate_limit", "close_operational_day",
    "create_admin_notification", "create_order_delay_ticket", "create_user_notification",
    "create_user_notifications", "get_product_likes_count", "increment_coupon_usage",
    "is_identity_banned", "open_operational_day", "redeem_loyalty_points",
    "validate_coupon_for_checkout", "image-search", "ai-product-assistant", "ai-chat-support",
    "ai-enhanced-import", "import-products", "categorize-products", "generate-product-descriptions",
    "product-images", "share-preview", "send-order-email", "whatsapp-notify",
    "notification-fanout", "send-partner-approval", "create-partner-user", "database-backup",
    "security-monitor", "process-email-queue", "delete-account", "request-account-deletion",
    "account-deletion",
}


@router.post("/functions/{function_name}")
async def function_proxy(function_name: str, request: Request, user: User | None = Depends(optional_user), session: AsyncSession = Depends(get_session)):
    if function_name not in FUNCTION_MAP:
        raise HTTPException(status_code=404, detail="function_not_found")
    body = await request.json()
    if function_name == "database-backup":
        if user is None or not set(await roles_for(session, user.id)).intersection({"admin", "manager"}):
            raise HTTPException(status_code=403, detail="admin_required")
        coordinator = BackupCoordinator()
        payload = (
            await coordinator.create_backup(session, actor=user, selected_tables=list((body or {}).get("tables") or []))
            if get_settings().app_env == "test"
            else await coordinator.queue_backup(session, actor=user, selected_tables=list((body or {}).get("tables") or []))
        )
        await session.commit()
        return {"data": payload}
    result = await execute_function(function_name, body, user, session, request)
    await session.commit()
    return result


@router.post("/ai/chat")
async def ai_chat_support_compat(request: Request, user: User | None = Depends(public_optional_user), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    return await execute_public_ai_chat(body, user, session, request)


@router.post("/ai/image-search")
async def ai_image_search_compat(request: Request, user: User | None = Depends(public_optional_user), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    result = await execute_function("image-search", body, user, session, request)
    await session.commit()
    return result


@router.post("/ai/product-assistant")
async def ai_product_assistant_compat(request: Request, user: User | None = Depends(public_optional_user), session: AsyncSession = Depends(get_session)):
    body = await request.json()
    result = await execute_function("ai-product-assistant", body, user, session, request)
    await session.commit()
    return {"success": True, "result": result}


@router.post("/backups/create")
async def create_backup(request: Request, staff: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    try:
        body = await request.json()
    except Exception:
        body = {}
    selected_tables = list((body or {}).get("tables") or [])
    coordinator = BackupCoordinator()
    row = (
        await coordinator.create_backup(session, actor=staff, selected_tables=selected_tables)
        if get_settings().app_env == "test"
        else await coordinator.queue_backup(session, actor=staff, selected_tables=selected_tables)
    )
    _add_audit_log(session, staff.id, "admin.backups.create", "Requested encrypted backup bundle")
    await session.commit()
    return {**row, "data": row}


@router.get("/backups")
async def backups(staff: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    return {"data": await BackupCoordinator().list_backups(session)}


@router.get("/backups/latest")
async def latest_backup(staff: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    rows = await BackupCoordinator().list_backups(session)
    return {"data": rows[0] if rows else None}


@router.get("/backups/{backup_id}")
async def backup_status(backup_id: uuid.UUID, staff: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    """Return one durable backup job status for dashboard polling."""
    model = MODEL_BY_TABLE["backup_records"]
    row = await session.get(model, backup_id)
    if row is None or row.deleted_at is not None:
        raise HTTPException(status_code=404, detail="backup_not_found")
    return {"data": BackupCoordinator._response(row)}


@router.get("/backups/{backup_id}/verify")
async def verify_backup(backup_id: uuid.UUID, staff: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    model = MODEL_BY_TABLE["backup_records"]
    row = await session.get(model, backup_id)
    if row is None:
        raise HTTPException(status_code=404, detail="backup_not_found")
    extra = row.extra_data or {}
    return {
        "ok": row.status == "ready" and extra.get("verification_status") == "verified",
        "status": row.status,
        "encrypted": bool(extra.get("encrypted_bundle_key")),
        "offsite_status": extra.get("offsite_status"),
        "restore_verification_status": extra.get("restore_verification_status"),
        "size_bytes": extra.get("size_bytes"),
        "checksum": extra.get("encrypted_checksum"),
    }


@router.get("/backups/{backup_id}/download")
async def download_backup(backup_id: uuid.UUID, staff: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    return await BackupCoordinator().download(session, backup_id)


@router.post("/api/realtime/tickets", status_code=201)
async def create_realtime_ticket(
    request: Request,
    user: User = Depends(current_user),
    roles: set[str] = Depends(user_roles),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    ticket = await RealtimeTicketService().issue(
        session,
        user=user,
        roles=roles,
        requested_channels=[str(item) for item in body.get("channels") or ["notifications"]],
        device_id=str(body.get("deviceId") or body.get("device_id") or ""),
        platform=str(body.get("platform") or "web"),
        origin=request.headers.get("origin"),
        last_event_id=body.get("lastEventId") or body.get("last_event_id"),
    )
    await session.commit()
    return {
        "data": {
            "ticket": ticket.token,
            "expires_at": ticket.expires_at.isoformat(),
            "channels": list(ticket.channels),
            "websocket_url": ticket.websocket_url,
            "protocol": REALTIME_PROTOCOL,
        }
    }


@router.post("/api/realtime/events", status_code=201)
async def create_realtime_event(
    request: Request,
    staff: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    channel = str(body.get("channel") or "").strip()
    if channel not in {"inventory", f"user:{staff.id}", f"courier:{staff.id}"} and not channel.startswith("inventory:partner:"):
        raise HTTPException(status_code=403, detail="realtime_event_channel_denied")
    payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
    event = await RealtimeEventService().record_event(
        session,
        channel=channel,
        event=str(body.get("event") or "system.event"),
        payload=payload,
        dedupe_key=body.get("dedupeKey") or body.get("dedupe_key"),
        user_id=staff.id if channel == f"user:{staff.id}" else None,
    )
    await session.commit()
    await realtime_hub.publish_recorded_event(
        channel,
        {
            "type": event.get("event") or body.get("event") or "system.event",
            "event": body.get("event") or "system.event",
            "payload": payload,
            "event_id": event.get("event_id") or event.get("id"),
            "channel": channel,
        },
    )
    return {"data": event}


@router.websocket("/ws/realtime")
async def websocket_secure_updates(websocket: WebSocket):
    if any(key.lower() in {"token", "access_token", "refresh_token"} for key in websocket.query_params.keys()):
        await websocket.close(code=4401)
        return
    raw_ticket = extract_realtime_ticket(websocket)
    if not raw_ticket:
        await websocket.close(code=4401)
        return
    async with SessionFactory() as session:
        try:
            realtime_session = await RealtimeTicketService().consume(
                session,
                ticket=raw_ticket,
                origin=websocket.headers.get("origin"),
            )
            await session.commit()
        except HTTPException as exc:
            await session.rollback()
            await websocket.close(code=4401 if exc.status_code == 401 else 4403)
            return
        except Exception:
            await session.rollback()
            await websocket.close(code=1011)
            return
    try:
        await websocket.accept(subprotocol=REALTIME_PROTOCOL)
        connection = await realtime_hub.register(realtime_session, websocket)
    except HTTPException:
        await websocket.close(code=4429)
        return
    await websocket.send_text(json.dumps({"type": "ready", "channels": sorted(connection.channels)}, ensure_ascii=False))
    async with SessionFactory() as session:
        replay = await RealtimeEventService().replay(session, channels=connection.channels, after_event_id=realtime_session.last_event_id)
    for event in replay:
        await connection.outbound_queue.put(json.dumps(event, ensure_ascii=False, default=str))
    send_task = asyncio.create_task(realtime_hub.send_loop(connection))
    last_pong = datetime.now(timezone.utc)
    settings = get_settings()
    try:
        while True:
            try:
                message = await asyncio.wait_for(
                    receive_secure_message(connection),
                    timeout=settings.realtime_heartbeat_interval_seconds,
                )
            except asyncio.TimeoutError:
                if (datetime.now(timezone.utc) - last_pong).total_seconds() > settings.realtime_pong_timeout_seconds:
                    await websocket.close(code=1001)
                    break
                await websocket.send_text(json.dumps({"type": "heartbeat", "at": datetime.now(timezone.utc).isoformat()}, ensure_ascii=False))
                continue
            if message is None:
                break
            message_type = str(message.get("type") or "")
            if message_type == "pong":
                last_pong = datetime.now(timezone.utc)
            elif message_type == "subscribe":
                requested = str(message.get("channel") or "")
                if requested in connection.channels:
                    continue
                if requested not in realtime_session.channels or len(connection.channels) >= settings.realtime_max_subscriptions_per_connection:
                    await websocket.close(code=1008)
                    break
                await realtime_hub.subscribe_connection(connection, requested)
            elif message_type == "unsubscribe":
                requested = str(message.get("channel") or "")
                if requested in connection.channels:
                    await realtime_hub.unsubscribe_connection(connection, requested)
            elif message_type == "resume":
                async with SessionFactory() as session:
                    replay = await RealtimeEventService().replay(
                        session,
                        channels=connection.channels,
                        after_event_id=message.get("lastEventId") or message.get("last_event_id"),
                    )
                for event in replay:
                    await connection.outbound_queue.put(json.dumps(event, ensure_ascii=False, default=str))
    except WebSocketDisconnect:
        pass
    finally:
        send_task.cancel()
        await realtime_hub.disconnect_connection(connection)


@router.websocket("/ws/{channel}")
async def websocket_legacy_rejected(websocket: WebSocket, channel: str):
    await websocket.close(code=4401)
