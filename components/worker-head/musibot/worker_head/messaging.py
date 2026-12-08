"""A *Worker Head's* connection to RabbitMQ.

Thin, like the `api` service's counterpart, and separate from it on purpose: a
*Worker Head* is installed next to a *Model*, often into that model's own
virtual environment, so it stays as small as it can be and depends only on
`core`.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

import aio_pika
from aio_pika.abc import AbstractExchange, AbstractRobustConnection, ExchangeType
from musibot.core import RabbitSettings
from musibot.core.execution import QueueDeclaration

logger = logging.getLogger(__name__)

MessageHandler = Callable[[bytes], Awaitable[None]]


@dataclass
class WorkMessage:
    """A work request, with the AMQP properties that say where to answer.

    Where the result goes is not in the payload — it is `reply_to`, set by
    whoever asked. That is what lets an *Orchestrator Head* and the `api`
    service request the same work and each get its own answer back, without
    either of them appearing in the message a *Model* is asked to run.
    """

    body: bytes
    reply_to: str | None
    correlation_id: str | None


WorkHandler = Callable[[WorkMessage], Awaitable[None]]

DEFAULT_EXCHANGE = ""
"""The nameless exchange, which routes to the queue named by the routing key.
How a result reaches the `reply_to` queue of whoever asked for the work."""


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
    """What a producer of messages needs, so that the worker can be tested
    without RabbitMQ."""

    async def publish(
        self,
        exchange: str,
        routing_key: str,
        body: bytes,
        *,
        expiration_seconds: float | None = None,
        correlation_id: str | None = None,
    ) -> None: ...


class Broker:
    """A live connection to RabbitMQ, owning one channel."""

    def __init__(self, settings: RabbitSettings):
        self._settings = settings
        self._connection: AbstractRobustConnection | None = None
        self._exchanges: dict[str, AbstractExchange] = {}

    async def connect(self, *, prefetch_count: int = 1) -> None:
        """Open the connection.

        The prefetch is small because a *Model* handles one command at a time:
        holding more messages here would only keep them from a *Worker* that is
        free to run them.
        """
        self._connection = await aio_pika.connect_robust(
            host=self._settings.rabbit_host,
            port=self._settings.rabbit_port,
            login=self._settings.rabbit_user,
            password=self._settings.rabbit_password.get_secret_value(),
            virtualhost=self._settings.rabbit_vhost,
        )
        self._channel = await self._connection.channel()
        await self._channel.set_qos(prefetch_count=prefetch_count)
        logger.info(
            "Connected to RabbitMQ at %s:%d", self._settings.rabbit_host, self._settings.rabbit_port
        )

    async def declare_exchange(self, name: str, exchange_type: ExchangeType) -> AbstractExchange:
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
        correlation_id: str | None = None,
    ) -> None:
        """Publish to a declared exchange, or to the default one when unnamed."""
        message = aio_pika.Message(
            body,
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.NOT_PERSISTENT,
            expiration=expiration_seconds,
            correlation_id=correlation_id,
        )
        target = (
            self._channel.default_exchange
            if exchange == DEFAULT_EXCHANGE
            else self._exchanges[exchange]
        )
        try:
            await target.publish(message, routing_key=routing_key)
        except asyncio.CancelledError:
            if _being_cancelled():
                raise
            raise PublishInterrupted(
                f"The connection to RabbitMQ closed while publishing to {exchange!r}"
            )

    async def consume_work(
        self,
        *,
        work_queue: QueueDeclaration,
        exchange: str,
        routing_key: str,
        handler: WorkHandler,
    ) -> None:
        """Consume the shared work queue for this *Worker's* one *Model*.

        How that queue is declared is not decided here — it comes from `core`,
        because every process declaring it has to agree and RabbitMQ refuses the
        ones that do not. See `musibot.core.execution.QueueDeclaration`.

        A message is acknowledged the instant execution begins, never when it
        ends: a *Worker* that crashes mid-execution must not have its work
        redelivered and the model run twice. The execution simply times out
        from the `api` service's point of view instead. That part *is* decided
        here — it is this head's policy about its own model, not something
        another process could contradict.
        """
        declared = self._exchanges.get(exchange) or await self.declare_exchange(
            exchange, ExchangeType.DIRECT
        )
        queue = await self._channel.declare_queue(
            work_queue.name,
            exclusive=work_queue.exclusive,
            auto_delete=work_queue.auto_delete,
            durable=work_queue.durable,
        )
        await queue.bind(declared, routing_key=routing_key)

        async def on_message(message: aio_pika.abc.AbstractIncomingMessage) -> None:
            await message.ack()
            work = WorkMessage(
                body=message.body,
                reply_to=message.reply_to,
                correlation_id=message.correlation_id,
            )
            try:
                await handler(work)
            except Exception:
                logger.exception("Dropping a work message that failed to handle")

        await queue.consume(on_message)
        logger.info("Consuming %r for routing key %r", work_queue.name, routing_key)

    async def subscribe(
        self,
        *,
        exchange: str,
        exchange_type: ExchangeType,
        handler: MessageHandler,
    ) -> None:
        """Consume a fanout exchange on a queue belonging to this process alone."""
        declared = self._exchanges.get(exchange) or await self.declare_exchange(
            exchange, exchange_type
        )
        queue = await self._channel.declare_queue("", exclusive=True, auto_delete=True)
        await queue.bind(declared)

        async def on_message(message: aio_pika.abc.AbstractIncomingMessage) -> None:
            async with message.process(requeue=False, ignore_processed=True):
                try:
                    await handler(message.body)
                except Exception:
                    logger.exception("Dropping a message that failed to handle on %r", exchange)

        await queue.consume(on_message)
        logger.info("Subscribed to exchange %r", exchange)

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
            logger.info("Disconnected from RabbitMQ")
