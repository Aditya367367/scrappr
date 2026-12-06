"""Email helpers: disposable-domain detection and normalisation for free-tier abuse checks."""

import hashlib
from functools import lru_cache
from pathlib import Path

from django.conf import settings

_GMAIL_DOMAINS = {"gmail.com", "googlemail.com"}


@lru_cache(maxsize=1)
def _blocklist() -> frozenset[str]:
    path = Path(__file__).with_name("disposable_domains.txt")
    domains = {
        line.strip().lower() for line in path.read_text().splitlines() if line.strip() and not line.startswith("#")
    }
    domains.update(d.strip().lower() for d in settings.DISPOSABLE_EMAIL_DOMAINS_EXTRA if d.strip())
    return frozenset(domains)


def is_disposable(email: str) -> bool:
    domain = email.rsplit("@", 1)[-1].lower().strip()
    blocklist = _blocklist()
    parts = domain.split(".")
    # match the domain itself and any parent domain (e.g. foo.mailinator.com)
    return any(".".join(parts[i:]) in blocklist for i in range(len(parts) - 1))


def normalize_email(email: str) -> str:
    """Canonical form used to detect the same inbox signing up twice (plus-tags, gmail dots)."""
    local, _, domain = email.strip().lower().partition("@")
    local = local.split("+", 1)[0]
    if domain in _GMAIL_DOMAINS:
        local = local.replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


def email_fingerprint(email: str) -> str:
    return hashlib.sha256(normalize_email(email).encode()).hexdigest()
