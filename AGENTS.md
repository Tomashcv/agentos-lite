# Working on AgentOS Lite

Keep this checkout self-contained. Use the Python standard library, Git and SQLite FTS5. Preserve the CLI and JSON contracts, search limits, cache behavior, and existing memory scope and schema. Keep graph snapshots opt-in and validate them before use.

Use synthetic repositories, snapshots, notes and caches in tests. Scope installer and storage tests to temporary homes. Keep actual local graphs, memories, caches, credentials and machine-specific settings out of the checkout. Run tests without graph tools, hooks, daemons or network access.

Before handing off a change, run the full unittest suite and shell syntax checks.

```sh
python3 -B -m unittest discover -s tests -v
sh -n agentos
sh -n install.sh
```
