import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, SupportsIndex, cast


class Datetime:
    def __init__(self, dt: str):
        self.dt = dt

    def __str__(self) -> str:
        """
        Renders the datetime as a valid SurrealQL datetime literal, e.g.
        ``d"2025-02-03T12:30:45.123456Z"``. The ISO string is JSON-encoded to
        get proper double-quote/backslash escaping.

        Returns:
            The SurrealQL string representation of the datetime.
        """
        return f"d{json.dumps(self.dt)}"

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self.dt!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Datetime):
            return self.dt == other.dt
        return False

    def __hash__(self) -> int:
        return hash(self.dt)


class PreciseDatetime(datetime):
    """A :class:`datetime` that remembers the nanoseconds it cannot store.

    ``datetime`` resolves to microseconds, so decoding a SurrealDB timestamp
    dropped its last three digits. That was not only a display problem: writing
    the value back stored the truncated form, so an ordinary read-modify-write
    destroyed precision *in the database*.

    Instances remain compatible with plain ``datetime`` values, and preserve
    :attr:`nanosecond` when copied, pickled, or written back to SurrealDB.

    Equality, ordering, and hashing use the inherited ``datetime`` behavior
    at microsecond precision. Two instants in the same microsecond can compare
    equal and collapse into one set entry. For UTC timestamps returned by
    SurrealDB, use ``(value, value.nanosecond)`` as a key when sorting,
    deduplicating, or choosing a pagination cursor::

        >>> earlier = PreciseDatetime.from_seconds_and_nanos(1767225600, 123456100)
        >>> later = PreciseDatetime.from_seconds_and_nanos(1767225600, 123456900)
        >>> earlier == later
        True
        >>> max([earlier, later], key=lambda value: (value, value.nanosecond)) is later
        True
        >>> len({(value, value.nanosecond) for value in [earlier, later]})
        2

    One limit is inherent: arithmetic goes through ``datetime``'s own
    constructors, which know nothing of the extra field, so a computed result
    carries ``nanosecond == 0``::

        stored.nanosecond                    # 789
        (stored + timedelta(days=1)).nanosecond  # 0
    """

    __slots__ = ("nanosecond",)

    # Declared for readers and type checkers; `__new__` sets it, because
    # `datetime` is immutable and has no `__init__` to assign in.
    nanosecond: int  # pyright: ignore[reportUninitializedInstanceVariable]

    def __new__(
        cls, *args: Any, nanosecond: int = 0, **kwargs: Any
    ) -> "PreciseDatetime":
        if not 0 <= nanosecond <= 999:
            raise ValueError(
                f"nanosecond must be the sub-microsecond remainder (0-999), got {nanosecond}"
            )
        instance = super().__new__(cls, *args, **kwargs)
        object.__setattr__(instance, "nanosecond", nanosecond)
        return instance

    def __reduce_ex__(self, protocol: SupportsIndex) -> tuple[Any, ...]:
        constructor, args = cast(
            tuple[Any, tuple[Any, ...]], super().__reduce_ex__(protocol)
        )
        return constructor, args, (None, {"nanosecond": self.nanosecond})

    @classmethod
    def from_seconds_and_nanos(
        cls, seconds: int, nanoseconds: int
    ) -> "PreciseDatetime":
        """Build one from the ``[seconds, nanoseconds]`` pair SurrealDB sends."""
        microseconds, remainder = divmod(nanoseconds, 1000)
        moment = datetime.fromtimestamp(seconds, timezone.utc) + timedelta(
            microseconds=microseconds
        )
        return cls(
            moment.year,
            moment.month,
            moment.day,
            moment.hour,
            moment.minute,
            moment.second,
            moment.microsecond,
            tzinfo=moment.tzinfo,
            nanosecond=remainder,
        )

    def isoformat_with_nanoseconds(self) -> str:
        """Render with all nine fractional digits, as SurrealDB expects.

        A naive value is read as UTC rather than as the machine's local time.
        ``astimezone`` assumes local for a naive datetime, while the encoder
        hands a plain naive ``datetime`` to cbor2 as UTC - so the same wall
        clock written both ways travelled as two different instants, five hours
        apart on a US East Coast machine and identical on a UTC one. Which of
        the two a value took depended on the host, not on anything the caller
        wrote, and CI runs on UTC so nothing here ever saw the difference.
        """
        moment = self if self.tzinfo is not None else self.replace(tzinfo=timezone.utc)
        utc = moment.astimezone(timezone.utc)
        return (
            utc.strftime("%Y-%m-%dT%H:%M:%S.")
            + f"{utc.microsecond:06d}{self.nanosecond:03d}Z"
        )


_ISO = re.compile(
    r"(?P<base>\d{4}-\d{2}-\d{2}(?:[Tt ]\d{2}:\d{2}(?::\d{2})?)?)"
    r"(?:[.,](?P<fraction>\d{1,9}))?"
    r"(?P<zone>[Zz]|[+-]\d{2}:?\d{2})?"
)


def parse_instant(text: str) -> PreciseDatetime:
    """The instant an ISO 8601 string names, to the nanosecond; with no zone, UTC.

    :raises ValueError: if *text* is not an ISO 8601 datetime.
    """
    match = _ISO.fullmatch(text.strip())
    try:
        if match is None:
            raise ValueError
        moment = datetime.fromisoformat(match["base"].replace("t", "T"))
    except ValueError:
        raise ValueError(
            f"{text!r} is not an ISO 8601 datetime; pass one such as "
            "'2026-01-01T12:00:00Z' or '2026-01-01T12:00:00.123456789+02:00'"
        ) from None
    zone = match["zone"]
    if zone is None or zone in "Zz":
        tz = timezone.utc
    else:
        sign = -1 if zone[0] == "-" else 1
        digits = zone[1:].replace(":", "")
        tz = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:])))
    fraction = (match["fraction"] or "").ljust(9, "0")
    return PreciseDatetime(
        moment.year,
        moment.month,
        moment.day,
        moment.hour,
        moment.minute,
        moment.second,
        int(fraction[:6]),
        tzinfo=tz,
        nanosecond=int(fraction[6:]),
    )
