# Per-run output directory

Pass `--out runs/<id>` to `autocutting fuzz` / `autocutting multi-fuzz` and the
campaign will write everything under one place:

```
runs/<id>/
├── corpus.sqlite     # FuzzCorpus persistent dedup + execution log
├── bugs/             # one JSON per unique bug signature
├── db/kuzu/          # embedded Kuzu DB scratch dir
└── run.log           # line-buffered iteration / summary log
```

Kuzu fuzzing uses per-process instance dirs named
`db/kuzu_inst_<pid>_<n>` and deletes them on normal adapter close. On a later
restart, the campaign also prunes stale `kuzu_inst_*` dirs whose owner process
is no longer running, so OK/no-bug rounds do not accumulate embedded database
files after timeouts or supervisor restarts.

This whole directory is in `.gitignore`. Move finished runs into
`experiments/<date>-<label>/` to archive.
