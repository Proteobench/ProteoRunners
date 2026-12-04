"""Job config building and the run agent's tools, against a real ProteoRunners config.

Uses config.template.yaml with a fake dataset on disk. Docker is not needed: the
validator skips image checks when no docker binary is found, and nothing is run.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from jobconfig import build_job_config, dry_run_command, validate  # noqa: E402

RUNNERS_ROOT = HERE.parent.parent
FILES = ["LFQ_Orbitrap_DDA_Condition_A_Sample_Alpha_01", "LFQ_Orbitrap_DDA_Condition_B_Sample_Alpha_01"]


@pytest.fixture
def base_cfg(tmp_path, monkeypatch):
    import config_validator

    monkeypatch.setattr(config_validator, "_docker_image_present", lambda image: True)
    data = tmp_path / "data" / "HYE_DDA_Orbitrap"
    mzml = tmp_path / "data" / "HYE_DDA_Orbitrap_mzml"
    data.mkdir(parents=True)
    mzml.mkdir()
    for f in FILES:
        (data / f"{f}.raw").write_bytes(b"raw")
        (mzml / f"{f}.mzML").write_text("<mzML/>")
    fasta = data / "HYE.fasta"
    fasta.write_text(">sp|P1|A_HUMAN\nPEPTIDEK\n")
    cfg = yaml.safe_load((RUNNERS_ROOT / "config.template.yaml").read_text())
    cfg["global"]["output_dir"] = str(tmp_path / "results")
    cfg["datasets"] = {"HYE_DDA_Orbitrap": {"path": str(data), "acquisition": "DDA", "format": "raw",
                                            "instrument": "Orbitrap", "fasta": str(fasta)}}
    for t in cfg["tools"].values():
        t["datasets"] = []
    cfg["tools"]["sage"]["datasets"] = ["HYE_DDA_Orbitrap"]
    cfg["tools"]["sage"]["versions"][0]["enabled"] = True
    return cfg


def test_rejects_unknown_override_and_version(base_cfg, tmp_path):
    _, errors = build_job_config(base_cfg, {}, "sage", "HYE_DDA_Orbitrap", "9.9", {"threads": 4}, None, tmp_path)
    assert any("cannot be overridden" in e for e in errors)
    assert any("not configured" in e for e in errors)


def test_overlay_version_and_extra_args(base_cfg, tmp_path):
    overlay = {"versions": {"sage": [{"id": "0.15.0", "image": "ghcr.io/lazear/sage:v0.15.0", "sage_bin": "/app/sage"}]}}
    cfg, errors = build_job_config(base_cfg, overlay, "sage", "HYE_DDA_Orbitrap", "0.15.0",
                                   {"fragment_mass_tolerance_ppm": 15}, "--annotate-matches", tmp_path / "out")
    assert errors == []
    assert list(cfg["tools"]) == ["sage"]
    ver = cfg["tools"]["sage"]["versions"]
    assert len(ver) == 1 and ver[0]["enabled"] and ver[0]["extra_args"] == "--annotate-matches"
    assert cfg["search_params"]["fragment_mass_tolerance_ppm"] == 15
    assert cfg["search_params"]["precursor_mass_tolerance_ppm"] == base_cfg["search_params"]["precursor_mass_tolerance_ppm"]
    assert cfg["global"]["output_dir"] == str(tmp_path / "out") and cfg["global"]["overwrite"] is True


def test_validates_and_previews_sage(base_cfg, tmp_path):
    cfg, errors = build_job_config(base_cfg, {}, "sage", "HYE_DDA_Orbitrap", "latest",
                                   {"missed_cleavages": 2}, None, tmp_path / "out")
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    assert validate(cfg, path) == []
    cmd = dry_run_command(cfg, "sage", "HYE_DDA_Orbitrap")
    assert "ghcr.io/lazear/sage:latest" in cmd and "sage_config.json" in cmd
    sage_cfg = json.loads(next((tmp_path / "out").rglob("sage_config.json")).read_text())
    assert sage_cfg["database"]["enzyme"]["missed_cleavages"] == 2
    assert all(p.endswith(".mzML") for p in sage_cfg["mzml_paths"]) and len(sage_cfg["mzml_paths"]) == 2


def _call(tools, name, args=None):
    t = next(t for t in tools if t.name == name)
    return asyncio.run(t.handler(args or {}))


def test_run_tools_flow(base_cfg, tmp_path):
    from run_tools import JobContext, build_tools

    spec = {"rec": {"kind": "vary_parameter", "parameter": "allowed_miscleavages", "direction": "higher",
                    "text": "...", "baselines": []},
            "module_id": "quant_lfq_DDA_ion_QExactive", "dataset": "HYE_DDA_Orbitrap", "tool": "Sage",
            "runner": "sage", "target_version": None, "search_param": "missed_cleavages",
            "baseline": {"missed_cleavages": 1}, "notes": []}
    ctx = JobContext(spec=spec, job_dir=tmp_path, base_cfg=base_cfg, overlay={}, max_attempts=1)
    tools = build_tools(ctx)

    brief = json.loads(_call(tools, "get_brief")["content"][0]["text"])
    assert brief["attempts_left"] == 1 and brief["configured_versions"][0]["id"] == "latest"

    bad = _call(tools, "preview_config", {"version_id": "latest", "overrides": {"output_dir": "/"}})
    assert bad.get("is_error")

    ok = _call(tools, "preview_config", {"version_id": "latest", "overrides": {"missed_cleavages": 2}})
    assert not ok.get("is_error") and "sage" in ok["content"][0]["text"]

    queued = _call(tools, "submit_config", {"version_id": "latest", "overrides": {"missed_cleavages": 2},
                                            "rationale": "one more than every submission so far"})
    assert not queued.get("is_error") and ctx.pending["overrides"] == {"missed_cleavages": 2}

    ctx.attempts_used = 1
    assert _call(tools, "submit_config", {"version_id": "latest", "overrides": {}}).get("is_error")

    _call(tools, "finish", {"status": "success", "report": "# done"})
    assert ctx.outcome["status"] == "success" and (tmp_path / "REPORT.md").read_text() == "# done"


def test_image_allowlist():
    from maint_tools import _image_allowed

    assert _image_allowed("sage", "ghcr.io/lazear/sage:v0.15.0")
    assert _image_allowed("diann", "diann:2.5.0")
    assert not _image_allowed("sage", "ghcr.io/evil/sage:latest")
    assert not _image_allowed("sage", "ghcr.io/lazear/sage:latest; rm -rf /")
    assert not _image_allowed("alphadia", "ghcr.io/lazear/sage:latest")


def test_pr_refuses_workflow_changes(tmp_path):
    import subprocess

    from maint_tools import MaintContext, build_tools

    repo = tmp_path / "wt"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "README.md").write_text("x")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], cwd=repo, check=True)
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "x.yml").write_text("on: push")
    (repo / "README.md").write_text("y")
    ctx = MaintContext(runner="sage", version="0.15.0", reason="", worktree=repo, branch="b", repo_slug="o/r",
                       token_file=tmp_path / "missing_token", base_cfg_path=tmp_path / "c.yaml",
                       dataset_for_preflight=None, verified_entries={"0.15.0": {"id": "0.15.0"}})
    res = _call(build_tools(ctx), "open_pull_request", {"version_id": "0.15.0", "title": "t", "body": "b"})
    assert res.get("is_error") and ".github/workflows/x.yml" in res["content"][0]["text"]
    assert ctx.pr_url is None
