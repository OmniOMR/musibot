"""The broker connection: what a publish does when the connection under it goes.

Only the exchange is faked — what matters is how `Broker.publish` reads the
`CancelledError` aiormq fails a publish with, not RabbitMQ.
"""

import asyncio
from typing import Any

import pytest

from musibot.worker_head.messaging import Broker, PublishInterrupted
from tests.test_model_process import run


class ClosingExchange:
    """Fails every publish the way aiormq does when its connection closes."""

    async def publish(self, message: Any, routing_key: str) -> None:
        raise asyncio.CancelledError


class SilentExchange:
    """Never confirms a publish, so that the publisher can be cancelled mid-way."""

    def __init__(self) -> None:
        self.waiting = asyncio.Event()

    async def publish(self, message: Any, routing_key: str) -> None:
        self.waiting.set()
        await asyncio.Event().wait()


def a_broker(exchange: Any) -> Broker:
    broker = Broker(settings=None)  # type: ignore[arg-type]
    broker._exchanges["musibot.test"] = exchange
    return broker


def test_a_connection_closing_under_a_publish_is_an_error_not_a_cancellation() -> None:
    broker = a_broker(ClosingExchange())

    async def scenario() -> None:
        await broker.publish("musibot.test", "", b"{}")

    with pytest.raises(PublishInterrupted):
        run(scenario)


def test_a_publisher_that_is_cancelled_is_still_cancelled() -> None:
    exchange = SilentExchange()
    broker = a_broker(exchange)

    async def scenario() -> None:
        publishing = asyncio.create_task(broker.publish("musibot.test", "", b"{}"))
        await exchange.waiting.wait()
        publishing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await publishing

    run(scenario)
