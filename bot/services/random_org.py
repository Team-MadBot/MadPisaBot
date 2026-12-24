import asyncio
import base64
import logging
from random import SystemRandom

import aiohttp

logger = logging.getLogger(__name__)

BATCH_BITS = 4096


class RandomOrgError(Exception):
    """A safe diagnostic without the API key or server-provided text."""


async def fetch_public_bits(session: aiohttp.ClientSession) -> int:
    # The public API shares a quota across the entire IP address.
    while True:
        async with session.get("https://www.random.org/quota/?format=plain", allow_redirects=False) as response:
            response.raise_for_status()
            quota = int(await response.text())
        if quota >= 0:
            break
        logger.warning("Квота RANDOM.ORG исчерпана, следующая проверка через 10 минут")
        await asyncio.sleep(600)

    params = {
        "num": BATCH_BITS // 8, "min": 0, "max": 255, "col": 1,
        "base": 10, "format": "plain", "rnd": "new",
    }
    async with session.get(
        "https://www.random.org/integers/", params=params, allow_redirects=False,
    ) as response:
        response.raise_for_status()
        raw = bytes(map(int, (await response.text()).split()))
    if len(raw) * 8 != BATCH_BITS:
        raise RandomOrgError("некорректный размер данных")
    return int.from_bytes(raw, "big")


async def fetch_bits(session: aiohttp.ClientSession, api_key: str) -> tuple[int, float]:
    if not api_key:
        return await fetch_public_bits(session), 0

    payload = {
        "jsonrpc": "2.0",
        "method": "generateBlobs",
        "params": {"apiKey": api_key, "n": 1, "size": BATCH_BITS},
        "id": 1,
    }
    async with session.post(
        "https://api.random.org/json-rpc/4/invoke", json=payload, allow_redirects=False,
    ) as response:
        response.raise_for_status()
        data = await response.json()

    if "error" in data:
        code = data["error"]["code"]
        raise RandomOrgError(f"JSON-RPC {code}" if type(code) is int else "JSON-RPC")
    if data["jsonrpc"] != "2.0" or data["id"] != 1:
        raise RandomOrgError("некорректный ответ JSON-RPC")
    result = data["result"]
    blob, = result["random"]["data"]
    raw = base64.b64decode(blob, validate=True)
    delay = result["advisoryDelay"]
    if len(raw) * 8 != BATCH_BITS or type(delay) is not int or delay < 0:
        raise RandomOrgError("некорректный размер данных или интервал запросов")
    return int.from_bytes(raw, "big"), delay / 1000


class GameRandom(SystemRandom):
    """Use prefetched bits for integer draws without waiting inside SQLite transactions."""

    def __init__(self):
        super().__init__()
        self._bits = 0
        self._remaining = 0
        self._refill = asyncio.Event()
        self._refill.set()

    def getrandbits(self, k: int) -> int:
        if k <= 0 or k > self._remaining:
            return super().getrandbits(k)
        value = self._bits & ((1 << k) - 1)
        self._bits >>= k
        self._remaining -= k
        if self._remaining <= BATCH_BITS // 4:
            self._refill.set()
        return value

    async def refill(self, api_key: str):
        retry = 60
        timeout = aiohttp.ClientTimeout(total=5 if api_key else 120)
        headers = {"User-Agent": "MadPisaBot (+https://github.com/Team-MadBot/MadPisaBot)"}
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            while True:
                await self._refill.wait()
                try:
                    bits, delay = await fetch_bits(session, api_key)
                except (RandomOrgError, aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError) as error:
                    reason = str(error) if isinstance(error, RandomOrgError) else type(error).__name__
                    logger.warning("RANDOM.ORG недоступен (%s), повтор через %s с", reason, retry)
                    await asyncio.sleep(retry)
                    retry = min(retry * 2, 3600)
                    continue
                self._bits |= bits << self._remaining
                self._remaining += BATCH_BITS
                self._refill.clear()
                retry = 60
                await asyncio.sleep(delay)


random = GameRandom()
