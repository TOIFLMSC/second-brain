"""Coalesce late and repeated parts of a permitted Telegram album."""

from dataclasses import dataclass

from second_brain.telegram.normalize import Intent, Observation

MAX_ALBUM_MEMBERS = 10


@dataclass(frozen=True)
class PendingPart:
    message_id: int
    first: int
    latest: int
    intent: str
    revision_order: int | None
    edited_at: str | None


@dataclass(frozen=True)
class AlbumProbe:
    grouped_id: int
    through: int
    member_ids: tuple[int, ...]
    pending: tuple[PendingPart, ...]


@dataclass(frozen=True)
class Album:
    peer_id: int
    grouped_id: int
    version: int = 0
    parts: tuple[Observation, ...] = ()

    def apply(self, part: Observation) -> "Album":
        if (
            part.place.peer_id != self.peer_id
            or part.grouped_id != self.grouped_id
            or part.intent is not Intent.PUBLICATION
        ):
            raise ValueError("Part belongs to a different publication")
        known = {value.place.message_id: value for value in self.parts}
        previous = known.get(part.place.message_id)
        if previous is not None and part.position < previous.position:
            return self
        if previous is not None and part.topic_id != previous.topic_id:
            raise ValueError("An album part changed its topic")
        if previous is not None and part.position == previous.position:
            if part != previous:
                raise ValueError("Conflicting album part at the same position")
            return self
        known[part.place.message_id] = part
        changed = previous is None or (part.text, part.mode, part.photo, part.pdf) != (
            previous.text, previous.mode, previous.photo, previous.pdf,
        )
        return Album(
            self.peer_id, self.grouped_id, self.version + int(changed),
            tuple(known[key] for key in sorted(known)),
        )
