from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import ACTIVE_STATUSES, SEVERITIES, AIAnalysisResult, Incident


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def summary(db: Session, days: int = 30, include_simulation: bool = True) -> dict:
    since = datetime.now(timezone.utc) - timedelta(days=days)
    q = select(Incident).where(Incident.created_at >= since)
    if not include_simulation:
        q = q.where(Incident.is_simulation.is_(False))
    incs = list(db.scalars(q))
    by_sev = Counter(i.severity for i in incs)
    by_status = Counter(i.status for i in incs)
    by_cat = Counter(i.category.name if i.category else "Uncategorised" for i in incs)
    by_transport = Counter(i.transport_type for i in incs)
    by_route = Counter(i.route.code if i.route else "—" for i in incs)
    per_day: dict[str, int] = defaultdict(int)
    for n in range(days - 1, -1, -1):
        per_day[(datetime.now(timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%d")] = 0
    for i in incs:
        per_day[_aware(i.created_at).strftime("%Y-%m-%d")] += 1
    res_times = [(_aware(i.resolved_at) - _aware(i.created_at)).total_seconds() / 60 for i in incs if i.resolved_at]
    ids = [i.id for i in incs]
    overrides = 0
    providers: Counter = Counter()
    if ids:
        for a in db.scalars(select(AIAnalysisResult).where(AIAnalysisResult.incident_id.in_(ids))):
            if a.provider == "human-override":
                overrides += 1
            else:
                providers[a.provider] += 1
    return {
        "days": days, "total": len(incs), "active": sum(1 for i in incs if i.status in ACTIVE_STATUSES),
        "sos": sum(1 for i in incs if i.is_sos), "simulated": sum(1 for i in incs if i.is_simulation),
        "by_severity": {s: by_sev.get(s, 0) for s in reversed(SEVERITIES)},
        "by_status": dict(by_status), "by_category": dict(by_cat.most_common(10)), "by_transport": dict(by_transport),
        "by_route": dict(by_route.most_common(10)), "per_day": dict(sorted(per_day.items())),
        "mean_resolution_minutes": round(sum(res_times) / len(res_times), 1) if res_times else None,
        "ai_overrides": overrides, "ai_providers": dict(providers),
        "override_rate": round(overrides / len(incs) * 100, 1) if incs else 0.0,
    }
