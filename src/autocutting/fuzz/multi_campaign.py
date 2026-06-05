"""Unified multi-backend fuzz campaign.

This is the single entry point for cross-system metamorphic + differential
testing. Each round:

1. ``FuzzRandomizer`` produces ONE :class:`FuzzCase` (graph + cypher template
   + partition strategy).
2. The selected partitioner cuts the graph into blocks.
3. We sample ``per_round_min .. per_round_max`` backends from the configured
   pool (defaults to 1-2). Sampling is RNG-deterministic given the case seed,
   so a campaign replay re-picks the exact same backends per round.
4. The same query text is executed on every sampled backend.
   SubtractiveOracle may compose a full-graph result from one backend with
   block-subgraph rows from other backends, while the lossy partition oracle
   intentionally verifies full and block rows from one backend.
5. Traditional full-graph cross-backend diffs remain as a secondary signal
    when at least two backends complete, using :class:`DifferentialRunner` to
    canonicalize rows uniformly across backends.
6. Any bug is persisted with a single JSON payload that explicitly names
   every participating backend, the cypher executed, the partition layout,
   and the minimal CREATE statement to rebuild the graph.

Compared to :class:`FuzzCampaign`, this orchestrator
* compares any pair of backends (not only X-vs-NetworkX),
* uses one canonical row comparator everywhere (no per-engine ad hoc paths
  that historically produced false positives),
* records the full participant list in the bug payload,
* runs at most ``per_round_max`` engines per case (cheaper, friendlier to
  small-RAM environments).
"""

from __future__ import annotations

import json
import copy
import os
import random
import signal
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from autocutting.adapters.base import GraphAdapter
from autocutting.differential import DifferentialRunner
from autocutting.fuzz.error_classifier import (
    AutoBanRegistry,
    classify_exception,
)
from autocutting.oracle import (
    APROracle,
    APRViolation,
    OracleViolation,
    SubtractiveOracle,
    lookup_apr_partner,
)
from autocutting.mutators.seed import AdaptiveSeedCandidate, AdaptiveSeedMutator
from autocutting.query_builder import (
    GENERATED_CYPHER_QUERY,
    CypherQueryBuilder,
    SubgraphRange,
    generated_query_metadata,
    generated_query_is_lossy_safe,
    resolve_generated_query_type,
)
from autocutting.runtime import QueryExecutor

from .campaign import (
    AdapterFactory,
    _annotate,
    _build_query,
    _build_reproduction,
    _case_summary,
    _normalize_row,
    _select_partitioner,
)
from .corpus import BugRecord, FuzzCorpus
from .gqs_lite import diff_expected, expected_rows
from .multi_registry import (
    QUERY_BACKEND_COMPAT as _QUERY_BACKEND_COMPAT,
    QUERY_ORACLE_MODE as _QUERY_ORACLE_MODE,
    LOSSY_ORACLE_TEMPLATES as _LOSSY_ORACLE_TEMPLATES,
    SUBTRACTIVE_REDUCERS as _SUBTRACTIVE_REDUCERS,
)
from .randomizer import FuzzCase, FuzzRandomizer, PATH_TEMPLATE_HOP_CAP


@dataclass(slots=True)
class MultiIterationResult:
    case: FuzzCase
    participants: list[str]
    bug_kind: str | None
    bug_signature: str | None
    new_bug: bool
    error: str | None
    full_rows: dict[str, int]
    elapsed_ms_full: dict[str, float]
    suppressed_kind: str | None = None
    triage_classification: str | None = None
    backend_errors: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class MultiCampaignReport:
    iterations: int = 0
    bug_iterations: int = 0
    new_bugs: int = 0
    duplicate_bugs: int = 0
    errors: int = 0
    elapsed_seconds: float = 0.0
    bug_signatures: list[str] = field(default_factory=list)
    suppressed_flaky: int = 0
    suppressed_oracle: int = 0


@dataclass(slots=True)
class CrossBackendSubtractiveViolation:
    full_backend: str
    block_backends: list[str]
    violation: OracleViolation


BACKEND_UNAVAILABLE_THRESHOLD: int = 3
_PATH_QUERY_FAMILY: frozenset[str] = frozenset(
    {
        "path",
        "var_path",
        "undirected_path",
        "var_len_zero",
        "length_distribution",
        "named_path_metrics",
        "list_predicate_path",
    }
)


class _BufferedCorpus:
    """Buffer per-round writes until the timeout wrapper commits them."""

    def __init__(self, inner: FuzzCorpus) -> None:
        self._inner = inner
        self._ops: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._dumps: list[tuple[str, dict[str, Any], Path | None]] = []
        self._pending_signatures: set[str] = set()
        self._discarded = False
        self._lock = threading.Lock()

    def _append(self, name: str, *args: Any, **kwargs: Any) -> None:
        with self._lock:
            if self._discarded:
                return
            self._ops.append((name, args, dict(kwargs)))

    def record_coverage_event(self, **kwargs: Any) -> None:
        self._append("record_coverage_event", **kwargs)

    def record_execution(self, **kwargs: Any) -> None:
        self._append("record_execution", **kwargs)

    def record_perf_noise(self, **kwargs: Any) -> None:
        self._append("record_perf_noise", **kwargs)

    def upsert_bug(self, record: BugRecord) -> bool:
        with self._lock:
            if self._discarded:
                return False
            new_bug = (
                record.signature not in self._pending_signatures
                and all(b.signature != record.signature for b in self._inner.list_bugs())
            )
            self._pending_signatures.add(record.signature)
            self._ops.append(("upsert_bug", (record,), {}))
            return new_bug

    def queue_dump(
        self,
        signature: str,
        payload: dict[str, Any],
        bug_dump_dir: Path | None,
    ) -> None:
        if bug_dump_dir is None:
            return
        with self._lock:
            if self._discarded:
                return
            self._dumps.append((signature, payload, bug_dump_dir))

    def flush(self) -> None:
        with self._lock:
            if self._discarded:
                return
            ops = list(self._ops)
            dumps = list(self._dumps)
            self._ops.clear()
            self._dumps.clear()
            self._discarded = True
        for name, args, kwargs in ops:
            getattr(self._inner, name)(*args, **kwargs)
        for signature, payload, bug_dump_dir in dumps:
            target = bug_dump_dir / f"{signature}.json"
            if target.exists():
                continue
            target.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False, default=str),
                encoding="utf-8",
            )

    def discard(self) -> None:
        with self._lock:
            self._ops.clear()
            self._dumps.clear()
            self._pending_signatures.clear()
            self._discarded = True


def _oracle_mode(query: str) -> str:
    return _QUERY_ORACLE_MODE.get(query, "differential")


def _case_query_type(case: FuzzCase) -> str:
    return resolve_generated_query_type(case.query, case.extra)


def _case_oracle_mode(case: FuzzCase, *, lossy_enabled: bool = False) -> str:
    if _case_uses_lossy_oracle(case, lossy_enabled):
        return "partition_lossy"
    return _QUERY_ORACLE_MODE.get(_case_query_type(case), "differential")


def _case_uses_lossy_oracle(case: FuzzCase, enabled: bool) -> bool:
    if not enabled:
        return False
    logical_query = _case_query_type(case)
    if case.query == GENERATED_CYPHER_QUERY:
        return (
            generated_query_is_lossy_safe(case.query, case.extra)
            and logical_query in _LOSSY_ORACLE_TEMPLATES
        )
    return case.query in _LOSSY_ORACLE_TEMPLATES


def _minimum_participants_for_query(
    query: str, configured_min: int, *, pool_size: int
) -> int:
    if pool_size == 1 and query in _SUBTRACTIVE_REDUCERS:
        return configured_min
    if _oracle_mode(query) == "differential":
        return max(configured_min, 2)
    return configured_min


def _coerce_int(
    value: Any,
    *,
    default: int,
    lower: int,
    upper: int,
) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(lower, min(upper, number))


def _bucket_count(value: int) -> str:
    if value <= 0:
        return "0"
    if value < 10:
        return "1-9"
    if value < 100:
        return "10-99"
    if value < 1000:
        return "100-999"
    if value < 10000:
        return "1k-9999"
    return "10k+"


def _seed_size_bucket(value: int) -> str:
    if value <= 12:
        return "3-12"
    if value <= 50:
        return "13-50"
    if value <= 120:
        return "51-120"
    if value <= 260:
        return "121-260"
    return "261+"


def _seed_size_from_bucket(
    bucket: str | None, rng: random.Random, fallback: int
) -> int:
    ranges = {
        "3-12": (3, 12),
        "13-50": (13, 50),
        "51-120": (51, 120),
        "121-260": (121, 260),
        "261+": (261, max(261, fallback)),
    }
    if bucket not in ranges:
        return fallback
    low, high = ranges[bucket]
    return rng.randint(low, high)


def _query_family(query: str) -> str:
    if query.startswith("gds_"):
        return "gds"
    if query in _PATH_QUERY_FAMILY:
        return "path"
    return "cypher"


def _query_for_family(
    queries: Sequence[str], family: str | None, rng: random.Random, fallback: str
) -> str:
    if family is None:
        return fallback
    candidates = [query for query in queries if _query_family(query) == family]
    if not candidates:
        return fallback
    return rng.choice(candidates)


class MultiBackendCampaign:
    """Per-round random multi-backend differential + metamorphic campaign."""

    def __init__(
        self,
        *,
        adapter_factories: dict[str, AdapterFactory],
        corpus: FuzzCorpus,
        randomizer: FuzzRandomizer | None = None,
        per_round_min: int = 1,
        per_round_max: int = 2,
        bug_dump_dir: str | Path | None = None,
        triage_replays: int = 2,
        keep_flaky: bool = False,
        on_progress: Callable[[MultiIterationResult, MultiCampaignReport], None] | None = None,
        planner_diff_rate: float = 0.0,
        round_timeout_s: float = 90.0,
        max_consecutive_hangs: int = 3,
        planner_diff_hints: Sequence[str] = (
            "",
            "CYPHER runtime=slotted",
            "CYPHER planner=cost",
            "CYPHER planner=idp",
            "CYPHER connectComponentsPlanner=greedy",
            "CYPHER connectComponentsPlanner=idp",
            "CYPHER updateStrategy=eager",
            "CYPHER operatorEngine=interpreted",
        ),
        template_ban_path: str | Path | None = None,
        template_timeout_strikes: int = 3,
        max_case_resamples: int = 64,
        adaptive_feedback: bool = False,
        adaptive_rate: float = 0.30,
        use_lossy_partition_oracle: bool = False,
        noise_dump_dir: str | Path | None = None,
        review_dump_dir: str | Path | None = None,
        lossy_replay_attempts: int = 3,
        lossy_replay_min: int = 3,
    ) -> None:
        if not adapter_factories:
            raise ValueError("MultiBackendCampaign needs at least one backend factory.")
        if per_round_min < 1:
            raise ValueError("per_round_min must be >= 1.")
        if per_round_max < per_round_min:
            raise ValueError("per_round_max must be >= per_round_min.")
        if not 0.0 <= planner_diff_rate <= 1.0:
            raise ValueError("planner_diff_rate must be in [0.0, 1.0].")
        if round_timeout_s <= 0:
            raise ValueError("round_timeout_s must be > 0.")
        if max_consecutive_hangs < 1:
            raise ValueError("max_consecutive_hangs must be >= 1.")
        if template_timeout_strikes < 1:
            raise ValueError("template_timeout_strikes must be >= 1.")
        if not 0.0 <= adaptive_rate <= 1.0:
            raise ValueError("adaptive_rate must be in [0.0, 1.0].")
        if lossy_replay_attempts < 1:
            raise ValueError("lossy_replay_attempts must be >= 1.")
        if not 1 <= lossy_replay_min <= lossy_replay_attempts:
            raise ValueError(
                "lossy_replay_min must be in [1, lossy_replay_attempts]."
            )
        self._round_timeout_s = round_timeout_s
        self._max_consecutive_hangs = max_consecutive_hangs
        self._consecutive_hangs = 0
        self._factories = dict(adapter_factories)
        self._pool = list(self._factories.keys())
        self._corpus = corpus
        self._randomizer = randomizer or FuzzRandomizer()
        self._per_round_min = per_round_min
        self._per_round_max = min(per_round_max, len(self._pool))
        self._bug_dump_dir = Path(bug_dump_dir) if bug_dump_dir else None
        if self._bug_dump_dir is not None:
            self._bug_dump_dir.mkdir(parents=True, exist_ok=True)
        self._triage_replays = max(1, triage_replays)
        self._keep_flaky = keep_flaky
        self._on_progress = on_progress
        self._planner_diff_rate = planner_diff_rate
        # Drop empty / duplicate hints; need at least 2 for a meaningful diff.
        self._planner_diff_hints = tuple(
            dict.fromkeys(h.strip() for h in planner_diff_hints)
        )
        self._stop = False
        # Auto-ban registry: tracks (template, backend) → strike count.
        # When a backend repeatedly emits parser_error / unsupported_feature
        # for the same template, we drop it from that template's eligible
        # pool to avoid recording the same root-cause bug repeatedly.
        self._ban_registry = AutoBanRegistry()
        # Persistent template-level ban list: templates are added only after
        # enough timeout strikes, so a single slow round remains operational
        # telemetry instead of permanently removing exploration surface.
        self._template_ban_path = (
            Path(template_ban_path) if template_ban_path else None
        )
        self._template_bans: set[str] = set()
        self._template_timeout_strikes: dict[str, int] = {}
        self._template_timeout_strike_limit = int(template_timeout_strikes)
        if self._template_ban_path is not None and self._template_ban_path.exists():
            try:
                data = json.loads(self._template_ban_path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self._template_bans.update(str(x) for x in data)
            except Exception:
                pass
        self._max_case_resamples = max(1, max_case_resamples)
        self._adaptive = AdaptiveSeedMutator() if adaptive_feedback else None
        self._adaptive_rate = float(adaptive_rate) if adaptive_feedback else 0.0
        self._use_lossy_partition_oracle = bool(use_lossy_partition_oracle)
        # Noise sink for non-logic-bug payloads (exception:*, transient
        # backend failures, parser/unsupported_feature, resource limits,
        # flaky lossy candidates). Defaults to a sibling `noise/` of
        # bug_dump_dir so a fuzz run yields:
        #   <out>/bugs/        — candidate logic bugs (replay-confirmed)
        #   <out>/noise/       — environmental noise (auto-routed)
        #   <out>/noise/flaky/ — lossy candidates that failed replay vote
        if noise_dump_dir is not None:
            self._noise_dump_dir = Path(noise_dump_dir)
        elif self._bug_dump_dir is not None:
            self._noise_dump_dir = self._bug_dump_dir.parent / "noise"
        else:
            self._noise_dump_dir = None
        if self._noise_dump_dir is not None:
            self._noise_dump_dir.mkdir(parents=True, exist_ok=True)
            (self._noise_dump_dir / "flaky").mkdir(parents=True, exist_ok=True)
        # review/ tier: lossy candidates that nearly confirmed (passes
        # >= 2 but < required) — worth a human look, kept out of bugs/.
        if review_dump_dir is not None:
            self._review_dump_dir = Path(review_dump_dir)
        elif self._bug_dump_dir is not None:
            self._review_dump_dir = self._bug_dump_dir.parent / "review"
        else:
            self._review_dump_dir = None
        if self._review_dump_dir is not None:
            self._review_dump_dir.mkdir(parents=True, exist_ok=True)
        self._lossy_replay_attempts = int(lossy_replay_attempts)
        self._lossy_replay_min = int(lossy_replay_min)

    def request_stop(self, *_: object) -> None:
        self._stop = True

    def _ban_template(self, template: str, reason: str) -> None:
        """Persistently ban a template across restarts."""
        if template in self._template_bans:
            return
        self._template_bans.add(template)
        sys.stderr.write(
            f"[multi-fuzz] template-ban add: {template} (reason={reason})\n"
        )
        sys.stderr.flush()
        if self._template_ban_path is not None:
            try:
                self._template_ban_path.parent.mkdir(parents=True, exist_ok=True)
                self._template_ban_path.write_text(
                    json.dumps(sorted(self._template_bans), indent=2),
                    encoding="utf-8",
                )
            except Exception:
                pass

    def run(
        self,
        *,
        max_iterations: int | None = None,
        max_seconds: float | None = None,
    ) -> MultiCampaignReport:
        # Note: when both bounds are None, run forever (until SIGINT). The CLI
        # only passes (None, None) when --forever is set, so honour it.
        previous_handler = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, self.request_stop)
        report = MultiCampaignReport()
        start = time.time()
        try:
            while not self._stop:
                if max_iterations is not None and report.iterations >= max_iterations:
                    break
                if max_seconds is not None and (time.time() - start) >= max_seconds:
                    break
                # Resample until we get a non-banned template with at least
                # one compatible backend. Do not run explicitly incompatible
                # pairs: e.g. MAGE PageRank is normalized by graph size, so
                # the Neo4j-GDS partition oracle would be unsound on memgraph.
                case = self._next_case()
                resamples = 0
                logical_query = _case_query_type(case)
                participants = self._sample_participants(
                    case.rng_seed,
                    case.query,
                    hint=case.hint,
                    logical_query=logical_query,
                    lossy_eligible=_case_uses_lossy_oracle(
                        case, self._use_lossy_partition_oracle
                    ),
                )
                while (case.query in self._template_bans or not participants) and (
                    resamples < self._max_case_resamples
                ):
                    case = self._next_case()
                    logical_query = _case_query_type(case)
                    participants = self._sample_participants(
                        case.rng_seed,
                        case.query,
                        hint=case.hint,
                        logical_query=logical_query,
                        lossy_eligible=_case_uses_lossy_oracle(
                            case, self._use_lossy_partition_oracle
                        ),
                    )
                    resamples += 1
                if not participants:
                    self._record_coverage_event(
                        case=case,
                        participants=[],
                        event_type="sampling",
                        status="skipped",
                        skip_reason="no_compatible_backend",
                    )
                    iteration = MultiIterationResult(
                        case=case,
                        participants=[],
                        bug_kind=None,
                        bug_signature=None,
                        new_bug=False,
                        error=f"no compatible backend for query {case.query!r}",
                        full_rows={},
                        elapsed_ms_full={},
                    )
                else:
                    iteration = self._run_round_with_timeout(case, participants)
                report.iterations += 1
                if iteration.error is not None:
                    report.errors += 1
                if iteration.bug_kind is not None:
                    report.bug_iterations += 1
                    if iteration.new_bug:
                        report.new_bugs += 1
                        assert iteration.bug_signature is not None
                        report.bug_signatures.append(iteration.bug_signature)
                    else:
                        report.duplicate_bugs += 1
                if iteration.suppressed_kind is not None:
                    if iteration.triage_classification == "flaky":
                        report.suppressed_flaky += 1
                    elif iteration.triage_classification == "oracle_internal_error":
                        report.suppressed_oracle += 1
                self._register_feedback(iteration)
                if self._on_progress is not None:
                    self._on_progress(iteration, report)
        finally:
            signal.signal(signal.SIGINT, previous_handler)
            report.elapsed_seconds = time.time() - start
        return report

    # ---- internals ----

    def _next_case(self) -> FuzzCase:
        case = self._randomizer.next_case()
        if self._adaptive is None or self._adaptive_rate <= 0.0:
            return case
        rng = random.Random(case.rng_seed ^ 0xA11CE)
        if rng.random() >= self._adaptive_rate:
            return case
        try:
            candidate = self._adaptive.pop_next()
        except IndexError:
            return case
        return self._apply_adaptive_candidate(case, candidate)

    def _apply_adaptive_candidate(
        self,
        case: FuzzCase,
        candidate: AdaptiveSeedCandidate,
    ) -> FuzzCase:
        parameters = candidate.cutting_parameters
        rng = random.Random(case.rng_seed ^ 0x5EED5EED)
        seed_size = _seed_size_from_bucket(
            candidate.seed_size_bucket, rng, case.seed_size
        )
        topologies = tuple(getattr(self._randomizer, "_topologies", ()))
        topology = case.topology
        if candidate.topology and (not topologies or candidate.topology in topologies):
            topology = candidate.topology
        queries = tuple(getattr(self._randomizer, "_queries", ()))
        query = _query_for_family(queries, candidate.query_family, rng, case.query)
        graph = case.graph
        extra = dict(case.extra)
        if seed_size != case.seed_size or topology != case.topology:
            graph, extra = self._randomizer._generate_graph(topology, seed_size, rng)
        if query == GENERATED_CYPHER_QUERY:
            extra.update(
                generated_query_metadata(
                    graph,
                    seed=rng.randrange(1, 2**31 - 1),
                    max_hops=PATH_TEMPLATE_HOP_CAP,
                )
            )
        blocks = _coerce_int(
            parameters.get("blocks"),
            default=case.blocks,
            lower=2,
            upper=max(2, len(graph.nodes)),
        )
        hint = "" if candidate.optimizer_hint == "default" else candidate.optimizer_hint
        return replace(
            case,
            graph=graph,
            topology=topology,
            seed_size=seed_size,
            strategy=candidate.cutting_strategy or case.strategy,
            blocks=blocks,
            query=query,
            hint=hint,
            extra=extra,
        )

    def _register_feedback(self, iteration: MultiIterationResult) -> None:
        if self._adaptive is None:
            return
        logical_query = _case_query_type(iteration.case)
        oracle_mode = _case_oracle_mode(
            iteration.case, lossy_enabled=self._use_lossy_partition_oracle
        )
        row_signatures = [
            f"rows:{backend}:{_bucket_count(row_count)}"
            for backend, row_count in sorted(iteration.full_rows.items())
        ]
        signatures = [
            f"query:{iteration.case.query}",
            f"logical_query:{logical_query}",
            f"query_family:{_query_family(iteration.case.query)}",
            f"topology:{iteration.case.topology}",
            f"seed_size:{_seed_size_bucket(iteration.case.seed_size)}",
            f"oracle:{oracle_mode}",
            f"status:{iteration.bug_kind or 'ok'}",
            *[f"backend:{backend}" for backend in sorted(iteration.participants)],
            *row_signatures,
        ]
        if iteration.error is not None:
            signatures.append(f"error:{iteration.error.split(':', 1)[0]}")
        self._adaptive.register_observation(
            cutting_strategy=iteration.case.strategy,
            optimizer_hint=iteration.case.hint or "default",
            cutting_parameters={
                "blocks": iteration.case.blocks,
                "seed_size": iteration.case.seed_size,
                "participants": len(iteration.participants),
            },
            new_feature_signatures=signatures,
            new_operators=[
                f"query:{iteration.case.query}",
                f"logical_query:{logical_query}",
                f"query_family:{_query_family(iteration.case.query)}",
                f"oracle:{oracle_mode}",
                f"bug:{iteration.bug_kind or 'none'}",
                *[f"backend:{backend}" for backend in sorted(iteration.participants)],
            ],
            seed_size_bucket=_seed_size_bucket(iteration.case.seed_size),
            query_family=_query_family(iteration.case.query),
            topology=iteration.case.topology,
        )

    def _record_coverage_event(
        self,
        *,
        case: FuzzCase,
        participants: Sequence[str],
        event_type: str,
        status: str,
        skip_reason: str | None = None,
        row_count: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        try:
            logical_query = _case_query_type(case)
            oracle_mode = _case_oracle_mode(
                case, lossy_enabled=self._use_lossy_partition_oracle
            )
            event_metadata = dict(metadata or {})
            if logical_query != case.query:
                event_metadata.setdefault("logical_query", logical_query)
                event_metadata.setdefault(
                    "cypher_generator_shape",
                    (case.extra or {}).get("cypher_generator_shape")
                    if isinstance(case.extra, dict)
                    else None,
                )
            self._corpus.record_coverage_event(
                case_id=case.case_id,
                backend="+".join(sorted(participants)) or "-",
                strategy=case.strategy,
                query_type=case.query,
                oracle_mode=oracle_mode,
                topology=case.topology,
                hint=case.hint,
                event_type=event_type,
                status=status,
                skip_reason=skip_reason,
                row_count=row_count,
                metadata=event_metadata,
            )
        except Exception:
            # Coverage is observability, not part of the oracle decision.
            pass

    def _sample_participants(
        self,
        rng_seed: int,
        query: str,
        *,
        hint: str = "",
        logical_query: str | None = None,
        lossy_eligible: bool = False,
    ) -> list[str]:
        rng = random.Random(rng_seed ^ 0x5BD1E9A3)
        # Filter pool by per-query backend compatibility. The networkx
        # in-process baseline only understands the original four templates
        # (path / triangle / aggregate / var_path); the GSlicer-style
        # extended templates emit Cypher constructs the NetworkX adapter
        # cannot interpret, so we drop it from the round entirely instead
        # of letting it raise ``oracle_internal_error`` every time.
        compat = set(_QUERY_BACKEND_COMPAT.get(query, set(self._pool)))
        canonical_query = logical_query or query
        if query == GENERATED_CYPHER_QUERY and canonical_query != query:
            compat &= set(_QUERY_BACKEND_COMPAT.get(canonical_query, compat))
        # Lossy partition oracle is per-backend independent, so a single
        # eligible backend is sufficient — bypass the differential 2-min
        # rule that would otherwise drop the round on a memgraph-only or
        # neo4j-only pool.
        if lossy_eligible:
            required_min = 1
        else:
            required_min = _minimum_participants_for_query(
                canonical_query, self._per_round_min, pool_size=len(self._pool)
            )
        eligible = [
            name for name in self._pool
            if name in compat
            and not self._ban_registry.is_banned(query, name, hint=hint)
        ]
        # If too many backends have been auto-banned for this template to
        # honour ``per_round_min``, restore the compat-set so we still get
        # a real cross-backend diff. Without this the auto-ban registry
        # silently degrades multi-fuzz to single-backend rounds, which
        # cannot detect any logic divergence by definition.
        if len(eligible) < required_min:
            eligible = [n for n in self._pool if n in compat]
        if len(eligible) < required_min:
            return []
        upper = min(max(self._per_round_max, required_min), len(eligible))
        k = rng.randint(required_min, upper)
        return rng.sample(eligible, k)

    def _cross_backend_subtractive_violations(
        self,
        *,
        query: str,
        participants: Sequence[str],
        per_backend_full: dict[str, list[Any]],
        per_backend_blocks: dict[str, list[list[Any]]],
        cutting_pairs: Iterable[tuple[Any, Any]],
    ) -> dict[str, CrossBackendSubtractiveViolation]:
        if query not in _SUBTRACTIVE_REDUCERS or len(per_backend_full) < 2:
            return {}

        succeeded = [
            name for name in participants
            if name in per_backend_full and name in per_backend_blocks
        ]
        if len(succeeded) < 2:
            return {}

        cutting = list(cutting_pairs)
        findings: dict[str, CrossBackendSubtractiveViolation] = {}
        oracle = SubtractiveOracle()
        include_full_for_blocks = os.environ.get(
            "AUTOCUT_BLOCK_ASSIGNMENT", ""
        ).strip().lower() in {"1", "true", "yes", "include-full", "all"}
        for full_backend in succeeded:
            block_candidates = (
                list(succeeded)
                if include_full_for_blocks
                else [name for name in succeeded if name != full_backend]
            )
            if not block_candidates:
                continue
            block_count = len(per_backend_blocks.get(block_candidates[0], []))
            if block_count == 0:
                continue

            block_rows: list[list[Any]] = []
            block_backends: list[str] = []
            for block_index in range(block_count):
                block_backend = block_candidates[block_index % len(block_candidates)]
                blocks = per_backend_blocks.get(block_backend, [])
                if block_index >= len(blocks):
                    block_rows = []
                    break
                block_rows.append(blocks[block_index])
                block_backends.append(block_backend)
            if not block_rows:
                continue

            try:
                if len(block_rows) >= 2:
                    oracle.verify_k_way(
                        per_backend_full[full_backend],
                        block_rows,
                        cutting,
                        query_type=query,
                    )
                else:
                    oracle.verify(
                        per_backend_full[full_backend],
                        block_rows[0],
                        [],
                        cutting,
                        query_type=query,
                    )
            except OracleViolation as violation:
                key = "full:{full}|blocks:{blocks}".format(
                    full=full_backend,
                    blocks=",".join(
                        f"{index}:{backend}"
                        for index, backend in enumerate(block_backends)
                    ),
                )
                findings[key] = CrossBackendSubtractiveViolation(
                    full_backend=full_backend,
                    block_backends=block_backends,
                    violation=violation,
                )
        return findings

    def _single_backend_subtractive_violations(
        self,
        *,
        query: str,
        participants: Sequence[str],
        per_backend_full: dict[str, list[Any]],
        per_backend_blocks: dict[str, list[list[Any]]],
        cutting_pairs: Iterable[tuple[Any, Any]],
    ) -> dict[str, CrossBackendSubtractiveViolation]:
        if query not in _SUBTRACTIVE_REDUCERS:
            return {}

        cutting = list(cutting_pairs)
        findings: dict[str, CrossBackendSubtractiveViolation] = {}
        oracle = SubtractiveOracle()
        for backend in participants:
            if backend not in per_backend_full or backend not in per_backend_blocks:
                continue
            block_rows = per_backend_blocks[backend]
            if not block_rows:
                continue
            try:
                if len(block_rows) >= 2:
                    oracle.verify_k_way(
                        per_backend_full[backend],
                        block_rows,
                        cutting,
                        query_type=query,
                    )
                else:
                    oracle.verify(
                        per_backend_full[backend],
                        block_rows[0],
                        [],
                        cutting,
                        query_type=query,
                    )
            except OracleViolation as violation:
                key = "full:{full}|blocks:{blocks}".format(
                    full=backend,
                    blocks=",".join(
                        f"{index}:{backend}" for index, _ in enumerate(block_rows)
                    ),
                )
                findings[key] = CrossBackendSubtractiveViolation(
                    full_backend=backend,
                    block_backends=[backend for _ in block_rows],
                    violation=violation,
                )
        return findings

    def _run_round_with_timeout(
        self, case: FuzzCase, participants: Sequence[str]
    ) -> MultiIterationResult:
        """Wrap :meth:`_run_round` with a hard wall-clock timeout.

        The adapter layer has no per-query cancellation, so a pathological
        Cypher query can block the campaign indefinitely. We run each round
        on a worker thread and treat exceeding ``round_timeout_s`` as
        performance/noise rather than a correctness bug. The worker thread is
        leaked (Python cannot cancel C-level driver calls), so after
        ``max_consecutive_hangs`` consecutive hangs we exit the process so an
        external supervisor can restart with fresh adapters and clean memory.
        """
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="round")
        round_corpus = _BufferedCorpus(self._corpus)
        worker = copy.copy(self)
        worker._corpus = round_corpus
        future = executor.submit(worker._run_round, case, participants)
        try:
            iteration = future.result(timeout=self._round_timeout_s)
            round_corpus.flush()
            self._consecutive_hangs = 0
            executor.shutdown(wait=False, cancel_futures=False)
            return iteration
        except FuturesTimeout:
            round_corpus.discard()
            self._consecutive_hangs += 1
            executor.shutdown(wait=False, cancel_futures=False)
            # Persistent template-level ban so the supervisor + master_seed
            # checkpoint do not reanimate repeatedly poisonous templates.
            # A single timeout is an operational signal, not a correctness
            # bug and not enough evidence to permanently ban a template.
            strikes = self._template_timeout_strikes.get(case.query, 0) + 1
            self._template_timeout_strikes[case.query] = strikes
            template_banned = False
            if strikes >= self._template_timeout_strike_limit:
                template_banned = case.query not in self._template_bans
                self._ban_template(
                    case.query,
                    reason=f"round_timeout_x{self._template_timeout_strike_limit}",
                )
            payload = {
                "exception": "round_timeout",
                "classification": "round_timeout",
                "message": (
                    f"Round exceeded {self._round_timeout_s:.0f}s "
                    "wall clock; thread leaked."
                ),
                "case": _case_summary(case),
                "query": case.query,
                "topology": case.topology,
                "strategy": case.strategy,
                "seed_size": case.seed_size,
                "participants": list(participants),
                "consecutive_hangs": self._consecutive_hangs,
                "template_timeout_strikes": strikes,
                "template_timeout_strike_limit": self._template_timeout_strike_limit,
                "template_banned": template_banned,
            }
            self._corpus.record_perf_noise(
                case_id=case.case_id,
                backend="+".join(sorted(participants)),
                strategy=case.strategy,
                query_type=case.query,
                topology=case.topology,
                hint=case.hint,
                noise_kind="round_timeout",
                message=payload["message"],
                metadata=payload,
            )
            self._record_coverage_event(
                case=case,
                participants=participants,
                event_type="perf_noise",
                status="timeout",
                skip_reason="round_timeout",
                metadata=payload,
            )
            iteration = MultiIterationResult(
                case=case,
                participants=list(participants),
                bug_kind=None,
                bug_signature=None,
                new_bug=False,
                error=(
                    f"TIMEOUT round_timeout={self._round_timeout_s:.0f}s "
                    f"template_timeout_strikes={strikes}/{self._template_timeout_strike_limit}"
                    + (" template-ban add" if template_banned else "")
                ),
                full_rows={},
                elapsed_ms_full={},
            )
            if self._consecutive_hangs >= self._max_consecutive_hangs:
                # External bash supervisor will restart us with a fresh
                # process tree; in-process recovery is unsafe because the
                # leaked worker still holds adapter handles and DB locks.
                try:
                    if self._on_progress is not None:
                        self._on_progress(iteration, MultiCampaignReport())
                except Exception:  # noqa: BLE001
                    pass
                sys.stderr.write(
                    f"[multi-fuzz] {self._consecutive_hangs} consecutive "
                    f"round hangs (>{self._round_timeout_s:.0f}s); exiting "
                    "for supervisor restart.\n"
                )
                sys.stderr.flush()
                os._exit(7)
            return iteration
        except Exception:
            round_corpus.discard()
            executor.shutdown(wait=False, cancel_futures=False)
            raise

    def _run_round(
        self, case: FuzzCase, participants: Sequence[str]
    ) -> MultiIterationResult:
        graph = case.graph.copy()
        max_subgraph_id = _annotate(graph)
        partition = _select_partitioner(
            case.strategy, case.blocks, num_nodes=len(graph.nodes)
        ).partition(graph)
        partition.assert_node_disjoint()

        builder = CypherQueryBuilder()
        subgraph_range = SubgraphRange(0, max(max_subgraph_id, 0))
        max_hops = (
            case.extra.get("max_hops") if isinstance(case.extra, dict) else None
        )
        logical_query = _case_query_type(case)
        cypher = _build_query(
            builder,
            case.query,
            subgraph_range,
            case.hint or None,
            max_hops=int(max_hops) if isinstance(max_hops, int) else None,
            case_extra=case.extra,
            graph=graph,
        )

        oracle_mode = _QUERY_ORACLE_MODE.get(logical_query, "differential")
        if _case_uses_lossy_oracle(case, self._use_lossy_partition_oracle):
            oracle_mode = "partition_lossy"
        apr_partner: tuple[str, str] | None = None
        partner_cypher = None
        if oracle_mode == "differential" and case.query != GENERATED_CYPHER_QUERY:
            apr_partner = lookup_apr_partner(logical_query)
            if apr_partner is not None:
                partner_query, _canonical_query = apr_partner
                try:
                    partner_cypher = _build_query(
                        builder,
                        partner_query,
                        subgraph_range,
                        case.hint or None,
                        max_hops=int(max_hops) if isinstance(max_hops, int) else None,
                        case_extra=case.extra,
                        graph=graph,
                    )
                except ValueError:
                    partner_cypher = None

        planner_diff_request: tuple[str, str] | None = None
        planner_cypher_a = None
        planner_cypher_b = None
        if (
            oracle_mode == "differential"
            and self._planner_diff_rate > 0.0
            and len(self._planner_diff_hints) >= 2
        ):
            pd_rng = random.Random(case.rng_seed ^ 0x504C4E44)  # 'PLND'
            if pd_rng.random() < self._planner_diff_rate:
                hint_a, hint_b = pd_rng.sample(self._planner_diff_hints, 2)
                if hint_a != hint_b:
                    try:
                        planner_cypher_a = _build_query(
                            builder,
                            case.query,
                            subgraph_range,
                            hint_a or None,
                            max_hops=int(max_hops) if isinstance(max_hops, int) else None,
                            case_extra=case.extra,
                            graph=graph,
                        )
                        planner_cypher_b = _build_query(
                            builder,
                            case.query,
                            subgraph_range,
                            hint_b or None,
                            max_hops=int(max_hops) if isinstance(max_hops, int) else None,
                            case_extra=case.extra,
                            graph=graph,
                        )
                        planner_diff_request = (hint_a, hint_b)
                    except ValueError:
                        planner_cypher_a = planner_cypher_b = None

        query_batch = {"primary": cypher}
        if partner_cypher is not None:
            query_batch["apr_partner"] = partner_cypher
        if planner_cypher_a is not None and planner_cypher_b is not None:
            query_batch["planner_a"] = planner_cypher_a
            query_batch["planner_b"] = planner_cypher_b
        block_query_keys = (
            {"primary"}
            if (
                oracle_mode == "partition_lossy"
                or (
                    oracle_mode == "differential"
                    and logical_query in _SUBTRACTIVE_REDUCERS
                )
            )
            else set()
        )

        per_backend_full: dict[str, list[Any]] = {}
        per_backend_blocks: dict[str, list[list[Any]]] = {}
        per_backend_full_ms: dict[str, float] = {}
        apr_partner_rows: dict[str, list[Any]] = {}
        planner_rows_a: dict[str, list[Any]] = {}
        planner_rows_b: dict[str, list[Any]] = {}
        adapters_for_diff: dict[str, GraphAdapter] = {}
        backend_errors: dict[str, str] = {}
        partition_oracle_telemetry: dict[str, Any] | None = None
        adapters_to_close: list[GraphAdapter] = []

        try:
            def _execute_backend_batch(backend_name: str):
                try:
                    adapter = self._factories[backend_name]()
                except Exception as exc:  # noqa: BLE001
                    return backend_name, None, None, (
                        "factory",
                        f"factory: {type(exc).__name__}: {exc}",
                        str(exc),
                    )
                try:
                    executor = QueryExecutor(adapter)
                    batch_reports = executor.execute_many(
                        query_batch,
                        partition,
                        block_query_keys=block_query_keys,
                    )
                    return backend_name, adapter, batch_reports, None
                except Exception as exc:  # noqa: BLE001
                    return backend_name, adapter, None, (
                        "execute",
                        f"execute: {type(exc).__name__}: {exc}",
                        str(exc),
                    )

            try:
                requested_workers = int(
                    os.environ.get("AUTOCUT_BACKEND_WORKERS", len(participants))
                )
            except ValueError:
                requested_workers = len(participants)
            backend_workers = max(1, min(len(participants), requested_workers))
            if backend_workers == 1 or len(participants) <= 1:
                backend_results = [
                    _execute_backend_batch(backend_name)
                    for backend_name in participants
                ]
            else:
                with ThreadPoolExecutor(
                    max_workers=backend_workers,
                    thread_name_prefix="backend",
                ) as backend_pool:
                    backend_results = list(
                        backend_pool.map(_execute_backend_batch, participants)
                    )

            for backend_name, adapter, batch_reports, error_info in backend_results:
                if adapter is not None:
                    adapters_to_close.append(adapter)
                if error_info is not None:
                    phase, message, raw_message = error_info
                    backend_errors[backend_name] = message
                    if phase == "execute":
                        # Record a strike for auto-ban tracking. Only
                        # parser_error / unsupported_feature classifications
                        # actually count toward the ban threshold; runtime /
                        # entity_not_found / timeout do not.
                        classification = classify_exception(raw_message)
                        self._ban_registry.record(
                            case.query, backend_name, classification, hint=case.hint
                        )
                    continue
                if batch_reports is None:
                    continue
                try:
                    execution = batch_reports["primary"]
                    per_backend_full[backend_name] = [
                        _normalize_row(r) for r in execution.full.rows
                    ]
                    per_backend_blocks[backend_name] = [
                        [_normalize_row(r) for r in execution.blocks[b.block_id].rows]
                        for b in partition.blocks
                        if b.block_id in execution.blocks
                    ]
                    per_backend_full_ms[backend_name] = execution.full.elapsed_ms
                    if "apr_partner" in batch_reports:
                        apr_partner_rows[backend_name] = [
                            _normalize_row(r)
                            for r in batch_reports["apr_partner"].full.rows
                        ]
                    if "planner_a" in batch_reports:
                        planner_rows_a[backend_name] = [
                            _normalize_row(r)
                            for r in batch_reports["planner_a"].full.rows
                        ]
                    if "planner_b" in batch_reports:
                        planner_rows_b[backend_name] = [
                            _normalize_row(r)
                            for r in batch_reports["planner_b"].full.rows
                        ]
                    if adapter is not None:
                        adapters_for_diff[backend_name] = adapter
                except Exception as exc:  # noqa: BLE001
                    backend_errors[backend_name] = (
                        f"materialize: {type(exc).__name__}: {exc}"
                    )
                    classification = classify_exception(str(exc))
                    self._ban_registry.record(
                        case.query, backend_name, classification, hint=case.hint
                    )

            if not per_backend_full:
                per_backend_classifications = {
                    backend: classify_exception(message)
                    for backend, message in backend_errors.items()
                }
                suppressed_exception_kinds = {
                    "backend_unavailable",
                    "unsupported_feature",
                    "parser_error",
                    "entity_not_found",
                    "resource_limit",
                    "transient_conflict",
                }
                candidate_kinds = [
                    kind for kind in per_backend_classifications.values()
                    if kind not in suppressed_exception_kinds
                ]
                first_error = next(iter(backend_errors.values()), "")
                sub_kind = candidate_kinds[0] if candidate_kinds else classify_exception(first_error)
                self._record_coverage_event(
                    case=case,
                    participants=participants,
                    event_type="execution",
                    status="failed",
                    skip_reason=sub_kind,
                    metadata={"backend_errors": backend_errors},
                )
                bug_kind: str | None = None
                signature: str | None = None
                new_bug = False
                if candidate_kinds:
                    bug_kind = f"exception:{sub_kind}"
                    payload = {
                        "exception": "all_backend_failure",
                        "classification": sub_kind,
                        "per_backend_errors": dict(backend_errors),
                        "per_backend_classifications": per_backend_classifications,
                        "case": _case_summary(case),
                        "participants": list(participants),
                        "reproduction": _build_reproduction(graph, cypher, partition),
                    }
                    signature = FuzzCorpus.signature_for(
                        bug_kind=bug_kind,
                        payload=[
                            "multi",
                            case.query,
                            case.hint,
                            sorted(per_backend_classifications.items()),
                            sorted(backend_errors.items()),
                        ],
                    )
                    new_bug = self._corpus.upsert_bug(
                        BugRecord(
                            signature=signature,
                            bug_kind=bug_kind,
                            backend="+".join(sorted(participants)),
                            strategy=case.strategy,
                            query_type=case.query,
                            case_id=case.case_id,
                            payload=payload,
                        )
                    )
                    self._maybe_dump(signature, payload)
                return MultiIterationResult(
                    case=case,
                    participants=list(participants),
                    bug_kind=bug_kind,
                    bug_signature=signature,
                    new_bug=new_bug,
                    error=f"all backends failed ({sub_kind})",
                    full_rows={},
                    elapsed_ms_full={},
                    backend_errors=dict(backend_errors),
                )

            # ----- Single-backend exception (partial failure) ------------
            # When at least one participant produced rows AND at least one
            # other participant raised, that asymmetric failure is itself a
            # cross-backend disagreement: a real bug shape that previously
            # got silently swallowed (we only escalated when *all* backends
            # blew up). Record it as ``single_backend_exception:<kind>`` so
            # the operator sees the divergence, then fall through so the
            # remaining oracles still run on the surviving rows.
            partial_failure_recorded: tuple[str, str, bool] | None = None
            if backend_errors and per_backend_full and len(participants) >= 2:
                first_failed_backend, first_error_msg = next(
                    iter(backend_errors.items())
                )
                pf_classification = classify_exception(first_error_msg)
                # Backend-unavailable, dialect/parser gaps, shared-state leaks,
                # and resource exhaustion are harness/environment noise. Other
                # asymmetric failures are kept as candidate bugs instead of
                # being silently swallowed, because they may be the only signal
                # for a single-backend-compatible template.
                if pf_classification not in {
                    "backend_unavailable",
                    "unsupported_feature",
                    "parser_error",
                    "entity_not_found",
                    "resource_limit",
                    "transient_conflict",
                }:
                    pf_kind = f"single_backend_exception:{pf_classification}"
                    pf_payload = {
                        "exception": "partial_backend_failure",
                        "classification": pf_classification,
                        "failed_backends": sorted(backend_errors.keys()),
                        "succeeded_backends": sorted(per_backend_full.keys()),
                        "per_backend_errors": dict(backend_errors),
                        "per_backend_classifications": {
                            b: classify_exception(m)
                            for b, m in backend_errors.items()
                        },
                        "succeeded_row_counts": {
                            b: len(rows) for b, rows in per_backend_full.items()
                        },
                        "case": _case_summary(case),
                        "participants": list(participants),
                        "reproduction": _build_reproduction(graph, cypher, partition),
                    }
                    pf_signature = FuzzCorpus.signature_for(
                        bug_kind=pf_kind,
                        payload=[
                            "multi",
                            case.query,
                            case.hint,
                            pf_classification,
                            sorted(backend_errors.keys()),
                            sorted(per_backend_full.keys()),
                        ],
                    )
                    pf_new_bug = self._corpus.upsert_bug(
                        BugRecord(
                            signature=pf_signature,
                            bug_kind=pf_kind,
                            backend="+".join(sorted(backend_errors.keys())),
                            strategy=case.strategy,
                            query_type=case.query,
                            case_id=case.case_id,
                            payload=pf_payload,
                        )
                    )
                    self._maybe_dump(pf_signature, pf_payload)
                    partial_failure_recorded = (pf_kind, pf_signature, pf_new_bug)
                    _ = pf_new_bug

            # ----- Partition-oracle short-circuit ------------------------
            # For templates registered as `partition` mode, skip the cross-
            # backend differential / subtractive / APR oracles entirely and
            # run the GSlicer-style partition oracle on a single backend
            # (the first participant whose execution succeeded). The oracle
            # exploits natural disconnected components of `case.graph`: it
            # runs the algorithm on each WCC subgraph and verifies a strict
            # ε-absolute or set-implication invariant against the full-graph
            # result. With <2 WCCs the oracle is a no-op (skip_reason
            # `single_wcc`), no bug recorded.
            if oracle_mode == "expected":
                expected = expected_rows(graph, logical_query, case.extra)
                expected_violations: dict[str, dict[str, Any]] = {}
                for name, rows in per_backend_full.items():
                    missing, unexpected = diff_expected(expected, rows, logical_query)
                    if missing or unexpected:
                        expected_violations[name] = {
                            "missing": [str(item) for item in missing[:50]],
                            "unexpected": [str(item) for item in unexpected[:50]],
                            "missing_count": len(missing),
                            "unexpected_count": len(unexpected),
                        }

                bug_kind: str | None = None
                bug_signature: str | None = None
                new_bug = False
                if expected_violations:
                    bug_kind = "expected_result_oracle"
                    bug_payload = {
                        "oracle_mode": "expected",
                        "template": case.query,
                        "logical_query": logical_query,
                        "expected_count": len(expected),
                        "violations": expected_violations,
                        "case": _case_summary(case),
                        "participants": list(participants),
                        "reproduction": _build_reproduction(graph, cypher, partition),
                    }
                    bug_signature = FuzzCorpus.signature_for(
                        bug_kind=bug_kind,
                        payload=[
                            "expected",
                            logical_query,
                            sorted(expected_violations),
                            sorted(
                                (
                                    name,
                                    info["missing_count"],
                                    info["unexpected_count"],
                                )
                                for name, info in expected_violations.items()
                            ),
                        ],
                    )
                    new_bug = self._corpus.upsert_bug(
                        BugRecord(
                            signature=bug_signature,
                            bug_kind=bug_kind,
                            backend="+".join(sorted(expected_violations)),
                            strategy=case.strategy,
                            query_type=case.query,
                            case_id=case.case_id,
                            payload=bug_payload,
                        )
                    )
                    self._maybe_dump(bug_signature, bug_payload)

                self._record_coverage_event(
                    case=case,
                    participants=participants,
                    event_type="expected_result_oracle",
                    status="violated" if expected_violations else "passed",
                    row_count=sum(len(rows) for rows in per_backend_full.values()),
                    metadata={
                        "expected_count": len(expected),
                        "violating_backends": sorted(expected_violations),
                    },
                )
                self._corpus.record_execution(
                    case_id=f"{case.case_id}@multi-expected",
                    backend="+".join(sorted(participants)),
                    strategy=case.strategy,
                    query_type=case.query,
                    blocks=0,
                    seed_size=case.seed_size,
                    topology=case.topology,
                    hint=case.hint,
                    bug_kind=bug_kind,
                    bug_signature=bug_signature,
                )
                if bug_kind is None and partial_failure_recorded is not None:
                    bug_kind = partial_failure_recorded[0]
                    bug_signature = partial_failure_recorded[1]
                    new_bug = partial_failure_recorded[2]
                return MultiIterationResult(
                    case=case,
                    participants=list(participants),
                    bug_kind=bug_kind,
                    bug_signature=bug_signature,
                    new_bug=new_bug,
                    error=None,
                    full_rows={n: len(r) for n, r in per_backend_full.items()},
                    elapsed_ms_full=dict(per_backend_full_ms),
                )

            if oracle_mode == "partition_lossy":
                from autocutting.differential.partition_oracle import (
                    PartitionOracleResult,
                    lookup_lossy_partition_oracle_spec,
                    verify_partition_lossy,
                )

                # Lossy partition oracle judges EACH participating backend
                # independently — no cross-backend comparison. A bug is
                # raised iff that single backend violates the spec on its
                # own (full vs blocks) execution. This is the safest
                # signal the harness emits: violations are sound, do not
                # depend on dialect parity, and the bug signature carries
                # the backend so independent verdicts never collide.
                spec = lookup_lossy_partition_oracle_spec(logical_query)
                eligible_backends = [
                    b for b in per_backend_full.keys()
                    if b in per_backend_blocks and per_backend_blocks[b]
                ]
                cut_pairs = [
                    (e.source, e.target) for e in partition.cutting_edges
                ]

                per_backend_results: list[tuple[str, PartitionOracleResult]] = []
                if spec is None:
                    for b in eligible_backends or ["-"]:
                        per_backend_results.append((b, PartitionOracleResult(
                            template=logical_query, backend=b,
                            skipped=True,
                            skip_reason="template_not_registered_lossy",
                            num_wccs=0, spec=None,
                        )))
                elif not eligible_backends:
                    per_backend_results.append(("-", PartitionOracleResult(
                        template=logical_query, backend="-",
                        skipped=True, skip_reason="no_target_backend",
                        num_wccs=0, spec=spec,
                    )))
                else:
                    for b in eligible_backends:
                        full_rows = per_backend_full[b]
                        block_rows = per_backend_blocks[b]
                        try:
                            res = verify_partition_lossy(
                                template=logical_query,
                                backend=b,
                                full_rows=full_rows,
                                block_rows_per_block=block_rows,
                                cut_edges=cut_pairs,
                                spec=spec,
                            )
                        except Exception as exc:  # noqa: BLE001
                            backend_errors[b] = (
                                f"partition_oracle_lossy: {type(exc).__name__}: {exc}"
                            )
                            res = PartitionOracleResult(
                                template=logical_query, backend=b,
                                skipped=True,
                                skip_reason=f"verify_exception:{type(exc).__name__}",
                                num_wccs=len(block_rows), spec=spec,
                            )
                        per_backend_results.append((b, res))

                spec_payload = spec.to_payload() if spec else None
                any_violation = any(r.has_violations for _, r in per_backend_results)
                per_backend_status = {
                    b: ("violated" if r.has_violations
                        else ("skipped" if r.skipped else "passed"))
                    for b, r in per_backend_results
                }
                partition_oracle_telemetry = {
                    "mode": "lossy",
                    "per_backend": per_backend_status,
                    "status": "violated" if any_violation else (
                        "passed" if any(s == "passed" for s in per_backend_status.values())
                        else "skipped"
                    ),
                    "skip_reasons": {
                        b: r.skip_reason for b, r in per_backend_results if r.skipped
                    },
                    "violation_counts": {
                        b: len(r.violations) for b, r in per_backend_results
                    },
                    "num_blocks": next(
                        (r.num_wccs for _, r in per_backend_results), 0
                    ),
                    "oracle_spec": spec_payload,
                    "cut_edges": len(partition.cutting_edges),
                }

                bug_kind: str | None = None
                bug_signature: str | None = None
                new_bug = False
                for b, result in per_backend_results:
                    if not result.has_violations:
                        continue
                    # Optional replay-vote gate: only promote to bugs/ when
                    # the violation reproduces across self._lossy_replay_min
                    # of self._lossy_replay_attempts independent re-runs of
                    # the same case on the same backend. Otherwise the
                    # finding is recorded as a flaky candidate.
                    confirmed, votes = self._replay_lossy_vote(
                        backend=b, case=case, partition=partition,
                        query_batch=query_batch, block_query_keys=block_query_keys,
                        spec=spec, cut_pairs=cut_pairs,
                        first_violation_invariant=result.violations[0].invariant,
                    )
                    per_backend_bug_kind = (
                        "partition_oracle_lossy" if confirmed
                        else "partition_oracle_lossy:flaky"
                    )
                    per_backend_payload = {
                        "oracle_mode": "partition_lossy",
                        "template": case.query,
                        "logical_query": logical_query,
                        "backend": b,
                        "num_blocks": result.num_wccs,
                        "cut_edges": len(partition.cutting_edges),
                        "oracle_spec": spec_payload,
                        "violations": [v.to_payload() for v in result.violations[:50]],
                        "violation_count": len(result.violations),
                        "replay_vote": {
                            "attempts": self._lossy_replay_attempts,
                            "passes": votes,
                            "required": self._lossy_replay_min,
                            "confirmed": confirmed,
                        },
                        "case": _case_summary(case),
                        "participants": list(participants),
                        "reproduction": _build_reproduction(graph, cypher, partition),
                    }
                    per_backend_signature = FuzzCorpus.signature_for(
                        bug_kind=per_backend_bug_kind,
                        payload=[
                            "partition_lossy",
                            logical_query,
                            b,
                            result.violations[0].invariant,
                        ],
                    )
                    nb = self._corpus.upsert_bug(
                        BugRecord(
                            signature=per_backend_signature,
                            bug_kind=per_backend_bug_kind,
                            backend=b,
                            strategy=case.strategy,
                            query_type=case.query,
                            case_id=case.case_id,
                            payload=per_backend_payload,
                        )
                    )
                    self._maybe_dump(per_backend_signature, per_backend_payload)
                    # Surface the first violation in the iteration result;
                    # subsequent ones are still corpus-recorded and dumped.
                    if bug_kind is None:
                        bug_kind = per_backend_bug_kind
                        bug_signature = per_backend_signature
                        new_bug = nb

                self._record_coverage_event(
                    case=case,
                    participants=eligible_backends,
                    event_type="partition_oracle_lossy",
                    status=partition_oracle_telemetry["status"],
                    skip_reason=None,
                    row_count=sum(
                        len(per_backend_full.get(b, []))
                        for b in eligible_backends
                    ),
                    metadata={
                        "per_backend": per_backend_status,
                        "violation_counts": partition_oracle_telemetry["violation_counts"],
                        "oracle_spec": spec_payload,
                        "cut_edges": len(partition.cutting_edges),
                        "num_blocks": len(partition.blocks),
                    },
                )

                for b, result in per_backend_results:
                    self._corpus.record_execution(
                        case_id=f"{case.case_id}@multi-partition-lossy",
                        backend=b,
                        strategy=case.strategy,
                        query_type=case.query,
                        blocks=result.num_wccs,
                        seed_size=case.seed_size,
                        topology=case.topology,
                        hint=case.hint,
                        bug_kind=bug_kind if result.has_violations else None,
                        bug_signature=bug_signature if result.has_violations else None,
                    )
                if bug_kind is None and partial_failure_recorded is not None:
                    bug_kind = partial_failure_recorded[0]
                    bug_signature = partial_failure_recorded[1]
                    new_bug = partial_failure_recorded[2]
                return MultiIterationResult(
                    case=case,
                    participants=list(eligible_backends),
                    bug_kind=bug_kind,
                    bug_signature=bug_signature,
                    new_bug=new_bug,
                    error=None,
                    full_rows={
                        b: len(per_backend_full.get(b, []))
                        for b in eligible_backends
                    },
                    elapsed_ms_full={
                        b: per_backend_full_ms.get(b, 0.0)
                        for b in eligible_backends
                    },
                )

            if oracle_mode == "partition":
                from autocutting.differential.oracle_discovery import (
                    PartitionDiscoverySample,
                    discover_partition_specs,
                )
                from autocutting.differential.partition_oracle import (
                    duplicate_for_partition,
                    find_wccs,
                    lookup_partition_oracle_spec,
                    subgraph_for_nodes,
                    verify_partition,
                )

                target_backend = next(iter(per_backend_full))
                target_adapter = adapters_for_diff[target_backend]
                full_rows = per_backend_full[target_backend]

                wccs = find_wccs(graph)
                # `find_wccs` ignores nodes with no edges as singletons —
                # for the oracle we want only "interesting" WCCs (size ≥ 2)
                # because singletons trivially satisfy every invariant and
                # add cost without coverage.
                wccs_kept = [w for w in wccs if len(w) >= 2]
                synthetic_partition = False
                # ----- B.4 synthetic multi-WCC fallback ------------------
                # When the natural seed graph has < 2 interesting WCCs the
                # partition oracle would skip with reason "single_wcc",
                # which historically gave a ~100 % skip rate on fresh
                # power-law / scale-free seeds. Manufacture a 2-WCC graph
                # by duplicating the original component with renamed
                # node ids, re-load it on the target backend, and rerun
                # the full-graph query so ``full_rows`` and ``wccs_kept``
                # are consistent with the new graph.
                eval_graph = graph
                if len(wccs_kept) < 2:
                    try:
                        dup_graph = duplicate_for_partition(graph)
                        target_adapter.load_graph(dup_graph)
                        full_rows = [
                            _normalize_row(r) for r in target_adapter.run_query(
                                cypher.text, cypher.parameters
                            )
                        ]
                        eval_graph = dup_graph
                        wccs = find_wccs(dup_graph)
                        wccs_kept = [w for w in wccs if len(w) >= 2]
                        synthetic_partition = True
                    except Exception as exc:  # noqa: BLE001
                        backend_errors[target_backend] = (
                            f"partition_oracle_synth: {type(exc).__name__}: {exc}"
                        )
                        self._ban_registry.record(
                            case.query, target_backend,
                            classify_exception(str(exc)),
                            hint=case.hint,
                        )
                        wccs_kept = []  # force skip path below
                block_rows_per_wcc: list[list[Any]] = []
                if len(wccs_kept) >= 2:
                    for nodes in wccs_kept:
                        sub = subgraph_for_nodes(eval_graph, nodes)
                        try:
                            target_adapter.load_graph(sub)
                            block_rows_per_wcc.append(
                                [_normalize_row(r) for r in target_adapter.run_query(
                                    cypher.text, cypher.parameters
                                )]
                            )
                        except Exception as exc:  # noqa: BLE001
                            # Sub-graph execution failure → record as exception
                            # under the partition-oracle backend; auto-ban will
                            # consume repeated failures.
                            backend_errors[target_backend] = (
                                f"partition_oracle: {type(exc).__name__}: {exc}"
                            )
                            self._ban_registry.record(
                                case.query, target_backend,
                                classify_exception(str(exc)),
                                hint=case.hint,
                            )
                            block_rows_per_wcc = []
                            break

                if len(wccs_kept) >= 2 and block_rows_per_wcc:
                    result = verify_partition(
                        template=logical_query,
                        backend=target_backend,
                        full_rows=full_rows,
                        block_rows_per_wcc=block_rows_per_wcc,
                        wccs=wccs_kept,
                        eps=1e-4,
                    )
                else:
                    from autocutting.differential.partition_oracle import (
                        PartitionOracleResult,
                    )
                    result = PartitionOracleResult(
                        template=logical_query,
                        backend=target_backend,
                        skipped=True,
                        skip_reason="single_wcc" if len(wccs_kept) < 2 else "execution_error",
                        num_wccs=len(wccs_kept),
                        spec=lookup_partition_oracle_spec(logical_query),
                    )

                spec_payload = result.spec.to_payload() if result.spec is not None else None
                discovered_candidate_specs: list[dict[str, Any]] = []
                if len(wccs_kept) >= 2 and block_rows_per_wcc:
                    try:
                        discovered_candidate_specs = [
                            spec.to_payload()
                            for spec in discover_partition_specs(
                                [
                                    PartitionDiscoverySample(
                                        full_rows=full_rows,
                                        block_rows_per_wcc=block_rows_per_wcc,
                                        wccs=wccs_kept,
                                        template=logical_query,
                                        backend=target_backend,
                                        cutting_mode="lossless",
                                    )
                                ],
                                min_confirmations=1,
                                eps=1e-4,
                            )
                        ]
                    except Exception:
                        discovered_candidate_specs = []
                partition_oracle_telemetry = {
                    "backend": target_backend,
                    "status": "violated" if result.has_violations else (
                        "skipped" if result.skipped else "passed"
                    ),
                    "skip_reason": result.skip_reason if result.skipped else None,
                    "num_wccs": result.num_wccs,
                    "synthetic_partition": synthetic_partition,
                    "violation_count": len(result.violations),
                    "oracle_spec": spec_payload,
                    "discovered_candidate_specs": discovered_candidate_specs[:20],
                }

                bug_kind: str | None = None
                bug_signature: str | None = None
                new_bug = False
                if result.has_violations:
                    bug_kind = "partition_oracle"
                    bug_payload = {
                        "oracle_mode": "partition",
                        "template": case.query,
                        "logical_query": logical_query,
                        "backend": target_backend,
                        "num_wccs": result.num_wccs,
                        "synthetic_partition": synthetic_partition,
                        "oracle_spec": spec_payload,
                        "discovered_candidate_specs": discovered_candidate_specs[:20],
                        "violations": [v.to_payload() for v in result.violations[:50]],
                        "violation_count": len(result.violations),
                        "case": _case_summary(case),
                        "participants": list(participants),
                        "reproduction": _build_reproduction(graph, cypher, partition),
                    }
                    bug_signature = FuzzCorpus.signature_for(
                        bug_kind=bug_kind,
                        payload=[
                            "partition",
                            logical_query,
                            target_backend,
                            "synth" if synthetic_partition else "natural",
                            result.violations[0].invariant if result.violations else None,
                        ],
                    )
                    new_bug = self._corpus.upsert_bug(
                        BugRecord(
                            signature=bug_signature,
                            bug_kind=bug_kind,
                            backend=target_backend,
                            strategy=case.strategy,
                            query_type=case.query,
                            case_id=case.case_id,
                            payload=bug_payload,
                        )
                    )
                    self._maybe_dump(bug_signature, bug_payload)

                self._record_coverage_event(
                    case=case,
                    participants=[target_backend],
                    event_type="partition_oracle",
                    status="violated" if result.has_violations else (
                        "skipped" if result.skipped else "passed"
                    ),
                    skip_reason=result.skip_reason if result.skipped else None,
                    row_count=len(full_rows),
                    metadata={
                        "num_wccs": result.num_wccs,
                        "synthetic_partition": synthetic_partition,
                        "violation_count": len(result.violations),
                        "oracle_spec": spec_payload,
                        "discovered_candidate_specs": discovered_candidate_specs[:20],
                    },
                )

                self._corpus.record_execution(
                    case_id=f"{case.case_id}@multi-partition",
                    backend=target_backend,
                    strategy=case.strategy,
                    query_type=case.query,
                    blocks=result.num_wccs,
                    seed_size=case.seed_size,
                    topology=case.topology,
                    hint=case.hint,
                    bug_kind=bug_kind,
                    bug_signature=bug_signature,
                )
                if bug_kind is None and partial_failure_recorded is not None:
                    bug_kind = partial_failure_recorded[0]
                    bug_signature = partial_failure_recorded[1]
                    new_bug = partial_failure_recorded[2]
                return MultiIterationResult(
                    case=case,
                    participants=[target_backend],
                    bug_kind=bug_kind,
                    bug_signature=bug_signature,
                    new_bug=new_bug,
                    error=None,
                    full_rows={target_backend: len(full_rows)},
                    elapsed_ms_full={target_backend: per_backend_full_ms.get(target_backend, 0.0)},
                )
            # -------------------------------------------------------------

            # Cross-backend subtractive oracle (cut-aware metamorphic check).
            # GSlicer's subtractive invariant is evaluated with the full
            # graph rows from one backend and block-subgraph rows from the
            # other backend(s). This is the real multi-system partition
            # oracle: it does NOT merely ask every backend to solve the same
            # whole-graph query and compare their answers.
            cutting_pairs = [
                (e.source, e.target) for e in partition.cutting_edges
            ]
            if len(per_backend_full) >= 2:
                subtractive_violations = self._cross_backend_subtractive_violations(
                    query=logical_query,
                    participants=participants,
                    per_backend_full=per_backend_full,
                    per_backend_blocks=per_backend_blocks,
                    cutting_pairs=cutting_pairs,
                )
            else:
                subtractive_violations = self._single_backend_subtractive_violations(
                    query=logical_query,
                    participants=participants,
                    per_backend_full=per_backend_full,
                    per_backend_blocks=per_backend_blocks,
                    cutting_pairs=cutting_pairs,
                )

            # Per-backend APR (Algebraic Plan Rewriting) oracle: when the
            # current query has a registered equivalence partner, run the
            # partner query on every successfully-executing backend and
            # diff the canonicalized result sets. Disagreement is a
            # guaranteed planner / rewrite bug for that single backend.
            apr_violations: dict[str, APRViolation] = {}
            if apr_partner is not None and per_backend_full:
                partner_query, canonical_query = apr_partner
                if partner_cypher is not None:
                    apr_oracle = APROracle()
                    for name, primary_rows in per_backend_full.items():
                        partner_rows = apr_partner_rows.get(name)
                        if partner_rows is None:
                            continue
                        try:
                            apr_oracle.verify_pair(
                                primary_rows,
                                partner_rows,
                                backend=name,
                                query_a=logical_query,
                                query_b=partner_query,
                                canonical_query_type=canonical_query,
                            )
                        except APRViolation as v:
                            apr_violations[name] = v

            # Planner-differential mode: with `planner_diff_rate` probability,
            # re-execute the SAME query on the same backend with a DIFFERENT
            # planner / runtime hint and diff the canonicalised rows. Hint
            # invariance is mandated by openCypher semantics, so any diff is
            # a guaranteed planner / runtime bug local to that backend.
            planner_diff_violations: dict[str, dict[str, Any]] = {}
            if planner_diff_request is not None and per_backend_full:
                hint_a, hint_b = planner_diff_request
                apr_oracle = APROracle()
                for name in per_backend_full:
                    rows_a = planner_rows_a.get(name)
                    rows_b = planner_rows_b.get(name)
                    if rows_a is None or rows_b is None:
                        continue
                    try:
                        apr_oracle.verify_pair(
                            rows_a, rows_b,
                            backend=name,
                            query_a=logical_query,
                            query_b=logical_query,
                            canonical_query_type=logical_query,
                        )
                    except APRViolation as v:
                        planner_diff_violations[name] = {
                            "hint_a": hint_a,
                            "hint_b": hint_b,
                            "only_in_a": [str(x) for x in v.only_in_a],
                            "only_in_b": [str(x) for x in v.only_in_b],
                        }

            # Cross-backend differential (only when ≥ 2 succeeded).
            diff_records: list[dict[str, Any]] = []
            if len(per_backend_full) >= 2:
                runner = DifferentialRunner(adapters_for_diff)
                discrepancies = runner.diff_results(
                    per_backend_full, query_type=logical_query
                )
                diff_records = [
                    {
                        "backend_a": d.backend_a,
                        "backend_b": d.backend_b,
                        "only_in_a": [str(x) for x in d.only_in_a],
                        "only_in_b": [str(x) for x in d.only_in_b],
                    }
                    for d in discrepancies
                ]

            # Decide bug kind, applying triage / FP filters.
            bug_kind, bug_payload = self._classify(
                case=case,
                participants=list(participants),
                graph=graph,
                cypher=cypher,
                partition=partition,
                per_backend_full=per_backend_full,
                per_backend_blocks=per_backend_blocks,
                per_backend_full_ms=per_backend_full_ms,
                subtractive=subtractive_violations,
                apr=apr_violations,
                planner_diff=planner_diff_violations,
                diff_records=diff_records,
                backend_errors=backend_errors,
            )

            self._record_coverage_event(
                case=case,
                participants=participants,
                event_type="round",
                status=bug_kind or "passed",
                row_count=sum(len(rows) for rows in per_backend_full.values()),
                metadata={
                    "succeeded_backends": sorted(per_backend_full),
                    "failed_backends": sorted(backend_errors),
                    "backend_errors": backend_errors,
                    "subtractive_checked": bool(subtractive_violations),
                    "apr_violations": sorted(apr_violations),
                    "planner_diff_violations": sorted(planner_diff_violations),
                    "differential_records": len(diff_records),
                },
            )

            suppressed_kind: str | None = None
            triage_classification: str | None = None
            if bug_kind is not None and bug_kind in {
                "differential",
                "subtractive_oracle",
                "apr",
                "planner_diff",
            }:
                # Honour any pre-set triage classification (e.g. the
                # ``_classify`` step already flagged this as the known
                # cross-cut subtraction gap), otherwise replay N times to
                # confirm the bug is reproducible.
                pre = (bug_payload.get("inline_triage") or {}).get("classification")
                if pre is not None:
                    triage_classification = pre
                else:
                    triage_classification = self._inline_triage(
                        case=case,
                        participants=list(participants),
                        bug_kind=bug_kind,
                    )
                    bug_payload["inline_triage"] = {
                        "classification": triage_classification,
                        "replays": self._triage_replays,
                    }
                drop = {"gone", "adapter_artifact", "oracle_internal_error"}
                if not self._keep_flaky:
                    drop.add("flaky")
                if triage_classification in drop:
                    suppressed_kind = bug_kind
                    bug_kind = None
                    bug_payload = None
                elif triage_classification == "flaky" and self._keep_flaky:
                    # Rebrand as flaky:<original> so triage operators can
                    # filter / sort, but the bug is still recorded.
                    bug_kind = f"flaky:{bug_kind}"

            new_bug = False
            signature: str | None = None
            if bug_kind is not None and bug_payload is not None:
                signature = FuzzCorpus.signature_for(
                    bug_kind=bug_kind,
                    payload=[
                        "multi",
                        case.strategy,
                        case.query,
                        sorted(participants),
                        [
                            (d["backend_a"], d["backend_b"], sorted(d["only_in_a"]), sorted(d["only_in_b"]))
                            for d in bug_payload.get("differential", [])
                        ]
                        if bug_kind == "differential"
                        else None,
                        sorted(bug_payload.get("subtractive", {}).items())
                        if bug_kind == "subtractive_oracle"
                        else None,
                    ],
                )
                new_bug = self._corpus.upsert_bug(
                    BugRecord(
                        signature=signature,
                        bug_kind=bug_kind,
                        backend="+".join(sorted(participants)),
                        strategy=case.strategy,
                        query_type=case.query,
                        case_id=case.case_id,
                        payload=bug_payload,
                    )
                )
                self._maybe_dump(signature, bug_payload)

            self._corpus.record_execution(
                case_id=f"{case.case_id}@multi",
                backend="+".join(sorted(participants)),
                strategy=case.strategy,
                query_type=case.query,
                blocks=len(partition.blocks),
                seed_size=case.seed_size,
                topology=case.topology,
                hint=case.hint,
                bug_kind=bug_kind,
                bug_signature=signature,
            )

            # If no later oracle fired but we recorded a partial-failure
            # bug above, surface it as the iteration's bug so the report
            # counts it.
            if bug_kind is None and partial_failure_recorded is not None:
                bug_kind = partial_failure_recorded[0]
                signature = partial_failure_recorded[1]
                new_bug = partial_failure_recorded[2]
            return MultiIterationResult(
                case=case,
                participants=list(participants),
                bug_kind=bug_kind,
                bug_signature=signature,
                new_bug=new_bug,
                error=None,
                full_rows={n: len(r) for n, r in per_backend_full.items()},
                elapsed_ms_full=dict(per_backend_full_ms),
                suppressed_kind=suppressed_kind,
                triage_classification=triage_classification,
            )

        except Exception as exc:  # noqa: BLE001
            tb = traceback.format_exc(limit=8)
            sub_kind = classify_exception(str(exc))
            exception_bug_kind = f"exception:{sub_kind}"
            payload = {
                "exception": type(exc).__name__,
                "classification": sub_kind,
                "message": str(exc),
                "traceback": tb,
                "case": _case_summary(case),
                "participants": list(participants),
            }
            signature = FuzzCorpus.signature_for(
                bug_kind=exception_bug_kind,
                payload=["multi", sorted(participants), type(exc).__name__, str(exc)[:200]],
            )
            new_bug = self._corpus.upsert_bug(
                BugRecord(
                    signature=signature,
                    bug_kind=exception_bug_kind,
                    backend="+".join(sorted(participants)),
                    strategy=case.strategy,
                    query_type=case.query,
                    case_id=case.case_id,
                    payload=payload,
                )
            )
            self._maybe_dump(signature, payload)
            return MultiIterationResult(
                case=case,
                participants=list(participants),
                bug_kind=exception_bug_kind,
                bug_signature=signature,
                new_bug=new_bug,
                error=f"{type(exc).__name__}: {exc}",
                full_rows={},
                elapsed_ms_full={},
            )
        finally:
            # Emit per-round telemetry to disk (append as JSON lines). This
            # helps offline analysis of planner decisions, adapter timings,
            # errors, and resource usage for short experiments.
            try:
                if hasattr(self, "_bug_dump_dir") and self._bug_dump_dir is not None:
                    telemetry = {
                        "case_id": case.case_id if 'case' in locals() else None,
                        "query": case.query if 'case' in locals() else None,
                        "participants": list(participants) if 'participants' in locals() else [],
                        "per_backend_full_counts": {n: len(r) for n, r in per_backend_full.items()} if 'per_backend_full' in locals() else {},
                        "per_backend_block_counts": {n: [len(b) for b in per_backend_blocks.get(n, [])] for n in (per_backend_blocks.keys() if 'per_backend_blocks' in locals() else [])},
                        "per_backend_elapsed_ms": dict(per_backend_full_ms) if 'per_backend_full_ms' in locals() else {},
                        "backend_errors": dict(backend_errors) if 'backend_errors' in locals() else {},
                        "partition_oracle": partition_oracle_telemetry if 'partition_oracle_telemetry' in locals() else None,
                        "timestamp": time.time(),
                    }
                    try:
                        bug_dir = Path(self._bug_dump_dir)
                        telemetry_dir = (
                            bug_dir.parent / "telemetry"
                            if bug_dir.name == "bugs"
                            else bug_dir / "telemetry"
                        )
                        telemetry_dir.mkdir(parents=True, exist_ok=True)
                        tele_path = telemetry_dir / "telemetry.jsonl"
                        with tele_path.open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps(telemetry, ensure_ascii=False) + "\n")
                    except Exception:
                        pass
            except Exception:
                pass

            for adapter in adapters_to_close:
                try:
                    adapter.close()
                except Exception:
                    pass

    def _classify(
        self,
        *,
        case: FuzzCase,
        participants: list[str],
        graph: Any,
        cypher: Any,
        partition: Any,
        per_backend_full: dict[str, list[Any]],
        per_backend_blocks: dict[str, list[list[Any]]],
        per_backend_full_ms: dict[str, float],
        subtractive: dict[str, CrossBackendSubtractiveViolation],
        apr: dict[str, APRViolation],
        planner_diff: dict[str, dict[str, Any]],
        diff_records: list[dict[str, Any]],
        backend_errors: dict[str, str],
    ) -> tuple[str | None, dict[str, Any] | None]:
        repro = _build_reproduction(graph, cypher, partition)
        per_backend_summary = {
            name: {
                "full_rows": len(per_backend_full[name]),
                "block_rows": [len(b) for b in per_backend_blocks[name]],
                "elapsed_ms_full": per_backend_full_ms[name],
            }
            for name in per_backend_full
        }
        if subtractive:
            # Cross-backend partitioned subtractive oracle: full graph rows
            # come from one backend, while each block row-set comes from a
            # different backend. This is the primary GSlicer-style logic-bug
            # signal for multi-fuzz.
            harness_known_gap = False
            same_backend = all(
                set(finding.block_backends) == {finding.full_backend}
                for finding in subtractive.values()
            )
            payload = {
                "comparison": (
                    "single-backend-subtractive-oracle"
                    if same_backend else "cross-backend-subtractive-oracle"
                ),
                "participants": participants,
                "subtractive": {
                    key: {
                        "full_backend": finding.full_backend,
                        "block_backends": list(finding.block_backends),
                        "missing": [
                            str(x) for x in finding.violation.missing_results
                        ],
                        "unexpected": [
                            str(x) for x in finding.violation.unexpected_results
                        ],
                    }
                    for key, finding in subtractive.items()
                },
                "cutting_edges": [
                    [e.source, e.target] for e in partition.cutting_edges
                ],
                "per_backend": per_backend_summary,
                "backend_errors": backend_errors,
                "case": _case_summary(case),
                "reproduction": repro,
                "harness_known_gap": harness_known_gap,
            }
            return "subtractive_oracle", payload

        # Differential is now secondary: it still catches useful cross-system
        # disagreements, but it is not the main partition oracle and should
        # not mask a full-vs-block GSlicer violation.
        if diff_records:
            payload = {
                "comparison": "multi-backend",
                "participants": participants,
                "differential": diff_records,
                "per_backend": per_backend_summary,
                "backend_errors": backend_errors,
                "case": _case_summary(case),
                "reproduction": repro,
            }
            return "differential", payload

        if apr:
            # Per-backend APR (algebraic plan rewriting) violation: same
            # backend returned different multisets for two openCypher-
            # equivalent rewrites. This is a guaranteed planner / rewrite
            # bug for that backend, independent of cross-backend differences.
            repro = _build_reproduction(graph, cypher, partition)
            payload = {
                "comparison": "apr",
                "participants": participants,
                "apr": {
                    name: {
                        "query_a": v.query_a,
                        "query_b": v.query_b,
                        "only_in_a": [str(x) for x in v.only_in_a],
                        "only_in_b": [str(x) for x in v.only_in_b],
                    }
                    for name, v in apr.items()
                },
                "per_backend": per_backend_summary,
                "backend_errors": backend_errors,
                "case": _case_summary(case),
                "reproduction": repro,
            }
            return "apr", payload

        if planner_diff:
            repro = _build_reproduction(graph, cypher, partition)
            payload = {
                "comparison": "planner_diff",
                "participants": participants,
                "planner_diff": planner_diff,
                "per_backend": per_backend_summary,
                "backend_errors": backend_errors,
                "case": _case_summary(case),
                "reproduction": repro,
            }
            return "planner_diff", payload

        return None, None

    def _inline_triage(
        self, *, case: FuzzCase, participants: list[str], bug_kind: str
    ) -> str:
        """Re-execute the round and check whether the bug is reproducible.

        Each bug class is replayed through its own oracle path. Differential
        and subtractive bugs reuse the multi-backend replay, while APR and
        planner-diff bugs rerun their equivalent-query comparisons directly.
        Returns one of: ``confirmed`` | ``flaky`` | ``gone`` |
        ``oracle_internal_error``.
        """
        try:
            confirmed = 0
            for _ in range(self._triage_replays):
                if self._silent_replay_bug_kind(case, participants, bug_kind):
                    confirmed += 1
            if confirmed == self._triage_replays:
                return "confirmed"
            if confirmed == 0:
                return "gone"
            return "flaky"
        except Exception:
            return "oracle_internal_error"

    def _silent_replay_bug_kind(
        self,
        case: FuzzCase,
        participants: Sequence[str],
        bug_kind: str,
    ) -> bool:
        logical_query = _case_query_type(case)
        if bug_kind in {"differential", "subtractive_oracle"}:
            _, _, repeats_diff, repeats_sub = self._silent_replay(case, participants)
            if bug_kind == "differential":
                return bool(repeats_diff)
            return bool(repeats_sub)
        if bug_kind == "apr":
            if case.query == GENERATED_CYPHER_QUERY:
                return False
            partner = lookup_apr_partner(logical_query)
            if partner is None:
                return False
            partner_query, canonical_query = partner
            return self._silent_replay_equivalent_pair(
                case=case,
                participants=participants,
                query_a=logical_query,
                query_b=partner_query,
                hint_a=case.hint,
                hint_b=case.hint,
                canonical_query_type=canonical_query,
            )
        if bug_kind == "planner_diff":
            if len(self._planner_diff_hints) < 2:
                return False
            pd_rng = random.Random(case.rng_seed ^ 0x504C4E44)  # 'PLND'
            pd_rng.random()
            hint_a, hint_b = pd_rng.sample(self._planner_diff_hints, 2)
            if hint_a == hint_b:
                return False
            return self._silent_replay_equivalent_pair(
                case=case,
                participants=participants,
                query_a=case.query,
                query_b=case.query,
                hint_a=hint_a,
                hint_b=hint_b,
                canonical_query_type=logical_query,
            )
        if bug_kind == "expected_result_oracle":
            graph = case.graph.copy()
            max_subgraph_id = _annotate(graph)
            partition = _select_partitioner(
                case.strategy, case.blocks, num_nodes=len(graph.nodes)
            ).partition(graph)
            builder = CypherQueryBuilder()
            max_hops = (
                case.extra.get("max_hops") if isinstance(case.extra, dict) else None
            )
            cypher = _build_query(
                builder,
                case.query,
                SubgraphRange(0, max(max_subgraph_id, 0)),
                case.hint or None,
                max_hops=int(max_hops) if isinstance(max_hops, int) else None,
                case_extra=case.extra,
                graph=graph,
            )
            expected = expected_rows(graph, logical_query, case.extra)
            adapters_to_close: list[GraphAdapter] = []
            try:
                for name in participants:
                    adapter = self._factories[name]()
                    adapters_to_close.append(adapter)
                    reports = QueryExecutor(adapter).execute_many(
                        {"primary": cypher},
                        partition,
                        block_query_keys=set(),
                    )
                    actual = [_normalize_row(r) for r in reports["primary"].full.rows]
                    missing, unexpected = diff_expected(expected, actual, logical_query)
                    if missing or unexpected:
                        return True
            finally:
                for adapter in adapters_to_close:
                    try:
                        adapter.close()
                    except Exception:
                        pass
            return False
        return False

    def _silent_replay_equivalent_pair(
        self,
        *,
        case: FuzzCase,
        participants: Sequence[str],
        query_a: str,
        query_b: str,
        hint_a: str,
        hint_b: str,
        canonical_query_type: str,
    ) -> bool:
        graph = case.graph.copy()
        max_subgraph_id = _annotate(graph)
        partition = _select_partitioner(
            case.strategy, case.blocks, num_nodes=len(graph.nodes)
        ).partition(graph)
        builder = CypherQueryBuilder()
        subgraph_range = SubgraphRange(0, max(max_subgraph_id, 0))
        max_hops = (
            case.extra.get("max_hops") if isinstance(case.extra, dict) else None
        )
        cypher_a = _build_query(
            builder,
            query_a,
            subgraph_range,
            hint_a or None,
            max_hops=int(max_hops) if isinstance(max_hops, int) else None,
            case_extra=case.extra,
            graph=graph,
        )
        cypher_b = _build_query(
            builder,
            query_b,
            subgraph_range,
            hint_b or None,
            max_hops=int(max_hops) if isinstance(max_hops, int) else None,
            case_extra=case.extra,
            graph=graph,
        )
        adapters_to_close: list[GraphAdapter] = []
        try:
            apr_oracle = APROracle()
            for name in participants:
                try:
                    adapter = self._factories[name]()
                    adapters_to_close.append(adapter)
                    reports = QueryExecutor(adapter).execute_many(
                        {"a": cypher_a, "b": cypher_b},
                        partition,
                        block_query_keys=set(),
                    )
                    rows_a = [_normalize_row(r) for r in reports["a"].full.rows]
                    rows_b = [_normalize_row(r) for r in reports["b"].full.rows]
                    apr_oracle.verify_pair(
                        rows_a,
                        rows_b,
                        backend=name,
                        query_a=query_a,
                        query_b=query_b,
                        canonical_query_type=canonical_query_type,
                    )
                except APRViolation:
                    return True
                except Exception:
                    continue
            return False
        finally:
            for adapter in adapters_to_close:
                try:
                    adapter.close()
                except Exception:
                    pass

    def _silent_replay(
        self, case: FuzzCase, participants: Sequence[str]
    ) -> tuple[
        dict[str, list[Any]],
        dict[str, list[list[Any]]],
        list[dict[str, Any]],
        dict[str, CrossBackendSubtractiveViolation],
    ]:
        graph = case.graph.copy()
        max_subgraph_id = _annotate(graph)
        partition = _select_partitioner(
            case.strategy, case.blocks, num_nodes=len(graph.nodes)
        ).partition(graph)
        builder = CypherQueryBuilder()
        subgraph_range = SubgraphRange(0, max(max_subgraph_id, 0))
        max_hops = (
            case.extra.get("max_hops") if isinstance(case.extra, dict) else None
        )
        logical_query = _case_query_type(case)
        cypher = _build_query(
            builder,
            case.query,
            subgraph_range,
            case.hint or None,
            max_hops=int(max_hops) if isinstance(max_hops, int) else None,
            case_extra=case.extra,
            graph=graph,
        )
        per_full: dict[str, list[Any]] = {}
        per_blocks: dict[str, list[list[Any]]] = {}
        adapters_for_diff: dict[str, GraphAdapter] = {}
        adapters_to_close: list[GraphAdapter] = []
        try:
            for name in participants:
                try:
                    a = self._factories[name]()
                    adapters_to_close.append(a)
                    reports = QueryExecutor(a).execute_many(
                        {"primary": cypher},
                        partition,
                        block_query_keys=(
                            {"primary"} if logical_query in _SUBTRACTIVE_REDUCERS else set()
                        ),
                    )
                    execution = reports["primary"]
                    per_full[name] = [_normalize_row(r) for r in execution.full.rows]
                    per_blocks[name] = [
                        [_normalize_row(r) for r in execution.blocks[b.block_id].rows]
                        for b in partition.blocks
                        if b.block_id in execution.blocks
                    ]
                    adapters_for_diff[name] = a
                except Exception:
                    continue
            cutting_pairs = [
                (e.source, e.target) for e in partition.cutting_edges
            ]
            if len(per_full) >= 2:
                subtractive_violations = self._cross_backend_subtractive_violations(
                    query=logical_query,
                    participants=participants,
                    per_backend_full=per_full,
                    per_backend_blocks=per_blocks,
                    cutting_pairs=cutting_pairs,
                )
            else:
                subtractive_violations = self._single_backend_subtractive_violations(
                    query=logical_query,
                    participants=participants,
                    per_backend_full=per_full,
                    per_backend_blocks=per_blocks,
                    cutting_pairs=cutting_pairs,
                )
            diff_records: list[dict[str, Any]] = []
            if len(per_full) >= 2:
                runner = DifferentialRunner(adapters_for_diff)
                discrepancies = runner.diff_results(per_full, query_type=logical_query)
                diff_records = [
                    {
                        "backend_a": d.backend_a,
                        "backend_b": d.backend_b,
                        "only_in_a": [str(x) for x in d.only_in_a],
                        "only_in_b": [str(x) for x in d.only_in_b],
                    }
                    for d in discrepancies
                ]
            return per_full, per_blocks, diff_records, subtractive_violations
        finally:
            for a in adapters_to_close:
                try:
                    a.close()
                except Exception:
                    pass

    @staticmethod
    def _route_for_bug(payload: dict[str, Any]) -> str:
        """Return one of ``"bugs"``, ``"review"``, ``"noise"``, ``"flaky"``.

        ``noise``: backend transient/parser/unsupported/resource-limit
        failures.
        ``flaky``: lossy candidates whose replay produced only the
        original observation (passes == 1).
        ``review``: lossy candidates that nearly confirmed (passes >= 2
        but below ``required``) — worth a human look but not clean
        enough for ``bugs/``.
        ``bugs``: everything else, including replay-confirmed lossy
        violations and differential/subtractive/APR oracle hits.
        """
        if not isinstance(payload, dict):
            return "bugs"
        exc = payload.get("exception")
        cls = (payload.get("classification") or "").lower()
        noise_excs = {
            "partial_backend_failure",
            "all_backend_failure",
            "round_timeout",
        }
        noise_classes = {
            "backend_unavailable",
            "unsupported_feature",
            "parser_error",
            "resource_limit",
            "entity_not_found",
            "transient_conflict",
        }
        if exc in noise_excs:
            return "noise"
        # ``exception:<sub>`` bug_kinds always emit one of the keys above
        # at payload top-level when produced by single/all-backend failure
        # paths. Triage-only payloads may set ``classification`` directly
        # without ``exception``; treat known noise classes as noise too.
        if cls in noise_classes:
            return "noise"
        replay = payload.get("replay_vote")
        if isinstance(replay, dict) and replay.get("confirmed") is False:
            passes = replay.get("passes")
            required = replay.get("required")
            if (
                isinstance(passes, int) and isinstance(required, int)
                and 2 <= passes < required
            ):
                return "review"
            return "flaky"
        return "bugs"

    def _maybe_dump(self, signature: str, payload: dict[str, Any]) -> None:
        # Route the payload to bugs/ vs noise/ vs noise/flaky/ first; the
        # corpus queue still keys on bug_dump_dir but only the bugs/ tier
        # uses that queue. Noise is written directly so deferred-batch
        # commit logic does not retain pointers to large noise payloads.
        route = self._route_for_bug(payload)
        if route == "bugs":
            queue_dump = getattr(self._corpus, "queue_dump", None)
            if callable(queue_dump):
                queue_dump(signature, payload, self._bug_dump_dir)
                return
            target_dir = self._bug_dump_dir
        elif route == "review":
            target_dir = self._review_dump_dir
        elif route == "flaky":
            target_dir = (
                self._noise_dump_dir / "flaky" if self._noise_dump_dir else None
            )
        else:  # noise
            target_dir = self._noise_dump_dir
        if target_dir is None:
            return
        target = target_dir / f"{signature}.json"
        if target.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )

    def _replay_lossy_vote(
        self,
        *,
        backend: str,
        case,
        partition,
        query_batch: dict[str, Any],
        block_query_keys: set,
        spec,
        cut_pairs: list,
        first_violation_invariant: str,
    ) -> tuple[bool, int]:
        """Re-execute the full+block queries on ``backend`` up to
        ``self._lossy_replay_attempts - 1`` extra times. The original
        execution already counts as one positive vote.

        Returns ``(confirmed, total_votes)`` where ``confirmed`` is True
        iff total_votes >= self._lossy_replay_min and at least one of the
        re-runs reproduced the same invariant.
        """
        from autocutting.differential.partition_oracle import (
            verify_partition_lossy,
        )

        attempts = self._lossy_replay_attempts
        votes = 1  # the violation we just observed
        extra_needed = attempts - 1
        logical_query = _case_query_type(case)
        for _ in range(extra_needed):
            try:
                adapter = self._factories[backend]()
            except Exception:
                # Backend went away between attempts — abstain from this
                # vote rather than counting it as a pass.
                continue
            try:
                executor = QueryExecutor(adapter)
                reports = executor.execute_many(
                    query_batch,
                    partition,
                    block_query_keys=block_query_keys,
                )
                exe = reports.get("primary")
                if exe is None:
                    continue
                full_rows = [_normalize_row(r) for r in exe.full.rows]
                block_rows = [
                    [_normalize_row(r) for r in exe.blocks[b.block_id].rows]
                    for b in partition.blocks
                    if b.block_id in exe.blocks
                ]
                result = verify_partition_lossy(
                    template=logical_query,
                    backend=backend,
                    full_rows=full_rows,
                    block_rows_per_block=block_rows,
                    cut_edges=cut_pairs,
                    spec=spec,
                )
                if result.has_violations and any(
                    v.invariant == first_violation_invariant
                    for v in result.violations
                ):
                    votes += 1
            except Exception:
                # Replay execution failure does not vote either way.
                continue
            finally:
                try:
                    adapter.close()
                except Exception:
                    pass
        return votes >= self._lossy_replay_min, votes
