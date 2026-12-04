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
    assert "without submit_config or finish" in captured["prompts"][1]


def test_version_request_queues_maintenance(tmp_path, base_cfg, monkeypatch):
    ap = _autopilot(tmp_path, base_cfg)

    async def ask(tools):
        await tools["request_version"].handler({"version": "0.15.0", "reason": "newest release"})
        await tools["finish"].handler({"status": "blocked_version", "report": "needs 0.15.0"})

    _script(monkeypatch, [ask])
    spec, _ = to_job(REC, {"sage"})
    assert asyncio.run(ap.run_job(spec.to_dict())) == "blocked_version"
    queued = ap.ledger.queued_maintenance()
    assert [(q["runner"], q["version"]) for q in queued] == [("sage", "0.15.0")]


def test_version_gate_and_overlay(tmp_path, base_cfg):
    ap = _autopilot(tmp_path, base_cfg)
    assert not ap.has_version("sage", "0.15.0")
    ap.add_overlay_version("sage", {"id": "0.15.0", "image": "ghcr.io/lazear/sage:v0.15.0", "sage_bin": "/app/sage"})
    assert ap.has_version("sage", "v0.15.0")


def test_plan_listing(tmp_path, base_cfg, capsys):
    ap = _autopilot(tmp_path, base_cfg)
    recs = json.loads((HERE / "sample_recs.json").read_text())
    (ap.state / "plan.json").write_text(json.dumps({"recommendations": recs}))
    specs, skipped = ap.candidate_jobs(ap.plan())
    assert specs and all(s["runner"] == "sage" for s in specs) or not specs
    assert any("not enabled" in why for _, why in skipped)
