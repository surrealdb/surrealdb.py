"""A blocking live subscriber slower than the changes it is sent, on a fake server.

Nothing in the blocking transport reads the socket while the caller handles a
notification, and ``websockets`` stops reading by itself once 16 messages are
unread. SurrealDB 3.3 closes a connection that leaves its notifications unread,
and on older servers the keepalive never saw its pong, so the client closed a
healthy socket. Either way the reconnect carried on without the changes that
were lost, and without an error.

The tests ask for a pong once the notifications are sent. It arrives behind
them, so reading it means they have all been taken off the socket.
"""

import threading
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from websockets.protocol import State

from surrealdb.connections.blocking_ws import BlockingWsSurrealConnection
from surrealdb.connections.reconnect import ReconnectOptions
from surrealdb.errors import ConnectionUnavailableError, UnexpectedResponseError
from tests.unit_tests.fake_surreal import Call, FakeSurreal, RpcFailure

FAST = ReconnectOptions(
    attempts=2, retry_delay=0.01, retry_delay_max=0.02, retry_delay_jitter=0
)

# Well past the 16 unread messages at which ``websockets`` stops reading.
COUNT = 40


@pytest.fixture
def fake() -> Iterator[FakeSurreal]:
    server = FakeSurreal()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def db(fake: FakeSurreal) -> Iterator[BlockingWsSurrealConnection]:
    connection = BlockingWsSurrealConnection(fake.url, reconnect=FAST)
    connection.connect()
    try:
        yield connection
    finally:
        connection.close()


def _push(fake: FakeSurreal, live_id: Any) -> None:
    for n in range(COUNT):
        fake.notify(live_id, "CREATE", {"n": n})


def _everything_sent_is_read(db: BlockingWsSurrealConnection) -> bool:
    assert db.socket is not None
    return db.socket.ping().wait(3)


def _paused(db: BlockingWsSurrealConnection) -> bool:
    assert db.socket is not None
    return db.socket.recv_messages.paused


def _received(subscription: Any) -> list[int]:
    """What the subscription yields, read on a thread so a gap cannot hang."""
    got: list[int] = []

    def read() -> None:
        for change in subscription:
            got.append(change["result"]["n"])
            if len(got) == COUNT:
                break

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(3)
    return got


def test_changes_are_read_while_the_subscriber_is_busy(
    fake: FakeSurreal, db: BlockingWsSurrealConnection
) -> None:
    sub = db.live("person")

    _push(fake, sub)

    assert _everything_sent_is_read(db)
    assert _received(sub) == list(range(COUNT))


def test_changes_are_read_after_a_reconnect(
    fake: FakeSurreal, db: BlockingWsSurrealConnection
) -> None:
    sub = db.live("person")
    dropped = db.socket
    assert dropped is not None
    fake.drop()
    fake.wait_for(lambda: dropped.state is not State.OPEN)
    db.version()

    _push(fake, uuid.UUID(db._registry.resolve(str(sub))))

    assert _everything_sent_is_read(db)
    assert _received(sub) == list(range(COUNT))


def test_changes_already_read_survive_a_reconnect_a_request_makes(
    fake: FakeSurreal, db: BlockingWsSurrealConnection
) -> None:
    sub = db.live("person")
    dropped = db.socket
    assert dropped is not None
    _push(fake, sub)
    assert _everything_sent_is_read(db)
    fake.drop()
    fake.wait_for(lambda: dropped.state is not State.OPEN)

    db.version()

    assert fake.sockets_opened == 2
    assert _received(sub) == list(range(COUNT))


def test_changes_read_as_a_dropped_socket_closes_survive_the_reconnect(
    fake: FakeSurreal,
    db: BlockingWsSurrealConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The websocket's own thread may queue its last messages that late."""
    sub = db.live("person")
    dropped = db.socket
    assert dropped is not None
    _push(fake, sub)
    assert _everything_sent_is_read(db)
    _dropped(fake, db)
    unread = dropped.recv_messages.frames
    late = [unread.get_nowait() for _ in range(COUNT)]
    close = dropped.close

    def close_after_the_last_messages() -> None:
        while late:
            unread.put(late.pop(0))
        close()

    monkeypatch.setattr(dropped, "close", close_after_the_last_messages)

    db.version()

    assert _received(sub) == list(range(COUNT))


def test_an_undecodable_message_does_not_stop_the_reconnect(
    fake: FakeSurreal, db: BlockingWsSurrealConnection
) -> None:
    sub = db.live("person")
    errors: list[Any] = []
    db.subscribe("error", errors.append)
    fake.send_raw(b"\xff")
    _push(fake, sub)
    assert _everything_sent_is_read(db)
    _dropped(fake, db)

    assert db.version() == fake.version

    assert [type(error) for error in errors] == [UnexpectedResponseError]
    assert _received(sub) == list(range(COUNT))


def test_closing_while_another_thread_ends_a_subscription(
    db: BlockingWsSurrealConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    subs = [db.live("person"), db.live("person")]
    first, second = db.live_queues.values()
    put = first[0].put

    def end_the_other(item: Any) -> None:
        db.live_queues.pop(str(subs[1]), None)
        put(item)

    monkeypatch.setattr(first[0], "put", end_the_other)

    db.close()

    assert db.socket is None
    assert second[0].qsize() == 1


def test_subscribing_resumes_a_reader_that_had_already_stopped(
    fake: FakeSurreal, db: BlockingWsSurrealConnection
) -> None:
    live_id = uuid.uuid4()
    _push(fake, live_id)
    fake.wait_for(lambda: _paused(db))

    sub = db.live_of(live_id)

    assert _everything_sent_is_read(db)
    assert _received(sub) == list(range(COUNT))
    assert not _paused(db)


def test_one_of_two_subscriptions_ending_leaves_the_other_read(
    fake: FakeSurreal, db: BlockingWsSurrealConnection
) -> None:
    ended, sub = db.live("person"), db.live("person")
    changes = db.subscribe_live(ended)
    fake.notify(ended.id, "KILLED")
    assert list(changes) == []
    assert list(db.live_queues) == [str(sub)]

    _push(fake, sub)

    assert _everything_sent_is_read(db)
    assert _received(sub) == list(range(COUNT))


def _unread(db: BlockingWsSurrealConnection) -> Any:
    assert db.socket is not None
    return db.socket.recv_messages


class _SubscribedMeanwhile(dict[str, Any]):
    """Live queries that another thread adds to just as they are found empty."""

    def __init__(self, fake: FakeSurreal, db: BlockingWsSurrealConnection) -> None:
        super().__init__()
        self.fake = fake
        self.db = db
        self.armed = False
        self.made: list[Any] = []

    def _subscribe(self) -> None:
        self.made.append(self.db.subscribe_live(uuid.uuid4()))

    def __bool__(self) -> bool:
        if len(self) or not self.armed:
            return len(self) > 0
        locked = _unread(self.db).mutex.locked()
        other = threading.Thread(target=self._subscribe, daemon=True)
        other.start()
        self.fake.wait_for(lambda: len(self) == 1)
        if not locked:
            other.join(3)
        return False


def _ends(changes: list[Any]) -> bool:
    """Drop the last reference to a subscription on another thread."""
    ending = threading.Thread(target=changes.clear, daemon=True)
    ending.start()
    ending.join(3)
    return not ending.is_alive()


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("meanwhile", [False, True])
def test_a_subscription_can_end_while_the_unread_messages_are_locked(
    fake: FakeSurreal, db: BlockingWsSurrealConnection, meanwhile: bool, started: bool
) -> None:
    """The garbage collector may end one on the thread that holds that lock."""
    db.live_queues = queues = _SubscribedMeanwhile(fake, db)
    live_id = db.live("person").id
    changes = [db.subscribe_live(live_id)]
    if started:
        fake.notify(live_id, "CREATE", {"n": 0})
        next(changes[0])
    queues.armed = meanwhile

    with _unread(db).mutex:
        assert _ends(changes)

    if meanwhile:
        fake.wait_for(lambda: len(queues.made) == 1)
        _push(fake, uuid.uuid4())
        assert _everything_sent_is_read(db)
    else:
        fake.wait_for(lambda: _unread(db).high is not None)
        _push(fake, uuid.uuid4())
        fake.wait_for(lambda: _paused(db))
        db.version()


def test_a_subscription_made_as_another_ends_is_still_read(
    fake: FakeSurreal, db: BlockingWsSurrealConnection
) -> None:
    db.live_queues = queues = _SubscribedMeanwhile(fake, db)
    changes = [db.subscribe_live(db.live("person").id)]
    queues.armed = True

    assert _ends(changes)
    fake.wait_for(lambda: len(queues.made) == 1)

    _push(fake, uuid.uuid4())

    assert _everything_sent_is_read(db)


def test_unread_messages_are_limited_again_once_an_iteration_is_closed(
    fake: FakeSurreal, db: BlockingWsSurrealConnection
) -> None:
    live_id = db.live("person").id
    changes = db.subscribe_live(live_id)
    fake.notify(live_id, "CREATE", {"n": 0})
    next(changes)
    changes.close()

    _push(fake, live_id)

    fake.wait_for(lambda: _paused(db))
    # Closing waits out its handshake behind messages left unread.
    db.version()


def test_unread_messages_are_limited_again_once_a_subscription_is_dropped_unread(
    fake: FakeSurreal, db: BlockingWsSurrealConnection
) -> None:
    live_id = db.live("person").id
    assert db.live_queues == {}

    _push(fake, live_id)

    fake.wait_for(lambda: _paused(db))
    db.version()


def _refuse(call: Call) -> Any:
    raise RpcFailure("refused")


def _killed_elsewhere(fake: FakeSurreal, db: BlockingWsSurrealConnection) -> None:
    fake.notify(next(iter(db.live_queues)), "KILLED")
    db.version()


def _closed(fake: FakeSurreal, db: BlockingWsSurrealConnection) -> None:
    db.close()
    db.version()


def _dropped(fake: FakeSurreal, db: BlockingWsSurrealConnection) -> None:
    dropped = db.socket
    assert dropped is not None
    fake.drop()
    fake.wait_for(lambda: dropped.state is not State.OPEN)


def _reconnected(fake: FakeSurreal, db: BlockingWsSurrealConnection) -> None:
    _dropped(fake, db)
    db.version()


def _not_restarted(fake: FakeSurreal, db: BlockingWsSurrealConnection) -> None:
    fake.respond("live", _refuse)
    _reconnected(fake, db)


def _given_up(fake: FakeSurreal, db: BlockingWsSurrealConnection) -> None:
    fake.accepting = False
    _dropped(fake, db)
    with pytest.raises(ConnectionUnavailableError):
        db.version()
    fake.accepting = True
    db.version()


@pytest.mark.parametrize(
    ("managed", "end"),
    [
        pytest.param(True, lambda _, db: db.kill(*db.live_queues), id="kill"),
        pytest.param(True, lambda _, db: db.reset(), id="reset"),
        pytest.param(True, _closed, id="close"),
        pytest.param(True, _killed_elsewhere, id="killed-elsewhere"),
        pytest.param(True, _not_restarted, id="not-restarted"),
        pytest.param(True, _given_up, id="reconnect-given-up"),
        pytest.param(False, _reconnected, id="live-of-dropped"),
    ],
)
def test_an_ended_subscription_still_in_scope_does_not_lift_the_limit(
    fake: FakeSurreal,
    db: BlockingWsSurrealConnection,
    managed: bool,
    end: Callable[[FakeSurreal, BlockingWsSurrealConnection], None],
) -> None:
    sub = db.live("person") if managed else db.live_of(uuid.uuid4())
    end(fake, db)
    assert not sub.is_alive

    _push(fake, uuid.uuid4())

    fake.wait_for(lambda: _paused(db))
    db.version()
