import sqlite3
import sys
db = sys.argv[1] if len(sys.argv) > 1 else "fuzz_corpus_multi7.sqlite"
c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
print("execs total:", c.execute("SELECT COUNT(*) FROM executions").fetchone()[0])
print("per-template (count, bugs):")
for r in c.execute(
    "SELECT query_type, COUNT(*), SUM(CASE WHEN bug_kind IS NULL THEN 0 ELSE 1 END) "
    "FROM executions GROUP BY query_type ORDER BY 2 DESC"
):
    print(" ", r)
print("bugs:")
for r in c.execute("SELECT bug_kind, COUNT(*) FROM bugs GROUP BY bug_kind ORDER BY 2 DESC"):
    print(" ", r)
print("GDS rows:")
for r in c.execute(
    "SELECT query_type, backend, bug_kind, COUNT(*) FROM executions "
    "WHERE query_type LIKE 'gds%' GROUP BY query_type, backend, bug_kind"
):
    print(" ", r)
