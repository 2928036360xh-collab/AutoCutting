from .profile import GraphProfile

try:
    from .probe import GraphFeatureProbe  # type: ignore
except ModuleNotFoundError:  # probe.py is optional; only `detect` needs it
    GraphFeatureProbe = None  # type: ignore[assignment]

__all__ = ["GraphFeatureProbe", "GraphProfile"]
