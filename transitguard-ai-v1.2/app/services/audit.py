from __future__ import annotations

from fastapi import Request
from sqlalchemy.orm import Session

from ..models import AuditLog


def audit(db: Session, action: str, user_id: int | None = None, entity: str | None = None, entity_id=None,
          details: dict | None = None, request: Request | None = None, commit: bool = False) -> None:
    ip = None
    if request is not None:
        from ..security import client_ip
        ip = client_ip(request)
    db.add(AuditLog(user_id=user_id, action=action, entity=entity, entity_id=str(entity_id) if entity_id is not None else None,
                    details=details or {}, ip=ip))
    if commit:
        db.commit()
