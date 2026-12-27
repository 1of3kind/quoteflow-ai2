"""The path a paying customer depends on: photo in, contractor checks the
draft, customer receives a price they can approve."""

import asyncio
import contextlib
from unittest import mock

import httpx
import pytest

from core import database as db
from core.conversation_manager import ConversationManager
from core.database import OrgCustomerModel, QuoteModel
from core.image_analyzer import ImageAnalysis
from core.security import is_allowed_twilio_media_redirect
from services.quote_delivery import normalize_phone
from tests.test_review_fixes import _map_number, _twilio_headers
import workers.celery_tasks as tasks

ORG_NUMBER = "+15554440000"
PHONE = "+15559990000"
PRIVATE = ("overhead", "profit", "margin", "hourly_rate", "unit_cost", "labor_cost", "narrative")


@pytest.fixture
def outbox(monkeypatch):
    sent = []

    def text(self, to, body, from_number=None):
        sent.append(("sms", to, body, from_number))
        return {"sid": "SM1"}

    async def email(self, to, subject, body, quote_id, sender_name=None):
        sent.append(("email", to, body, sender_name))
        return True

    monkeypatch.setattr("services.sms_handler.SMSHandler.send_text", text)
    monkeypatch.setattr("services.email_processor.EmailProcessor.send_quote_email", email)
    return sent


async def _customer(client, org, **fields):
    r = await client.post("/org/customers", headers=org["headers"], json={"name": "Ann", **fields})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _draft(client, org, customer_id):
    r = await client.post("/quotes", headers=org["headers"], json={
        "org_customer_id": customer_id, "trade": "plumbing", "title": "Water heater",
        "labor_lines": [{"skill_name": "Plumber", "hours": 4, "hourly_rate": 50}],
        "material_lines": [{"name": "Heater", "unit_cost": 600}]})
    assert r.status_code == 201, r.text
    return r.json()["quote_id"]


async def _photo_task(org, analysis=None):
    """Run the real task body the way the worker does: outside this loop."""
    cid = f"sms:{org['org_id']}:{PHONE}"
    await ConversationManager().get_or_create(customer_id=cid, phone=PHONE,
                                              organization_id=org["org_id"])
    analyzer = mock.Mock()
    analyzer.analyze_batch = mock.AsyncMock(return_value=analysis)
    with mock.patch.object(tasks, "_download_photo", return_value="/tmp/none.jpg"), \
            mock.patch.object(tasks, "get_analyzer", return_value=analyzer):
        return await asyncio.to_thread(
            tasks.process_photos_and_quote.run, cid, ["https://api.twilio.com/x"],
            "roofing", organization_id=org["org_id"])


def _analysis(confidence):
    return ImageAnalysis("roofing", 1000, "medium", "minor", ["shingles"], "easy",
                         confidence, "Missing shingles", [])


async def test_photo_quote_waits_for_contractor(client, org_a, outbox):
    result = await _photo_task(org_a, _analysis(0.8))
    assert result["status"] == "draft"
    assert [m for m in outbox if m[1] == PHONE] == []
    assert any(m[0] == "email" and m[1] == org_a["email"] for m in outbox)
    async with db.AsyncSessionLocal() as s:
        q = await s.get(QuoteModel, result["quote_id"])
        customer = await s.get(OrgCustomerModel, q.org_customer_id)
        assert (q.status, customer.phone) == ("draft", PHONE)
        assert not q.notes  # notes are shown to the customer


async def test_unreadable_photos_never_become_a_price(client, org_a, outbox):
    result = await _photo_task(org_a, _analysis(0.0))
    assert result["status"] == "needs_contractor"
    async with db.AsyncSessionLocal() as s:
        assert (await s.execute(db.select(QuoteModel))).scalars().all() == []
    assert any("couldn't be read" in m[2] for m in outbox)


async def test_production_without_ai_key_does_not_invent_a_quote(client, org_a, outbox, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    result = await _photo_task(org_a, _analysis(0.9))
    assert result["status"] == "needs_contractor"


async def test_send_reaches_customer_without_private_numbers(client, org_a, outbox):
    await _map_number(client, org_a["headers"], ORG_NUMBER)
    qid = await _draft(client, org_a, await _customer(
        client, org_a, phone="(555) 999-0000", email="ann@example.com"))
    d = (await client.post(f"/quotes/{qid}/send", headers=org_a["headers"])).json()
    assert d["delivery"] == {"sms": True, "email": True, "delivered": True}
    sms = next(m for m in outbox if m[0] == "sms")
    assert (sms[1], sms[3]) == (PHONE, ORG_NUMBER)
    assert d["approval_url"] in sms[2]
    assert not any(w in m[2].lower() for m in outbox for w in ("margin", "overhead", "profit"))

    path = d["approval_url"].split("http://test", 1)[1]
    public = (await client.get(path)).text
    assert not any(word in public for word in PRIVATE)
    page = await client.get(path, headers={"Accept": "text/html"})
    assert page.headers["content-type"].startswith("text/html")

    # The customer's ACCEPT reply finds the quote that was just sent.
    form = {"From": PHONE, "To": ORG_NUMBER, "Body": "Accept"}
    r = await client.post("/webhook/sms", data=form, headers=_twilio_headers(form, "/webhook/sms"))
    assert r.headers["content-type"].startswith("application/xml")
    assert r.text.startswith("<?xml") and "approved" in r.text
    async with db.AsyncSessionLocal() as s:
        assert (await s.get(QuoteModel, qid)).status == "accepted"


async def test_undelivered_quote_says_so(client, org_a):
    qid = await _draft(client, org_a, await _customer(client, org_a))
    d = (await client.post(f"/quotes/{qid}/send", headers=org_a["headers"])).json()
    assert d["delivery"]["delivered"] is False and d["approval_url"]


async def test_draft_can_be_corrected_until_sent(client, org_a, org_b, outbox):
    qid = await _draft(client, org_a, await _customer(client, org_a))
    body = {"labor_lines": [{"skill_name": "Plumber", "hours": 6, "hourly_rate": 50}],
            "material_lines": [{"name": "Heater", "unit_cost": 700}]}
    r = await client.patch(f"/quotes/{qid}", headers=org_a["headers"], json=body)
    assert r.status_code == 200, r.text
    # (300 labor + 700 materials) * 1.15 overhead / 0.8 margin
    assert r.json()["recommended_price"] == 1437.5
    assert (await client.get(f"/quotes/{qid}/explain", headers=org_a["headers"])).status_code == 200
    assert (await client.patch(f"/quotes/{qid}", headers=org_b["headers"], json=body)).status_code == 404
    await client.post(f"/quotes/{qid}/send", headers=org_a["headers"])
    assert (await client.patch(f"/quotes/{qid}", headers=org_a["headers"], json=body)).status_code == 409


async def test_draft_cannot_be_approved_by_text(client, org_a, outbox):
    await _map_number(client, org_a["headers"], ORG_NUMBER)
    await _photo_task(org_a, _analysis(0.8))
    form = {"From": PHONE, "To": ORG_NUMBER, "Body": "yes"}
    r = await client.post("/webhook/sms", data=form, headers=_twilio_headers(form, "/webhook/sms"))
    assert "open for approval" in r.text
    async with db.AsyncSessionLocal() as s:
        assert (await s.execute(db.select(QuoteModel))).scalar().status == "draft"


async def test_follow_up_goes_out_exactly_once(client, org_a, outbox):
    await _map_number(client, org_a["headers"], ORG_NUMBER)
    qid = await _draft(client, org_a, await _customer(client, org_a, phone=PHONE))
    await client.post(f"/quotes/{qid}/send", headers=org_a["headers"])
    cid = f"sms:{org_a['org_id']}:{PHONE}"
    outbox.clear()
    first = await asyncio.to_thread(tasks.send_follow_up.run, cid, qid)
    second = await asyncio.to_thread(tasks.send_follow_up.run, cid, qid)
    assert (first["status"], second["status"], len(outbox)) == ("sent", "skipped", 1)


async def test_voice_webhook_returns_xml(client):
    form = {"To": ORG_NUMBER}
    r = await client.post("/voice/welcome", data=form, headers=_twilio_headers(form, "/voice/welcome"))
    assert r.headers["content-type"].startswith("application/xml") and r.text.startswith("<?xml")


def test_photo_redirect_drops_credentials(monkeypatch):
    calls = []

    @contextlib.contextmanager
    def stream(method, url, auth=None, **kw):
        calls.append((url, auth))
        request = httpx.Request(method, url)
        if len(calls) == 1:
            yield httpx.Response(307, headers={"location": "https://mms.twiliocdn.com/a"}, request=request)
        else:
            yield httpx.Response(200, content=b"photo", request=request)

    monkeypatch.setattr(httpx, "stream", stream)
    path = tasks._download_photo("https://api.twilio.com/a")
    with open(path, "rb") as f:
        assert f.read() == b"photo"
    assert calls[0][1] is not None and calls[1][1] is None
    assert not is_allowed_twilio_media_redirect("https://169.254.169.254/x")
    assert not is_allowed_twilio_media_redirect("https://s3-external-1.amazonaws.com/other/x")


def test_phone_formats():
    assert normalize_phone("(555) 999-0000") == PHONE
    assert normalize_phone("1-555-999-0000") == PHONE
    assert normalize_phone("999-0000") is None
