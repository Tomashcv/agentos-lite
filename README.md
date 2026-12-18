# AgentOS Lite

AgentOS Lite provides local search and technical notes for Git worktrees. It uses Git and Python’s standard library with SQLite FTS5. Run commands from a worktree or any of its subdirectories. Successful search and memory commands print JSON.

## Quick start

### Option A — Ask your AI coding agent (recommended)

Give your agent this prompt:

> Install and configure AgentOS Lite from https://github.com/Tomashcv/agentos-lite following the Quick start instructions in its README. Ask for my approval before changing global agent instructions.

Agent setup checklist:

1. Confirm Linux and the prerequisites in [Install](#install). Choose a stable checkout location with the user; reuse an existing installation if appropriate.
2. Review the installer, clone the repository if needed, and install the launcher following Option B. Do not overwrite an unrelated installation.
3. Identify the agent's actual global instruction file. For Codex this is `$CODEX_HOME/AGENTS.md` (normally `~/.codex/AGENTS.md`). For other agents, verify their supported instruction mechanism rather than guessing.
4. Show the proposed instruction changes and obtain explicit user approval before editing. Back up any existing file, preserve all existing rules, and add or update the single AgentOS Lite section below without duplicating it. If instructions conflict, ask the user.
5. Verify `agentos --version` and `agentos --help`. In an authorized, trusted Git worktree, try a read-only search for a known symbol. Report the installation location, instruction changes and any blockers. Start a fresh agent session to load the updated instructions.

### Option B — Manual installation

Run these commands from a directory where you want to keep the checkout:

```sh
git clone https://github.com/Tomashcv/agentos-lite.git
cd agentos-lite
./install.sh
export PATH="$HOME/.local/bin:$PATH"
agentos --version
```

The PATH export applies to the current shell only. If needed, configure your shell's PATH separately with your approval. Keep the checkout in place.

Add the following section to your agent's supported global instruction file (for Codex, see Option A). Back up existing instructions first and preserve them.

```markdown
## AgentOS Lite
- Use `agentos recall` when resuming relevant previous technical work.
- Use `agentos find` to locate unfamiliar code in the current trusted Git worktree.
- Prefer direct file reads or exact search when the location or symbol is already known.
- Verify search results and recalled notes against current source and tests.
- Use `agentos remember` only for verified technical knowledge when authorized by the user.
- Never put credentials, secrets or sensitive data in queries, notes or caches.
- Use optional persistent caching only when authorized; it stores plaintext derived from source.
- Skip AgentOS when it adds no value. Respect existing scope and security rules.
```

The installer does not edit agent instructions or shell startup files. AgentOS is a CLI, not an automatically invoked hook or background service. Instructions guide the agent but do not guarantee it will use the tool. Token savings have not yet been established through controlled benchmarks.

## Install

Installation requires Linux, Python 3.11 or newer, Git 2.36 or newer, and FTS5 in Python’s SQLite build. The installer enforces Git 2.36 as the minimum. CI uses the Ubuntu runner’s Git, so the exact minimum is untested.

```sh
./agentos --help
./install.sh
export PATH="$HOME/.local/bin:$PATH"
```

The installer creates a symlink at `~/.local/bin/agentos` pointing to the launcher in this checkout. Keep the checkout in place while the link is installed. The installer refuses to overwrite an unrelated file or link, checks ownership and permissions on destination directories, and leaves shell startup files alone. Run `./install.sh --uninstall` from the same checkout to remove its link. The memory database and search caches survive uninstall.

## Search

Run these examples from a Git worktree with tracked source files. Substitute search terms that occur in your project.

```sh
agentos find 'payment settlement'
agentos find 'payment settlement' --cached --limit 10
agentos find 'paymentSettlement' --native
```

Ranked search uses tracked files’ current working-tree bytes, including unstaged edits. It uses weighted FTS5 matches in supported source and plain-text formats, gives more weight to symbols and filenames, and returns at most one location per file. It indexes up to 2,000 files, 256,000 bytes per file and 16,000,000 bytes total. The ranked query limit is 16 normalized terms and 256 characters. The result limit defaults to 5 and accepts 1–20.

The default ranked index is in memory. `--cached` stores a rebuildable per-worktree SQLite index in `~/.cache/agentos-lite/`. Each refresh hashes eligible files and reuses rows for unchanged bytes. If the persistent cache fails, AgentOS tries an in-memory index. `--ranked` keeps the ranked response on an empty result. `--cached` also keeps an empty ranked response when SQLite works.

Native search uses case-insensitive, literal Git grep and looks for all terms in the same tracked text file. It accepts up to eight whitespace-separated terms and 256 characters. `--native` requests native search directly. The default search also uses it when the ranked query is unsupported, the result is empty, or ranked search is unavailable. Ranked responses contain `results` with paths, line numbers and symbols. Native responses contain `paths`. Both report `more`. Automatic native fallback also reports a `fallback` reason.

Ranked search excludes hidden paths, common dependency and build directories, symlinked sources and hard-linked files. Ranked search, graph sources and memory references share the same sensitive-name rules for path components. The rules cover names such as `credentials.py`, `api-token.txt` and `id_ed25519`, and are heuristic. The cache uses a new version so prior indexes are never reused under these rules. Old cache files can be removed manually.

Explicit native search and automatic native fallback both use Git grep’s tracked-file scope, which can inspect hard-linked files and sensitive files excluded by ranked search and return their paths. `--ranked` and `--cached` suppress fallback on empty ranked results. Ranked search failures can still trigger native fallback. Keep secrets out of tracked files and use AgentOS only in worktrees you trust.

Each Git subprocess has a 10-second deadline, with 30 seconds for native grep. Ranked file listings and native grep output are each capped at 16 MiB. Git metadata lookups have smaller output caps. Exceeding a ranked Git limit makes ranked search unavailable and can trigger native fallback. Exceeding a native limit fails the command without returning partial results. A graph validation limit discards the snapshot.

## Memory

Run these examples from a Git worktree with a commit. Use a tracked path from that worktree for `--ref` and replace `UUID` with the `id` returned by `remember`.

```sh
agentos remember --title 'Cache refresh' --content 'Refresh uses working-tree bytes.' --ref scripts/ranked_search.py
agentos recall 'cache refresh'
agentos stats
agentos forget UUID
```

Notes are opt-in and stored in plaintext SQLite at `~/.local/share/agentos/memory.sqlite3`. The scope identifies the exact local worktree using resolved filesystem paths, device IDs and inode numbers. Separate clones and linked worktrees have separate scopes. Moving or replacing a checkout can make old notes inaccessible through its new scope. Memory requires a committed HEAD. An exact repeat of the title, content and sorted references refreshes the existing note. A note accepts up to four safe tracked-file references. Recall defaults to three results and accepts limits of 1–10. It reports whether the recorded revision differs and whether referenced file bytes still match. Verify recalled notes against current source and tests.

Memory commands wait up to five seconds for the storage lock. Recall omits malformed stored reference metadata and continues returning the note and any valid references.

The search cache also stores plaintext derived from source, including searchable tokens and paths. File permissions restrict access by other ordinary local accounts. Anyone with sufficient access to the account, its files or its backups can read those databases. Query strings, titles, note text and other CLI arguments can appear in process listings, shell history and logs. Keep credentials and sensitive material out of CLI arguments and notes. `forget` removes the record from queries. SQLite storage and backups can retain traces.

## Optional graph-assisted symbol search

```sh
agentos find 'payment settlement' --graph-snapshot /path/to/reviewed-snapshot
```

Supply a directory containing `manifest.json` and `graph.json`. Relative directory paths are interpreted from the caller’s current directory. AgentOS reads only that explicit snapshot. It validates the whole snapshot before using any graph hit, places graph hits ahead of SQLite results, and deduplicates by path. Exact normalized symbol matches come first, followed by matches containing every query token, with the original node order breaking ties. Missing, stale, malformed or foreign snapshots silently follow ordinary search. `--graph-snapshot` works with `--ranked` and `--cached` and is incompatible with `--native`.

### Version 1 format

Both files use UTF-8 JSON with unique object keys. Version 1 is AgentOS Lite’s normalized snapshot format for a manually reviewed graph or a locally prepared export. The reader accepts this format only and uses it to match symbol labels. Native Graphify export support requires a separately validated adapter.

The table lists every field in `manifest.json`.

| Field | Value |
| --- | --- |
| `version` | Integer `1`. |
| `worktree` | The current local scope ID, an `s` followed by a lowercase SHA-256 digest. |
| `head` | Full commit ID at the worktree’s HEAD. |
| `graph_sha256` | Lowercase SHA-256 of the exact `graph.json` bytes. |
| `sources` | Object mapping reviewed repository-relative paths to lowercase SHA-256 digests of current working-tree bytes. |

From the target worktree, use the standard-library Git helper in this checkout to print its worktree ID and HEAD on separate lines. Set the import directory to the Lite checkout’s `scripts` directory.

```sh
PYTHONPATH=/path/to/agentos-lite/scripts python3 -B -c '
from pathlib import Path
from git_local import repository, root_for
print(*repository(root_for(Path.cwd()).resolve()), sep="\n")
'
```

Each reviewed source must have a regular, stage-zero Git index entry and be a readable regular UTF-8 text file in the worktree. Paths must be relative to the worktree with forward slashes and without empty, dot-prefixed, sensitive or excluded directory components. AgentOS rejects symlinks in path components and hard links to input files.

`graph.json` has exactly two keys, `nodes` and `links`.

```json
{
  "nodes": [
    {"id": "external", "label": "External dependency"},
    {"id": "settlement", "label": "paymentSettlement()", "source_file": "src/service.py", "source_location": "L2-L4"}
  ],
  "links": [{"source": "settlement", "target": "external"}]
}
```

Node IDs are unique strings of 1–128 ASCII letters, digits or `-_.:/@+` characters. Labels are printable strings of 1–256 characters with at least one non-whitespace character. A node either has both location fields or has only its ID and label. A located node must name a reviewed source. Locations use one-based inclusive LF-delimited lines, in the form `L2`, `L2-L4` or `L2-4`. Every range must fit its file. Links are unique directed pairs naming existing node IDs. Nodes without locations never appear in search results. The reader validates links for consistency. Search matches located node labels without traversing links.

The reader caps the manifest at 512 KiB, the graph at 4 MiB, and the graph at 20,000 nodes and 50,000 links. Reviewed sources are capped at 2,000 files, 256,000 bytes per file and 16,000,000 bytes total. Any mismatch rejects the whole snapshot. A same-commit clone or linked worktree needs its own snapshot identity. The hashes check correspondence to local bytes. They provide no signature or evidence that labels and edges are accurate. Review snapshots before use and recreate them after relevant changes. Validation observes files and Git state at read time and cannot make a changing worktree atomic.

## Tests

```sh
python3 -B -m unittest discover -s tests -v
sh -n agentos
sh -n install.sh
```

Tests use synthetic worktrees, snapshots and databases. Installer tests use temporary homes. CI runs on Linux with Python 3.11 and 3.15.
