"""Bounded fair queue: round-robin across members, FIFO within a member (FR 24, Section 7), by priority (S9.2).

A request carries its member's priority rank when it is queued: 0 for everyone, higher for the levels an
administrator assigns (D-56). A higher rank is always served first; within a rank, members take turns and each
member's own requests keep their order. The per-member and queue-wide limits count every rank together.
"""
from collections import OrderedDict, deque


class QueueFull(Exception):
    def __init__(self, scope: str):
        super().__init__(scope)
        self.scope = scope  # "member" or "group"


class FairQueue:
    def __init__(self, per_member: int = 2, group_limit: int = 10):
        self.per_member = per_member
        self.group_limit = group_limit
        # rank -> member -> that member's requests; the OrderedDict's order is the round-robin order
        self._ranks: "dict[int, OrderedDict[str, deque[str]]]" = {}
        self._owner: dict[str, tuple[str, int]] = {}  # request -> (member, rank)

    def __len__(self) -> int:
        return len(self._owner)

    def __contains__(self, request_id: str) -> bool:
        return request_id in self._owner

    def _order(self) -> list[int]:
        return sorted(self._ranks, reverse=True)

    def member_of(self, request_id: str) -> str | None:
        entry = self._owner.get(request_id)
        return entry[0] if entry else None

    def check(self, member_id: str) -> None:
        if len(self) >= self.group_limit:
            raise QueueFull("group")
        if len(self.requests_of(member_id)) >= self.per_member:
            raise QueueFull("member")

    def push(self, member_id: str, request_id: str, rank: int = 0) -> None:
        self.check(member_id)
        self._ranks.setdefault(rank, OrderedDict()).setdefault(member_id, deque()).append(request_id)
        self._owner[request_id] = (member_id, rank)

    def pop(self) -> tuple[str, str] | None:
        for rank in self._order():
            lanes = self._ranks[rank]
            member_id, items = next(iter(lanes.items()))
            request_id = items.popleft()
            del self._owner[request_id]
            lanes.pop(member_id)
            if items:
                lanes[member_id] = items  # move to the back of the round
            if not lanes:
                del self._ranks[rank]
            return member_id, request_id
        return None

    def take(self, request_id: str) -> bool:
        """Start serving `request_id`, which may not be at the front (S7.3: the front request's model may have no
        free deployment). Its member moves to the back of its rank's round, as `pop` does, so fairness holds."""
        entry = self._owner.get(request_id)
        if entry is None or not self.remove(request_id):
            return False
        member_id, rank = entry
        lanes = self._ranks.get(rank)
        if lanes and member_id in lanes:
            lanes[member_id] = lanes.pop(member_id)
        return True

    def remove(self, request_id: str) -> bool:
        entry = self._owner.pop(request_id, None)
        if entry is None:
            return False
        member_id, rank = entry
        lanes = self._ranks[rank]
        items = lanes[member_id]
        items.remove(request_id)
        if not items:
            del lanes[member_id]
        if not lanes:
            del self._ranks[rank]
        return True

    def requests_of(self, member_id: str) -> list[str]:
        return [rid for rank in self._order() for rid in self._ranks[rank].get(member_id, ())]

    def service_order(self) -> list[str]:
        """Projected order in which queued requests will be served: highest rank first, round-robin within."""
        order: list[str] = []
        for rank in self._order():
            lanes = [deque(items) for items in self._ranks[rank].values()]
            while lanes:
                nxt = []
                for lane in lanes:
                    order.append(lane.popleft())
                    if lane:
                        nxt.append(lane)
                lanes = nxt
        return order

    def position(self, request_id: str) -> int | None:
        order = self.service_order()
        return order.index(request_id) + 1 if request_id in order else None
