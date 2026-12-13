"""Build batches from message time, preserved assignments and reply metadata."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID, uuid5

from second_brain.telegram.normalize import Intent

FORWARD_GAP = timedelta(seconds=2)


@dataclass(frozen=True)
class BatchMessage:
    id: int
    capture_id: UUID
    document_id: UUID
    revision_id: UUID
    occurred_at: datetime
    intent: Intent
    reply_to: int | None
    grouped_id: int | None
    origin: str
    text: str = field(repr=False)
    retained_until: datetime | None
    derived_until: datetime | None = None


@dataclass(frozen=True)
class Member:
    message: BatchMessage
    series_id: int


def time_order(member: Member) -> tuple[datetime, int]:
    return member.message.occurred_at, member.message.id


def adjacent_forwards(left: BatchMessage, right: BatchMessage) -> bool:
    return (
        left.intent is Intent.SELECTION and right.intent is Intent.SELECTION
        and left.reply_to is None and right.reply_to is None
        and timedelta(0) <= right.occurred_at - left.occurred_at <= FORWARD_GAP
    )


def later_forward_positions(
    ordered: list[BatchMessage], assigned: dict[int, tuple[UUID, int]], albums: dict[int, tuple[UUID, int]],
    manual: set[UUID],
) -> dict[int, tuple[UUID, int]]:
    """Find an existing automatic batch for a newly available prefix of its forward series."""
    message_ids = {message.id for message in ordered}
    positions = {}
    following = None
    anchor = None
    for message in reversed(ordered):
        if message.reply_to in message_ids:
            continue
        existing = assigned.get(message.id)
        album = albums.get(message.grouped_id) if message.grouped_id is not None else None
        matched = existing if existing is not None and existing[0] in manual else album or existing
        if matched is not None:
            anchor = matched if matched[0] not in manual else None
        elif anchor is not None and following is not None and adjacent_forwards(message, following):
            positions[message.id] = anchor
        else:
            anchor = None
        following = message
    return positions


def form_batches(
    namespace: UUID, messages: list[BatchMessage], assigned: dict[int, tuple[UUID, int]], manual: set[UUID],
) -> dict[UUID, list[Member]]:
    """Keep existing boundaries and add only messages available in this scope."""
    ordered = sorted(messages, key=lambda message: message.id)
    albums = {message.grouped_id: assigned[message.id] for message in reversed(ordered)
              if message.grouped_id is not None and message.id in assigned}
    following_positions = later_forward_positions(ordered, assigned, albums, manual)
    positions = dict(assigned)
    previous_root: BatchMessage | None = None
    for message in ordered:
        parent = positions.get(message.reply_to) if message.reply_to is not None else None
        album = albums.get(message.grouped_id) if message.grouped_id is not None else None
        existing = positions.get(message.id)
        position = existing if existing is not None and existing[0] in manual else parent or album or existing
        if position is None and previous_root is not None and adjacent_forwards(previous_root, message):
            position = positions[previous_root.id]
        if position is None:
            position = following_positions.get(message.id) or (
                uuid5(namespace, f"telegram-batch:{message.capture_id}"), message.id,
            )
        positions[message.id] = position
        if message.grouped_id is not None:
            albums.setdefault(message.grouped_id, position)
        if parent is None:
            previous_root = message if message.reply_to is None else None
    timeline = sorted((Member(message, positions[message.id][1]) for message in ordered), key=time_order)
    roots = connected_roots(timeline)
    preferred = {index: positions[member.message.id] for index, member in enumerate(timeline) if roots[member.message.id] == index}
    pinned = set()
    for member in timeline:
        existing = assigned.get(member.message.id)
        base = roots[member.message.id]
        if existing is not None and existing[0] in manual and base not in pinned:
            preferred[base] = existing
            pinned.add(base)
    result: dict[UUID, list[Member]] = defaultdict(list)
    for member in timeline:
        message = member.message
        existing = assigned.get(message.id)
        batch, series = existing if existing is not None and existing[0] in manual else preferred[roots[message.id]]
        result[batch].append(Member(message, series))
    return dict(result)


def connected_roots(members: list[Member]) -> dict[int, int]:
    """Return the earliest position of each independent reply or album component."""
    order = {member.message.id: index for index, member in enumerate(members)}
    parents = list(range(len(members)))
    albums: dict[int, int] = {}

    def root(index: int) -> int:
        while parents[index] != index:
            index = parents[index]
        return index

    for index, member in enumerate(members):
        message = member.message
        connections = [order[message.reply_to]] if message.reply_to is not None and message.reply_to in order else []
        if message.grouped_id is not None:
            connections.append(albums.setdefault(message.grouped_id, index))
        for connected in connections:
            left, right = sorted((root(index), root(connected)))
            parents[right] = left
    return {message_id: root(index) for message_id, index in order.items()}


def split_points(members: list[Member]) -> tuple[int, ...]:
    roots = connected_roots(members)
    return tuple(member.message.id for index, member in enumerate(members) if index and roots[member.message.id] == index)


def split_members(members: list[Member], before: int) -> tuple[list[Member], list[Member]] | None:
    roots = connected_roots(members)
    boundary = next((index for index, member in enumerate(members) if member.message.id == before), 0)
    if not boundary or roots[before] != boundary:
        return None
    parts: tuple[list[Member], list[Member]] = ([], [])
    series: tuple[dict[int, int], dict[int, int]] = ({}, {})
    for member in members:
        side = int(roots[member.message.id] >= boundary)
        anchor = series[side].setdefault(member.series_id, member.message.id)
        parts[side].append(Member(member.message, anchor))
    return parts
