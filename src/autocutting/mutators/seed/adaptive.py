from __future__ import annotations

import heapq
import itertools
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping


@dataclass(slots=True, frozen=True)
class StrategyHintKey:
    cutting_strategy: str
    optimizer_hint: str


@dataclass(slots=True, frozen=True)
class AdaptiveSeedCandidate:
    cutting_strategy: str
    optimizer_hint: str
    cutting_parameters: dict[str, Any]
    feature_signature_count: int
    feature_signatures: tuple[str, ...]
    triggered_operators: tuple[str, ...]
    seed_size_bucket: str | None = None
    query_family: str | None = None
    topology: str | None = None
    variant_id: int | None = None
    parent_combination: StrategyHintKey | None = None

    @property
    def priority(self) -> int:
        return self.feature_signature_count


@dataclass(slots=True)
class _CombinationState:
    key: StrategyHintKey
    cutting_parameters: dict[str, Any]
    seed_size_bucket: str | None = None
    query_family: str | None = None
    topology: str | None = None
    feature_signatures: set[str] = field(default_factory=set)
    triggered_operators: set[str] = field(default_factory=set)
    version: int = 0
    variants_spawned: bool = False


class AdaptiveSeedMutator:
    def __init__(
        self,
        *,
        perturbation_ratio: float = 0.2,
        variant_count: int = 10,
    ) -> None:
        if perturbation_ratio <= 0:
            raise ValueError("perturbation_ratio must be positive.")
        if variant_count <= 0:
            raise ValueError("variant_count must be positive.")

        self._perturbation_ratio = perturbation_ratio
        self._variant_count = variant_count
        self._heap: list[tuple[int, int, str, StrategyHintKey | None, int | None, AdaptiveSeedCandidate]] = []
        self._entry_counter = itertools.count()
        self._states: dict[StrategyHintKey, _CombinationState] = {}

    def register_observation(
        self,
        cutting_strategy: str,
        optimizer_hint: str,
        cutting_parameters: Mapping[str, Any],
        new_feature_signatures: Iterable[str],
        *,
        new_operators: Iterable[str] | None = None,
        operator_pairs: Iterable[tuple[str, str]] | None = None,
        seed_size_bucket: str | None = None,
        query_family: str | None = None,
        topology: str | None = None,
    ) -> list[AdaptiveSeedCandidate]:
        key = StrategyHintKey(cutting_strategy, optimizer_hint)
        state = self._states.get(key)
        if state is None:
            state = _CombinationState(
                key=key,
                cutting_parameters=dict(cutting_parameters),
            )
            self._states[key] = state
        else:
            state.cutting_parameters = dict(cutting_parameters)
        state.seed_size_bucket = seed_size_bucket
        state.query_family = query_family
        state.topology = topology

        state.feature_signatures.update(str(signature) for signature in new_feature_signatures)
        state.triggered_operators.update(
            self._normalize_operators(new_operators, operator_pairs)
        )
        state.version += 1

        base_candidate = self._build_base_candidate(state)
        self._push_candidate(base_candidate, state.key, state.version)

        if len(state.triggered_operators) > 3 and not state.variants_spawned:
            state.variants_spawned = True
            variants = self._derive_variants(base_candidate)
            for variant in variants:
                self._push_candidate(variant, None, None)
            return variants

        return []

    def pop_next(self) -> AdaptiveSeedCandidate:
        while self._heap:
            _, _, entry_kind, key, version, candidate = heapq.heappop(self._heap)
            if entry_kind == "variant":
                return candidate

            if key is None or version is None:
                continue
            state = self._states.get(key)
            if state is None or state.version != version:
                continue
            return candidate

        raise IndexError("AdaptiveSeedMutator priority queue is empty.")

    def _build_base_candidate(self, state: _CombinationState) -> AdaptiveSeedCandidate:
        return AdaptiveSeedCandidate(
            cutting_strategy=state.key.cutting_strategy,
            optimizer_hint=state.key.optimizer_hint,
            cutting_parameters=dict(state.cutting_parameters),
            feature_signature_count=len(state.feature_signatures),
            feature_signatures=tuple(sorted(state.feature_signatures)),
            triggered_operators=tuple(sorted(state.triggered_operators)),
            seed_size_bucket=state.seed_size_bucket,
            query_family=state.query_family,
            topology=state.topology,
        )

    def _push_candidate(
        self,
        candidate: AdaptiveSeedCandidate,
        key: StrategyHintKey | None,
        version: int | None,
    ) -> None:
        entry_kind = "variant" if candidate.variant_id is not None else "base"
        heapq.heappush(
            self._heap,
            (
                -candidate.priority,
                next(self._entry_counter),
                entry_kind,
                key,
                version,
                candidate,
            ),
        )

    def _derive_variants(
        self,
        candidate: AdaptiveSeedCandidate,
    ) -> list[AdaptiveSeedCandidate]:
        numeric_keys = [
            key
            for key, value in candidate.cutting_parameters.items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        ]
        if not numeric_keys:
            return []

        factors = self._perturbation_factors()
        parent_key = StrategyHintKey(candidate.cutting_strategy, candidate.optimizer_hint)
        variants: list[AdaptiveSeedCandidate] = []
        for variant_id, factor in enumerate(factors, start=1):
            perturbed = dict(candidate.cutting_parameters)
            for key in numeric_keys:
                perturbed[key] = self._perturb_numeric_value(perturbed[key], factor)
            variants.append(
                AdaptiveSeedCandidate(
                    cutting_strategy=candidate.cutting_strategy,
                    optimizer_hint=candidate.optimizer_hint,
                    cutting_parameters=perturbed,
                    feature_signature_count=candidate.feature_signature_count,
                    feature_signatures=candidate.feature_signatures,
                    triggered_operators=candidate.triggered_operators,
                    seed_size_bucket=candidate.seed_size_bucket,
                    query_family=candidate.query_family,
                    topology=candidate.topology,
                    variant_id=variant_id,
                    parent_combination=parent_key,
                )
            )
        return variants

    def _perturbation_factors(self) -> list[float]:
        if self._variant_count == 1:
            return [0.0]

        step = (2 * self._perturbation_ratio) / (self._variant_count - 1)
        return [
            -self._perturbation_ratio + (index * step)
            for index in range(self._variant_count)
        ]

    def _perturb_numeric_value(self, value: int | float, factor: float) -> int | float:
        mutated = value * (1 + factor)
        if isinstance(value, int) and not isinstance(value, bool):
            return int(round(mutated))
        return mutated

    def _normalize_operators(
        self,
        new_operators: Iterable[str] | None,
        operator_pairs: Iterable[tuple[str, str]] | None,
    ) -> set[str]:
        operators = {str(operator) for operator in (new_operators or [])}
        for parent, child in operator_pairs or []:
            operators.add(str(parent))
            operators.add(str(child))
        return operators
