from __future__ import annotations

from abc import ABC, abstractmethod

from autocutting.graph_model import PropertyGraph


class GraphGenerator(ABC):
    @abstractmethod
    def generate(self) -> PropertyGraph:
        """Produce a backend-agnostic graph instance for analysis or replay."""
