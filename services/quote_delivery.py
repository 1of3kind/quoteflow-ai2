"""Gets quotes to customers and photo requests to the contractor.

Customer messages carry only the price and an approval link. Labor rates,
overhead and margin belong to the contractor and never leave the account.
"""

import asyncio
import logging
import re
from typing import Optional

from sqlalchemy import select

from core.conversation_manager import ConversationManager, ConversationStage
from core.database import (
    OrganizationChannelModel, OrganizationModel, OrgCustomerModel, QuoteModel, UserModel,
)
from services.notification_service import Notification, NotificationService

logger = logging.getLogger("quote_delivery")


def normalize_phone(raw: Optional[str]) -> Optional[str]:
    """E.164, reading bare 10-digit numbers as US/Canada. None if unusable."""
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if raw.strip().startswith("+"):
        return f"+{digits}" if 8 <= len(digits) <= 15 else None
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return None


async def org_sms_number(session, organization_id: str) -> Optional[str]:
    """The organization's own number, so replies route back to it."""
    return await session.scalar(
        select(OrganizationChannelModel.channel_value).where(
            OrganizationChannelModel.organization_id == organization_id,
            OrganizationChannelModel.provider == "sms",
            OrganizationChannelModel.active.is_(True),
        ).order_by(OrganizationChannelModel.created_at).limit(1))


async def deliver(phone: Optional[str], email: Optional[str], subject: str, body: str,
                  from_number: Optional[str] = None,
                  sender_name: Optional[str] = None) -> dict:
    """Try each available channel; report what the provider really accepted."""
    notifier = NotificationService()
    out = {"sms": False, "email": False}
    for channel, target in (("sms", phone), ("email", email)):
        if not target:
            continue
        try:
            result = await notifier.send(Notification(
                channel=channel, to_phone=phone, to_email=email, subject=subject,
                body=body, from_number=from_number, sender_name=sender_name))
            value = result.get(channel)
            out[channel] = bool(value.get("sid")) if isinstance(value, dict) else bool(value)
        except Exception as e:
            logger.error("%s delivery failed: %s", channel, e)
    out["delivered"] = out["sms"] or out["email"]
    return out


async def deliver_quote(session, q: QuoteModel, approval_url: str) -> dict:
    """Send a quote the contractor has approved to its customer."""
    org = await session.get(OrganizationModel, q.organization_id)
    customer = await session.get(OrgCustomerModel, q.org_customer_id) if q.org_customer_id else None
    if not org or not customer:
        return {"sms": False, "email": False, "delivered": False}

    phone = normalize_phone(customer.phone)
    number = await org_sms_number(session, org.id)
    body = (f"{org.name}: your quote for {q.title} is ${q.total:,.2f} including tax.\n"
            f"View and approve: {approval_url}")
    if number and phone:
        body += "\nOr reply ACCEPT to approve."

    # Attach the quote first: a fast ACCEPT reply must find it.
    if number and phone:
        conversations = ConversationManager()
        conversation_id = f"sms:{org.id}:{phone}"
        await conversations.get_or_create(customer_id=conversation_id, phone=phone,
                                          organization_id=org.id)
        await conversations.set_quote_id(conversation_id, q.quote_id)
        await conversations.update_stage(conversation_id, ConversationStage.QUOTE_SENT)

    # Only text from a number this organization owns; replies go to its owner.
    return await deliver(phone if number else None, customer.email,
                         f"Your quote from {org.name}", body,
                         from_number=number, sender_name=org.name)


async def notify_owner(session, organization_id: str, subject: str, body: str) -> dict:
    """Tell the contractor something needs them (email, then text if set)."""
    org = await session.get(OrganizationModel, organization_id)
    info = (org.business_info or {}) if org else {}
    owner_email = await session.scalar(
        select(UserModel.email).where(
            UserModel.organization_id == organization_id,
            UserModel.role == "OWNER", UserModel.is_active.is_(True)).limit(1))
    number = await org_sms_number(session, organization_id)
    return await deliver(normalize_phone(info.get("phone")) if number else None,
                         owner_email or info.get("email"), subject, body, from_number=number)
