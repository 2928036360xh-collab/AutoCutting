import time
from autocutting.adapters.neo4j_adapter import Neo4jAdapter
from autocutting.adapters.memgraph_adapter import MemgraphAdapter
from autocutting.adapters.kuzu_adapter import KuzuAdapter
from autocutting.fuzz.randomizer import FuzzRandomizer


def bench(adapter, label: str) -> None:
    adapter.connect()
    for n in [50, 200, 500, 1000]:
        rng = FuzzRandomizer(master_seed=123, seed_size_range=(n, n))
        case = rng.next_case()
        try:
            adapter.run_query("MATCH (n) DETACH DELETE n")
        except Exception as exc:
            print(f"[{label}] cleanup failed: {exc}")
        t0 = time.perf_counter()
        try:
            adapter.load_graph(case.graph)
        except Exception as exc:
            print(f"[{label}] n={n} LOAD FAILED: {type(exc).__name__}: {exc}")
            continue
        dt = (time.perf_counter() - t0) * 1000
        nodes = len(case.graph.nodes)
        edges = len(case.graph.edges)
        print(f"[{label}] n={n:4d}  nodes={nodes:4d}  edges={edges:5d}  load={dt:8.1f}ms")
    adapter.close()


if __name__ == "__main__":
    import shutil, os
    bench(Neo4jAdapter("bolt://localhost:7689", "neo4j", "12345678"), "neo4j")
    bench(MemgraphAdapter("bolt://localhost:7688", "", ""), "memgraph")
    kuzu_path = ".kuzu_bench"
    if os.path.exists(kuzu_path):
        shutil.rmtree(kuzu_path, ignore_errors=True)
    bench(KuzuAdapter(kuzu_path), "kuzu")
    shutil.rmtree(kuzu_path, ignore_errors=True)
