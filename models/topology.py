"""Validated summary of the expected GNS3 topology."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TopologySummary:
    project_name: str
    project_id: str
    router_count: int
    link_count: int
    edges: tuple[tuple[str, str], ...]
