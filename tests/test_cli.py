"""Tests for the unified CLI (scripts.cli).

Covers: dispatch + --json emission, status/validate/papers list (read-only),
candidates update/delete on a temp candidate file, and the cron --ingest round
with fetch_arxiv mocked off.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import cli as cli_mod


# --------------------------------------------------------------------------- #
# Hermetic environment fixture
# --------------------------------------------------------------------------- #
@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Point every module's DATA_DIR / OUTPUT_DIR / CANDIDATES_DIR at tmp_path."""
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "output"
    cand_dir = out_dir / "candidates"
    cand_dir.mkdir(parents=True, exist_ok=True)

    # A valid paper in post_training
    pdir = data_dir / "post_training"
    pdir.mkdir(parents=True)
    (pdir / "_meta.yaml").write_text(
        "direction: post_training\nname: Post-Training\nname_cn: \"Post-Training\"\ndescription: test\n",
        encoding="utf-8",
    )
    paper = {
        "id": "post_training-2026-001",
        "title": "Test Paper on RLHF",
        "authors": ["Alice"],
        "affiliations": ["OpenAI"],
        "date": "2026-03-01",
        "direction": "post_training",
        "tags": ["rlhf"],
        "category": "method",
        "citations": 10,
        "is_open_source": True,
        "is_deployed": False,
        "core_contribution": "A reward model improvement.",
        "summary": "Dual-head reward model reducing reward hacking.",
        "importance": "high",
        "read_status": "unread",
    }
    (pdir / "2026-03.yaml").write_text(
        yaml.dump({"papers": [paper]}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    # Patch every module that bound DATA_DIR / OUTPUT_DIR at import time.
    monkeypatch.setattr("scripts.loader.DATA_DIR", data_dir)
    monkeypatch.setattr("scripts.ingest.DATA_DIR", data_dir)
    monkeypatch.setattr("scripts.ingest.OUTPUT_DIR", out_dir)
    monkeypatch.setattr("scripts.ingest.CANDIDATES_DIR", cand_dir)
    monkeypatch.setattr("scripts.report_html.OUTPUT_DIR", out_dir)
    monkeypatch.setattr("scripts.cli.OUTPUT_DIR", out_dir)
    monkeypatch.setattr("scripts.cli.CANDIDATES_DIR", cand_dir)
    return {"data_dir": data_dir, "out_dir": out_dir, "cand_dir": cand_dir, "paper": paper}


def _run(argv, capsys):
    """Run cli.main(argv), return (rc, parsed_json_or_None, captured_stdout)."""
    rc = cli_mod.main(argv)
    out = capsys.readouterr().out
    parsed = None
    if "--json" in argv or "-j" in argv:
        try:
            parsed = json.loads(out)
        except json.JSONDecodeError:
            parsed = None
    return rc, parsed, out


# --------------------------------------------------------------------------- #
# Read-only subcommands
# --------------------------------------------------------------------------- #
def test_status_json(isolated_env, capsys):
    rc, parsed, _ = _run(["--json", "status"], capsys)
    assert rc == 0
    assert parsed is not None
    assert "directions" in parsed
    assert parsed["directions"]["post_training"] >= 1
    assert parsed["total"] >= 1


def test_validate_json_ok(isolated_env, capsys):
    rc, parsed, _ = _run(["--json", "validate"], capsys)
    assert rc == 0
    assert parsed["ok"] is True
    assert parsed["errors"] == []


def test_papers_list_json(isolated_env, capsys):
    rc, parsed, _ = _run(["--json", "papers", "list"], capsys)
    assert rc == 0
    assert parsed["count"] >= 1
    ids = [p["id"] for p in parsed["papers"]]
    assert "post_training-2026-001" in ids


def test_papers_list_filter(isolated_env, capsys):
    rc, parsed, _ = _run(["--json", "papers", "list", "--direction", "post_training", "--tag", "rlhf"], capsys)
    assert rc == 0
    assert parsed["count"] == 1


def test_status_text_not_json(isolated_env, capsys):
    rc, parsed, out = _run(["status"], capsys)
    assert rc == 0
    assert parsed is None  # not JSON
    assert "post_training" in out


# --------------------------------------------------------------------------- #
# candidates update / delete
# --------------------------------------------------------------------------- #
def _write_candidate(cand_dir, direction="post_training", date_str="2026-07-02"):
    path = cand_dir / f"{direction}_{date_str}.yaml"
    path.write_text(
        yaml.dump(
            {"fetch_query": "test", "papers": [
                {"id": "cand-1", "title": "Candidate One", "direction": direction, "importance": "medium"},
                {"id": "cand-2", "title": "Candidate Two", "direction": direction, "importance": "low"},
            ]},
            allow_unicode=True, sort_keys=False,
        ),
        encoding="utf-8",
    )
    return path


def test_candidates_list_json(isolated_env, capsys):
    _write_candidate(isolated_env["cand_dir"])
    rc, parsed, _ = _run(["--json", "candidates", "list"], capsys)
    assert rc == 0
    assert len(parsed["files"]) == 1
    assert parsed["files"][0]["count"] == 2


def test_candidates_update_by_id(isolated_env, capsys):
    path = _write_candidate(isolated_env["cand_dir"])
    rc, parsed, _ = _run(
        ["--json", "candidates", "update", "--direction", "post_training", "--date", "2026-07-02",
         "--id", "cand-2", "--field", "importance=high", "--field", "citations=42"],
        capsys,
    )
    assert rc == 0
    assert parsed["updated"]["importance"] == "high"
    assert parsed["updated"]["citations"] == 42  # coerced to int
    # Persisted to disk
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    cand2 = [p for p in data["papers"] if p["id"] == "cand-2"][0]
    assert cand2["importance"] == "high"
    assert cand2["citations"] == 42


def test_candidates_delete_by_id(isolated_env, capsys):
    path = _write_candidate(isolated_env["cand_dir"])
    rc, parsed, _ = _run(
        ["--json", "candidates", "delete", "--direction", "post_training", "--date", "2026-07-02", "--id", "cand-1"],
        capsys,
    )
    assert rc == 0
    assert parsed["removed"] == "cand-1"
    assert parsed["remaining"] == 1
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert [p["id"] for p in data["papers"]] == ["cand-2"]


def test_candidates_update_missing_id_errors(isolated_env, capsys):
    _write_candidate(isolated_env["cand_dir"])
    rc, _, _ = _run(
        ["--json", "candidates", "update", "--direction", "post_training", "--date", "2026-07-02",
         "--id", "nope", "--field", "importance=high"],
        capsys,
    )
    assert rc == 1  # handler raised SystemExit


# --------------------------------------------------------------------------- #
# cron --ingest with fetch mocked
# --------------------------------------------------------------------------- #
def test_cron_ingest_round(isolated_env, capsys, monkeypatch):
    fake_paper = {
        "id": "cand-x",
        "title": "Cron Fetched Paper",
        "direction": "post_training",
        "authors": ["Bob"],
        "affiliations": [],
        "date": "2026-07-01",
        "tags": ["rlhf"],
        "category": "method",
        "citations": 0,
        "is_open_source": False,
        "is_deployed": False,
        "core_contribution": "auto-fetched",
        "summary": "summary",
        "importance": "medium",
        "read_status": "unread",
    }

    def fake_fetch(direction, query=None, days=30, limit=30):
        return ([fake_paper], "arxiv")

    monkeypatch.setattr("scripts.cli.fetch_arxiv", fake_fetch)

    rc, parsed, _ = _run(["--json", "cron", "--direction", "post_training", "--days", "7", "--ingest"], capsys)
    assert rc == 0
    assert parsed["direction"] == "post_training"
    assert parsed["fetched"] == 1
    assert parsed["ingested"] == 1
    # Paper landed in the data store
    rc2, parsed2, _ = _run(["--json", "papers", "list"], capsys)
    titles = [p["title"] for p in parsed2["papers"]]
    assert "Cron Fetched Paper" in titles


def test_cron_no_ingest_when_flag_absent(isolated_env, capsys, monkeypatch):
    fake_paper = {"id": "cand-y", "title": "Not Ingested", "direction": "post_training",
                  "authors": [], "affiliations": [], "date": "2026-07-01", "tags": [],
                  "category": "method", "citations": 0, "is_open_source": False,
                  "is_deployed": False, "core_contribution": "x", "summary": "y",
                  "importance": "medium", "read_status": "unread"}

    monkeypatch.setattr("scripts.cli.fetch_arxiv", lambda *a, **k: ([fake_paper], "arxiv"))

    rc, parsed, _ = _run(["--json", "cron", "--direction", "post_training"], capsys)
    assert rc == 0
    assert parsed["fetched"] == 1
    assert parsed["ingested"] is None  # --ingest not passed
    # Candidate file written but NOT ingested into data store
    assert any(p["title"] != "Not Ingested" for p in _run(["--json", "papers", "list"], capsys)[1]["papers"])


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #
def test_coerce():
    assert cli_mod._coerce("true") is True
    assert cli_mod._coerce("false") is False
    assert cli_mod._coerce("42") == 42
    assert cli_mod._coerce("3.14") == 3.14
    assert cli_mod._coerce("hello") == "hello"


def test_locate_index_by_id():
    papers = [{"id": "a"}, {"id": "b"}]
    assert cli_mod._locate_index(papers, "b", None) == 1


def test_locate_index_by_index():
    papers = [{"id": "a"}, {"id": "b"}]
    assert cli_mod._locate_index(papers, None, 0) == 0


def test_locate_index_missing():
    with pytest.raises(SystemExit):
        cli_mod._locate_index([{"id": "a"}], "nope", None)


def test_help_lists_subcommands(capsys):
    with pytest.raises(SystemExit):
        cli_mod.main(["--help"])
    out = capsys.readouterr().out
    for cmd in ("fetch", "cron", "candidates", "ingest", "papers", "validate", "status", "report"):
        assert cmd in out
