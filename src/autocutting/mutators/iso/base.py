from __future__ import annotations

from abc import ABC, abstractmethod

from autocutting.graph_model import PropertyGraph


class IsomorphicMutator(ABC):
    @abstractmethod
    def mutate(self, graph: PropertyGraph) -> PropertyGraph:
        """Return a graph variant that preserves structure-level equivalence."""
