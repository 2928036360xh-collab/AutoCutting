# Copilot instructions for AutoCutting

Build, test, and lint commands

- Install development extras: pip install -e .[dev,networkx] (use .[neo4j] or .[kuzu] for other backends).
- Run the full test suite (unit tests only by default): pytest.
- Run a single test file: pytest tests/path/to/test_file.py.
- Run a single test by test node: pytest tests/...::TestClass::test_method or use -k for expression matching.
- Integration tests (require running DB backends) are marked with @pytest.mark.integration; run them explicitly with: pytest -m integration.

High-level architecture

- Package root: src/autocutting/.
- adapter_layer/: adapters implementing the GraphAdapter abstract interface for different backends (Neo4j, Kuzu, NetworkX). Adapters lazily import heavy optional dependencies.
- graph_generator/: GraphGenerator classes that produce a backend-agnostic PropertyGraph.
- isomorphic_mutator/: IsomorphicMutator implementations that transform PropertyGraph while preserving isomorphism semantics.
- graph_model.py: the in-memory PropertyGraph representation used across generators, mutators, and adapters.
- Oracles and fuzzing: Differential logic centers on a SubtractiveOracle concept — compare full-graph results vs. subgraph results and record ull_backend and lock_backends used in multi-fuzz runs.

Key conventions (repository-specific)

- Backend-agnostic core: Prefer working at the PropertyGraph abstraction. Adapters handle translation/load/query for specific backends.
- Extras-based installs: Use pip install -e .[networkx] or other extras to add optional backend drivers.
- Tests: pytest is configured to skip integration-marked tests by default (see 	ool.pytest.ini_options.addopts). Use markers to separate fast unit tests from DB-backed integration tests.
- Mutators/generators naming: generators expose generate(), mutators expose mutate(); adapters expose connect() and load_graph().
- Avoid direct backend imports in core modules; follow existing lazy-import pattern in adapters to keep core lightweight.

Existing docs and AI assistant configs

- README.md already contains a concise architecture summary and quick-start; include it when prompting Copilot or other AIs.
- No repository-specific AI assistant config files were detected (CLAUDE.md, .cursorrules, AGENTS.md, .windsurfrules, CONVENTIONS.md, .clinerules). If added later, merge relevant guidance into this file.

When requesting changes from Copilot

- Ask for modifications at the abstraction layer you want to affect (PropertyGraph/GraphGenerator/IsomorphicMutator) so changes are backend-agnostic.
- For backend-specific behavior, request changes inside dapter_layer/ and add an integration-marked test that exercises the adapter against a running backend.

MCP servers

- Would you like to configure MCP servers (e.g., database runners for integration tests such as Neo4j or Kuzu)? If yes, specify which backends to automate.

Summary

- Created/updated .github/copilot-instructions.md summarizing build/test commands, architecture, and repo-specific conventions. Would you like any additions (CI steps, common debug commands, or example test patterns)?
