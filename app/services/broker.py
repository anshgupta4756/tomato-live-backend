import asyncio
from collections import deque
from dataclasses import dataclass
from typing import Any

QUEUE_MAXSIZE = 100


@dataclass(frozen=True)
class BrokerEvent:
    event: str
    data: dict[str, Any]


class SubscriberQueue(asyncio.Queue[BrokerEvent]):
    def __init__(self) -> None:
        super().__init__(maxsize=QUEUE_MAXSIZE)
        self._critical_overflow: deque[BrokerEvent] = deque()

    def _refill(self) -> None:
        while self._critical_overflow and not self.full():
            super().put_nowait(self._critical_overflow.popleft())

    async def get(self) -> BrokerEvent:
        self._refill()
        event = await super().get()
        self._refill()
        return event

    def get_nowait(self) -> BrokerEvent:
        self._refill()
        event = super().get_nowait()
        self._refill()
        return event


class EventBroker:
    def __init__(self) -> None:
        self._subscribers: dict[str, set[SubscriberQueue]] = {}

    def subscribe(self, topic: str) -> SubscriberQueue:
        subscription = SubscriberQueue()
        self._subscribers.setdefault(topic, set()).add(subscription)
        return subscription

    def unsubscribe(self, topic: str, subscription: SubscriberQueue) -> None:
        subscribers = self._subscribers.get(topic)
        if subscribers is None:
            return
        subscribers.discard(subscription)
        if not subscribers:
            del self._subscribers[topic]

    def subscriber_count(self, topic: str) -> int:
        return len(self._subscribers.get(topic, ()))

    def publish(self, topic: str, event: str, data: dict[str, Any]) -> None:
        subscribers = self._subscribers.get(topic)
        if not subscribers:
            return
        message = BrokerEvent(event=event, data=data)
        for subscription in tuple(subscribers):
            if subscription._critical_overflow:
                if event != "location":
                    subscription._critical_overflow.append(message)
                continue
            if subscription.full() and not _drop_oldest_location(subscription):
                if event != "location":
                    subscription._critical_overflow.append(message)
                continue
            subscription.put_nowait(message)


def _drop_oldest_location(queue: SubscriberQueue) -> bool:
    # A newer position supersedes an older one, but state-transition events cannot be coalesced.
    retained: list[BrokerEvent] = []
    dropped = False
    while not queue.empty():
        event = asyncio.Queue.get_nowait(queue)
        queue.task_done()
        if event.event == "location" and not dropped:
            dropped = True
        else:
            retained.append(event)
    for event in retained:
        asyncio.Queue.put_nowait(queue, event)
    return dropped


# This broker is intentionally process-local for a single deployable; multiple instances need
# Redis pub/sub (or another shared broker) so subscribers on every instance receive events.
broker = EventBroker()


def order_topic(order_id: str) -> str:
    return f"order:{order_id}"


def rider_topic(rider_id: str) -> str:
    return f"rider:{rider_id}"
