from collections import OrderedDict
import datetime
import json
import os
import re
import time
import uuid

from upstash_redis.asyncio import Redis

from app.core.config import settings
from app.utilities.logger import setup_logger

logging = setup_logger("redis", "redis.log")
r = Redis(url=settings.REDIS_URL, token=settings.REDIS_TOKEN, allow_telemetry=False)
_KEY_NAMESPACE = settings.redis_key_namespace


def namespaced_key(key: str) -> str:
    """Prefix a key with the environment namespace so environments sharing one Redis never read each other's data."""
    return f"{_KEY_NAMESPACE}:{key}" if _KEY_NAMESPACE else key


class _L1TTLCache:
    """Bounded in-process LRU+TTL cache sitting in front of remote Upstash Redis.

    Eliminates ~150-200ms HTTPS roundtrips on hot read paths while remaining
    bounded in memory and immediately invalidated on writes.
    """

    __slots__ = ("_data", "_max_size")

    def __init__(self, max_size: int = 4096) -> None:
        self._data: OrderedDict[str, tuple[float, object]] = OrderedDict()
        self._max_size = max_size

    def get(self, key: str):
        entry = self._data.get(key)
        if entry is None:
            return None
        expires_at, val = entry
        if time.monotonic() >= expires_at:
            self._data.pop(key, None)
            return None
        self._data.move_to_end(key)
        return val

    def set(self, key: str, value: object, ttl: float) -> None:
        self._data[key] = (time.monotonic() + ttl, value)
        self._data.move_to_end(key)
        while len(self._data) > self._max_size:
            self._data.popitem(last=False)

    def delete(self, key: str) -> None:
        self._data.pop(key, None)

    def delete_prefix(self, prefix: str) -> None:
        keys = [k for k in self._data if k.startswith(prefix)]
        for k in keys:
            self._data.pop(k, None)

    def clear(self) -> None:
        self._data.clear()


_l1_cache = _L1TTLCache(max_size=4096)
_L1_DASHBOARD_TTL = 5.0
_L1_ENTITLEMENT_TTL = 5.0
_L1_RECAP_TTL = 30.0


def clear_l1_cache() -> None:
    """Clear the in-process L1 cache (useful for tests)."""
    _l1_cache.clear()


async def _l1_get_json(key: str, *, ttl: float, error_context: str) -> dict | None:
    """Read a JSON dict from L1 string cache, falling back to Upstash Redis.

    Stores raw JSON strings in L1 and parses on read so callers always get a
    fresh dict with identical JSON types to Redis (no mutable-reference leaks).
    Bypassed under pytest to prevent cross-test state leakage.
    """
    use_l1 = not os.getenv("PYTEST_CURRENT_TEST")
    if use_l1:
        hit = _l1_cache.get(key)
        if isinstance(hit, str):
            return json.loads(hit)
    try:
        cached = await r.get(key)
        if not cached:
            return None
        parsed = json.loads(cached)
        if use_l1:
            _l1_cache.set(key, cached, ttl)
        return parsed
    except (Exception, json.JSONDecodeError) as e:
        logging.error(f"Redis error {error_context}: {str(e)}")
        return None


class DateEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, (datetime.date, datetime.datetime)):
            return obj.isoformat()
        return super().default(obj)


# 30 minutes expiration time by default
async def store_transaction(
    transaction_id: str, transaction_data, user_id, expire_time=1800
):
    """Store transaction data in Redis with expiration time"""
    try:
        # Store the data as hash
        await r.hmset(
            namespaced_key(transaction_id),
            {"data": json.dumps(transaction_data, cls=DateEncoder), "user_id": user_id},
        )

        await r.expire(namespaced_key(transaction_id), expire_time)

        return True
    except Exception as e:
        logging.error(f"Redis error storing transaction {transaction_id}: {str(e)}")
        return False


async def get_transaction(transaction_id: str):
    """Retrieve transaction data from Redis with proper decoding"""
    try:
        cached_data = await r.hgetall(namespaced_key(transaction_id))
        if not cached_data:
            return None

        # Parse JSON string back to dict
        if "data" in cached_data:
            cached_data["data"] = json.loads(cached_data["data"])

        return cached_data
    except (Exception, json.JSONDecodeError) as e:
        logging.error(f"Error retrieving transaction {transaction_id}: {str(e)}")
        return None


async def delete_transaction(transaction_id: str):
    """Delete transaction data from Redis"""
    try:
        await r.delete(namespaced_key(transaction_id))

        return True
    except Exception as e:
        logging.error(f"Error deleting transaction {transaction_id}: {str(e)}")
        return False


# ==================== Recap Caching Functions ====================


def _get_recap_key(user_id: int, year: int) -> str:
    """Generate Redis key for user recap"""
    return namespaced_key(f"recap:{user_id}:{year}")


def _get_recap_status_key(user_id: int, year: int) -> str:
    """Generate Redis key for recap generation status"""
    return namespaced_key(f"recap_status:{user_id}:{year}")


async def get_recap(user_id: int, year: int) -> dict | None:
    """Retrieve recap data from L1 cache, falling back to Redis."""
    return await _l1_get_json(
        _get_recap_key(user_id, year),
        ttl=_L1_RECAP_TTL,
        error_context=f"retrieving recap for user {user_id}, year {year}",
    )


async def get_recap_status(user_id: int, year: int) -> dict | None:
    """Retrieve recap generation status directly from Redis (never L1-cached)."""
    try:
        key = _get_recap_status_key(user_id, year)
        cached_data = await r.get(key)

        if not cached_data:
            return None

        return json.loads(cached_data)
    except (Exception, json.JSONDecodeError) as e:
        logging.error(
            f"Error retrieving recap status for user {user_id}, year {year}: {str(e)}"
        )
        return None


# ==================== Dashboard Cache Functions ====================

# Removed `"comparison"` since this is not used for v3 migration but could be helpful for future features.
CACHE_PREFIXES = ["charts", "summary", "places_analytics"]
CACHE_TTL = 60 * 60 * 24 * 7  # 7 days in seconds


async def store_cached(
    prefix: str, user_id: int, filter_type: str, date_param: str, data: dict
) -> bool:
    """Store computed dashboard data in L1 cache and Redis with 7-day TTL."""
    key = namespaced_key(f"{prefix}:{user_id}:{filter_type}:{date_param}")
    serialized = json.dumps(data, cls=DateEncoder)
    if not os.getenv("PYTEST_CURRENT_TEST"):
        _l1_cache.set(key, serialized, _L1_DASHBOARD_TTL)
    try:
        await r.set(key, serialized, ex=CACHE_TTL)
        return True
    except Exception as e:
        logging.error(f"Redis error storing cache {key}: {str(e)}")
        return False


async def get_cached(
    prefix: str, user_id: int, filter_type: str, date_param: str
) -> dict | None:
    """Retrieve cached dashboard data from L1 cache, falling back to Redis."""
    key = namespaced_key(f"{prefix}:{user_id}:{filter_type}:{date_param}")
    return await _l1_get_json(
        key, ttl=_L1_DASHBOARD_TTL, error_context=f"retrieving cache {key}"
    )


# ==================== Chat conversation storage ====================

CHAT_CONVERSATION_PREFIX = "chat:conv"
CHAT_USER_INDEX_PREFIX = "chat:user"
CHAT_PENDING_PREFIX = "chat:pending"
CHAT_PENDING_TTL = 1800
CHAT_CONVERSATION_LOCK_PREFIX = "chat:lock:conv"
CHAT_CONVERSATION_LOCK_TTL = 120
CHAT_CONVERSATION_ID_MAX_LENGTH = 128

_CONVERSATION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

_SAVE_CONVERSATION_SCRIPT = """
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
redis.call('HSET', KEYS[2], ARGV[3], ARGV[4])
redis.call('EXPIRE', KEYS[2], ARGV[2])
return 1
"""

_DELETE_CONVERSATION_SCRIPT = """
local deleted = redis.call('DEL', KEYS[1])
redis.call('HDEL', KEYS[2], ARGV[1])
return deleted
"""

_MIGRATE_CONVERSATION_SCRIPT = """
if redis.call('GET', KEYS[2]) ~= ARGV[1] then
    return 0
end
if redis.call('EXISTS', KEYS[1]) == 0 then
    redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
    redis.call('HSET', KEYS[3], ARGV[3], ARGV[4])
    redis.call('EXPIRE', KEYS[3], ARGV[2])
end
redis.call('DEL', KEYS[2])
return 1
"""

_RELEASE_LOCK_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

_REFRESH_LOCK_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""


class PendingActionPersistenceError(RuntimeError):
    """Raised when an approval cannot be durably stored before rendering."""


def validate_conversation_id(conversation_id: str) -> str:
    """Validate the bounded, Redis-key-safe public conversation identifier."""
    if (
        not isinstance(conversation_id, str)
        or len(conversation_id) > CHAT_CONVERSATION_ID_MAX_LENGTH
        or not _CONVERSATION_ID_PATTERN.fullmatch(conversation_id)
    ):
        raise ValueError(
            "conversation_id must be 1-128 ASCII letters, numbers, '_' or '-'"
        )
    return conversation_id


def _chat_conversation_key(user_id: int, conversation_id: str) -> str:
    return namespaced_key(f"{CHAT_CONVERSATION_PREFIX}:{user_id}:{conversation_id}")


def _legacy_chat_conversation_key(conversation_id: str) -> str:
    return namespaced_key(f"{CHAT_CONVERSATION_PREFIX}:{conversation_id}")


def _chat_user_index_key(user_id: int) -> str:
    return namespaced_key(f"{CHAT_USER_INDEX_PREFIX}:{user_id}")


def _chat_pending_key(action_id: str) -> str:
    return namespaced_key(f"{CHAT_PENDING_PREFIX}:{action_id}")


def _chat_conversation_lock_key(user_id: int, conversation_id: str) -> str:
    return namespaced_key(f"{CHAT_CONVERSATION_LOCK_PREFIX}:{user_id}:{conversation_id}")


def _message_preview(msg: dict) -> str:
    """Best-effort text preview for the sidebar.

    Handles both legacy messages (``{role, content}``) and Vercel AI UI
    messages (``{id, role, parts}``) saved by the Pydantic AI flow.
    """
    content = msg.get("content")
    if isinstance(content, str) and content:
        return content
    parts = msg.get("parts") or []
    chunks: list[str] = []
    for part in parts:
        if isinstance(part, dict) and part.get("type") == "text":
            text = part.get("text")
            if isinstance(text, str):
                chunks.append(text)
    return "".join(chunks)


def _conversation_index_meta(
    messages: list[dict], title: str, updated_at: str, ttl: int
) -> dict[str, str | None]:
    preview = _message_preview(messages[-1])[:120] if messages else None
    try:
        updated = datetime.datetime.fromisoformat(updated_at)
    except ValueError:
        updated = datetime.datetime.now(datetime.timezone.utc)
    return {
        "title": title,
        "updated_at": updated_at,
        "expires_at": (updated + datetime.timedelta(seconds=ttl)).isoformat(),
        "last_message_preview": preview,
    }


async def acquire_conversation_lock(
    user_id: int,
    conversation_id: str,
    ttl: int = CHAT_CONVERSATION_LOCK_TTL,
) -> str | None:
    """Acquire a token-owned lock for one user's conversation."""
    validate_conversation_id(conversation_id)
    token = str(uuid.uuid4())
    acquired = await r.set(
        _chat_conversation_lock_key(user_id, conversation_id),
        token,
        nx=True,
        ex=ttl,
    )
    return token if acquired else None


async def refresh_conversation_lock(
    user_id: int,
    conversation_id: str,
    token: str,
    ttl: int = CHAT_CONVERSATION_LOCK_TTL,
) -> bool:
    """Extend a lock only while the caller still owns it."""
    refreshed = await r.eval(
        _REFRESH_LOCK_SCRIPT,
        keys=[_chat_conversation_lock_key(user_id, conversation_id)],
        args=[token, str(ttl)],
    )
    return bool(refreshed)


async def release_conversation_lock(
    user_id: int, conversation_id: str, token: str
) -> bool:
    """Release a lock without deleting a newer owner's token."""
    released = await r.eval(
        _RELEASE_LOCK_SCRIPT,
        keys=[_chat_conversation_lock_key(user_id, conversation_id)],
        args=[token],
    )
    return bool(released)


async def get_conversation(conversation_id: str, user_id: int) -> dict | None:
    """Load an owned conversation, migrating a provably owned legacy value."""
    validate_conversation_id(conversation_id)
    try:
        key = _chat_conversation_key(user_id, conversation_id)
        raw = await r.get(key)
        if not raw:
            legacy_key = _legacy_chat_conversation_key(conversation_id)
            raw = await r.get(legacy_key)
            if not raw:
                return None
            data = json.loads(raw)
            if data.get("user_id") != user_id:
                return None

            legacy_ttl = await r.ttl(legacy_key)
            ttl = (
                int(legacy_ttl)
                if isinstance(legacy_ttl, int) and legacy_ttl > 0
                else settings.CHAT_CONVERSATION_TTL_SECONDS
            )
            index_meta = _conversation_index_meta(
                data.get("messages") or [],
                str(data.get("title") or "Conversation"),
                str(
                    data.get("updated_at")
                    or datetime.datetime.now(datetime.timezone.utc).isoformat()
                ),
                ttl,
            )
            migrated = await r.eval(
                _MIGRATE_CONVERSATION_SCRIPT,
                keys=[key, legacy_key, _chat_user_index_key(user_id)],
                args=[raw, str(ttl), conversation_id, json.dumps(index_meta)],
            )
            if not migrated:
                return None
            migrated_raw = await r.get(key)
            if not migrated_raw:
                return None
            migrated_data = json.loads(migrated_raw)
            return migrated_data if migrated_data.get("user_id") == user_id else None
        data = json.loads(raw)
        if data.get("user_id") != user_id:
            return None
        return data
    except (Exception, json.JSONDecodeError) as e:
        logging.error(f"Error loading conversation {conversation_id}: {e}")
        return None


async def save_conversation(
    conversation_id: str,
    user_id: int,
    messages: list[dict],
    title: str,
    ttl: int,
    model_messages: list[dict] | None = None,
) -> bool:
    """Persist public UI messages and private model history."""
    validate_conversation_id(conversation_id)
    try:
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        payload = {
            "id": conversation_id,
            "user_id": user_id,
            "title": title,
            "messages": messages,
            "model_messages": model_messages,
            "updated_at": now,
        }
        conv_key = _chat_conversation_key(user_id, conversation_id)
        index_key = _chat_user_index_key(user_id)
        await r.eval(
            _SAVE_CONVERSATION_SCRIPT,
            keys=[conv_key, index_key],
            args=[
                json.dumps(payload, cls=DateEncoder),
                str(ttl),
                conversation_id,
                json.dumps(_conversation_index_meta(messages, title, now, ttl)),
            ],
        )
        return True
    except Exception as e:
        logging.error(f"Error saving conversation {conversation_id}: {e}")
        return False


async def list_user_conversations(user_id: int) -> list[dict]:
    """List conversation summaries for a user."""
    try:
        index_key = _chat_user_index_key(user_id)
        entries = await r.hgetall(index_key)
        if not entries:
            return []
        result = []
        stale_ids: list[str] = []
        now = datetime.datetime.now(datetime.timezone.utc)
        for conv_id, meta_raw in entries.items():
            meta = json.loads(meta_raw)
            expires_at = meta.get("expires_at")
            if expires_at and datetime.datetime.fromisoformat(expires_at) <= now:
                stale_ids.append(conv_id)
                continue
            result.append(
                {
                    "id": conv_id,
                    "title": meta.get("title") or "Conversation",
                    "updated_at": meta.get("updated_at"),
                    "last_message_preview": meta.get("last_message_preview"),
                }
            )
        if stale_ids:
            await r.hdel(index_key, *stale_ids)
        result.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
        return result
    except Exception as e:
        logging.error(f"Error listing conversations for user {user_id}: {e}")
        return []


async def delete_conversation(conversation_id: str, user_id: int) -> bool:
    validate_conversation_id(conversation_id)
    try:
        conv = await get_conversation(conversation_id, user_id)
        if not conv:
            return False
        deleted = await r.eval(
            _DELETE_CONVERSATION_SCRIPT,
            keys=[
                _chat_conversation_key(user_id, conversation_id),
                _chat_user_index_key(user_id),
            ],
            args=[conversation_id],
        )
        return bool(deleted)
    except Exception as e:
        logging.error(f"Error deleting conversation {conversation_id}: {e}")
        return False


async def store_pending_action(
    action_id: str,
    user_id: int,
    conversation_id: str,
    tool_name: str,
    tool_args: dict,
    preview: dict,
    response_language: str = "en",
    expire_time: int = CHAT_PENDING_TTL,
    turn_id: int | None = None,
) -> bool:
    try:
        payload = {
            "user_id": user_id,
            "conversation_id": conversation_id,
            "tool_name": tool_name,
            "tool_args": tool_args,
            "preview": preview,
            "response_language": response_language,
            "turn_id": turn_id,
        }
        key = _chat_pending_key(action_id)
        await r.set(
            key,
            json.dumps(payload, cls=DateEncoder),
            ex=expire_time,
        )
        return True
    except Exception as e:
        logging.error(f"Error storing pending action {action_id}: {e}")
        raise PendingActionPersistenceError(
            "Pending approval could not be persisted"
        ) from e


async def get_pending_action(action_id: str, user_id: int) -> dict | None:
    try:
        raw = await r.get(_chat_pending_key(action_id))
        if not raw:
            return None
        data = json.loads(raw)
        if data.get("user_id") != user_id:
            return None
        return data
    except (Exception, json.JSONDecodeError) as e:
        logging.error(f"Error loading pending action {action_id}: {e}")
        return None


async def delete_pending_action(action_id: str) -> bool:
    try:
        await r.delete(_chat_pending_key(action_id))
        return True
    except Exception as e:
        logging.error(f"Error deleting pending action {action_id}: {e}")
        return False


async def claim_pending_action(action_id: str, user_id: int) -> dict | None:
    """Load and delete a pending action in one winner-takes-all step.

    Two concurrent confirms of the same action must not both execute it. Only
    the caller whose DELETE removes the key gets the payload; the other gets None.
    """
    pending = await get_pending_action(action_id, user_id)
    if pending is None:
        return None
    try:
        deleted = await r.delete(_chat_pending_key(action_id))
    except Exception as e:
        logging.error(f"Error claiming pending action {action_id}: {e}")
        return None
    return pending if deleted == 1 else None


async def invalidate_user_cache(user_id: int) -> bool:
    """Delete all cached dashboard data for a user (L1 + Redis SCAN + DEL)."""
    for prefix in CACHE_PREFIXES:
        _l1_cache.delete_prefix(namespaced_key(f"{prefix}:{user_id}:"))
    _l1_cache.delete(_entitlement_key(user_id))
    try:
        for prefix in CACHE_PREFIXES:
            pattern = namespaced_key(f"{prefix}:{user_id}:*")
            cursor = 0
            while True:
                cursor, keys = await r.scan(cursor, match=pattern, count=100)
                if keys:
                    await r.delete(*keys)
                if cursor == 0:
                    break
        # Also drop the entitlement cache so a fresh webhook is reflected
        # immediately on the next chat turn.
        await r.delete(_entitlement_key(user_id))
        return True
    except Exception as e:
        logging.error(f"Redis error invalidating cache for user {user_id}: {str(e)}")
        return False


# ==================== Rate limiting ====================

RATE_LIMIT_PREFIX = "rate-limit"

_FIXED_WINDOW_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return count
"""


async def hit_rate_limit(key: str, window_seconds: int) -> tuple[int, int]:
    """Count one hit in the current fixed window.

    Returns (hits in this window, seconds until the window resets). Raises on
    Redis errors so callers can decide whether to fail open or closed.
    """
    now = int(time.time())
    window_start = now - now % window_seconds
    count = await r.eval(
        _FIXED_WINDOW_SCRIPT,
        keys=[namespaced_key(f"{RATE_LIMIT_PREFIX}:{key}:{window_seconds}:{window_start}")],
        args=[str(window_seconds)],
    )
    return int(count), window_start + window_seconds - now


async def peek_rate_limit(key: str, window_seconds: int) -> int:
    """Hits counted so far in the current window, without counting one."""
    now = int(time.time())
    window_start = now - now % window_seconds
    count = await r.get(namespaced_key(f"{RATE_LIMIT_PREFIX}:{key}:{window_seconds}:{window_start}"))
    return int(count or 0)


# ==================== Subscription entitlement cache ====================

ENTITLEMENT_PREFIX = "chat:ent"
ENTITLEMENT_TTL = 3600  # 1 hour


def _entitlement_key(user_id: int) -> str:
    return namespaced_key(f"{ENTITLEMENT_PREFIX}:{user_id}")


async def get_entitlement(user_id: int) -> dict | None:
    """Read the cached entitlement payload (L1 cache -> Redis)."""
    return await _l1_get_json(
        _entitlement_key(user_id),
        ttl=_L1_ENTITLEMENT_TTL,
        error_context=f"reading entitlement {user_id}",
    )


async def set_entitlement(user_id: int, payload: dict) -> bool:
    key = _entitlement_key(user_id)
    serialized = json.dumps(payload, default=str)
    if not os.getenv("PYTEST_CURRENT_TEST"):
        _l1_cache.set(key, serialized, _L1_ENTITLEMENT_TTL)
    try:
        await r.set(key, serialized, ex=ENTITLEMENT_TTL)
        return True
    except Exception as e:
        logging.error(f"Redis error writing entitlement {user_id}: {e}")
        return False


async def invalidate_entitlement(user_id: int) -> bool:
    key = _entitlement_key(user_id)
    _l1_cache.delete(key)
    try:
        await r.delete(key)
        return True
    except Exception as e:
        logging.error(f"Redis error deleting entitlement {user_id}: {e}")
        return False
