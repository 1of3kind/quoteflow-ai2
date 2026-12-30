"""Photos added by the contractor in the app become a draft for their customer."""
import base64
import io
import os
from unittest import mock

import pytest
from PIL import Image

from api.routes import quotes_routes
from core import database as db
from core.auth import jwt_secret
from core.database import OrgCustomerModel, QuoteModel
from core.image_analyzer import VisionAnalyzer
from tests.conftest import make_customer
from tests.test_quote_delivery import _analysis


def photo(fmt="JPEG", mode="RGB"):
    buf = io.BytesIO()
    Image.new(mode, (40, 30)).save(buf, format=fmt)
    return f"data:image/{fmt.lower()};base64," + base64.b64encode(buf.getvalue()).decode()


@pytest.fixture(autouse=True)
def fresh_limiter(monkeypatch):
    monkeypatch.setattr(quotes_routes, "photo_rate_limiter",
                        quotes_routes.RateLimiter(max_requests=20, window_seconds=600))


@pytest.fixture
def analyzer(monkeypatch):
    fake = mock.Mock()
    fake.paths = []

    async def analyze(paths, trade, catalog=None):
        assert all(os.path.getsize(p) for p in paths)
        fake.paths = list(paths)
        fake.catalog = catalog
        analysis = _analysis(fake.confidence)
        analysis.materials = fake.materials
        return analysis

    fake.confidence = 0.8
    fake.materials = []
    fake.analyze_batch = mock.AsyncMock(side_effect=analyze)
    monkeypatch.setattr(quotes_routes, "get_analyzer", lambda *a, **k: fake)
    return fake


async def _post(client, org, customer, **over):
    return await client.post("/quotes/photos", headers=org["headers"], json={
        "org_customer_id": customer, "trade": "roofing", "photos": [photo()], **over})


async def _quotes():
    async with db.AsyncSessionLocal() as s:
        return (await s.execute(db.select(QuoteModel))).scalars().all()


async def test_photos_become_a_draft_for_the_chosen_customer(client, org_a, analyzer):
    cust = await make_customer(client, org_a["headers"], "Pat")
    r = await _post(client, org_a, cust, photos=[photo(), photo("PNG", "RGBA")])
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["status"], body["customer_id"], body["customer_name"]) == ("draft", cust, "Pat")
    assert body["photo_analysis"]["notes"] == "Missing shingles"
    assert len(analyzer.paths) == 2 and not any(os.path.exists(p) for p in analyzer.paths)
    quotes = await _quotes()
    assert len(quotes) == 1 and quotes[0].created_by
    async with db.AsyncSessionLocal() as s:
        assert len((await s.execute(db.select(OrgCustomerModel))).scalars().all()) == 1
        sub = (await s.execute(db.select(db.SubscriptionModel))).scalars().one()
        assert sub.quotes_used_this_period == 1


async def test_unreadable_photos_make_no_quote(client, org_a, analyzer):
    analyzer.confidence = 0
    cust = await make_customer(client, org_a["headers"], "Pat")
    r = await _post(client, org_a, cust)
    assert r.status_code == 502 and "couldn't be read" in r.text
    assert await _quotes() == []
    assert not any(os.path.exists(p) for p in analyzer.paths)


async def test_rejects_other_orgs_customer_urls_and_too_many(client, org_a, org_b, analyzer):
    theirs = await make_customer(client, org_b["headers"], "Theirs")
    mine = await make_customer(client, org_a["headers"], "Mine")
    assert (await _post(client, org_a, theirs)).status_code == 404
    assert (await _post(client, org_a, mine, photos=["https://example.com/a.jpg"])).status_code == 422
    assert (await _post(client, org_a, mine, photos=["data:image/svg+xml;base64,AA=="])).status_code == 422
    assert (await _post(client, org_a, mine, photos=[photo()] * 6)).status_code == 422
    assert (await _post(client, org_a, mine, photos=[])).status_code == 422
    assert (await client.post("/quotes/photos", json={})).status_code in (401, 403)
    analyzer.analyze_batch.assert_not_awaited()


async def test_quota_and_rate_limit_stop_paid_calls(client, org_a, analyzer, monkeypatch):
    cust = await make_customer(client, org_a["headers"], "Pat")
    monkeypatch.setattr(quotes_routes, "photo_rate_limiter",
                        quotes_routes.RateLimiter(max_requests=1, window_seconds=600))
    assert (await _post(client, org_a, cust)).status_code == 201
    assert (await _post(client, org_a, cust)).status_code == 429
    async with db.AsyncSessionLocal() as s:
        sub = (await s.execute(db.select(db.SubscriptionModel))).scalars().first()
        sub.quotes_used_this_period = 10 ** 6
        await s.commit()
    assert (await _post(client, org_a, cust)).status_code == 402
    assert analyzer.analyze_batch.await_count == 1


async def test_production_without_a_key_never_uses_sample_data(client, org_a, analyzer, monkeypatch):
    cust = await make_customer(client, org_a["headers"], "Pat")
    monkeypatch.setattr("core.auth.JWT_SECRET", jwt_secret())  # keep the login valid
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert (await _post(client, org_a, cust)).status_code == 503
    assert await _quotes() == []


def test_transparent_png_can_be_sent_to_the_ai(tmp_path):
    path = tmp_path / "p.png"
    Image.new("RGBA", (40, 30)).save(path)
    assert VisionAnalyzer("k")._encode_image(str(path))
