"""Email-specific media ingestion. Never send Twilio credentials to email hosts."""
import base64
import binascii
import os
import tempfile
from urllib.parse import urlparse

import httpx

MAX_EMAIL_BYTES = 20 * 1024 * 1024
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


def email_media_url_allowed(url):
    parsed = urlparse(url)
    hosts = {h.strip().lower() for h in os.getenv(
        "EMAIL_MEDIA_ALLOWED_HOSTS", "").split(",") if h.strip()}
    return (parsed.scheme == "https" and parsed.hostname in hosts
            and not parsed.username and not parsed.password
            and parsed.port in (None, 443))


def download_email_photo(value):
    """Accept signed-webhook inline data, or explicitly trusted HTTPS hosts.

    Redirects must also be allowlisted; requests never carry provider credentials.
    """
    if value.startswith("data:"):
        header, encoded = value.split(",", 1)
        if header not in {f"data:{t};base64" for t in IMAGE_TYPES}:
            raise ValueError("Unsupported email image type")
        if len(encoded) > (MAX_EMAIL_BYTES * 4 // 3 + 4):
            raise ValueError("Email image exceeds 20 MB")
        try:
            content = base64.b64decode(encoded, validate=True)
        except binascii.Error as exc:
            raise ValueError("Invalid email image encoding") from exc
        return _write_image([content])
    url = value
    for _ in range(4):
        if not email_media_url_allowed(url):
            raise ValueError("Email media host is not allowlisted")
        with httpx.stream("GET", url, timeout=30, follow_redirects=False) as response:
            if response.is_redirect:
                url = str(httpx.URL(url).join(response.headers["location"]))
                continue
            response.raise_for_status()
            if response.headers.get("content-type", "").split(";")[0] not in IMAGE_TYPES:
                raise ValueError("Unsupported email image type")
            return _write_image(response.iter_bytes())
    raise ValueError("Too many email media redirects")


def _write_image(chunks):
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as handle:
        try:
            size = 0
            for chunk in chunks:
                size += len(chunk)
                if size > MAX_EMAIL_BYTES:
                    raise ValueError("Email image exceeds 20 MB")
                handle.write(chunk)
            if not size:
                raise ValueError("Empty email image")
        except Exception:
            os.unlink(handle.name)
            raise
    return handle.name
