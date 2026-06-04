"""Phase 3-a plan-equivalence fuzz lane.

Independent of the partition-cutting oracle: each round loads ONE random
graph into ONE backend, runs a curated set of seed Cypher queries plus
their rewritten variants (see :mod:`autocutting.oracle.variant_generator`)
against that same loaded graph, and asserts identical bag results.

Differences vs. ``MultiBackendCampaign``:
  * no partitioning, no cross-backend comparison, no APR/planner oracles
  * variant set is derived per-query from the generator's 6 rewrite rules
  * mismatches dump to ``<out>/bugs/`` with a stable signature derived from
    (backend, rule, normalized base_query); harness/parser errors go to
    ``<out>/noise/``.
"""
from __future__ import annotations

import hashlib
import json
import random
import signal
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from autocutting.adapters.base import GraphAdapter
from autocutting.fuzz.error_classifier import classify_exception as classify_error_msg
from autocutting.fuzz.randomizer import FuzzRandomizer
from autocutting.graph_model import PropertyGraph
from autocutting.oracle.plan_equivalence import (
    PlanEquivalenceViolation,
    canonical_bag,
    verify_plan_equivalence,
)
from autocutting.oracle.variant_generator import Variant, generate_variants

AdapterFactory = Callable[[], GraphAdapter]


@dataclass(frozen=True, slots=True)
class SeedQuery:
    """A Cypher query template that exercises >=1 rewrite rule.

    ``needs_anchor`` queries embed a real ``node_id`` from the random graph.
    """

    name: str
    template: str
    needs_anchor: bool = False


SEED_QUERIES: tuple[SeedQuery, ...] = (
    SeedQuery(
        name="r1_match_where",
        template="MATCH (a) WHERE a.node_id = '{anchor}' RETURN a.node_id",
        needs_anchor=True,
    ),
    SeedQuery(
        name="r2_optional_isnull",
        template=(
            "MATCH (a) OPTIONAL MATCH (a)-[]->(b) WITH a, b WHERE b IS NULL "
            "RETURN a.node_id AS leaf"
        ),
    ),
    SeedQuery(
        name="r3_count_star",
        template="MATCH (n) RETURN count(*) AS c",
    ),
    SeedQuery(
        name="r4_distinct",
        template="MATCH (a)-[]->(b) RETURN DISTINCT a.node_id, b.node_id",
    ),
    SeedQuery(
        name="r5_and_commute",
        template=(
            "MATCH (a)-[]->(b) WHERE a.node_id <> b.node_id "
            "AND a.node_id < b.node_id RETURN a.node_id, b.node_id"
        ),
    ),
    SeedQuery(
        name="r6_union_all",
        template=(
            "MATCH (a) RETURN a.node_id AS id "
            "UNION ALL "
            "MATCH (a)-[]->(b) RETURN b.node_id AS id"
        ),
    ),
)


@dataclass(slots=True)
class PlanEquivIterationResult:
    iter_id: int
    backend: str
    seed_name: str
    base_query: str
    error: str | None = None
    error_class: str | None = None
    violations: list[PlanEquivalenceViolation] = field(default_factory=list)


@dataclass(slots=True)
class PlanEquivCampaignReport:
    iterations: int = 0
    bugs: int = 0
    noise: int = 0
    new_signatures: set[str] = field(default_factory=set)


def _signature(backend: str, rule: str, base_query: str) -> str:
    h = hashlib.sha256()
    h.update(backend.encode("utf-8"))
    h.update(b"|")
    h.update(rule.encode("utf-8"))
    h.update(b"|")
    h.update(" ".join(base_query.split()).encode("utf-8"))
    return h.hexdigest()[:16]


def _serialise(rows: list[Any]) -> list[Any]:
    out: list[Any] = []
    for r in rows[:200]:
        if isinstance(r, dict):
            out.append({str(k): _scalar(v) for k, v in r.items()})
        elif hasattr(r, "_asdict"):
            out.append({str(k): _scalar(v) for k, v in r._asdict().items()})  # type: ignore[attr-defined]
        elif isinstance(r, (list, tuple)):
            out.append([_scalar(x) for x in r])
        else:
            out.append(_scalar(r))
    return out


def _scalar(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        try:
            if v != v:  # NaN
                return None
        except Exception:
            return None
        return v
    try:
        return str(v)
    except Exception:
        return repr(v)


def _pick_anchor(graph: PropertyGraph, rng: random.Random) -> str | None:
    nodes = list(graph.nodes.keys())
    if not nodes:
        return None
    return rng.choice(nodes)


def _normalise_rows(raw: Any) -> list[Any]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    # kuzu: QueryResult.get_as_df() but adapters typically already return rows.
    if hasattr(raw, "__iter__"):
        try:
            return list(raw)
        except Exception:
            return []
    return [raw]


class PlanEquivalenceCampaign:
    """Per-backend per-round runner for the plan-equivalence oracle."""

    def __init__(
        self,
        *,
        adapter_factories: dict[str, AdapterFactory],
        randomizer: FuzzRandomizer,
        bug_dump_dir: str | Path | None = None,
        noise_dump_dir: str | Path | None = None,
        round_timeout_s: float = 60.0,
        on_progress: Callable[[PlanEquivIterationResult, PlanEquivCampaignReport], None] | None = None,
    ) -> None:
        if not adapter_factories:
            raise ValueError("PlanEquivalenceCampaign needs at least one backend factory.")
        self._factories = dict(adapter_factories)
        self._pool = list(self._factories.keys())
        self._randomizer = randomizer
        self._bug_dump_dir = Path(bug_dump_dir) if bug_dump_dir else None
        self._noise_dump_dir = Path(noise_dump_dir) if noise_dump_dir else None
        for d in (self._bug_dump_dir, self._noise_dump_dir):
            if d is not None:
                d.mkdir(parents=True, exist_ok=True)
        self._round_timeout_s = float(round_timeout_s)
        self._on_progress = on_progress
        self._stop = False
        self._seen_sigs: set[str] = set()

    def request_stop(self, *_: object) -> None:
        self._stop = True

    def run(
        self,
        *,
        max_iterations: int | None = None,
        max_seconds: float | None = None,
    ) -> PlanEquivCampaignReport:
        previous_handler = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, self.request_stop)
        report = PlanEquivCampaignReport()
        start = time.time()
        try:
            while not self._stop:
                if max_iterations is not None and report.iterations >= max_iterations:
                    break
                if max_seconds is not None and (time.time() - start) >= max_seconds:
                    break
                iter_id = report.iterations + 1
                result = self._run_round(iter_id)
                report.iterations = iter_id
                if result.violations:
                    for v in result.violations:
                        sig = _signature(v.backend, v.rule, v.base_query)
                        if sig not in self._seen_sigs:
                            self._seen_sigs.add(sig)
                            report.new_signatures.add(sig)
                        report.bugs += 1
                        self._dump_bug(sig, result, v)
                elif result.error is not None:
                    report.noise += 1
                    self._dump_noise(result)
                if self._on_progress is not None:
                    try:
                        self._on_progress(result, report)
                    except Exception:
                        pass
        finally:
            signal.signal(signal.SIGINT, previous_handler)
        return report

    def _run_round(self, iter_id: int) -> PlanEquivIterationResult:
        case = self._randomizer.next_case()
        graph = case.graph
        backend = random.choice(self._pool)
        seed = random.choice(SEED_QUERIES)
        rng = random.Random(iter_id * 6151 ^ hash(backend))
        anchor = _pick_anchor(graph, rng) if seed.needs_anchor else ""
        base_query = seed.template.format(anchor=anchor) if seed.needs_anchor else seed.template
        if seed.needs_anchor and not anchor:
            return PlanEquivIterationResult(
                iter_id=iter_id, backend=backend, seed_name=seed.name,
                base_query=base_query, error="empty_graph", error_class="empty_graph",
            )

        adapter = None
        try:
            try:
                adapter = self._factories[backend]()
            except Exception as exc:
                return PlanEquivIterationResult(
                    iter_id=iter_id, backend=backend, seed_name=seed.name,
                    base_query=base_query,
                    error=f"adapter_init: {type(exc).__name__}: {exc}",
                    error_class="backend_unavailable",
                )
            try:
                adapter.reset()
                adapter.load_graph(graph)
            except Exception as exc:
                return PlanEquivIterationResult(
                    iter_id=iter_id, backend=backend, seed_name=seed.name,
                    base_query=base_query,
                    error=f"load_graph: {type(exc).__name__}: {exc}",
                    error_class=classify_error_msg(str(exc)),
                )

            variants = generate_variants(base_query)
            if not variants:
                return PlanEquivIterationResult(
                    iter_id=iter_id, backend=backend, seed_name=seed.name,
                    base_query=base_query,
                )

            errors: list[str] = []

            def execute(q: str) -> list[Any]:
                try:
                    return _normalise_rows(adapter.run_query(q))
                except Exception as exc:
                    errors.append(f"{type(exc).__name__}: {exc}")
                    raise

            try:
                result = verify_plan_equivalence(
                    backend=backend, base_query=base_query, execute=execute,
                    variants=variants,
                )
            except Exception as exc:
                msg = errors[-1] if errors else f"{type(exc).__name__}: {exc}"
                return PlanEquivIterationResult(
                    iter_id=iter_id, backend=backend, seed_name=seed.name,
                    base_query=base_query, error=msg,
                    error_class=classify_error_msg(msg),
                )

            return PlanEquivIterationResult(
                iter_id=iter_id, backend=backend, seed_name=seed.name,
                base_query=base_query, violations=list(result.violations),
            )
        finally:
            if adapter is not None:
                try:
                    adapter.close()
                except Exception:
                    pass

    def _dump_bug(self, sig: str, iter_res: PlanEquivIterationResult,
                  v: PlanEquivalenceViolation) -> None:
        if self._bug_dump_dir is None:
            return
        payload = {
            "kind": "plan_equivalence_violation",
            "signature": sig,
            "iter": iter_res.iter_id,
            "backend": v.backend,
            "rule": v.rule,
            "seed_name": iter_res.seed_name,
            "base_query": v.base_query,
            "variant_query": v.variant_query,
            "base_bag_len": v.base_bag_len,
            "variant_bag_len": v.variant_bag_len,
            "only_in_base_sample": [list(r) for r in v.diff_only_in_base],
            "only_in_variant_sample": [list(r) for r in v.diff_only_in_variant],
        }
        path = self._bug_dump_dir / f"{sig}.json"
        path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")

    def _dump_noise(self, iter_res: PlanEquivIterationResult) -> None:
        if self._noise_dump_dir is None or iter_res.error is None:
            return
        h = hashlib.sha256()
        h.update(iter_res.backend.encode())
        h.update((iter_res.error_class or "").encode())
        h.update(iter_res.base_query.encode())
        sig = h.hexdigest()[:16]
        path = self._noise_dump_dir / f"noise_{sig}.json"
        if path.exists():
            return
        payload = {
            "kind": "plan_equivalence_noise",
            "iter": iter_res.iter_id,
            "backend": iter_res.backend,
            "seed_name": iter_res.seed_name,
            "base_query": iter_res.base_query,
            "error_class": iter_res.error_class,
            "error": iter_res.error,
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
