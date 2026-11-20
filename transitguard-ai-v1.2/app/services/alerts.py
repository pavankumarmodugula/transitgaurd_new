"""Outbound alert channels via AWS SNS: mobile push (free up to 1M/month) and SMS (UK ~£0.04 each, fallback only).

With SNS_ENABLED=false (the default for local runs) nothing leaves the server: each push/SMS is recorded as
"simulated" with the exact text that would have been sent, so the SOS flow can be demonstrated end to end.
Simulation-mode incidents never send real messages either.
"""
from __future__ import annotations

import json
import logging
import re
from functools import lru_cache

from ..config import get_settings

log = logging.getLogger("transitguard.alerts")
settings = get_settings()


def normalise_uk_phone(phone: str | None) -> str | None:
    """Return E.164 (+44…) or None. Accepts 07…, 01…, 02…, +44…, 0044…"""
    if not phone:
        return None
    p = re.sub(r"[^\d+]", "", phone)
    if p.startswith("00"):
        p = "+" + p[2:]
    if p.startswith("0") and len(p) in (10, 11):
        p = "+44" + p[1:]
    return p if re.fullmatch(r"\+\d{10,15}", p) else None


@lru_cache
def _sns():
    import boto3
    kw = {"region_name": settings.sns_region}
    if settings.aws_access_key_id:
        kw.update(aws_access_key_id=settings.aws_access_key_id, aws_secret_access_key=settings.aws_secret_access_key)
    return boto3.client("sns", **kw)


def send_sms(phone: str | None, text: str, *, simulate: bool = False) -> tuple[str, str]:
    """Returns (status, detail): sent | simulated | skipped | failed."""
    number = normalise_uk_phone(phone)
    if not number:
        return "skipped", "no valid mobile number on the user's profile"
    if simulate or not settings.sns_enabled:
        return "simulated", f"SMS to {number}: {text}"
    try:
        r = _sns().publish(PhoneNumber=number, Message=text[:600], MessageAttributes={
            "AWS.SNS.SMS.SMSType": {"DataType": "String", "StringValue": "Transactional"},
            "AWS.SNS.SMS.SenderID": {"DataType": "String", "StringValue": settings.sns_sms_sender_id[:11]}})
        return "sent", f"SMS to {number} (message id {r.get('MessageId')})"
    except Exception as exc:
        log.warning("SMS failed: %s", exc)
        return "failed", f"SMS to {number} failed: {type(exc).__name__}: {str(exc)[:150]}"


def send_push(endpoint_arn: str | None, title: str, body: str, data: dict | None = None, *, simulate: bool = False) -> tuple[str, str]:
    """AWS SNS mobile push to a registered device endpoint (FCM/APNs) — used by a native/wrapped mobile app."""
    if not endpoint_arn:
        return "skipped", "no push endpoint registered for this user (in-app live alert used instead)"
    if simulate or not settings.sns_enabled:
        return "simulated", f"Push to {endpoint_arn[-24:]}: {title} — {body}"
    payload = {"default": f"{title}: {body}",
               "GCM": json.dumps({"notification": {"title": title, "body": body}, "data": data or {}, "priority": "high"}),
               "APNS": json.dumps({"aps": {"alert": {"title": title, "body": body}, "sound": "default",
                                           "interruption-level": "critical"}, **(data or {})})}
    try:
        r = _sns().publish(TargetArn=endpoint_arn, Message=json.dumps(payload), MessageStructure="json")
        return "sent", f"push message id {r.get('MessageId')}"
    except Exception as exc:
        log.warning("Push failed: %s", exc)
        return "failed", f"push failed: {type(exc).__name__}: {str(exc)[:150]}"
