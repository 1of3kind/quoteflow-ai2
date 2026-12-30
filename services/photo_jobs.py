"""Durable photo batches. One contact's unsent job owns at most one draft.

The database row lock, not Celery task identity, serializes duplicate deliveries.
Provider payloads live in the database; the broker carries only the job ID.
"""
from datetime import datetime, timedelta
import uuid

from sqlalchemy import select

from core import database as db
from core.database import (
    CatalogItemModel, ConversationModel, PhotoQuoteJobModel, QuoteModel, SupplierModel,
)

PHOTO_BATCH_SECONDS = 60
MAX_JOB_PHOTOS = 10
MAX_CATALOG_ITEMS = 200  # keeps the AI request small
JOB_WINDOW = timedelta(hours=24)  # photos after this are a new job
MAX_JOB_PAYLOAD = 28 * 1024 * 1024  # up to 20 MB of base64-encoded email images


async def photo_catalog(session, organization_id) -> list[dict]:
    """The contractor's own materials, cheapest first when a name repeats."""
    rows = (await session.execute(select(CatalogItemModel).join(
        SupplierModel, SupplierModel.id == CatalogItemModel.supplier_id).where(
        CatalogItemModel.organization_id == organization_id,
        CatalogItemModel.is_active.is_(True), SupplierModel.is_active.is_(True),
    ).order_by(CatalogItemModel.name, CatalogItemModel.unit_price)
        .limit(MAX_CATALOG_ITEMS))).scalars().all()
    return [{"name": i.name, "unit": i.unit, "unit_price": i.unit_price} for i in rows]


def price_materials(materials: list[dict], catalog: list[dict]) -> list[dict]:
    """Use the contractor's price where the catalog has the item. Any other
    price is the AI's estimate, and is marked so the contractor checks it."""
    own = {}
    for item in catalog:
        own.setdefault(item["name"].strip().lower(), item)
    priced = []
    for m in materials:
        item = own.get(m["name"].strip().lower())
        priced.append({**m, "name": item["name"], "unit": item["unit"],
                       "unit_cost": item["unit_price"], "price_source": "catalog"}
                      if item else {**m, "price_source": "estimate"})
    return priced


async def add_job_photos(customer_id, organization_id, trade, photos, source):
    """Persist photos and return the active job ID. Caller queues it after commit."""
    async with db.AsyncSessionLocal() as session:
        # Stable parent row serializes simultaneous messages, including first batch.
        conv = (await session.execute(select(ConversationModel).where(
            ConversationModel.id == customer_id,
            ConversationModel.organization_id == organization_id,
        ).with_for_update())).scalar_one()
        job = (await session.execute(select(PhotoQuoteJobModel).where(
            PhotoQuoteJobModel.conversation_id == customer_id
        ).order_by(PhotoQuoteJobModel.created_at.desc()).limit(1)
            .with_for_update())).scalar_one_or_none()
        if job and (job.closed_at or datetime.utcnow() - job.created_at > JOB_WINDOW):
            job = None  # a failed or old job must not swallow a new request
        if job and job.quote_id:
            quote = await session.get(QuoteModel, job.quote_id)
            if not quote or quote.status != "draft":
                job = None  # a sent/closed quote is a different job
        if job is None:
            job = PhotoQuoteJobModel(
                id=str(uuid.uuid4()), conversation_id=customer_id,
                organization_id=organization_id, trade=trade, source=source,
                photos=[], created_at=datetime.utcnow())
            session.add(job)
        if job.source != source:
            raise ValueError("Photo source does not match job")
        merged = list(dict.fromkeys([*(job.photos or []), *photos]))
        if len(merged) > MAX_JOB_PHOTOS or sum(map(len, merged)) > MAX_JOB_PAYLOAD:
            raise ValueError("A job supports up to 10 photos and 20 MB of email images")
        changed = merged != job.photos
        job.photos = merged
        conv.last_activity = datetime.utcnow()
        if not job.quote_id:
            conv.stage = "photo_received"
        await session.commit()
        return job.id, job.quote_id if changed else None
