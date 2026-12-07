"""The orchestrator's job loop, with the agent, docker run and ProteoBench check faked."""

import asyncio
import json
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import agents  # noqa: E402
import orchestrator  # noqa: E402
import run_tools  # noqa: E402
from agents import SessionResult  # noqa: E402
from mapping import to_job  # noqa: E402
from test_job_tools import base_cfg  # noqa: E402,F401  (fixture)

REC = {"kind": "vary_parameter", "module_id": "quant_lfq_DDA_ion_QExactive", "tool": "Sage",
       "parameter": "fragment_mass_tolerance", "direction": "higher", "weight": 1,
       "text": "Take an existing Sage parameter setup and change only the fragment mass tolerance: try a higher value"}


def _autopilot(tmp_path, base_cfg):
    cfg_path = tmp_path / "runners_config.yaml"
    cfg_path.write_text(yaml.safe_dump(base_cfg))
    settings_path = tmp_path / "autopilot.yaml"
    settings_path.write_text(yaml.safe_dump({"proteorunners_config": str(cfg_path), "proteobench_python": "python3",
                                             "state_dir": str(tmp_path / "state")}))
    return orchestrator.Autopilot(orchestrator.load_settings(settings_path))


def _script(monkeypatch, steps):
    """Each step is a function(tools) the fake agent runs in one session."""
    captured = {}

    def fake_build_server(ctx):
        captured["tools"] = {t.name: t for t in run_tools.build_tools(ctx)}
        return run_tools.create_sdk_mcp_server(name="job", tools=list(captured["tools"].values()))

    monkeypatch.setattr(run_tools, "build_server", fake_build_server)
    calls = iter(steps)

    async def fake_session(prompt, options, transcript):
        captured.setdefault("prompts", []).append(prompt)
        step = next(calls)
        await step(captured["tools"])
        return SessionResult(session_id="s1", subtype="success", cost_usd=0.1, turns=3, final_text="ok")

    monkeypatch.setattr(agents, "run_session", fake_session)
    return captured


def submit(tol):
    async def step(tools):
        r = await tools["submit_config"].handler({"version_id": "latest", "overrides": {"fragment_mass_tolerance_ppm": tol}})
        assert not r.get("is_error"), r
    return step


def finish(status):
    async def step(tools):
        await tools["finish"].handler({"status": status, "report": f"# {status}"})
    return step


def test_retry_then_success(tmp_path, base_cfg, monkeypatch):
    ap = _autopilot(tmp_path, base_cfg)
    captured = _script(monkeypatch, [submit(15), submit(20), finish("success")])
    runs = iter([{"success": False, "error_msg": "exit code 1"},
                 {"success": True, "output_dir": str(tmp_path / "r")}])
    monkeypatch.setattr(ap, "_run_proteorunners", lambda ctx, h: next(runs))
    checks = []

    def fake_check(ctx, attempt, results_dir):
        checks.append((attempt, ap._expectations(ctx.spec, ctx.pending["overrides"])))
        return {"ok": True, "problems": [], "warnings": []}

    monkeypatch.setattr(ap, "_check", fake_check)
    spec, _ = to_job(REC, {"sage"})
    status = asyncio.run(ap.run_job(spec.to_dict()))

    assert status == "done_ok"
    assert checks == [(2, {"fragment_mass_tolerance": 20})]  # only the successful run is checked
    assert "exit code 1" in captured["prompts"][1] and "No check" in captured["prompts"][1]
    row = ap.ledger.job(spec.key)
    assert row["status"] == "done_ok" and row["attempts"] == 2 and abs(row["cost_usd"] - 0.3) < 1e-9
    assert not ap.ledger.should_run(spec.key, cooldown_days=30)


def test_agent_that_never_finishes_is_nudged_once(tmp_path, base_cfg, monkeypatch):
    ap = _autopilot(tmp_path, base_cfg)

    async def idle(tools):
        return None

    captured = _script(monkeypatch, [idle, idle])
    spec, _ = to_job(REC, {"sage"})
    assert asyncio.run(ap.run_job(spec.to_dict())) == "failed"
    assert "without submit_config, request_fix or finish" in captured["prompts"][1]


def test_setup_problem_runs_fixer_first(tmp_path, base_cfg, monkeypatch):
    ap = _autopilot(tmp_path, base_cfg)
    rec = {**REC, "kind": "new_release", "parameter": None, "direction": None, "version": "0.15.0",
           "text": "Sage 0.15.0 is the newest release, but"}
    spec, _ = to_job(rec, {"sage"})
    fixer_calls = []

    async def fake_fixer(spec_, problems):
        fixer_calls.append([p["kind"] for p in problems])
        ap.setup.add_version("sage", {"id": "0.15.0", "image": "ghcr.io/lazear/sage:v0.15.0"})
        return {"status": "fixed", "report": "added 0.15.0"}

    monkeypatch.setattr(ap, "run_fixer", fake_fixer)
    _script(monkeypatch, [finish("success")])
    assert asyncio.run(ap.run_job(spec.to_dict())) == "done_ok"
    assert fixer_calls == [["version"]]
    assert ap.has_version("sage", "0.15.0")


def test_unfixable_setup_blocks_without_run_agent(tmp_path, base_cfg, monkeypatch):
    ap = _autopilot(tmp_path, base_cfg)
    rec = {**REC, "module_id": "quant_lfq_DIA_ion_Astral"}  # HYE_Astral is not configured in the fixture
    spec, _ = to_job(rec, {"sage"})

    async def fake_fixer(spec_, problems):
        return {"status": "cannot_fix", "report": "not on the data roots, downloads off"}

    monkeypatch.setattr(ap, "run_fixer", fake_fixer)
    captured = _script(monkeypatch, [])
    assert asyncio.run(ap.run_job(spec.to_dict())) == "blocked"
    assert "prompts" not in captured  # the run agent never started
    report = (next((ap.state / "jobs").iterdir()) / "REPORT.md").read_text()
    assert "HYE_Astral is not configured" in report and "downloads off" in report


def test_run_agent_can_request_a_fix_and_continue(tmp_path, base_cfg, monkeypatch):
    ap = _autopilot(tmp_path, base_cfg)

    async def ask(tools):
        await tools["request_fix"].handler({"kind": "other", "details": "image missing"})

    async def fake_fixer(spec_, problems):
        assert problems[0]["details"] == "image missing"
        return {"status": "fixed", "report": "pulled it"}

    monkeypatch.setattr(ap, "run_fixer", fake_fixer)
    captured = _script(monkeypatch, [ask, finish("success")])
    spec, _ = to_job(REC, {"sage"})
    assert asyncio.run(ap.run_job(spec.to_dict())) == "done_ok"
    assert "pulled it" in captured["prompts"][1]


def test_version_gate_and_overlay(tmp_path, base_cfg):
    ap = _autopilot(tmp_path, base_cfg)
    assert not ap.has_version("sage", "0.15.0")
    ap.setup.add_version("sage", {"id": "0.15.0", "image": "ghcr.io/lazear/sage:v0.15.0", "sage_bin": "/app/sage"})
    assert ap.has_version("sage", "v0.15.0")


def test_plan_listing(tmp_path, base_cfg, capsys):
    ap = _autopilot(tmp_path, base_cfg)
    recs = json.loads((HERE / "sample_recs.json").read_text())
    (ap.state / "plan.json").write_text(json.dumps({"recommendations": recs}))
    specs, skipped = ap.candidate_jobs(ap.plan())
    # Every runner in the config and the selection is a candidate: the fixer can add a version for it.
    assert specs and {s["runner"] for s in specs} <= set(ap.s["selection"]["runners"])
    assert any("no ProteoRunners runner" in why for _, why in skipped)  # Spectronaut and friends
    ap.s["selection"]["runners"] = ["alphadia"]
    specs, _ = ap.candidate_jobs(ap.plan())
    assert specs and {s["runner"] for s in specs} == {"alphadia"}


def test_run_fixer_wiring_and_cooldown(tmp_path, base_cfg, monkeypatch):
    import fixer_tools

    ap = _autopilot(tmp_path, base_cfg)
    ap.s["fixer"]["data_roots"] = [str(tmp_path)]
    seen = {}

    def fake_build_server(ctx):
        seen["ctx"] = ctx
        seen["tools"] = {t.name: t for t in fixer_tools.build_tools(ctx)}
        return fixer_tools.create_sdk_mcp_server(name="fix", tools=list(seen["tools"].values()))

    monkeypatch.setattr(fixer_tools, "build_server", fake_build_server)
    calls = []

    async def fake_session(prompt, options, transcript):
        calls.append(options.allowed_tools)
        await seen["tools"]["finish"].handler({"status": "cannot_fix", "report": "no such image"})
        return SessionResult(session_id="f", subtype="success", cost_usd=0.05, turns=2, final_text="")

    monkeypatch.setattr(agents, "run_session", fake_session)
    spec, _ = to_job(REC, {"sage"})
    problems = [{"kind": "version", "runner": "sage", "dataset": spec.dataset, "version": "9.9", "details": "x"}]
    out = asyncio.run(ap.run_fixer(spec.to_dict(), problems))
    assert out["status"] == "cannot_fix"
    assert "mcp__fix__*" in calls[0] and not any(t.startswith(("Bash", "Edit")) for t in calls[0])
    assert seen["ctx"].data_roots == [tmp_path] and seen["ctx"].allow_downloads is False

    again = asyncio.run(ap.run_fixer(spec.to_dict(), problems))  # within cooldown: no second agent session
    assert len(calls) == 1 and "Tried before" in again["report"]


def test_unreachable_data_root_stops_before_agent(tmp_path, base_cfg, monkeypatch):
    ap = _autopilot(tmp_path, base_cfg)
    ap.s["fixer"]["data_roots"] = [str(tmp_path / "not_mounted")]

    async def must_not_run(*a, **k):
        raise AssertionError("no agent session when a data root is down")

    monkeypatch.setattr(agents, "run_session", must_not_run)
    spec, _ = to_job(REC, {"sage"})
    out = asyncio.run(ap.run_fixer(spec.to_dict(), [{"kind": "dataset", "details": "x"}]))
    assert out["status"] == "cannot_fix" and "not responding" in out["report"]
    assert ap.ledger.fix(orchestrator.problem_key([{"kind": "dataset"}])) is None  # not cooled down


def test_bug_reports_become_pr_tasks_once(tmp_path, base_cfg):
    ap = _autopilot(tmp_path, base_cfg)
    spec, _ = to_job(REC, {"sage"})
    report = {"title": "setup.nf ignores --download_datasets", "what_happened": "x", "evidence": "y"}
    ap.queue_bug_reports([report], spec.to_dict(), "fixer")
    ap.queue_bug_reports([{**report, "title": "Setup.nf  ignores --download_datasets"}], spec.to_dict(), "run agent")
    queued = ap.ledger.queued_maintenance()
    assert len(queued) == 1 and queued[0]["kind"] == "bug" and "y" in queued[0]["reason"]


def test_pr_gate_for_bug_fixes(tmp_path, monkeypatch):
    import subprocess

    import maint_tools
    from maint_tools import MaintContext, build_tools

    # Only pytest here: the fake worktree has no Nextflow tests, even where nf-test is installed.
    real_which = maint_tools.shutil.which
    monkeypatch.setattr(maint_tools.shutil, "which", lambda name, *a, **k: None if name == "nf-test" else real_which(name))

    wt = tmp_path / "wt"
    (wt / "tests" / "python").mkdir(parents=True)
    (wt / "tests" / "python" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    (wt / "setup.nf").write_text("// v1\n")
    subprocess.run(["git", "init", "-q"], cwd=wt, check=True)
    subprocess.run(["git", "add", "-A"], cwd=wt, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], cwd=wt, check=True)
    ctx = MaintContext(runner=None, version=None, reason="evidence", worktree=wt, branch="b", repo_slug="o/r",
                       token_file=tmp_path / "token", base_cfg_path=tmp_path / "c.yaml", dataset_for_preflight=None,
                       kind="bug", title="setup.nf ignores --download_datasets")
    tools = {t.name: t for t in build_tools(ctx)}
    pr = lambda: asyncio.run(tools["open_pull_request"].handler({"title": "Fix", "body": "b"}))  # noqa: E731

    (wt / "setup.nf").write_text("// v2 fixed\n")
    assert "run_tests has not passed" in pr()["content"][0]["text"]

    asyncio.run(tools["run_tests"].handler({}))
    assert ctx.tested_state is not None
    (wt / "setup.nf").write_text("// v3 changed after testing\n")
    assert "run_tests has not passed" in pr()["content"][0]["text"]

    (wt / ".github").mkdir()
    (wt / ".github" / "ci.yml").write_text("on: push\n")
    asyncio.run(tools["run_tests"].handler({}))
    msg = pr()["content"][0]["text"]
    assert "may not be changed" in msg and ".github/ci.yml" in msg  # passed the test gate, stopped by the path check


def test_fork_push_falls_back_to_compare_link(tmp_path, monkeypatch):
    import maint_tools
    from maint_tools import MaintContext, build_tools

    calls = []

    async def fake_run(cmd, timeout, cwd=None, env=None):
        calls.append(cmd)
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return 0, " M setup.nf\n"
        if cmd[0] == "gh":
            return 1, "GraphQL: Resource not accessible by personal access token"
        return 0, ""

    monkeypatch.setattr(maint_tools, "_run", fake_run)
    token = tmp_path / "token"
    token.write_text("github_pat_secret")
    wt = tmp_path / "maintenance" / "wt"
    wt.mkdir(parents=True)
    ctx = MaintContext(runner=None, version=None, reason="r", worktree=wt, branch="autopilot/fix-x",
                       repo_slug="Proteobench/ProteoRunners", token_file=token, base_cfg_path=tmp_path / "c.yaml",
                       dataset_for_preflight=None, kind="bug", title="x", push_slug="rodvrees/ProteoRunners")
    tools = {t.name: t for t in build_tools(ctx)}

    # Pretend the tests passed on the current tree: every tree hash is "same".
    monkeypatch.setattr(maint_tools, "hashlib", type("H", (), {"sha1": staticmethod(lambda b: type("D", (), {"hexdigest": lambda self: "same"})())}))
    ctx.tested_state = "same"
    res = asyncio.run(tools["open_pull_request"].handler({"title": "Fix x", "body": "b"}))
    text = res["content"][0]["text"]
    push = next(c for c in calls if "push" in c)
    assert "https://github.com/rodvrees/ProteoRunners.git" in push
    assert any(c[0] == "gh" and "rodvrees:autopilot/fix-x" in c for c in calls)
    assert "compare/main...rodvrees:autopilot/fix-x" in text and "secret" not in text
    assert ctx.pr_url.endswith("?expand=1") and (wt.parent / "PR_BODY.md").exists()


def test_pr_branch_does_not_clash_with_an_autopilot_branch(tmp_path):
    import subprocess

    repo = tmp_path / "r"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True)  # noqa: E731
    run("init", "-q", "-b", "main")
    (repo / "f").write_text("x")
    run("add", "-A")
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i")
    run("branch", "autopilot")
    b = orchestrator.pr_branch("bug", "bug:fd7fe1abcd", "setup.nf ignores --download_datasets when no tool is set up")
    assert not b.startswith("autopilot/") and "--" not in b
    assert run("worktree", "add", "-b", b, str(tmp_path / "wt"), "main").returncode == 0


def test_results_dir_elsewhere(tmp_path, base_cfg, monkeypatch):
    ap = _autopilot(tmp_path, base_cfg)
    ap.s["results_dir"] = str(tmp_path / "remote_results")
    (tmp_path / "remote_results").mkdir()
    seen = {}

    async def look(tools):
        brief = json.loads((await tools["get_brief"].handler({}))["content"][0]["text"])
        seen["folder"] = brief["results_folder"]
        await tools["submit_config"].handler({"version_id": "latest", "overrides": {}})
        seen["cfg"] = yaml.safe_load((next((ap.state / "jobs").iterdir()) / "config.yaml").read_text())

    _script(monkeypatch, [look, finish("success")])
    monkeypatch.setattr(ap, "_run_proteorunners", lambda ctx, h: {"success": False, "error_msg": "x"})
    spec, _ = to_job(REC, {"sage"})
    asyncio.run(ap.run_job(spec.to_dict()))
    assert seen["folder"].startswith(str(tmp_path / "remote_results"))
    assert seen["cfg"]["global"]["output_dir"] == seen["folder"]


def test_unreachable_results_dir_stops_before_agent(tmp_path, base_cfg, monkeypatch):
    ap = _autopilot(tmp_path, base_cfg)
    ap.s["results_dir"] = str(tmp_path / "not_mounted")
    captured = _script(monkeypatch, [])
    spec, _ = to_job(REC, {"sage"})
    assert asyncio.run(ap.run_job(spec.to_dict())) == "failed"
    assert "prompts" not in captured


def test_skip_rules():
    rule = orchestrator.skipped_by_rule
    rules = ["alphadia:*timsTOF*", "alphadia:*diaPASEF*", "quant_lfq_DIA_ion_plasma"]
    assert rule(rules, "alphadia", "quant_lfq_DIA_ion_timsTOF_lowinput") == "alphadia:*timsTOF*"
    assert rule(rules, "alphadia", "quant_lfq_DIA_ion_diaPASEF") == "alphadia:*diaPASEF*"
    assert rule(rules, "diann", "quant_lfq_DIA_ion_diaPASEF") is None          # other tools still run
    assert rule(rules, "diann", "quant_lfq_DIA_ion_plasma") == "quant_lfq_DIA_ion_plasma"  # module rule: any tool
    assert rule(rules, "alphadia", "quant_lfq_DIA_ion_Astral") is None


def test_skip_rules_with_version():
    rule = orchestrator.skipped_by_rule
    rules = ["diann:*@2.6.1", "diann:*@2.7.*"]
    assert rule(rules, "diann", "quant_lfq_DIA_ion_Astral", "2.6.1") == "diann:*@2.6.1"
    assert rule(rules, "diann", "quant_lfq_DIA_ion_Astral", "2.7.0") == "diann:*@2.7.*"
    assert rule(rules, "diann", "quant_lfq_DIA_ion_Astral", "2.5.1") is None
    assert rule(rules, "diann", "quant_lfq_DIA_ion_Astral", None) is None      # no target version: runs
    assert rule(rules, "alphadia", "quant_lfq_DIA_ion_Astral", "2.6.1") is None


def test_skip_rules_in_candidates(tmp_path, base_cfg):
    ap = _autopilot(tmp_path, base_cfg)
    recs = json.loads((HERE / "sample_recs.json").read_text())
    (ap.state / "plan.json").write_text(json.dumps({"recommendations": recs}))
    ap.s["selection"]["runners"] = ["alphadia"]
    ap.s["selection"]["skip"] = ["alphadia:*diaPASEF*"]
    specs, skipped = ap.candidate_jobs(ap.plan())
    assert all("diaPASEF" not in s["module_id"] for s in specs)
    assert any(why == "selection.skip: alphadia:*diaPASEF*" for _, why in skipped)


def test_timeout_stops_containers(tmp_path, base_cfg, monkeypatch):
    import subprocess as sp

    ap = _autopilot(tmp_path, base_cfg)
    stopped = []
    monkeypatch.setattr(orchestrator, "stop_job_containers", lambda d: stopped.append(d) or ["abc"])

    def too_slow(*a, **k):
        raise sp.TimeoutExpired(cmd="x", timeout=1)

    monkeypatch.setattr(orchestrator.subprocess, "run", too_slow)
    ctx = type("C", (), {"pending": {"version_id": "latest"}, "spec": {"runner": "sage", "dataset": "d"},
                         "config_path": tmp_path / "c.yaml", "results": tmp_path / "res"})()
    out = ap._run_proteorunners(ctx, 0.0001)
    assert stopped == [tmp_path / "res"] and "1 container(s) stopped" in out["error_msg"]


def test_successful_run_is_filtered_to_upload_files(tmp_path, base_cfg):
    ap = _autopilot(tmp_path, base_cfg)
    out = tmp_path / "res" / "HYE" / "diann_v2.5.1"
    (out / "lib").mkdir(parents=True)
    for name in ("report.parquet", "report.log.txt", "report.stats.tsv", "lib/speclib.predicted.speclib"):
        (out / name).write_text("x")
    ctx = type("C", (), {"job_dir": tmp_path})()
    status = ap._filter_outputs(ctx, {"success": True, "tool": "diann", "output_dir": str(out)})
    assert status == "ok"
    assert sorted(p.name for p in out.rglob("*")) == ["report.log.txt", "report.parquet"]
    assert not (tmp_path / "filter_input.json").exists()
