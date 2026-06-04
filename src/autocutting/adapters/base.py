from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Mapping

from autocutting.graph_model import PropertyGraph


class GraphAdapter(ABC):
    @property
    @abstractmethod
    def backend_name(self) -> str:
        """Return the backend name for logging and routing."""

    @abstractmethod
    def connect(self) -> None:
        """Initialize any backend connection state."""

    @abstractmethod
    def close(self) -> None:
        """Release backend resources."""

    @abstractmethod
    def reset(self) -> None:
        """Clear the underlying graph storage."""

    @abstractmethod
    def load_graph(self, graph: PropertyGraph) -> None:
        """Persist a backend-agnostic graph into the current backend."""

    @abstractmethod
    def export_graph(self) -> PropertyGraph:
        """Read the current backend graph into the shared in-memory model."""

    @abstractmethod
    def run_query(
        self,
        query: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> Any:
        """Execute a backend-specific query and return the raw result."""
