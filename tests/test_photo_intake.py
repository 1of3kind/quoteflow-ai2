"""Photo intake regressions: providers mocked, persistence and worker real."""
import asyncio
import contextlib
import os
import tempfile
from unittest import mock

import httpx
import pytest
import pytest_asyncio

from api.main import app
from core import database as db
from core.conversation_manager import ConversationManager
from core.database import QuoteModel
from services.email_processor import EmailProcessor
from services.sms_handler import SMSHandler
from tests.test_quote_delivery import _analysis, outbox  # noqa: F401
from tests.test_review_fixes import _map_number, _twilio_headers
import workers.celery_tasks as tasks
from services.photo_jobs import add_job_photos
from services.email_media import download_email_photo, email_media_url_allowed


@pytest_asyncio.fixture(autouse=True)
async def photo_database(test_db):
    """Opt-in Postgres run exercises real row locks, not SQLite's no-op locks."""
    url = os.getenv("PHOTO_TEST_POSTGRES_URL")
    if url:
        await db.engine.dispose()
        db.set_database_url(url)
        async with db.engine.begin() as connection:
            await connection.run_sync(db.Base.metadata.drop_all)
        await db.init_db()
    yield
    if url:
        await db.engine.dispose()
        db.set_database_url("sqlite+aiosqlite:///:memory:")


@pytest.fixture(autouse=True)
def handlers(monkeypatch):
    app.state.conversations = ConversationManager()
    app.state.email = EmailProcessor()
    app.state.sms = SMSHandler()
    from services.voice_handler import VoiceHandler
    app.state.voice = VoiceHandler()
    monkeypatch.setenv("EMAIL_WEBHOOK_SECRET", "intake-test-secret")
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://test")


async def test_email_attachment_reaches_draft(client, org_a, outbox):
    await _map_number(client, org_a["headers"], "jobs@example.test", provider="email")
    queued = []
    with mock.patch("api.main.process_photo_job.apply_async",
                    side_effect=lambda **kw: queued.append(kw)):
        response = await client.post("/webhook/email", data={
            "from": "Ann Customer <ANN@example.test>",
            "to": "Jobs <jobs@example.test>",
            "subject": "Roofing repair", "text": "Missing shingles",
        }, files={"attachment1": ("roof.jpg", b"image-fixture", "image/jpeg")},
            headers={"X-EZFlow-Webhook-Secret": "intake-test-secret"})
    assert response.status_code == 200, response.text
    assert len(queued) == 1
    assert queued[0]["countdown"] == 60
    result, analyzer = await _run_job(queued[0]["args"][0])
    assert result["status"] == "draft"
    assert analyzer.analyze_batch.await_count == 1
    async with db.AsyncSessionLocal() as session:
        quotes = (await session.execute(db.select(QuoteModel))).scalars().all()
        assert len(quotes) == 1 and quotes[0].status == "draft"
        customer = await session.get(db.OrgCustomerModel, quotes[0].org_customer_id)
        assert customer.email == "ann@example.test"
    assert not any(m[1] == "ann@example.test" and "$" in m[2] for m in outbox)


async def _job(org, phone="+15559990000"):
    cid = f"sms:{org['org_id']}:{phone}"
    await ConversationManager().get_or_create(
        customer_id=cid, phone=phone, organization_id=org["org_id"])
    job_id, _ = await add_job_photos(cid, org["org_id"], "roofing",
                                    ["https://api.twilio.com/one"], "sms")
    return cid, job_id


async def test_late_photos_preserve_contractor_edits_and_usage(client, org_a, outbox):
    cid, job_id = await _job(org_a)
    with mock.patch.object(tasks, "_download_photo", return_value="/tmp/intake-fixture.jpg"):
        first, _ = await _run_job(job_id)
    async with db.AsyncSessionLocal() as session:
        quote = await session.get(QuoteModel, first["quote_id"])
        quote.notes = "Contractor checked this."
        quote.total = 1234.56
        await session.commit()
    same, existing = await add_job_photos(cid, org_a["org_id"], "roofing",
        ["https://api.twilio.com/two"], "sms")
    assert (same, existing) == (job_id, first["quote_id"])
    again, analyzer = await _run_job(job_id)
    assert again["status"] == "skipped" and not analyzer.analyze_batch.called
    async with db.AsyncSessionLocal() as session:
        quotes = (await session.execute(db.select(QuoteModel))).scalars().all()
        assert len(quotes) == 1
        assert (quotes[0].total, quotes[0].notes) == (1234.56, "Contractor checked this.")
        usage = (await session.execute(db.select(db.SubscriptionModel))).scalar_one()
        assert usage.quotes_used_this_period == 1
        quotes[0].status = "sent"
        await session.commit()
    new_job, existing = await add_job_photos(cid, org_a["org_id"], "roofing",
        ["https://api.twilio.com/new-job"], "sms")
    assert new_job != job_id and existing is None
    async with db.AsyncSessionLocal() as session:
        job = await session.get(db.PhotoQuoteJobModel, new_job)
        assert job.photos == ["https://api.twilio.com/new-job"]


async def test_email_auth_and_unmapped_recipient_have_no_side_effects(client, org_a):
    with mock.patch("api.main.process_photo_job.apply_async") as queue:
        rejected = await client.post("/webhook/email", json={"from": "a@example.test"})
        assert rejected.status_code == 403
        ignored = await client.post("/webhook/email", json={
            "from": "a@example.test", "to": "not-mapped@example.test"},
            headers={"X-EZFlow-Webhook-Secret": "intake-test-secret"})
        assert ignored.json()["status"] == "ignored"
        queue.assert_not_called()
    async with db.AsyncSessionLocal() as session:
        assert not (await session.execute(db.select(db.ConversationModel))).scalars().all()
        assert not (await session.execute(db.select(db.PhotoQuoteJobModel))).scalars().all()


async def test_json_email_photo_uses_email_downloader(client, org_a, outbox, monkeypatch):
    await _map_number(client, org_a["headers"], "jobs@example.test", provider="email")
    monkeypatch.setenv("EMAIL_MEDIA_ALLOWED_HOSTS", "photos.example.test")
    queued = []
    with mock.patch("api.main.process_photo_job.apply_async",
                    side_effect=lambda **kw: queued.append(kw)):
        response = await client.post("/webhook/email", json={
            "from": "ann@example.test", "to": "jobs@example.test",
            "subject": "Roofing repair", "attachments": 1,
            "attachment1_url": "https://photos.example.test/roof.jpg",
            "attachment1_type": "image/jpeg"},
            headers={"X-EZFlow-Webhook-Secret": "intake-test-secret"})
    assert response.status_code == 200 and queued
    with mock.patch("services.email_media.download_email_photo",
                    return_value="/tmp/intake-fixture.jpg") as email_download, \
         mock.patch.object(tasks, "_download_photo") as twilio_download:
        result, _ = await _run_job(queued[0]["args"][0])
    assert result["status"] == "draft"
    email_download.assert_called_once_with("https://photos.example.test/roof.jpg")
    twilio_download.assert_not_called()


async def test_sms_trade_and_photo_together_are_not_dropped(client, org_a):
    await _map_number(client, org_a["headers"], "+15554440000")
    form = {"From": "+15559990000", "To": "+15554440000", "Body": "roofing",
            "NumMedia": "1", "MediaUrl0": "https://api.twilio.com/one"}
    with mock.patch("api.main.process_photo_job.apply_async") as queue:
        response = await client.post("/webhook/sms", data=form,
            headers=_twilio_headers(form, "/webhook/sms"))
    assert response.status_code == 200
    queue.assert_called_once()


async def test_late_photo_alerts_owner_not_customer(client, org_a, outbox):
    cid, job_id = await _job(org_a)
    with mock.patch.object(tasks, "_download_photo", return_value="/tmp/intake-fixture.jpg"):
        first, _ = await _run_job(job_id)
    outbox.clear()
    with mock.patch("api.main.process_photo_job.apply_async"):
        from api.main import _queue_photo_job
        await _queue_photo_job(cid, org_a["org_id"], "roofing",
                               ["https://api.twilio.com/late"], "sms")
    assert any(first["quote_id"] in m[2] and m[1] == org_a["email"] for m in outbox)
    assert not any(m[1] == "+15559990000" for m in outbox)


async def test_email_image_limit_is_rejected_before_queue(client, org_a, monkeypatch):
    import services.email_processor as processor
    monkeypatch.setattr(processor, "MAX_EMAIL_BYTES", 4)
    await _map_number(client, org_a["headers"], "jobs@example.test", provider="email")
    with mock.patch("api.main.process_photo_job.apply_async") as queue:
        response = await client.post("/webhook/email", data={
            "from": "a@example.test", "to": "jobs@example.test", "subject": "roofing"},
            files={"attachment1": ("a.jpg", b"12345", "image/jpeg")},
            headers={"X-EZFlow-Webhook-Secret": "intake-test-secret"})
    assert response.status_code == 413
    queue.assert_not_called()


async def test_orgs_do_not_share_a_photo_job(client, org_a, org_b):
    _, a = await _job(org_a)
    _, b = await _job(org_b)
    assert a != b


def test_email_download_allowlist_redirects_and_no_credentials(monkeypatch):
    monkeypatch.setenv("EMAIL_MEDIA_ALLOWED_HOSTS", "photos.example.test,cdn.example.test")
    calls = []

    @contextlib.contextmanager
    def stream(method, url, **kwargs):
        calls.append((url, kwargs))
        request = httpx.Request(method, url)
        if len(calls) == 1:
            yield httpx.Response(302, headers={"location": "https://cdn.example.test/a"},
                                 request=request)
        else:
            yield httpx.Response(200, content=b"image", headers={"content-type": "image/jpeg"},
                                 request=request)

    with mock.patch.object(httpx, "stream", stream):
        path = download_email_photo("https://photos.example.test/a")
    try:
        assert open(path, "rb").read() == b"image"
    finally:
        os.unlink(path)
    assert not any("auth" in kwargs or "headers" in kwargs for _, kwargs in calls)
    for url in ["http://photos.example.test/a", "https://127.0.0.1/a",
                "https://169.254.169.254/latest", "https://photos.example.test.evil/a",
                "https://user:pass@photos.example.test/a", "file:///etc/passwd"]:
        assert not email_media_url_allowed(url)
    monkeypatch.delenv("EMAIL_MEDIA_ALLOWED_HOSTS")
    with pytest.raises(ValueError, match="allowlisted"):
        download_email_photo("https://photos.example.test/a")


async def test_transaction_rolls_back_quote_usage_and_job_together(client, org_a, outbox):
    _, job_id = await _job(org_a)
    analyzer = mock.Mock(analyze_batch=mock.AsyncMock(return_value=_analysis(0.9)))
    from sqlalchemy.ext.asyncio import AsyncSession
    original = AsyncSession.commit

    async def fail_job_commit(session):
        if any(isinstance(row, db.PhotoQuoteJobModel) and row.quote_id for row in session.dirty):
            raise RuntimeError("simulated commit failure")
        return await original(session)

    with mock.patch.object(tasks, "_download_photo", return_value="/tmp/intake-fixture.jpg"), \
         mock.patch.object(tasks, "get_analyzer", return_value=analyzer), \
         mock.patch.object(AsyncSession, "commit", fail_job_commit):
        with pytest.raises(RuntimeError, match="simulated"):
            await tasks._process_photo_job(job_id)
    async with db.AsyncSessionLocal() as session:
        assert not (await session.execute(db.select(QuoteModel))).scalars().all()
        assert (await session.get(db.PhotoQuoteJobModel, job_id)).quote_id is None
        sub = (await session.execute(db.select(db.SubscriptionModel))).scalar_one()
        assert sub.quotes_used_this_period == 0
    with mock.patch.object(tasks, "_download_photo", return_value="/tmp/intake-fixture.jpg"):
        recovered, _ = await _run_job(job_id)
    assert recovered["status"] == "draft"


async def test_concurrent_postgres_messages_and_workers(client, org_a, outbox):
    if db.engine.dialect.name != "postgresql":
        pytest.skip("Run with PHOTO_TEST_POSTGRES_URL for real database row locks")
    cid, job_id = await _job(org_a)
    jobs = await asyncio.gather(*[
        add_job_photos(cid, org_a["org_id"], "roofing", [f"https://api.twilio.com/{i}"], "sms")
        for i in range(4)
    ])
    assert {job for job, _ in jobs} == {job_id}

    async def analyze(*args, **kwargs):
        await asyncio.sleep(0.1)
        return _analysis(0.9)

    def download(*args):
        handle = tempfile.NamedTemporaryFile(delete=False)
        handle.close()
        return handle.name

    analyzer = mock.Mock(analyze_batch=mock.AsyncMock(side_effect=analyze))
    with mock.patch.object(tasks, "get_analyzer", return_value=analyzer), \
         mock.patch.object(tasks, "_download_photo", side_effect=download):
        results = await asyncio.gather(tasks._process_photo_job(job_id),
                                       tasks._process_photo_job(job_id))
    assert sorted(r["status"] for r in results) == ["draft", "skipped"]
    assert analyzer.analyze_batch.await_count == 1
    assert len(analyzer.analyze_batch.call_args.args[0]) == 5
    async with db.AsyncSessionLocal() as session:
        assert len((await session.execute(db.select(QuoteModel))).scalars().all()) == 1
        assert (await session.execute(db.select(db.SubscriptionModel))).scalar_one().quotes_used_this_period == 1
async def _run_job(job_id):
    # Webhook fixture connections belong to this loop; a real worker starts
    # separately with a fresh pool.
    await db.engine.dispose()
    analyzer = mock.Mock()
    analyzer.analyze_batch = mock.AsyncMock(return_value=_analysis(0.9))
    with mock.patch.object(tasks, "get_analyzer", return_value=analyzer):
        result = await asyncio.to_thread(tasks.process_photo_job.run, job_id)
    return result, analyzer


async def test_split_texts_one_draft_and_duplicate_task_is_safe(client, org_a, outbox):
    number, phone = "+15554440000", "+15559990000"
    await _map_number(client, org_a["headers"], number)
    queued = []
    with mock.patch("api.main.process_photo_job.apply_async",
                    side_effect=lambda **kw: queued.append(kw)):
        for body, url in [("roofing", None), ("", "one"), ("", "two")]:
            form = {"From": phone, "To": number, "Body": body}
            if url:
                form.update(NumMedia="1", MediaUrl0=f"https://api.twilio.com/{url}")
            response = await client.post("/webhook/sms", data=form,
                headers=_twilio_headers(form, "/webhook/sms"))
            assert response.status_code == 200
    assert len(queued) == 2
    assert queued[0]["args"] == queued[1]["args"]
    job_id = queued[0]["args"][0]
    with mock.patch.object(tasks, "_download_photo", return_value="/tmp/intake-fixture.jpg"):
        first, analyzer = await _run_job(job_id)
        second, _ = await _run_job(job_id)
    assert first["status"] == "draft" and second["status"] == "skipped"
    assert len(analyzer.analyze_batch.call_args.args[0]) == 2
    async with db.AsyncSessionLocal() as session:
        quotes = (await session.execute(db.select(QuoteModel))).scalars().all()
        assert len(quotes) == 1 and quotes[0].status == "draft"


async def test_failed_job_does_not_swallow_later_photos(client, org_a, outbox):
    cid, job_id = await _job(org_a)
    await tasks._photo_job_failed(job_id)
    fresh, existing = await add_job_photos(
        cid, org_a["org_id"], "roofing", ["https://api.twilio.com/two"], "sms")
    assert fresh != job_id and existing is None
    async with db.AsyncSessionLocal() as session:
        job = await session.get(db.PhotoQuoteJobModel, fresh)
        assert job.photos == ["https://api.twilio.com/two"]


async def test_old_unsent_draft_does_not_swallow_a_new_job(client, org_a, outbox):
    from datetime import timedelta
    cid, job_id = await _job(org_a)
    with mock.patch.object(tasks, "_download_photo", return_value="/tmp/intake-fixture.jpg"):
        assert (await _run_job(job_id))[0]["status"] == "draft"
    async with db.AsyncSessionLocal() as session:
        job = await session.get(db.PhotoQuoteJobModel, job_id)
        job.created_at -= timedelta(hours=25)
        await session.commit()
    fresh, existing = await add_job_photos(
        cid, org_a["org_id"], "roofing", ["https://api.twilio.com/two"], "sms")
    assert fresh != job_id and existing is None


async def test_too_many_photos_alerts_owner(client, org_a, outbox):
    from fastapi import HTTPException
    from api.main import _queue_photo_job
    cid, _ = await _job(org_a)
    with pytest.raises(HTTPException):
        await _queue_photo_job(cid, org_a["org_id"], "roofing",
                               [f"https://api.twilio.com/x{i}" for i in range(10)], "sms")
    assert any("more photos than one quote" in m[2] for m in outbox)
