"""
tree.py
A minimal behavior-tree engine: leaves test or act on a shared blackboard,
composites decide which children run and in what order.

    root = Selector("root", [
        Sequence("too dry", [Condition("below refill", lambda bb: bb.theta < bb.refill),
                             Action("irrigate", lambda bb: bb.open_valve())]),
        Action("hold", lambda bb: None),
    ])
    root.tick(blackboard)

There is no RUNNING status: the controller makes one decision per hour from
a fresh observation and keeps no state between ticks, so every tick finishes.

Written by Diego Revilla on 27-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence as Seq
from enum import Enum
from typing import Any


class Status(Enum):
    SUCCESS = "success"
    FAILURE = "failure"


class Node(ABC):
    """Every tick is recorded on the blackboard's `trace` (when it has one),
    so a decision can be explained afterwards: which branches were tried and
    which one acted."""

    def __init__(self, name: str):
        self.name = name

    def tick(self, bb: Any) -> Status:
        status = self._tick(bb)
        trace = getattr(bb, "trace", None)
        if trace is not None:
            trace.append((self.name, status))
        return status

    @abstractmethod
    def _tick(self, bb: Any) -> Status: ...

    def describe(self) -> dict:
        """The tree's shape as nested dicts, for drawing it."""
        out = {"name": self.name, "kind": type(self).__name__.lower()}
        children = getattr(self, "children", ())
        if children:
            out["children"] = [c.describe() for c in children]
        return out

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.name!r})"


class Condition(Node):
    """SUCCESS when the predicate holds. Never changes the blackboard."""

    def __init__(self, name: str, predicate: Callable[[Any], bool]):
        super().__init__(name)
        self.predicate = predicate

    def _tick(self, bb: Any) -> Status:
        return Status.SUCCESS if self.predicate(bb) else Status.FAILURE


class Action(Node):
    """Runs its effect and succeeds."""

    def __init__(self, name: str, effect: Callable[[Any], None]):
        super().__init__(name)
        self.effect = effect

    def _tick(self, bb: Any) -> Status:
        self.effect(bb)
        return Status.SUCCESS


class Composite(Node):
    def __init__(self, name: str, children: Seq[Node]):
        super().__init__(name)
        if not children:
            raise ValueError(f"{type(self).__name__} {name!r} needs at least one child")
        self.children = tuple(children)


class Sequence(Composite):
    """AND: ticks the children in order and stops at the first FAILURE."""

    def _tick(self, bb: Any) -> Status:
        # stopping early is what keeps an Action from running when its guard Condition failed
        for child in self.children:
            if child.tick(bb) is Status.FAILURE:
                return Status.FAILURE
        return Status.SUCCESS


class Selector(Composite):
    """OR, also called Fallback: tries the children in priority order and
    stops at the first SUCCESS."""

    def _tick(self, bb: Any) -> Status:
        # the controller's root is a Selector, so its children's order is the rules' priority
        for child in self.children:
            if child.tick(bb) is Status.SUCCESS:
                return Status.SUCCESS
        return Status.FAILURE
