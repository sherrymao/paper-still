"""Unified agent-friendly CLI for the paper-still research workflow.

Wraps the existing fetch / ingest / validate / report functions into subcommands
with optional ``--json`` machine-readable output. This is a facade — it imports
and reuses the same functions the per-script ``__main__`` blocks and the Flask
server use, so behaviour stays consistent. It does NOT replace those entry
points; ``make fetch`` / ``make ingest`` / ``make validate`` / ``make html``
keep working unchanged.

Run as:
    python -m scripts.cli [--json] <subcommand> [args]

Subcommands (minimal core loop):
    fetch           fetch papers from arXiv (+ OpenAlex fallback)
    cron            one fetch round, optionally auto-ingest (for schedulers)
    candidates      list / update / delete entries in a candidate file
    ingest          merge reviewed candidates into the data store
    papers          list / delete papers in the data store
    validate        validate data integrity
    status          data coverage + output status
    report          regenerate the static HTML dashboard

``--json`` is a global flag (place it before the subcommand). In JSON mode the
progress prints emitted by fetch internals are suppressed so stdout is pure
JSON — agents can parse it directly.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
from datetime import date
from pathlib import Path
from typing import Optional

import yaml

from scripts.ingest import (
    CANDIDATES_DIR,
    delete_papers,
    ingest_file,
    load_candidate_file,
)
from scripts.fetch import fetch_arxiv, load_search_config, write_candidates
from scripts.loader import filter_papers, load_all_papers, load_direction
from scripts.models import VALID_DIRECTIONS
from scripts.utils import OUTPUT_DIR
from scripts.validate import validate_all


# --------------------------------------------------------------------------- #
# Output helpers
# --------------------------------------------------------------------------- #
def _emit(result: dict, as_json: bool) -> None:
    """Print ``result`` as JSON or human text depending on ``as_json``."""
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        _emit_text(result)


def _emit_text(result: dict) -> None:
    """Generic human-readable rendering for the result shapes this CLI returns."""
    if not isinstance(result, dict):
        print(result)
        return

    # Paper lists (papers list / cron / fetch summary)
    if "papers" in result and isinstance(result["papers"], list):
        count = result.get("count", len(result["papers"]))
        print(f"{count} paper(s)")
        for p in result["papers"]:
            pid = p.get("id", "?")
            title = p.get("title", "?")
            score = p.get("score")
            tail = f" ({score})" if score else ""
            print(f"  {pid}: {str(title)[:70]}{tail}")
        return

    # Fetch / cron rounds
    if "rounds" in result:
        for r in result["rounds"]:
            print(f"  {r['direction']}: {r['count']} new -> {r.get('file') or '(no file)'}")
        print(f"Total: {result.get('total', 0)} new paper(s)")
        return

    # Candidate files
    if "files" in result:
        for f in result["files"]:
            print(f"  {f.get('file')}: {f.get('count', 0)} candidate(s)")
        print(f"{len(result['files'])} candidate file(s)")
        return

    # Fallback: key/value
    for key, value in result.items():
        if isinstance(value, (list, dict)):
            print(f"  {key}: {json.dumps(value, ensure_ascii=False, default=str)}")
        else:
            print(f"  {key}: {value}")


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
def _fetch_round(
    direction: str,
    query: Optional[str],
    days: int,
    limit: int,
    no_citations: bool,
) -> dict:
    """Run one fetch for a single direction. Returns a result dict.

    Caller is responsible for suppressing stdout in --json mode (see main()),
    so fetch_arxiv's progress prints don't pollute the JSON output.
    """
    config = load_search_config()
    defaults = config.get("defaults", {})
    days = days or defaults.get("time_window_days", 30)
    limit = limit or defaults.get("max_results", 30)
    if no_citations:
        # Mirrors fetch.main: mutate the loaded config (citation enrichment is
        # configured via config['citations']['enabled']).
        config.setdefault("citations", {})["enabled"] = False

    papers, source = fetch_arxiv(direction, query=query, days=days, limit=limit)
    out_path = write_candidates(direction, papers, query=query) if papers else None

    return {
        "direction": direction,
        "query_used": query,
        "source": source,
        "count": len(papers),
        "file": str(out_path) if out_path else None,
        "paper_ids": [p.get("id") or str(p.get("title", ""))[:60] for p in papers],
    }


def _find_candidate_file(direction: Optional[str], date_str: Optional[str]) -> Path:
    """Locate a candidate file. Errors if not found / ambiguous."""
    if not CANDIDATES_DIR.exists():
        raise SystemExit("No output/candidates/ directory. Run `cli fetch` first.")
    if direction and date_str:
        p = CANDIDATES_DIR / f"{direction}_{date_str}.yaml"
        if not p.exists():
            raise SystemExit(f"Candidate file not found: {p}")
        return p
    files = sorted(CANDIDATES_DIR.glob("*.yaml"))
    if direction:
        files = [f for f in files if f.name.startswith(f"{direction}_")]
    if date_str:
        files = [f for f in files if date_str in f.name]
    if not files:
        raise SystemExit(f"No candidate file matches direction={direction} date={date_str}")
    if len(files) > 1:
        raise SystemExit(f"Ambiguous: multiple candidate files match: {[f.name for f in files]}. Specify --date.")
    return files[0]


def _locate_index(papers: list[dict], paper_id: Optional[str], index: Optional[int]) -> int:
    """Find a paper's index in the candidate list by --id (preferred) or --index."""
    if paper_id is not None:
        for i, p in enumerate(papers):
            if p.get("id") == paper_id:
                return i
        raise SystemExit(f"No candidate with id={paper_id!r} in this file.")
    if index is not None:
        if index < 0 or index >= len(papers):
            raise SystemExit(f"Index {index} out of range (0..{len(papers) - 1}).")
        return index
    raise SystemExit("Specify --id or --index to identify the candidate.")


def _coerce(value: str):
    """Coerce a CLI string value to int/float/bool/str for YAML writing."""
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    return value


# --------------------------------------------------------------------------- #
# Subcommand handlers — each returns a result dict
# --------------------------------------------------------------------------- #
def cmd_fetch(args) -> dict:
    if not args.all and not args.direction:
        raise SystemExit("fetch requires --direction or --all")
    if args.direction and args.direction not in VALID_DIRECTIONS:
        raise SystemExit(f"Invalid direction '{args.direction}'. Must be one of: {', '.join(sorted(VALID_DIRECTIONS))}")
    directions = sorted(VALID_DIRECTIONS) if args.all else [args.direction]
    rounds = [_fetch_round(d, args.query, args.days, args.limit, args.no_citations) for d in directions]
    return {"rounds": rounds, "total": sum(r["count"] for r in rounds)}


def cmd_cron(args) -> dict:
    """One fetch round, optionally auto-ingest. Designed to be called repeatedly
    by an external scheduler or ScheduleWakeup — not an OS crontab itself."""
    if args.direction not in VALID_DIRECTIONS:
        raise SystemExit(f"Invalid direction '{args.direction}'. Must be one of: {', '.join(sorted(VALID_DIRECTIONS))}")
    round_result = _fetch_round(args.direction, args.query, args.days, args.limit, args.no_citations)
    ingested = None
    file_path = round_result.get("file")
    if args.ingest and file_path:
        ingested = ingest_file(Path(file_path), dry_run=False)
    return {
        "direction": args.direction,
        "fetched": round_result["count"],
        "file": file_path,
        "ingested": ingested,
    }


def cmd_candidates_list(args) -> dict:
    files = sorted(CANDIDATES_DIR.glob("*.yaml")) if CANDIDATES_DIR.exists() else []
    out = []
    for f in files:
        direction, papers, query = load_candidate_file(f)
        if args.direction and direction != args.direction:
            continue
        if args.date and args.date not in f.name:
            continue
        out.append({
            "file": str(f),
            "direction": direction,
            "fetch_query": query,
            "count": len(papers),
            "paper_ids": [p.get("id") or str(p.get("title", ""))[:60] for p in papers],
        })
    return {"files": out}


def cmd_candidates_update(args) -> dict:
    path = _find_candidate_file(args.direction, args.date)
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    papers = data.get("papers", [])
    idx = _locate_index(papers, args.id, args.index)
    for kv in args.field:
        key, sep, val = kv.partition("=")
        if not sep:
            raise SystemExit(f"--field expects key=value, got: {kv}")
        papers[idx][key] = _coerce(val)
    data["papers"] = papers
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
    return {"updated": papers[idx], "file": str(path)}


def cmd_candidates_delete(args) -> dict:
    path = _find_candidate_file(args.direction, args.date)
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    papers = data.get("papers", [])
    idx = _locate_index(papers, args.id, args.index)
    removed = papers.pop(idx)
    data["papers"] = papers
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
    return {"removed": removed.get("id") or str(removed.get("title", ""))[:60], "remaining": len(papers), "file": str(path)}


def cmd_ingest(args) -> dict:
    if args.file:
        n = ingest_file(Path(args.file), dry_run=args.dry_run)
        return {"ingested": n, "file": args.file, "dry_run": args.dry_run}
    files = sorted(CANDIDATES_DIR.glob("*.yaml")) if CANDIDATES_DIR.exists() else []
    results = []
    total = 0
    for f in files:
        n = ingest_file(f, dry_run=args.dry_run)
        total += n
        results.append({"file": str(f), "count": n})
    return {"ingested": total, "files": results, "dry_run": args.dry_run}


def cmd_papers_list(args) -> dict:
    papers = load_all_papers()
    papers = filter_papers(
        papers,
        direction=args.direction,
        category=args.category,
        importance=args.importance,
        tags=args.tag,
    )
    return {"count": len(papers), "papers": [p.to_dict() for p in papers]}


def cmd_papers_delete(args) -> dict:
    n = delete_papers(args.ids)
    return {"deleted": n, "ids": args.ids}


def cmd_validate(args) -> dict:
    errors = validate_all()
    return {
        "ok": not errors,
        "errors": [{"paper_id": e.paper_id, "field": e.field, "message": e.message} for e in errors],
    }


def cmd_status(args) -> dict:
    dirs = {}
    total = 0
    for d in sorted(VALID_DIRECTIONS):
        n = len(load_direction(d))
        dirs[d] = n
        total += n
    outputs = {}
    for sub in ("html", "candidates"):
        p = OUTPUT_DIR / sub
        outputs[sub] = len(os.listdir(p)) if p.is_dir() else 0
    return {"directions": dirs, "total": total, "outputs": outputs}


def cmd_report(args) -> dict:
    from scripts.report_html import generate_html_dashboard

    out = generate_html_dashboard()
    return {"path": str(out)}


# --------------------------------------------------------------------------- #
# Argument wiring
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts.cli",
        description="paper-still research workflow CLI (agent-friendly, --json for machine output).",
    )
    parser.add_argument("--json", "-j", action="store_true", help="Emit machine-readable JSON on stdout (place before subcommand).")
    sub = parser.add_subparsers(dest="command", required=True, metavar="<command>")

    # fetch
    p = sub.add_parser("fetch", help="Fetch papers from arXiv (+ OpenAlex fallback).")
    p.add_argument("--direction", "-d", help="Research direction (or use --all).")
    p.add_argument("--query", "-q", help="Custom search query (overrides config keywords).")
    p.add_argument("--days", type=int, help="Time window in days.")
    p.add_argument("--limit", type=int, help="Max results to fetch.")
    p.add_argument("--all", action="store_true", help="Fetch all directions.")
    p.add_argument("--no-citations", action="store_true", help="Skip citation enrichment.")
    p.set_defaults(handler=cmd_fetch)

    # cron
    p = sub.add_parser("cron", help="One fetch round, optionally auto-ingest (for schedulers).")
    p.add_argument("--direction", "-d", required=True, help="Research direction.")
    p.add_argument("--query", "-q", help="Custom search query.")
    p.add_argument("--days", type=int, help="Time window in days.")
    p.add_argument("--limit", type=int, help="Max results to fetch.")
    p.add_argument("--no-citations", action="store_true", help="Skip citation enrichment.")
    p.add_argument("--ingest", action="store_true", help="Auto-ingest fetched candidates into the data store.")
    p.set_defaults(handler=cmd_cron)

    # candidates
    pc = sub.add_parser("candidates", help="List / update / delete entries in candidate files.")
    pcs = pc.add_subparsers(dest="candidates_cmd", required=True, metavar="<action>")

    pl = pcs.add_parser("list", help="List candidate files (and their papers).")
    pl.add_argument("--direction", help="Filter by direction.")
    pl.add_argument("--date", help="Filter by date substring (YYYY-MM-DD).")
    pl.set_defaults(handler=cmd_candidates_list)

    pu = pcs.add_parser("update", help="Update a field on a candidate entry (writes back to YAML).")
    pu.add_argument("--direction", help="Direction of the candidate file.")
    pu.add_argument("--date", help="Date of the candidate file (YYYY-MM-DD).")
    pu.add_argument("--id", help="Paper id to locate (preferred).")
    pu.add_argument("--index", type=int, help="Index into the file's paper list (fallback).")
    pu.add_argument("--field", action="append", required=True, help="key=value to set (repeatable).")
    pu.set_defaults(handler=cmd_candidates_update)

    pd = pcs.add_parser("delete", help="Delete an entry from a candidate file.")
    pd.add_argument("--direction", help="Direction of the candidate file.")
    pd.add_argument("--date", help="Date of the candidate file (YYYY-MM-DD).")
    pd.add_argument("--id", help="Paper id to locate (preferred).")
    pd.add_argument("--index", type=int, help="Index into the file's paper list (fallback).")
    pd.set_defaults(handler=cmd_candidates_delete)

    # ingest
    p = sub.add_parser("ingest", help="Merge reviewed candidates into the data store.")
    p.add_argument("--file", "-f", help="Specific candidate file to ingest (default: all in output/candidates/).")
    p.add_argument("--dry-run", action="store_true", help="Show what would be ingested without writing.")
    p.set_defaults(handler=cmd_ingest)

    # papers
    pp = sub.add_parser("papers", help="List / delete papers in the data store.")
    pps = pp.add_subparsers(dest="papers_cmd", required=True, metavar="<action>")

    pl = pps.add_parser("list", help="List papers (optionally filtered).")
    pl.add_argument("--direction", help="Filter by direction.")
    pl.add_argument("--category", help="Filter by category.")
    pl.add_argument("--importance", help="Filter by importance (high/medium/low).")
    pl.add_argument("--tag", action="append", help="Filter by tag (repeatable, OR semantics).")
    pl.set_defaults(handler=cmd_papers_list)

    pd = pps.add_parser("delete", help="Delete papers by id.")
    pd.add_argument("--ids", nargs="+", required=True, help="Paper id(s) to delete.")
    pd.set_defaults(handler=cmd_papers_delete)

    # validate / status / report
    sub.add_parser("validate", help="Validate data integrity.").set_defaults(handler=cmd_validate)
    sub.add_parser("status", help="Show data coverage + output status.").set_defaults(handler=cmd_status)
    sub.add_parser("report", help="Regenerate the static HTML dashboard.").set_defaults(handler=cmd_report)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    # In JSON mode, suppress any stdout prints the underlying libraries emit
    # (fetch progress, ingest summaries) so stdout is pure JSON.
    ctx = contextlib.redirect_stdout(io.StringIO()) if args.json else contextlib.nullcontext()
    try:
        with ctx:
            result = args.handler(args)
    except SystemExit as e:
        # Handler-raised errors → print message to stderr, non-zero exit.
        if e.code and isinstance(e.code, str):
            print(e.code, file=sys.stderr)
        return 1
    _emit(result, as_json=args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
