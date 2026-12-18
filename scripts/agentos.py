"""Bounded local search and memory for Git worktrees."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from git_local import SEARCH_OUTPUT_LIMIT, git_command, git_records, root_for


def find(root, query, limit=5):
    terms = query.split()
    if not terms or len(terms) > 8 or len(query) > 256 or "\x00" in query:
        raise ValueError("Use 1..8 search terms, at most 256 characters")
    if not 1 <= limit <= 20:
        raise ValueError("Limit must be 1..20")
    cmd = git_command(root, "--no-pager", "grep", "-I", "-i", "-F", "-l", "-z",
                      "--no-textconv", "--no-recurse-submodules", "--all-match")
    for term in terms:
        cmd.extend(["-e", term])
    cmd.append("--")
    rows = []
    for raw in git_records(cmd, max_bytes=SEARCH_OUTPUT_LIMIT, timeout=30, ok=(0, 1)):
        if not raw or len(rows) > limit:
            continue
        path = os.fsdecode(raw)
        # Never return source contents or silently truncate a path.
        if len(path) > 512:
            continue
        rows.append(path)
    return {"scope": "tracked working-tree text; all terms in same file",
            "paths": rows[:limit], "more": len(rows) > limit}


def search(root, query, limit, *, cached=False, explicit_ranked=False, graph_snapshot=None):
    try:
        import sqlite3
        from ranked_search import InvalidRankedQuery, ranked
    except ImportError:
        fallback = "FTS5 unavailable or failed"
    else:
        try:
            if cached:
                try:
                    return ranked(root, query, limit, cached=True, graph_snapshot=graph_snapshot)
                except (OSError, sqlite3.DatabaseError):
                    result = ranked(root, query, limit, graph_snapshot=graph_snapshot)
                    result["cache"] = {"status": "unavailable; used in-memory index"}
                    return result
            result = ranked(root, query, limit, graph_snapshot=graph_snapshot)
            if result["results"] or explicit_ranked:
                return result
            fallback = "No ranked matches"
        except InvalidRankedQuery:
            if cached or explicit_ranked:
                raise
            fallback = "Query unsupported by ranked search"
        except sqlite3.DatabaseError:
            fallback = "FTS5 unavailable or failed"
        except (OSError, subprocess.SubprocessError):
            fallback = "Ranked search unavailable or failed"

    result = find(root, query, limit)
    result["fallback"] = fallback
    if cached:
        result["cache"] = {"status": "unavailable"}
    return result


def main():
    parser = argparse.ArgumentParser(
        prog="agentos",
        description=__doc__,
        epilog="Run from a Git worktree or any of its subdirectories.",
    )
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    sub = parser.add_subparsers(dest="action", required=True)
    command = sub.add_parser("find", help="Search tracked working-tree text")
    command.add_argument("query")
    command.add_argument("--limit", type=int, default=5)
    command.add_argument("--ranked", action="store_true", help="Keep ranked output on empty results")
    command.add_argument("--cached", action="store_true", help="Reuse a private local FTS5 index")
    command.add_argument("--native", action="store_true", help="Search tracked text with Git only")
    command.add_argument("--graph-snapshot", type=Path, metavar="DIR",
                         help="Use a reviewed normalized snapshot for graph-assisted symbol search")
    remember = sub.add_parser("remember", help="Store a technical note in this worktree")
    remember.add_argument("--title", required=True)
    remember.add_argument("--content", required=True)
    remember.add_argument("--ref", action="append", default=[], metavar="PATH")
    recall = sub.add_parser("recall", help="Search this worktree's historical notes")
    recall.add_argument("query")
    recall.add_argument("--limit", type=int, default=3)
    sub.add_parser("forget", help="Delete one note from this worktree").add_argument("memory_id")
    sub.add_parser("stats", help="Count notes in this worktree")
    args = parser.parse_args()
    if args.action != "find":
        from agentos_memory import cli
        return cli(args)
    if args.native and (args.ranked or args.cached):
        command.error("--native cannot be combined with --ranked or --cached")
    if args.native and args.graph_snapshot is not None:
        command.error("--native cannot be combined with --graph-snapshot")
    try:
        root = root_for(Path.cwd())
        if args.native:
            result = find(root, args.query, args.limit)
        else:
            result = search(root, args.query, args.limit, cached=args.cached,
                            explicit_ranked=args.ranked, graph_snapshot=args.graph_snapshot)
        print(json.dumps(result,
                         ensure_ascii=True, separators=(",", ":")))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print("Search unavailable: " + type(exc).__name__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
