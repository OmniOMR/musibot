"""The `api` service's connection to RabbitMQ.

Everything the service exchanges with the rest of Musibot travels through here:
it publishes execution requests and consumes results, discovery announcements
and logs. The message *shapes* are defined in `core`; this module only moves
their bytes.

It is deliberately thin. The service is async (FastAPI on one event loop), so
publishing and consuming both happen on that loop with no threads to coordinate,
and aio-pika's robust connection handles reconnection underneath.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

import aio_pika
from aio_pika.abc import AbstractExchange, AbstractRobustConnection, ExchangeType
from musibot.core import RabbitSettings

logger = logging.getLogger(__name__)

# A handler is given a raw message body and does something useful with it.
MessageHandler = Callable[[bytes], Awaitable[None]]


class PublishInterrupted(ConnectionError):
    """The connection to RabbitMQ closed while a publish was waiting on it.

    aiormq fails a publish caught in a closing connection with the
    `asyncio.CancelledError` its reader task ended with. That is not a
    cancellation of whoever was publishing, yet it looks exactly like one, and a
    loop that catches `Exception` to survive a broker going away lets it through
    and dies. It killed a production *Worker* when the connection was dropped as
    stuck: its heartbeat took the error for a request to stop, and the process
    exited cleanly instead of waiting for aio-pika to reconnect.

    So it is raised as this instead: a plain error, which any caller already
    prepared for a broker that has gone away handles without knowing about it.
    """


def _being_cancelled() -> bool:
    """Whether the running task has itself been asked to stop."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


class MessagePublisher(Protocol):
    """What a producer of messages needs. Narrow on purpose, so the routes
    depend on this rather than on aio-pika."""

    async def publish(
        self,
        exchange: str,
        routing_key: str,
        body: bytes,
        *,
        expiration_seconds: float | None = None,
        reply_to: str | None = None,
        correlation_id: str | None = None,
    ) -> None: ...


class Broker:
    """A live connection to RabbitMQ, owning one channel.

    Exchanges are declared once (`declare_exchange`) and then referred to by
    name. Nothing here is durable: all of Musibot's state is ephemeral, so a
    broker restart is a system restart.
    """

    def __init__(self, settings: RabbitSettings):
        self._settings = settings
        self._connection: AbstractRobustConnection | None = None
        self._exchanges: dict[str, AbstractExchange] = {}

    async def connect(self) -> None:
        self._connection = await aio_pika.connect_robust(
            host=self._settings.rabbit_host,
            port=self._settings.rabbit_port,
            login=self._settings.rabbit_user,
            password=self._settings.rabbit_password.get_secret_value(),
            virtualhost=self._settings.rabbit_vhost,
        )
        self._channel = await self._connection.channel()
        logger.info(
            "Connected to RabbitMQ at %s:%d", self._settings.rabbit_host, self._settings.rabbit_port
        )

    async def declare_exchange(self, name: str, exchange_type: ExchangeType) -> AbstractExchange:
        """Declare an exchange (idempotent) and remember it for publishing."""
        exchange = await self._channel.declare_exchange(
            name, exchange_type, durable=False, auto_delete=False
        )
        self._exchanges[name] = exchange
        return exchange

    async def publish(
        self,
        exchange: str,
        routing_key: str,
        body: bytes,
        *,
        expiration_seconds: float | None = None,
        reply_to: str | None = None,
        correlation_id: str | None = None,
    ) -> None:
        """Publish a message to a previously declared exchange.

        `expiration_seconds` sets the message's TTL: a request that reaches a
        queue nobody is draining expires rather than being run long after anyone
        cared. `reply_to` and `correlation_id` are how a *Model* execution names
        the queue its result goes back to — the result of a *Model* run belongs
        to the one requester that asked for it, not to a known service.
        """
        message = aio_pika.Message(
            body,
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.NOT_PERSISTENT,
            expiration=expiration_seconds,
            reply_to=reply_to,
            correlation_id=correlation_id,
        )
        try:
            await self._exchanges[exchange].publish(message, routing_key=routing_key)
        except asyncio.CancelledError:
            if _being_cancelled():
                raise
            raise PublishInterrupted(
                f"The connection to RabbitMQ closed while publishing to {exchange!r}"
            )

    async def subscribe(
        self,
        *,
        exchange: str,
        exchange_type: ExchangeType,
        handler: MessageHandler,
        routing_key: str = "",
        queue_name: str = "",
    ) -> None:
        """Consume an exchange, calling `handler` with each message body.

        The queue is exclusive and auto-deleting: it belongs to this one service
        instance and vanishes when the instance disconnects, leaving nothing
        behind to accumulate messages. A `handler` that raises is logged and the
        message dropped — a poison message must not wedge the consumer or be
        redelivered forever.
        """
        declared = self._exchanges.get(exchange) or await self.declare_exchange(
            exchange, exchange_type
        )
        queue = await self._channel.declare_queue(
            queue_name, exclusive=True, auto_delete=True, durable=False
        )
        await queue.bind(declared, routing_key=routing_key)

        async def on_message(message: aio_pika.abc.AbstractIncomingMessage) -> None:
            async with message.process(requeue=False, ignore_processed=True):
                try:
                    await handler(message.body)
                except Exception:
                    logger.exception("Dropping a message that failed to handle on %r", exchange)

        await queue.consume(on_message)
        logger.info("Subscribed to exchange %r", exchange)

    async def declare_reply_queue(self, name: str, handler: MessageHandler) -> None:
        """Consume a queue of this service's own, bound to no exchange.

        Results of *Model* executions come back here rather than through a
        shared exchange, because they belong to the one requester that asked:
        the request carries this queue's name as its `reply_to`, and a *Worker
        Head* publishes the result to it through the default exchange.
        """
        queue = await self._channel.declare_queue(
            name, exclusive=True, auto_delete=True, durable=False
        )

        async def on_message(message: aio_pika.abc.AbstractIncomingMessage) -> None:
            async with message.process(requeue=False, ignore_processed=True):
                try:
                    await handler(message.body)
                except Exception:
                    logger.exception("Dropping a message that failed to handle on %r", name)

        await queue.consume(on_message)
        logger.info("Consuming the reply queue %r", name)

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
            logger.info("Disconnected from RabbitMQ")
