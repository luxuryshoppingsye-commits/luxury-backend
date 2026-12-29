"""Integration checks. Run only with APP_ENV=test and a disposable PostgreSQL DB."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from backend.app.api.routes import operations as routes
from backend.app.config import get_settings
from backend.app.database import SessionFactory
from backend.app.models import MODEL_BY_TABLE as models
from backend.app.models.domain import Order, OrderItem, User, StaffPermissionSet, UserRole
from backend.app.services import partner_payouts
from backend.app.services.financial_calculator import sync_order_payment_status
from backend.app.services.merchant_order_scope import merchant_order_detail, merchant_order_list


async def fixture():
    assert get_settings().is_test_environment and get_settings().allow_test_fixtures
    async with SessionFactory() as s:
        merchant, staff, customer = [User(email=f"{uuid4()}@example.test", password_hash="unused") for _ in range(3)]
        s.add_all([merchant, staff, customer])
        await s.flush()
        s.add(UserRole(user_id=staff.id, role="finance"))
        order = Order(user_id=customer.id, created_by=customer.id, status="delivered",
                      subtotal=1000, discount_total=0, shipping_total=5000, total=6000,
                      currency_code="YER", payment_status="pending", payment_method="cash",
                      shipping_address={"city": "صنعاء"}, extra_data={})
        s.add(order)
        await s.flush()
        s.add(OrderItem(order_id=order.id, product_name="Redmi 9A", quantity=1,
                        unit_price=1000, total_price=1000, partner_id=merchant.id))
        s.add(models["order_payments"](order_id=order.id, status="confirmed", amount=6000))
        await s.flush()
        await sync_order_payment_status(s, order)
        await s.flush()
        await sync_order_payment_status(s, order)
        await s.flush()
        settlement = (await s.scalars(select(models["partner_settlements"]).where(
            models["partner_settlements"].partner_id == merchant.id))).one()
        assert settlement.amount == Decimal("850.00")
        assert settlement.extra_data["commission_amount"] == "150.00"
        await s.commit()
        return staff, order.id, merchant.id, settlement.id


async def payout(staff, merchant, key, **changes):
    async def body():
        return {"partner_id": str(merchant), "partner_name": "تاجر الاختبار",
                "amount": 850, "orders_settled": [str(key)], "status": "paid", **changes}
    async with SessionFactory() as session:
        return await routes.api_create_partner_payment(
            SimpleNamespace(json=body), staff, {"finance"}, session)


@pytest.mark.asyncio
async def test_single_payout_and_matching_reports():
    actor, order, merchant, key = await fixture()
    results = await asyncio.gather(payout(actor, merchant, key), payout(actor, merchant, key),
                                   return_exceptions=True)
    assert sorted(r.status_code if isinstance(r, HTTPException) else 201 if isinstance(r, dict) else 500
                  for r in results) == [201, 409], repr(results)
    async with SessionFactory() as s:
        payment = (await s.scalars(select(models["partner_payments"]).where(
            models["partner_payments"].partner_id == merchant))).one()
        assert payment.order_id == order
        row = await s.get(models["partner_settlements"], key)
        assert row.status == "paid" and row.extra_data["payment_id"] == str(payment.id)
        voucher = (await s.scalars(select(models["financial_vouchers"]).where(
            models["financial_vouchers"].user_id == actor.id))).one()
        assert voucher.extra_data["reference_id"] == str(payment.id)
        assert voucher.amount == payment.amount == 850
        assert voucher.extra_data["voucher_number"] == payment.extra_data["voucher_number"]
        assert (await s.scalars(select(models["audit_logs"]).where(
            models["audit_logs"].user_id == actor.id,
            models["audit_logs"].type == "partner.settlement.paid"))).one().extra_data["record_id"] == str(payment.id)
        summary = await routes._partner_sales_analytics(s, partner_id=merchant, period="all")
        assert summary["paidPartnerEarnings"] == "850.00"
        assert summary["pendingPartnerEarnings"] == "0.00"
        assert summary["dues"]["recorded_due"] == "0.00"
        db_order = await s.get(Order, order)
        db_order.payment_status = "pending"
        await s.flush()
        listing = await merchant_order_list(s, partner_id=merchant)
        details = await merchant_order_detail(s, partner_id=merchant, order_id=order)
        assert details["order"]["payment_status"] == listing[0]["payment_status"] == "paid"
        assert "ledger_total" not in listing[0] and "ledger_total" not in details["order"]


@pytest.mark.asyncio
async def test_invalid_and_view_only_payouts():
    actor, _, merchant, key = await fixture()
    for kwargs in ({"orders_settled": []}, {"partner_id": str(uuid4())}, {"amount": 849},
                   {"orders_settled": [str(key), str(key)]}, {"currency_code": "USD"}, {"status": None}):
        with pytest.raises(HTTPException) as exc:
            await payout(actor, merchant, key, **kwargs)
        assert exc.value.status_code == 422
    async with SessionFactory() as s:
        s.add(StaffPermissionSet(user_id=actor.id, permissions=["accounting.view", "vouchers.view"]))
        await s.commit()
    with pytest.raises(HTTPException) as exc:
        await payout(actor, merchant, key)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("link", ["none", "order", "order_ids", "orders_settled"])
async def test_previous_cash_out_requires_reconciliation(link):
    actor, order, merchant, key = await fixture()
    extra = {"currency_code": "YER"}
    if link in {"order_ids", "orders_settled"}:
        extra[link] = [str(order if link == "order_ids" else key)]
    async with SessionFactory() as s:
        s.add(models["partner_payments"](
            partner_id=merchant, order_id=order if link == "order" else None,
            status="paid", amount=850 if link == "none" else 900, extra_data=extra))
        await s.commit()
    with pytest.raises(HTTPException) as exc:
        await payout(actor, merchant, key)
    assert exc.value.status_code == 409
    assert exc.value.detail == "partner_payment_reconciliation_required"
    async with SessionFactory() as s:
        assert (await s.get(models["partner_settlements"], key)).status == "pending"
        assert len((await s.scalars(select(models["partner_payments"]).where(
            models["partner_payments"].partner_id == merchant))).all()) == 1


@pytest.mark.asyncio
async def test_finance_can_check_the_orders_and_one_issued_voucher():
    actor, order, merchant, key = await fixture()
    req = SimpleNamespace(url=SimpleNamespace(path="/api/finance/partner-settlements/pending"))
    async with SessionFactory() as s:
        s.add(StaffPermissionSet(user_id=actor.id, permissions=[
            "accounting.view", "finance.view", "finance.update", "vouchers.view"]))
        await s.commit()
        before = await routes.api_partner_settlements(req, actor, s)
        group, = [row for row in before["data"] if row["partnerId"] == str(merchant)]
        assert group["settlementIds"] == [str(key)] and group["partnerShareAmount"] == 850
        assert group["orders"][0]["orderId"] == str(order)
    result = await payout(actor, merchant, key)
    async with SessionFactory() as s:
        after = await routes.api_partner_settlements(req, actor, s)
        assert not any(row["partnerId"] == str(merchant) for row in after["data"])
        vouchers = await routes.api_list_vouchers("payment", actor, s)
        matches = [row for row in vouchers["data"]
                   if row["voucher_number"] == result["data"]["voucher_number"]]
        assert len(matches) == 1 and str(matches[0]["id"]) == result["data"]["voucher_id"]


@pytest.mark.asyncio
async def test_failed_audit_rolls_back_everything(monkeypatch):
    actor, _, merchant, key = await fixture()
    def fail(*args, **kwargs):
        raise RuntimeError("audit unavailable")
    monkeypatch.setattr(partner_payouts, "add_audit_log", fail)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        await payout(actor, merchant, key)
    async with SessionFactory() as s:
        assert (await s.get(models["partner_settlements"], key)).status == "pending"
        assert not await s.scalar(select(models["partner_payments"].id).where(
            models["partner_payments"].partner_id == merchant))
        assert not await s.scalar(select(models["financial_vouchers"].id).where(
            models["financial_vouchers"].user_id == actor.id))


@pytest.mark.asyncio
async def test_default_quote_matches_checkout_and_specific_zone_wins():
    assert get_settings().is_test_environment
    from backend.app.services.financial_calculator import _shipping_total
    async with SessionFactory() as s:
        async def quote(**kwargs):
            async def body():
                return kwargs
            return await routes.shipping_quote(SimpleNamespace(json=body), s)
        cfg = models["site_settings"](name="shipping_config", extra_data={
            "setting_value": {"default_fee": 5000, "free_shipping_threshold": 10000},
        })
        s.add(cfg)
        await s.flush()
        default = await quote(subtotal=1000, address="منطقة غير مسجلة")
        assert default["fee"] == "5000.00" and default["source"] == "default_config"
        standard = models["shipping_zones"](name="صنعاء", is_active=True, fee=700, sort_order=0)
        exact = models["shipping_zones"](name="صنعاء", is_active=True, fee=500, sort_order=1,
                                         extra_data={"city": "معين", "governorate": "صنعاء"})
        s.add_all([standard, exact])
        await s.flush()
        address = {"governorate": "صنعاء", "city": "معين"}
        q = await quote(**address, subtotal=1000)
        assert q["shippingZoneId"] == str(exact.id)
        fee, _, _ = await _shipping_total(s, {"shippingAddress": address}, subtotal=Decimal(1000))
        assert Decimal(q["fee"]) == fee == 500
        assert (await quote(**address, subtotal=10000))["fee"] == "0.00"
        with pytest.raises(HTTPException) as error:
            await quote(shippingZoneId=str(uuid4()), subtotal=1000)
        assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_assigned_courier_can_update_store_order_but_not_someone_elses():
    from backend.app.api.routes.commerce import change_order_status
    actor, order_id, merchant, _ = await fixture()
    async def body():
        return {"status": "out_for_delivery"}
    async with SessionFactory() as s:
        order = await s.get(Order, order_id)
        order.status = "shipped"
        s.add(models["courier_assignments"](order_id=order_id, user_id=actor.id,
                                              status="accepted", extra_data={"is_current": True}))
        await s.flush()
        with pytest.raises(HTTPException) as exc:
            await change_order_status(order_id, SimpleNamespace(json=body),
                                      SimpleNamespace(id=merchant), {"courier"}, s)
        assert exc.value.status_code == 403
        result = await change_order_status(order_id, SimpleNamespace(json=body), actor, {"courier"}, s)
        assert result["status"] == "out_for_delivery"


@pytest.mark.asyncio
async def test_manual_order_stock_is_checked_and_deducted_atomically():
    from backend.app.models.domain import Product
    actor, _, _, _ = await fixture()
    async with SessionFactory() as s:
        s.add(UserRole(user_id=actor.id, role="admin"))
        item = Product(name="Redmi 9A", sku=uuid4().hex, price=1000, is_active=True,
                       approval_status="approved", stock_quantity=1, track_inventory=True)
        s.add(item)
        await s.commit()
        product_id = item.id
        async def body():
            return {"items": [{"product_id": str(product_id), "product_name": item.name,
                               "unit_price": 1000, "quantity": 1}] * count}
        count = 2
        with pytest.raises(HTTPException) as exc:
            await routes.api_create_manual_order(SimpleNamespace(json=body), actor, s)
        assert exc.value.status_code == 409
        await s.refresh(item)
        assert item.stock_quantity == 1
        count = 1
        saved = await routes.api_create_manual_order(SimpleNamespace(json=body), actor, s)
        assert Decimal(saved["data"]["total"]) == 1000
        await s.refresh(item)
        assert item.stock_quantity == 0
        assert (await s.scalars(select(OrderItem).where(OrderItem.product_id == product_id))).one().quantity == 1


@pytest.mark.asyncio
async def test_registration_email_works_for_mobile_and_web_sign_in():
    from starlette.requests import Request
    from starlette.responses import Response
    from backend.app.api.routes.auth import login, web_login
    from backend.app.schemas.auth import LoginRequest
    from backend.app.security.passwords import hash_password
    from backend.app.models.domain import Profile
    assert get_settings().is_test_environment
    async with SessionFactory() as s:
        email = f"test-{uuid4().hex}@example.com"
        password = f"Qa!{uuid4().hex}8"
        user = User(email=email, password_hash=hash_password(password), is_active=True)
        s.add(user)
        await s.flush()
        s.add(Profile(id=user.id, user_id=user.id, full_name="تاجر اختبار", email=email))
        s.add(UserRole(user_id=user.id, role="partner"))
        s.add(UserRole(user_id=user.id, role="customer"))
        await s.commit()
        req = Request({"type": "http", "method": "POST", "path": "/auth/login",
                       "client": ("127.0.0.1", 3456), "headers": [], "scheme": "https",
                       "query_string": b"", "server": ("example.test",443)})
        body = LoginRequest(email=email.upper(), password=password, remember_me=True)
        mobile = await login(body, req, s)
        assert mobile.get("access_token")
        web = await web_login(body, req, Response(), s)
        assert web["session"]["access_token"]
        with pytest.raises(HTTPException) as exc:
            await login(LoginRequest(email=email, password="Wrong-password-123"), req, s)
        assert exc.value.status_code == 401
