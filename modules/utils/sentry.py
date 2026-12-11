from typing import Any

import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration

from config import settings


def _scrub_event(event: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    """Keep the client's request and identity out of every event and transaction.

    Drops the request block (its query string, headers such as CF-Connecting-IP
    and X-Browser-Id, cookies and body) and the user, and takes the query out of
    the outgoing requests that transaction spans record.
    """
    event.pop("request", None)
    event.pop("user", None)
    for span in event.get("spans") or ():
        data = span.get("data")
        if isinstance(data, dict):
            data.pop("http.query", None)
            if isinstance(data.get("url"), str):
                data["url"] = data["url"].split("?", 1)[0]
    return event


def init_sentry(**options: Any) -> None:
    """Initialize Sentry error tracking if SENTRY_DSN is configured.

    ``options`` are passed on to ``sentry_sdk.init`` (tests pass a transport).
    """
    if settings.sentry_dsn:
        sentry_sdk.init(
            dsn=settings.sentry_dsn,
            integrations=[
                FastApiIntegration(
                    transaction_style="endpoint",
                    failed_request_status_codes=[400, 404, 422, 403, 406, 415],
                ),
                SqlalchemyIntegration(),
            ],
            # Set traces_sample_rate to 1.0 to capture 100%
            # of transactions for performance monitoring.
            # We recommend adjusting this value in production.
            traces_sample_rate=0.1 if settings.app_env == "production" else 1.0,
            # Set profiles_sample_rate to 1.0 to profile 100%
            # of sampled transactions.
            # We recommend adjusting this value in production.
            profiles_sample_rate=0.1 if settings.app_env == "production" else 1.0,
            environment=settings.app_env,
            # No request data or personal data. send_default_pii stays unset (it
            # defaults to off and is deprecated), and on top of that: no request
            # bodies (the chat prompt, the login form), no stack-frame locals
            # (they hold the same values), no breadcrumbs (they quote log lines
            # and outgoing URLs), and _scrub_event drops the request and user.
            max_request_body_size="never",
            include_local_variables=False,
            max_breadcrumbs=0,
            before_send=_scrub_event,
            before_send_transaction=_scrub_event,
            **options,
        )
        print(f"Sentry initialized for environment: {settings.app_env}")
    else:
        print("Sentry DSN not configured, skipping Sentry initialization")
