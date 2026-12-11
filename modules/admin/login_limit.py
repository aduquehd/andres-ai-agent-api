"""Rate limits for the admin login, kept in Redis.

Two sliding windows, both failing closed: if Redis errors or takes longer than
CALL_BUDGET_SECONDS, the login answers 503 rather than going unprotected.

- ``admin_login``: 10 attempts per 15 minutes per client IP (IPv6 per /64),
  whatever their outcome.
- ``admin_login_fail_global``: 50 failed logins per hour from all clients
  together. A login reserves a failure before its credentials are checked and
  gives it back when they are right, so logins running at the same time cannot
  check more guesses than the cap has room for. While the cap is full every
  login gets 429, the admin's included, until the window slides; to unlock
  early, delete the ``rl:v1:admin_login_fail_global:all`` key.

Each bucket is a sorted set at ``rl:v1:<rule>:<bucket>`` with one member per
admitted request, scored by its time in Unix milliseconds. A refused request is
not recorded, so retrying does not extend a lockout.
"""

import asyncio
import ipaddress
import logging
import secrets
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request, status
from redis.exceptions import RedisError

from modules.utils.redis import get_redis
from modules.utils.request import get_client_ip


log = logging.getLogger(__name__)

# Each Redis call must answer within this, or it counts as a Redis failure.
CALL_BUDGET_SECONDS = 0.3
# Retry-After of the 503 returned when Redis fails.
UNAVAILABLE_RETRY_AFTER_SECONDS = 30
# A bucket's key expires this long after its window, once nothing is admitted.
_TTL_GRACE_MS = 60_000
# A Redis outage is logged at most once per this interval.
_REDIS_ALERT_EVERY_MS = 60_000

GLOBAL_BUCKET = "all"

# Trims, counts, records and expires in one atomic call.
#   KEYS[1]  the bucket's key
#   ARGV[1]  now, Unix ms          ARGV[2]  the window, ms
#   ARGV[3]  the limit             ARGV[4]  a member unique to this request
#   ARGV[5]  the key's TTL, ms
#   ARGV[6]  "hit" to count the request and record it if admitted, or
#            "release" to remove the member an earlier hit recorded
# A hit returns {1, 0} when admitted and {0, retry_ms} when over the limit,
# retry_ms being how long until a request would be admitted again.
_SLIDING_WINDOW = """
local key = KEYS[1]

if ARGV[6] == 'release' then
  redis.call('ZREM', key, ARGV[4])
  return {1, 0}
end
if ARGV[6] ~= 'hit' then
  return redis.error_reply('sliding_window: unknown operation ' .. tostring(ARGV[6]))
end

local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])

-- An entry scored exactly now - window has left the window.
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local count = redis.call('ZCARD', key)
if count >= limit then
  -- Admitted again once the entry at rank count - limit (oldest first) leaves.
  local rank = count - limit
  local entry = redis.call('ZRANGE', key, rank, rank, 'WITHSCORES')
  if entry[2] == nil then
    return {0, window}
  end
  return {0, tonumber(entry[2]) + window - now}
end
redis.call('ZADD', key, now, ARGV[4])
redis.call('PEXPIRE', key, ARGV[5])
return {1, 0}
"""


@dataclass(frozen=True)
class Rule:
    """At most ``limit`` requests per ``window_seconds`` in each bucket."""

    name: str
    limit: int
    window_seconds: int
    # Log an error when the rule starts refusing requests (an abuse signal).
    alert: bool = False

    @property
    def window_ms(self) -> int:
        return self.window_seconds * 1000

    def key(self, bucket: str) -> str:
        return f"rl:v1:{self.name}:{bucket}"


LOGIN = Rule("admin_login", limit=10, window_seconds=15 * 60)
LOGIN_FAIL_GLOBAL = Rule("admin_login_fail_global", limit=50, window_seconds=60 * 60, alert=True)

# When each alert was last logged, so a lasting condition is logged once per
# interval rather than once per request.
_last_alert_ms: dict[str, int] = {}


def bucket_for(ip: str) -> str:
    """The bucket a client IP counts in.

    IPv4 counts by address and IPv6 by its /64, since one client usually holds
    a whole /64. Anything that is not an IP address counts as "unknown".
    """
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "unknown"
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(addr), 64), strict=False))
    return str(addr)


def retry_after_seconds(retry_ms: int, window_ms: int) -> int:
    """Whole seconds to wait, at least 1 and at most the window."""
    retry_ms = min(max(retry_ms, 1000), window_ms)
    return (retry_ms + 999) // 1000


class Reservation:
    """A request recorded in a rule's window, which :meth:`release` takes back."""

    def __init__(self, key: str, member: str) -> None:
        self.key = key
        self.member = member

    async def release(self) -> None:
        """Stop counting the request. If Redis fails, it stays counted until
        it leaves the window, which errs on the safe side."""
        try:
            await _call(self.key, [0, 0, 0, self.member, 0, "release"])
        except (RedisError, OSError) as exc:
            log.warning("admin login limiter: could not release %s: %r", self.key, exc)


async def reserve(rule: Rule, bucket: str) -> Reservation:
    """Count one request against a rule's bucket and return its reservation.

    Raises 429 with Retry-After when the bucket is full (the request is not
    recorded), and 503 with Retry-After when Redis fails or is too slow.
    """
    now_ms = time.time_ns() // 1_000_000
    key = rule.key(bucket)
    member = f"{now_ms}:{secrets.token_hex(8)}"
    args = [now_ms, rule.window_ms, rule.limit, member, rule.window_ms + _TTL_GRACE_MS, "hit"]
    try:
        allowed, retry_ms = await _call(key, args)
    except (RedisError, OSError) as exc:  # asyncio's timeout is TimeoutError, an OSError
        _alert("redis", _REDIS_ALERT_EVERY_MS, now_ms, "admin login limiter: Redis failed: %r", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service Unavailable",
            headers={"Retry-After": str(UNAVAILABLE_RETRY_AFTER_SECONDS)},
        ) from exc

    if not allowed:
        if rule.alert:
            _alert(rule.name, rule.window_ms, now_ms, "rate limit ceiling reached: %s", rule.name)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too Many Requests",
            headers={"Retry-After": str(retry_after_seconds(int(retry_ms), rule.window_ms))},
        )
    return Reservation(key, member)


async def limit_login_per_ip(request: Request) -> None:
    """Route dependency: count the attempt in the client's admin_login bucket."""
    await reserve(LOGIN, bucket_for(get_client_ip(request)))


async def _call(key: str, args: list[int | str]) -> list[int]:
    redis = get_redis()
    if redis is None:
        raise RedisError("Redis is not initialized")
    # register_script runs EVALSHA and loads the script again if Redis lost it.
    script = redis.register_script(_SLIDING_WINDOW)
    return await asyncio.wait_for(script(keys=[key], args=args), CALL_BUDGET_SECONDS)


def _alert(event: str, every_ms: int, now_ms: int, msg: str, *args: object) -> None:
    last = _last_alert_ms.get(event)
    if last is None or now_ms - last >= every_ms:
        _last_alert_ms[event] = now_ms
        log.error(msg, *args)
