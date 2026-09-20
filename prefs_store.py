import json
import logging
from typing import Optional

import redis.asyncio as aioredis

logger = logging.getLogger("tts_bot.prefs")

REDIS_KEY = "topa:voice_prefs"  # one hash: field = user id, value = JSON pref


class PrefsStore:
    """Per-user voice prefs, in Redis when REDIS_URL is set, else a local JSON file.

    Render's service disk is ephemeral, so a file there is wiped on every deploy;
    the Redis path is what makes /setvoice survive restarts in production.
    """

    def __init__(self, redis_url: Optional[str], file_path: str):
        self._file_path = file_path
        self._redis: Optional[aioredis.Redis] = (
            aioredis.from_url(redis_url, decode_responses=True, socket_connect_timeout=5) if redis_url else None
        )

    @property
    def backend(self) -> str:
        return "redis" if self._redis else "file"

    async def load(self) -> dict[int, dict[str, str]]:
        if self._redis:
            try:
                raw = await self._redis.hgetall(REDIS_KEY)
                return {int(uid): json.loads(val) for uid, val in raw.items()}
            except Exception as exc:
                # Prefs are non-critical: keep the bot up, but make the failure loud.
                logger.error("Redis prefs unavailable (%s: %s); falling back to local file", type(exc).__name__, exc)
                self._redis = None
        try:
            with open(self._file_path, encoding="utf-8") as fh:
                return {int(uid): val for uid, val in json.load(fh).items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.warning("Could not read %s, starting with defaults: %s", self._file_path, exc)
            return {}

    async def save(self, user_id: int, pref: dict[str, str], all_prefs: dict[int, dict[str, str]]) -> None:
        if self._redis:
            try:
                await self._redis.hset(REDIS_KEY, str(user_id), json.dumps(pref))
                return
            except Exception as exc:
                logger.error("Could not save pref to Redis (%s: %s)", type(exc).__name__, exc)
                return
        try:
            with open(self._file_path, "w", encoding="utf-8") as fh:
                json.dump({str(k): v for k, v in all_prefs.items()}, fh, indent=1)
        except OSError as exc:
            logger.warning("Could not save %s: %s", self._file_path, exc)

    async def close(self) -> None:
        if self._redis:
            await self._redis.aclose()
