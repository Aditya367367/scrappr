from typing import Any

from .models import AuditLog, User


def audit(user: User | None, action: str, target: str = "", **metadata: Any) -> AuditLog:
    if user is not None:
        metadata.setdefault("user_id", user.pk)
    return AuditLog.objects.create(user=user, action=action, target=str(target)[:255], metadata=metadata)
