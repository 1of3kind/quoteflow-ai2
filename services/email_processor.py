"""Email handler for receiving photos and sending quotes via SendGrid."""

import html
import base64
import json
from email.utils import parseaddr
from fastapi import HTTPException
from starlette.datastructures import UploadFile
from services.email_media import MAX_EMAIL_BYTES, IMAGE_TYPES
import os
import logging
import re
from typing import List, Optional
from dataclasses import dataclass
from datetime import datetime

import httpx

logger = logging.getLogger("email_processor")


@dataclass
class EmailMessage:
    from_email: str
    to_email: str
    subject: str
    body_text: str
    body_html: Optional[str]
    attachments: List[dict]
    received_at: str


class EmailProcessor:
    """Processes incoming emails with photo attachments."""

    def __init__(self):
        self.sendgrid_key = os.getenv("SENDGRID_API_KEY", "")
        self.webhook_secret = os.getenv("EMAIL_WEBHOOK_SECRET", "")

    async def read_inbound(self, request):
        """Accept SendGrid multipart files and the existing JSON URL adapter."""
        # Bound the whole request before the multipart parser spools uploads.
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 28 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="Email request exceeds 28 MB")
        request._body = bytes(raw)
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            form = await request.form(max_files=10, max_fields=100)
            payload = {key: value for key, value in form.items() if not isinstance(value, UploadFile)}
            attachments, total = [], 0
            try:
                for _, upload in form.multi_items():
                    if not isinstance(upload, UploadFile):
                        continue
                    if upload.content_type not in IMAGE_TYPES:
                        continue
                    content = await upload.read(MAX_EMAIL_BYTES + 1)
                    total += len(content)
                    if total > MAX_EMAIL_BYTES:
                        raise HTTPException(status_code=413, detail="Email images exceed 20 MB")
                    if content:
                        attachments.append({"content_type": upload.content_type,
                            "url": f"data:{upload.content_type};base64," +
                                   base64.b64encode(content).decode("ascii")})
            finally:
                await form.close()
            payload["attachments"] = 0
            payload["_images"] = attachments
            return payload
        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError()
            payload.pop("_images", None)
            return payload
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail="Expected email JSON object") from exc

    def parse_inbound(self, payload: dict) -> EmailMessage:
        headers = payload.get("headers", "")
        from_match = re.search(r'From: (.+)', headers)
        to_match = re.search(r'To: (.+)', headers)

        attachments = list(payload.get("_images", []))
        try:
            count = int(payload.get("attachments", 0))
            if not 0 <= count <= 10:
                raise ValueError()
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="Expected 0 to 10 attachments") from exc
        for i in range(count if not attachments else 0):
            att = {
                "filename": payload.get(f"attachment{i+1}", f"attachment_{i+1}"),
                "url": payload.get(f"attachment{i+1}_url", ""),
                "content_type": payload.get(f"attachment{i+1}_type", "application/octet-stream"),
            }
            attachments.append(att)

        return EmailMessage(
            from_email=parseaddr(from_match.group(1) if from_match else payload.get("from", ""))[1].lower(),
            to_email=parseaddr(to_match.group(1) if to_match else payload.get("to", ""))[1].lower(),
            subject=payload.get("subject", ""),
            body_text=payload.get("text", ""),
            body_html=payload.get("html", None),
            attachments=attachments,
            received_at=datetime.utcnow().isoformat(),
        )

    async def send_quote_email(self, to: str, subject: str, quote_text: str, quote_id: str,
                               sender_name: Optional[str] = None) -> bool:
        if not self.sendgrid_key:
            logger.warning("No SendGrid API key configured")
            return False

        url = "https://api.sendgrid.com/v3/mail/send"
        headers = {
            "Authorization": f"Bearer {self.sendgrid_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "personalizations": [{"to": [{"email": to}]}],
            "from": {"email": os.getenv("EMAIL_FROM", "no-reply@ezflow.local"),
                     "name": sender_name or os.getenv("BUSINESS_NAME", "E-ZFlow")},
            "subject": subject,
            "content": [
                {"type": "text/plain", "value": quote_text},
                {"type": "text/html", "value": "<p>" + re.sub(
                    r"(https?://[^\s<]+)", r'<a href="\1">\1</a>',
                    html.escape(quote_text)).replace("\n", "<br>") + "</p>"},
            ],
        }
        async with httpx.AsyncClient() as client:
            resp = await client.post(url, headers=headers, json=payload)
            return resp.status_code == 202
