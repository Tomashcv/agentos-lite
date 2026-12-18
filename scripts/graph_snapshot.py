"""Graph-assisted symbol search over an explicitly selected normalized snapshot."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from git_local import git, git_chunks, git_command, repository
from source_files import read_source, sensitive_name


MAX_MANIFEST = 512 * 1024
MAX_GRAPH = 4 * 1024 * 1024
MAX_SOURCES = 2000
MAX_SOURCE = 256_000
MAX_SOURCE_BYTES = 16_000_000
MAX_NODES = 20_000
MAX_EDGES = 50_000
DIGEST = re.compile(r"[0-9a-f]{64}")
NODE_ID = re.compile(r"[-a-zA-Z0-9_.:/@+]{1,128}")
LOCATION = re.compile(r"L([1-9][0-9]{0,8})(?:-L?([1-9][0-9]{0,8}))?")
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def open_directory(path):
    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError("Invalid snapshot directory")
    fd = os.open(path.anchor, DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def decode(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)


def valid_digest(value):
    return isinstance(value, str) and DIGEST.fullmatch(value)


def source_path(value):
    if (not value or len(value.encode("utf-8")) > 512 or not value.isprintable()
            or "\\" in value or any(not part or part.startswith(".")
                or part.lower() in {"node_modules", "vendor", "dist", "build"}
                or sensitive_name(part) for part in value.split("/"))):
        raise ValueError("Invalid graph source path")
    return Path(value)


def verify_tracked(root, paths):
    """Require one regular stage-zero index entry for each reviewed path."""
    if not paths:
        return
    command = git_command(root, "--literal-pathspecs", "ls-files", "--stage", "-z", "--", *paths)
    # A Git pathspec may also match descendants. Bound the raw output before parsing.
    expected_max = sum(len(path.encode("utf-8")) + 80 for path in paths)
    output = b"".join(git_chunks(command, max_bytes=expected_max))
    visited = set()
    entries = output.split(b"\0")
    if entries.pop():
        raise ValueError("Invalid Git index output")
    for entry in entries:
        metadata, name = entry.split(b"\t", 1)
        path = name.decode("utf-8")
        if (path not in paths or path in visited
                or not re.fullmatch(rb"100(?:644|755) [0-9a-f]{40}(?:[0-9a-f]{24})? 0", metadata)):
            raise ValueError("Invalid graph source index entry")
        visited.add(path)
    if visited != paths.keys():
        raise ValueError("Untracked graph source")


def source_lines(root, sources):
    if not isinstance(sources, dict) or len(sources) > MAX_SOURCES:
        raise ValueError("Invalid graph sources")
    reviewed = {}
    for value, digest in sources.items():
        path = source_path(value)
        if not valid_digest(digest):
            raise ValueError("Invalid source digest")
        reviewed[value] = path

    verify_tracked(root, reviewed)
    counts = {}
    remaining = MAX_SOURCE_BYTES
    with open_directory(root) as fd:
        for value, path in reviewed.items():
            raw = read_source(fd, path, min(MAX_SOURCE, remaining), single_link=True)
            raw.decode("utf-8")
            if hashlib.sha256(raw).hexdigest() != sources[value]:
                raise ValueError("Stale graph source")
            counts[value] = raw.count(b"\n") + bool(raw and not raw.endswith(b"\n"))
            remaining -= len(raw)
    return counts


def locations(graph, counts):
    if (not isinstance(graph, dict) or graph.keys() != {"nodes", "links"}
            or not isinstance(graph["nodes"], list) or len(graph["nodes"]) > MAX_NODES
            or not isinstance(graph["links"], list) or len(graph["links"]) > MAX_EDGES):
        raise ValueError("Invalid graph")
    nodes = set()
    hits = []
    for node in graph["nodes"]:
        if not isinstance(node, dict) or node.keys() not in (
                {"id", "label"}, {"id", "label", "source_file", "source_location"}):
            raise ValueError("Invalid graph node")
        node_id, label = node["id"], node["label"]
        if (not isinstance(node_id, str) or not NODE_ID.fullmatch(node_id) or node_id in nodes
                or not isinstance(label, str) or not 1 <= len(label) <= 256
                or not label.isprintable() or not label.strip()):
            raise ValueError("Invalid graph node ID or label")
        nodes.add(node_id)
        if "source_file" in node:
            path, location = node["source_file"], node["source_location"]
            if not isinstance(path, str) or path not in counts or not isinstance(location, str):
                raise ValueError("Invalid graph location")
            lines = LOCATION.fullmatch(location)
            if not lines:
                raise ValueError("Invalid graph line range")
            start, end = int(lines[1]), int(lines[2] or lines[1])
            if not start <= end <= counts[path]:
                raise ValueError("Graph line range is outside source")
            hits.append({"path": path, "line": start, "symbol": label.removesuffix("()")})
    edges = set()
    for link in graph["links"]:
        if not isinstance(link, dict) or link.keys() != {"source", "target"}:
            raise ValueError("Invalid graph edge")
        edge = link["source"], link["target"]
        if (any(not isinstance(node_id, str) or node_id not in nodes for node_id in edge)
                or edge in edges):
            raise ValueError("Duplicate or dangling graph edge")
        edges.add(edge)
    return hits


def load(root, directory):
    with open_directory(directory) as fd:
        manifest = decode(read_source(fd, Path("manifest.json"), MAX_MANIFEST, single_link=True))
        if (not isinstance(manifest, dict)
                or manifest.keys() != {"version", "worktree", "head", "graph_sha256", "sources"}
                or type(manifest["version"]) is not int or manifest["version"] != 1
                or not valid_digest(manifest["graph_sha256"])):
            raise ValueError("Invalid snapshot manifest")
        identity, head = repository(root)
        if manifest["worktree"] != identity or manifest["head"] != head:
            raise ValueError("Snapshot belongs to another worktree or revision")
        raw = read_source(fd, Path("graph.json"), MAX_GRAPH, single_link=True)
        if hashlib.sha256(raw).hexdigest() != manifest["graph_sha256"]:
            raise ValueError("Graph digest mismatch")
    hits = locations(decode(raw), source_lines(root, manifest["sources"]))
    if git(root, "rev-parse", "--verify", "HEAD^{commit}") != head:
        raise ValueError("HEAD changed during validation")
    return hits


def graph_hits(root, directory, terms, limit, normalize):
    try:
        hits = load(root, directory)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return []
    exact, partial = {}, {}
    query = set(terms)
    for hit in hits:
        tokens = normalize(hit["symbol"]).split()
        if tokens == terms:
            exact.setdefault(hit["path"], hit)
            if len(exact) == limit:
                break
        elif len(partial) < limit and query.issubset(tokens):
            partial.setdefault(hit["path"], hit)
    for path, hit in partial.items():
        if len(exact) == limit:
            break
        exact.setdefault(path, hit)
    return list(exact.values())
