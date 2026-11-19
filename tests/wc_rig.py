"""Shared WalletConnect test rig: the vendored fake relay on a background loop,
fake phones that pair with the plugin's manager, and an in-memory store."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

from wc_fake_relay import run_fake_relay
from wc_fake_wallet import FakeWallet


class RelayThread:
    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.url = ""
        self.fake = None
        self._ready = threading.Event()
        self._stop: asyncio.Event | None = None
        self._thread = threading.Thread(target=self._run, name="fake-relay", daemon=True)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._main())

    async def _main(self) -> None:
        self._stop = asyncio.Event()
        async with run_fake_relay() as (fake, url):
            self.fake, self.url = fake, url
            self._ready.set()
            await self._stop.wait()

    def start(self) -> "RelayThread":
        self._thread.start()
        if not self._ready.wait(10):
            raise RuntimeError("fake relay did not start")
        return self

    def run(self, coro, timeout: float = 15.0) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def stop(self) -> None:
        if self._stop is not None:
            self.loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(10)


class MemoryStore:
    def __init__(self, value: dict | None = None) -> None:
        self.value = value
        self.saves = 0

    def load(self):
        return self.value

    def save(self, value):
        self.value = value
        self.saves += 1


def pair_phone(relay: RelayThread, uri: str, *, address: str, answers: dict | None = None,
               name: str = "FakeWallet") -> FakeWallet:
    """A fake phone that scans ``uri`` and approves the session."""
    wallet = FakeWallet(relay.url, uri, account=f"eip155:1:{address}")
    if answers:
        wallet.answers.update(answers)

    async def start():
        return await wallet.start()

    relay.run(start())
    return wallet


def wait_for(predicate, timeout: float = 10.0, step: float = 0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    raise AssertionError("condition not met in time")
