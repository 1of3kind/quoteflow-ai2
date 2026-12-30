"""Background tasks for async image processing and quote generation.

Photo quotes are calculated by the authoritative pricing engine
(core.pricing_engine) with the organization's own settings and skill rates,
persisted with a full reproducibility snapshot, and usage-metered against
the org's subscription.
"""

import asyncio
import os
import logging
import secrets
import tempfile
from datetime import datetime, timedelta
from contextlib import asynccontextmanager
from typing import List, Optional

import httpx
from celery import Celery
from celery.exceptions import Retry

from core.image_analyzer import get_analyzer
from core.conversation_manager import ConversationManager, ConversationStage, get_response
from core.security import is_allowed_twilio_media_redirect, is_allowed_twilio_media_url
from services.quote_delivery import deliver, notify_owner, org_sms_number

logger = logging.getLogger("celery_tasks")

celery_app = Celery(
    "ezflow",
    broker=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
    backend=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_time_limit=300,
    beat_schedule={
        "daily-follow-ups": {
            "task": "workers.celery_tasks.daily_follow_ups",
            "schedule": 3600.0,
        },
    },
)

conversation_mgr = ConversationManager()

_COMPLEXITY_HOURS = {"simple": 3.0, "medium": 5.0, "complex": 8.0, "moderate": 5.0}
_DAMAGE_MULTIPLIER = {"minor": 1.0, "moderate": 1.25, "major": 1.5, "severe": 1.5, "none": 1.0}
_TRADE_SKILL_LEVEL = {
    "landscaping": ("General Labor", "junior"),
    "roofing": ("Tradesperson", "standard"),
    "plumbing": ("Tradesperson", "standard"),
    "electrical": ("Master Specialist", "master"),
    "autobody": ("Master Specialist", "master"),
}
_FALLBACK_RATE = {"junior": 25.0, "standard": 45.0, "master": 68.0}


@asynccontextmanager
async def _quote_session(existing=None):
    from core import database
    if existing is not None:
        yield existing
    else:
        async with database.AsyncSessionLocal() as session:
            yield session
            await session.commit()


async def _engine_quote_for_analysis(organization_id: str, trade: str, analysis,
                                     phone: Optional[str] = None,
                                     email: Optional[str] = None, session=None,
                                     customer=None) -> dict:
    """Build a PricingInput from the org's settings + skill rates and the
    image analysis, compute it with the authoritative engine, and persist
    the quote as a DRAFT. A photo gives a rough labor estimate and a
    suggested materials list, priced from the contractor's catalog when it has the
    item. The contractor checks both before a customer sees a price."""
    from core.database import (
        OrganizationModel, SkillRateModel, QuoteModel,
    )
    from core.pricing_engine import PricingInput, LaborLine, MaterialLine, compute
    from services.photo_jobs import photo_catalog, price_materials
    from sqlalchemy import select

    hours = _COMPLEXITY_HOURS.get((analysis.complexity or "medium").lower(), 5.0)
    hours *= _DAMAGE_MULTIPLIER.get((analysis.damage_level or "none").lower(), 1.0)
    if trade in ("landscaping", "roofing") and analysis.estimated_sqft:
        hours += min(float(analysis.estimated_sqft) / 1000.0, 8.0)

    skill_name, skill_level = _TRADE_SKILL_LEVEL.get(trade, ("Tradesperson", "standard"))
    settings = {}
    org = None

    async with _quote_session(session) as session:
        rate = _FALLBACK_RATE[skill_level]
        if organization_id:
            org = await session.get(OrganizationModel, organization_id)
            if org:
                settings = org.settings or {}
                skill = (await session.execute(
                    select(SkillRateModel).where(
                        SkillRateModel.organization_id == organization_id,
                        SkillRateModel.level == skill_level,
                        SkillRateModel.is_active.is_(True),
                    ).order_by(SkillRateModel.hourly_rate.desc()).limit(1))).scalar()
                if skill:
                    rate = skill.hourly_rate
                    skill_name = skill.name

        materials = price_materials(
            analysis.materials, await photo_catalog(session, organization_id)) if analysis.materials else []
        pricing_input = PricingInput(
            labor_lines=[LaborLine(
                skill_name=skill_name, skill_level=skill_level,
                workers=1, hours=round(hours, 2), hourly_rate=rate,
            )],
            material_lines=[MaterialLine(
                name=m["name"], unit_cost=m["unit_cost"], quantity=m["quantity"], unit=m["unit"],
            ) for m in materials],
            overhead_pct=settings.get("overhead_pct", 0.15),
            profit_margin_pct=settings.get("profit_margin_pct", 0.20),
            tax_rate=settings.get("tax_rate", 0.08),
            title=f"{trade.title()} service",
        )
        result = compute(pricing_input)
        customer = customer or await _find_or_create_customer(session, organization_id, phone, email)
        quote_id = f"Q-{trade[:3].upper()}-{secrets.token_hex(4).upper()}"
        valid_days = settings.get("valid_days", 14)
        quote = QuoteModel(
            quote_id=quote_id,
            organization_id=organization_id,
            trade=trade,
            org_customer_id=customer.id,
            customer_id=customer.id,
            title=pricing_input.title,
            line_items=[*result.labor_lines, *result.material_lines],
            subtotal=result.recommended_price,
            tax_rate=pricing_input.tax_rate,
            tax_amount=result.tax_amount,
            total=result.total_with_tax,
            breakdown={**result.as_dict(), "photo_analysis": {
                "confidence": analysis.confidence, "notes": analysis.notes,
                "materials_visible": analysis.materials_visible,
                "price_sources": {m["name"]: m["price_source"] for m in materials},
            }},
            engine_input=pricing_input.snapshot(),
            engine_result=result.as_dict(),
            valid_days=valid_days,
            expires_at=datetime.utcnow() + timedelta(days=valid_days),
            status="draft",
        )
        session.add(quote)

        from payments.billing import get_billing_service
        await get_billing_service().record_quote_usage(session, organization_id)
        await session.flush()

    return {"quote_id": quote_id, "total": result.total_with_tax,
            "materials": len(materials), "customer_name": customer.name}


async def _find_or_create_customer(session, organization_id: str,
                                   phone: Optional[str], email: Optional[str]):
    """Match an inbound contact to the org's customer list, else add them."""
    from core.database import OrgCustomerModel
    from services.quote_delivery import normalize_phone
    from sqlalchemy import select

    phone = normalize_phone(phone)
    rows = (await session.execute(select(OrgCustomerModel).where(
        OrgCustomerModel.organization_id == organization_id))).scalars().all()
    for c in rows:
        if phone and normalize_phone(c.phone) == phone:
            return c
        if email and (c.email or "").lower() == email.lower():
            return c
    customer = OrgCustomerModel(organization_id=organization_id, phone=phone, email=email,
                                name=f"New customer {phone or email or ''}".strip())
    session.add(customer)
    await session.flush()
    return customer


def _run(coro):
    """Run one task's async work in one event loop.

    Pooled database connections belong to the loop that opened them, so the
    pool is emptied before the loop closes and the next task starts clean.
    """
    from core import database

    async def main():
        try:
            return await coro
        finally:
            await database.engine.dispose()

    return asyncio.run(main())


def _download_photo(url: str) -> str:
    """Fetch one Twilio photo to a temp file. Credentials go only to
    api.twilio.com, never to the storage host it redirects to."""
    limit = 20 * 1024 * 1024
    if not is_allowed_twilio_media_url(url):
        raise ValueError("Unsupported media URL host")
    auth = (os.getenv("TWILIO_ACCOUNT_SID", ""), os.getenv("TWILIO_AUTH_TOKEN", ""))
    for _ in range(4):
        with httpx.stream("GET", url, auth=auth, timeout=30, follow_redirects=False) as resp:
            if resp.is_redirect:
                url = str(httpx.URL(url).join(resp.headers["location"]))
                if not is_allowed_twilio_media_redirect(url):
                    raise ValueError("Unsupported media redirect host")
                auth = None
                continue
            resp.raise_for_status()
            total = 0
            with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f:
                try:
                    for chunk in resp.iter_bytes():
                        total += len(chunk)
                        if total > limit:
                            raise ValueError("Image exceeds 20 MB limit")
                        f.write(chunk)
                except Exception:
                    os.unlink(f.name)
                    raise
            return f.name
    raise ValueError("Too many media redirects")


async def _draft_quote_from_photos(customer_id: str, photo_paths: List[str], trade: str,
                                   organization_id: str, session=None, defer_followthrough=False) -> dict:
    """Analyze photos, draft a quote, and hand it to the contractor."""
    from core import database
    from payments.billing import get_billing_service
    from services.photo_jobs import photo_catalog

    conv = await conversation_mgr.get(customer_id)
    phone = conv.customer_phone if conv else None
    email = conv.customer_email if conv else None
    who = phone or email or "A customer"

    async with _quote_session(session) as allowance_session:
        allowance = await get_billing_service().check_quote_allowance(allowance_session, organization_id)
        catalog = await photo_catalog(allowance_session, organization_id)

    problem = analysis = None
    if not photo_paths:
        problem = "The photos couldn't be read."
    elif not allowance["allowed"]:
        problem = "Your plan doesn't allow more quotes right now."
    else:
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        # Sample data is for development. Real customers never get made-up numbers.
        if not api_key and os.getenv("APP_ENV", "development") == "production":
            problem = "Photo analysis isn't set up."
        else:
            analysis = await get_analyzer(api_key, mock=not api_key).analyze_batch(
                photo_paths, trade, catalog=catalog)
            if analysis.confidence <= 0:
                problem = "The photos couldn't be read."

    if problem:
        async with database.AsyncSessionLocal() as session:
            await notify_owner(
                session, organization_id, f"New {trade} request from {who}",
                f"{who} sent photos for a {trade} job. {problem} "
                "Please contact them and create the quote yourself.")
        return {"status": "needs_contractor", "reason": problem, "customer_id": customer_id}

    draft = await _engine_quote_for_analysis(organization_id, trade, analysis, phone, email, session)
    if defer_followthrough:
        return {"status": "draft", **draft, "customer_id": customer_id,
                "organization_id": organization_id}
    await _draft_followthrough(customer_id, organization_id, trade, draft)
    return {"status": "draft", **draft, "customer_id": customer_id,
            "organization_id": organization_id}


async def _draft_followthrough(customer_id, organization_id, trade, draft):
    from core import database
    covers, check = (("labor and suggested materials", "Check the materials, prices and hours")
                     if draft.get("materials") else ("labor only", "Add materials, check the hours"))
    # The quote is saved. A failed alert must not trigger a retry and a duplicate.
    try:
        await conversation_mgr.set_quote_id(customer_id, draft["quote_id"])
        async with database.AsyncSessionLocal() as session:
            await notify_owner(
                session, organization_id, f"Draft {trade} quote ready to check",
                f"{draft['customer_name']} sent photos for a {trade} job. "
                f"Draft {draft['quote_id']} covers {covers} (${draft['total']:,.2f} with tax). "
                f"{check}, then send it from Quotes.")
    except Exception as e:
        logger.error("Draft %s saved but follow-through failed: %s", draft["quote_id"], e)


@celery_app.task(bind=True, max_retries=2)
def process_photos_and_quote(self, customer_id: str, photo_urls: List[str], trade: str,
                             organization_id: str):
    """Async task: download photos, analyze them, draft a quote for review."""
    photo_paths = []
    try:
        for url in photo_urls:
            try:
                photo_paths.append(_download_photo(url))
            except Exception as e:
                logger.warning("Failed to download %s: %s", url, e)
        if not photo_paths and self.request.retries < self.max_retries:
            raise self.retry(countdown=30)
        # Out of retries with no photos: the unreadable-photo path tells the owner.
        return _run(_draft_quote_from_photos(
            customer_id, photo_paths, trade, organization_id))
    except Retry:
        raise
    except Exception as e:
        logger.error("Quote generation failed: %s", e)
        if self.request.retries < self.max_retries:
            raise self.retry(countdown=60)
        return {"status": "failed", "error": str(e), "customer_id": customer_id}
    finally:
        for path in photo_paths:
            try:
                os.unlink(path)
            except OSError:
                pass


async def _follow_up(customer_id: str, quote_id: str) -> dict:
    from core import database
    from core.database import OrganizationModel, QuoteModel

    conv = await conversation_mgr.get(customer_id)
    if not conv or conv.stage != ConversationStage.QUOTE_SENT:
        return {"status": "skipped", "reason": "not waiting on a quote"}
    async with database.AsyncSessionLocal() as session:
        q = await session.get(QuoteModel, quote_id)
        if (q is None or q.organization_id != conv.organization_id or q.status != "sent"
                or (q.expires_at and q.expires_at < datetime.utcnow())):
            return {"status": "skipped", "reason": "quote no longer open"}
        org = await session.get(OrganizationModel, q.organization_id)
        number = await org_sms_number(session, q.organization_id)
        # One follow-up per sent quote. Moving on first means a crash skips a
        # reminder rather than texting the customer every hour.
        await conversation_mgr.update_stage(customer_id, ConversationStage.FOLLOW_UP)
        result = await deliver(conv.customer_phone if number else None, conv.customer_email,
                               f"Your quote from {org.name}",
                               get_response("follow_up", quote_id=quote_id),
                               from_number=number, sender_name=org.name)
    return {"status": "sent" if result["delivered"] else "not_delivered",
            "customer_id": customer_id, "quote_id": quote_id}


@celery_app.task
def send_follow_up(customer_id: str, quote_id: str):
    """Send the single follow-up for a quote the customer hasn't answered."""
    return _run(_follow_up(customer_id, quote_id))


@celery_app.task
def daily_follow_ups():
    """Queue follow-ups for quotes unanswered for 48 hours."""
    stale = _run(conversation_mgr.get_stale_conversations(hours=48))
    due = [c for c in stale if c.quote_id and c.stage == ConversationStage.QUOTE_SENT]
    for conv in due:
        send_follow_up.delay(conv.customer_id, conv.quote_id)
    return {"follow_ups_queued": len(due)}



async def _process_photo_job(job_id):
    from core import database
    from core.database import PhotoQuoteJobModel
    from services.email_media import download_email_photo
    from sqlalchemy import select

    paths = []
    try:
        async with database.AsyncSessionLocal() as session:
            # Lock through analysis and quote+usage persistence. A redelivery waits,
            # then sees quote_id; a crash rolls back both quote and job assignment.
            job = (await session.execute(select(PhotoQuoteJobModel).where(
                PhotoQuoteJobModel.id == job_id).with_for_update())).scalar_one_or_none()
            if not job or job.quote_id:
                return {"status": "skipped", "reason": "job missing or already drafted"}
            downloader = download_email_photo if job.source == "email" else _download_photo
            for value in job.photos:
                # Don't persist a partial analysis when one of a batch fails.
                paths.append(await asyncio.to_thread(downloader, value))
            result = await _draft_quote_from_photos(
                job.conversation_id, paths, job.trade, job.organization_id,
                session=session, defer_followthrough=True)
            if result["status"] == "draft":
                job.quote_id = result["quote_id"]
            await session.commit()
            customer_id, organization_id, trade = job.conversation_id, job.organization_id, job.trade
        if result["status"] == "draft":
            await _draft_followthrough(customer_id, organization_id, trade, result)
        return result
    finally:
        for path in paths:
            try:
                os.unlink(path)
            except OSError:
                pass


@celery_app.task(bind=True, max_retries=2)
def process_photo_job(self, job_id):
    try:
        return _run(_process_photo_job(job_id))
    except Exception:
        logger.exception("Photo job %s failed", job_id)
        if self.request.retries < self.max_retries:
            raise self.retry(countdown=60)
        _run(_photo_job_failed(job_id))
        return {"status": "needs_contractor", "job_id": job_id}


async def _photo_job_failed(job_id):
    from core import database
    from core.database import PhotoQuoteJobModel
    async with database.AsyncSessionLocal() as session:
        job = await session.get(PhotoQuoteJobModel, job_id)
        if job and not job.quote_id:
            job.closed_at = datetime.utcnow()
            await session.commit()
            await notify_owner(session, job.organization_id, "Photo request needs your help",
                "The photos couldn't be processed. Please contact the customer and create "
                "the quote yourself. No price has been sent.")
