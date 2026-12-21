"""Paths of the probes Docker and load balancers poll.

Sentry leaves them untraced and the global rate limit leaves them uncounted,
so a probe added or renamed in `app.api.v1.health` changes one list. Only
`settings` is imported here, since `app.core.sentry` starts before the app is
built and must never import `app.api`.
"""

from app.core.settings import settings

PROBE_PATHS = frozenset(
    f"{settings.API_V1_STR}/{probe}" for probe in ("live", "ready", "health")
)
