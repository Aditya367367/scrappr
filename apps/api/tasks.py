from __future__ import annotations

import hashlib
import hmac
import json
import time

import requests
import structlog
from celery import shared_task

from apps.scraping.models import ScrapeJob

from .net import UnsafeUrl, assert_public_url

log = structlog.get_logger(__name__)


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def job_payload(job: ScrapeJob) -> dict:
    from .serializers import ScrapeJobSerializer

    return {"event": "job.finished", "job": ScrapeJobSerializer(job).data}


@shared_task(bind=True, max_retries=6, acks_late=True)
def send_job_webhook(self, job_id: int) -> str:
    job = ScrapeJob.objects.select_related("user").filter(pk=job_id).first()
    if job is None or not job.webhook_url:
        return "skipped"
    try:
        assert_public_url(job.webhook_url)
    except UnsafeUrl as exc:
        log.warning("webhook_url_rejected", job_id=job_id, reason=str(exc))
        return "rejected"
    body = json.dumps(job_payload(job), default=str).encode()
    timestamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Rachayitha-Webhooks/1.0",
        "X-Rachayitha-Timestamp": timestamp,
        "X-Rachayitha-Signature": "sha256=" + sign(job.user.get_webhook_secret(), timestamp, body),
    }
    try:
        resp = requests.post(job.webhook_url, data=body, headers=headers, timeout=10, allow_redirects=False)
        resp.raise_for_status()
    except requests.RequestException as exc:
        log.info("job_webhook_retry", job_id=job_id, attempt=self.request.retries + 1)
        raise self.retry(exc=exc, countdown=min(3600, 30 * 2**self.request.retries)) from exc
    return "delivered"
