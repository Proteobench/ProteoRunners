"""ProteoBench autopilot: run suggested submissions with ProteoRunners, unattended.

    python autopilot/orchestrator.py --config autopilot.yaml plan        # what would run, no agents
    python autopilot/orchestrator.py --config autopilot.yaml cycle       # one full cycle
    python autopilot/orchestrator.py --config autopilot.yaml run-one KEY # one suggestion by ledger key
    python autopilot/orchestrator.py --config autopilot.yaml status

A cycle: fetch suggestions (ProteoBench recommender) -> map them to ProteoRunners jobs ->
add missing tool versions (maintenance agent, opens PRs) -> run jobs (run agent) ->
check each result with ProteoBench locally -> leave a review folder per job.
Nothing is ever submitted to ProteoBench.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import subprocess
import sys
import time
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
RUNNERS_ROOT = HERE.parent
sys.path.insert(0, str(HERE))

from jobconfig import load_yaml, merged_versions  # noqa: E402
from ledger import Ledger  # noqa: E402
from mapping import PARAM_TO_SEARCH_PARAM, to_job  # noqa: E402

DEFAULTS = {
    "model_run": "claude-sonnet-5-5",
    "model_maintenance": "claude-opus-5-5",
    "plan_max_age_hours": 20,
    "selection": {"kinds": ["vary_parameter", "new_release", "new_version", "thin_tool", "missing_tool"],
                  "modules": [], "runners": ["sage", "alphadia", "diann", "maxquant", "fragpipe"]},
    "limits": {"jobs_per_cycle": 3, "maintenance_per_cycle": 1, "run_attempts": 3, "run_timeout_hours": 12,
               "agent_max_turns": 60, "agent_budget_usd": 3.0, "daily_budget_usd": 25.0, "cooldown_days": 30,
               "threads_per_job": None},
    "maintenance": {"enabled": False, "repo": "Proteobench/ProteoRunners", "github_token_file": None,
                    "base_branch": "main", "preflight_dataset": {}},
}


def load_settings(path: Path) -> dict:
    s = yaml.safe_load(path.read_text()) or {}
    for k, v in DEFAULTS.items():
        if isinstance(v, dict):
            s[k] = {**v, **(s.get(k) or {})}
        else:
            s.setdefault(k, v)
    for req in ("proteorunners_config", "proteobench_python", "state_dir"):
        if not s.get(req):
            raise SystemExit(f"{path}: '{req}' is required")
    s["state_dir"] = Path(s["state_dir"]).expanduser()
    return s


class Autopilot:
    def __init__(self, settings: dict):
        self.s = settings
        self.state = settings["state_dir"]
        self.state.mkdir(parents=True, exist_ok=True)
        self.ledger = Ledger(self.state / "ledger.sqlite")
        self.base_cfg_path = Path(settings["proteorunners_config"]).expanduser()
        self.base_cfg = load_yaml(self.base_cfg_path)
        self.overlay_path = self.state / "versions_overlay.yaml"
        self.log_lines: list[str] = []

    # ------------------------------------------------------------------ helpers
    def log(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        self.log_lines.append(line)
        print(line, flush=True)

    @property
    def overlay(self) -> dict:
        return load_yaml(self.overlay_path) if self.overlay_path.exists() else {}

    def add_overlay_version(self, runner: str, entry: dict) -> None:
        ov = self.overlay
        ov.setdefault(runner, [])
        if all(str(e.get("id")) != str(entry["id"]) for e in ov[runner]):
            ov[runner].append({**entry, "enabled": True})
        self.overlay_path.write_text(yaml.safe_dump(ov, sort_keys=False))

    def enabled_runners(self) -> set[str]:
        """Runners in the selection with at least one enabled version (base config or overlay)."""
        tools = self.base_cfg.get("tools") or {}
        wanted = set(self.s["selection"]["runners"])
        return {t for t in tools if t in wanted
                and any(v.get("enabled") for v in merged_versions(self.base_cfg, self.overlay, t))}

    def has_version(self, runner: str, version: str) -> bool:
        ids = {str(v.get("id")).lstrip("vV") for v in merged_versions(self.base_cfg, self.overlay, runner)}
        return version.lstrip("vV") in ids

    def budget_left(self) -> float:
        return self.s["limits"]["daily_budget_usd"] - self.ledger.spent_today()

    # ------------------------------------------------------------------ plan
    def plan(self, refresh: bool = False) -> list[dict]:
        path = self.state / "plan.json"
        max_age = self.s["plan_max_age_hours"] * 3600
        if refresh or not path.exists() or time.time() - path.stat().st_mtime > max_age:
            self.log("fetching suggestions from the ProteoBench recommender (clones the results repos)...")
            cmd = [self.s["proteobench_python"], str(HERE / "pb_helper.py"), "plan", "--out", str(path)]
            for m in self.s["selection"]["modules"]:
                cmd += ["--module", m]
            subprocess.run(cmd, check=True)
        recs = json.loads(path.read_text())["recommendations"]
        recs.sort(key=lambda r: -float(r.get("weight") or 0))  # stable: keeps the shuffled order within a weight
        return recs

    def candidate_jobs(self, recs: list[dict]) -> tuple[list[dict], list[tuple[dict, str]]]:
        runnable, skipped = [], []
        runners = self.enabled_runners()
        kinds = set(self.s["selection"]["kinds"])
        for rec in recs:
            if rec.get("kind") not in kinds:
                continue
            spec, why = to_job(rec, runners, rec.get("baselines"))
            if spec is None:
                skipped.append((rec, why))
                continue
            runnable.append(spec.to_dict())
        return runnable, skipped

    # ------------------------------------------------------------------ maintenance
    async def run_maintenance(self, task) -> None:
        from agents import maint_agent_options, run_session
        from maint_tools import MaintContext, build_server

        m = self.s["maintenance"]
        key, runner, version = task["key"], task["runner"], task["version"]
        branch = f"autopilot/add-{runner}-{version}".replace(" ", "-")
        workdir = self.state / "maintenance" / f"{dt.date.today()}_{runner}_{version}"
        worktree = workdir / "ProteoRunners"
        workdir.mkdir(parents=True, exist_ok=True)
        self.log(f"maintenance: add {runner} {version} (worktree {worktree})")
        subprocess.run(["git", "-C", str(RUNNERS_ROOT), "fetch", "origin", m["base_branch"]], check=True)
        subprocess.run(["git", "-C", str(RUNNERS_ROOT), "worktree", "add", "-B", branch, str(worktree),
                        f"origin/{m['base_branch']}"], check=True)
        ctx = MaintContext(
            runner=runner, version=version, reason=task["reason"], worktree=worktree, branch=branch,
            repo_slug=m["repo"], token_file=Path(m["github_token_file"]), base_cfg_path=self.base_cfg_path,
            dataset_for_preflight=(m.get("preflight_dataset") or {}).get(runner),
        )
        self.ledger.update_maintenance(key, status="running")
        lim = self.s["limits"]
        opts = maint_agent_options(worktree, build_server(ctx), self.s["model_maintenance"],
                                   lim["agent_max_turns"], lim["agent_budget_usd"])
        res = await run_session("Start with get_task.", opts, workdir / "transcript.jsonl")
        self.ledger.add_spend(res.cost_usd)
        outcome = ctx.outcome or {"status": "failed", "report": f"ended without finish(): {res.subtype}\n{res.final_text}"}
        (workdir / "REPORT.md").write_text(outcome["report"])
        if ctx.pr_url and ctx.new_entry:
            self.add_overlay_version(runner, ctx.new_entry)
        self.ledger.update_maintenance(key, status=outcome["status"], pr_url=ctx.pr_url, summary=outcome["report"][:2000],
                                       cost_usd=res.cost_usd)
        self.log(f"maintenance {key}: {outcome['status']} {ctx.pr_url or ''} (${res.cost_usd:.2f})")

    # ------------------------------------------------------------------ one job
    def _run_proteorunners(self, ctx, timeout_h: float) -> dict:
        pending = ctx.pending
        spec = ctx.spec
        cmd = [self.s.get("runners_python", sys.executable), str(RUNNERS_ROOT / "nextflow" / "run_single_job.py"),
               "--config", str(ctx.config_path), "--tool", spec["runner"], "--version", pending["version_id"],
               "--dataset", spec["dataset"]]
        t0 = time.time()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_h * 3600, cwd=RUNNERS_ROOT)
            lines = [ln for ln in p.stdout.splitlines() if ln.strip().startswith("{")]
            result = json.loads(lines[-1]) if lines else {"success": False, "error_msg": p.stderr[-3000:]}
        except subprocess.TimeoutExpired:
            result = {"success": False, "error_msg": f"killed after {timeout_h} h"}
        result["wall_s"] = round(time.time() - t0)
        if result.get("stderr_log") and Path(result["stderr_log"]).exists():
            result["stderr_tail"] = Path(result["stderr_log"]).read_text(errors="replace")[-4000:]
        return result

    def _expectations(self, spec: dict, overrides: dict) -> dict:
        """The ProteoBench parameter value the run should report for the suggested change."""
        pb_param = spec["rec"].get("parameter")
        sp = PARAM_TO_SEARCH_PARAM.get(pb_param)
        if not sp or sp not in overrides or sp in {"variable_mods", "fixed_mods", "enzyme"}:
            return {}
        return {pb_param: overrides[sp]}

    def _check(self, ctx, attempt: int, results_dir: str) -> dict:
        spec = ctx.spec
        out = ctx.job_dir / f"check_{attempt}.json"
        cmd = [self.s["proteobench_python"], str(HERE / "pb_helper.py"), "check", "--module", spec["module_id"],
               "--format", spec["tool"], "--results", results_dir, "--out", str(out)]
        expect = self._expectations(spec, ctx.pending.get("overrides") or {})
        if expect:
            cmd += ["--expect", json.dumps(expect)]
        p = subprocess.run(cmd, capture_output=True, text=True)
        if not out.exists():
            return {"ok": False, "problems": [f"check crashed: {p.stderr[-2000:]}"]}
        report = json.loads(out.read_text())
        target = spec.get("target_version")
        got = str((report.get("params_parsed") or {}).get("software_version") or "")
        if target and got and target not in got:
            report.setdefault("warnings", []).append(f"wanted version {target}, the output reports {got}")
        return report

    async def run_job(self, spec: dict) -> str:
        from agents import run_agent_options, run_session
        from run_tools import JobContext, build_server

        lim = self.s["limits"]
        key = spec["key"]
        job_dir = self.state / "jobs" / f"{dt.date.today()}_{key}_{spec['module_id']}_{spec['runner']}"
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "spec.json").write_text(json.dumps(spec, indent=2, default=str))
        ctx = JobContext(spec=spec, job_dir=job_dir, base_cfg=self.base_cfg, overlay=self.overlay,
                         max_attempts=lim["run_attempts"])
        self.ledger.upsert_job(key, spec, "running", job_dir=str(job_dir))
        self.log(f"job {key}: {spec['rec']['kind']} {spec['tool']} on {spec['module_id']}")

        server = build_server(ctx)
        transcript = job_dir / "transcript.jsonl"
        prompt, session, cost, nudged = "Start with get_brief.", None, 0.0, False
        while True:
            if cost >= lim["agent_budget_usd"] or self.budget_left() <= 0:
                ctx.outcome = ctx.outcome or {"status": "failed", "report": "Stopped: budget used up."}
                break
            opts = run_agent_options(job_dir, server, self.s["model_run"], lim["agent_max_turns"],
                                     lim["agent_budget_usd"] - cost, session)
            res = await run_session(prompt, opts, transcript)
            session, cost = res.session_id or session, cost + res.cost_usd
            self.ledger.add_spend(res.cost_usd)
            if ctx.outcome:
                break
            if ctx.pending:
                ctx.attempts_used += 1
                self.ledger.bump_attempts(key)
                self.log(f"job {key}: attempt {ctx.attempts_used}, running {spec['runner']} {ctx.pending['version_id']}")
                run = self._run_proteorunners(ctx, lim["run_timeout_hours"])
                (job_dir / f"run_{ctx.attempts_used}.json").write_text(json.dumps(run, indent=2))
                check = self._check(ctx, ctx.attempts_used, run.get("output_dir") or str(job_dir / "results")) \
                    if run.get("success") else None
                ctx.pending = None
                prompt = (
                    f"Attempt {ctx.attempts_used} of {ctx.max_attempts} finished.\n\nRun result:\n"
                    f"```json\n{json.dumps(run, indent=2)[:6000]}\n```\n\n"
                    + (f"ProteoBench local check:\n```json\n{json.dumps(check, indent=2)[:6000]}\n```\n"
                       if check else "No check: the run did not succeed.\n")
                    + "Decide: fix and submit_config again, or finish."
                )
                continue
            if ctx.version_requests:
                ctx.outcome = {"status": "blocked_version", "report": res.final_text}
                break
            if nudged or res.subtype != "success":
                ctx.outcome = {"status": "failed", "report": f"Agent stopped ({res.subtype}) without finishing.\n\n{res.final_text}"}
                break
            prompt, nudged = "You ended your turn without submit_config or finish. Do one of them now.", True

        for req in ctx.version_requests:
            if self.ledger.request_version(req["runner"], req["version"], req["reason"]):
                self.log(f"queued maintenance: {req['runner']} {req['version']}")
        status = {"success": "done_ok", "flagged": "done_flagged", "failed": "failed",
                  "not_runnable": "not_runnable", "blocked_version": "blocked_version"}[ctx.outcome["status"]]
        (job_dir / "REPORT.md").write_text(ctx.outcome["report"])
        self.ledger.upsert_job(key, spec, status, summary=ctx.outcome["report"][:4000], cost_usd=cost)
        self.log(f"job {key}: {status} (${cost:.2f}) -> {job_dir / 'REPORT.md'}")
        return status

    # ------------------------------------------------------------------ cycle
    async def cycle(self, refresh: bool = False) -> None:
        lim = self.s["limits"]
        specs, _ = self.candidate_jobs(self.plan(refresh))

        # 1. Version gate: suggestions that need a version ProteoRunners does not have yet.
        ready = []
        for spec in specs:
            if not self.ledger.should_run(spec["key"], lim["cooldown_days"]):
                continue
            v = spec.get("target_version")
            if v and not self.has_version(spec["runner"], v):
                if self.s["maintenance"]["enabled"]:
                    self.ledger.request_version(spec["runner"], v, spec["rec"]["text"])
                self.ledger.upsert_job(spec["key"], spec, "blocked_version")
                continue
            ready.append(spec)

        # 2. Maintenance: add missing versions (each opens a PR).
        if self.s["maintenance"]["enabled"]:
            for task in self.ledger.queued_maintenance()[: lim["maintenance_per_cycle"]]:
                if self.budget_left() <= 0:
                    break
                await self.run_maintenance(task)
            for spec in specs:  # versions added just now unblock their jobs in this cycle
                v = spec.get("target_version")
                if v and spec not in ready and self.has_version(spec["runner"], v) \
                        and self.ledger.should_run(spec["key"], lim["cooldown_days"]):
                    ready.append(spec)

        # 3. Jobs: highest weight first, at most one per (module, tool) per cycle.
        seen, done = set(), 0
        for spec in ready:
            if done >= lim["jobs_per_cycle"] or self.budget_left() <= 0:
                break
            if (spec["module_id"], spec["tool"]) in seen:
                continue
            seen.add((spec["module_id"], spec["tool"]))
            await self.run_job(spec)
            done += 1
        self.write_cycle_summary()

    def write_cycle_summary(self) -> None:
        d = self.state / "cycles"
        d.mkdir(exist_ok=True)
        path = d / f"{dt.datetime.now():%Y-%m-%d_%H%M}.md"
        path.write_text("# Autopilot cycle\n\n```\n" + "\n".join(self.log_lines) + "\n```\n"
                        f"\nSpent today: ${self.ledger.spent_today():.2f}\n")
        self.log(f"summary: {path}")


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, required=True, help="autopilot settings (see autopilot.example.yaml)")
    p.add_argument("--refresh", action="store_true", help="refetch suggestions even if plan.json is recent")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan")
    sub.add_parser("cycle")
    one = sub.add_parser("run-one")
    one.add_argument("key")
    sub.add_parser("status")
    args = p.parse_args(argv)
    ap = Autopilot(load_settings(args.config))

    if args.cmd == "plan":
        specs, skipped = ap.candidate_jobs(ap.plan(args.refresh))
        for s in specs:
            have = "" if not s["target_version"] or ap.has_version(s["runner"], s["target_version"]) else "  [needs version]"
            print(f"{s['key']}  w={s['rec']['weight']:<4} {s['rec']['kind']:<15} {s['module_id']:<36} {s['tool']}{have}")
            print(f"              {s['rec']['text'][:150]}")
        reasons: dict[str, int] = {}
        for _, why in skipped:
            reasons[why] = reasons.get(why, 0) + 1
        print(f"\n{len(specs)} runnable, {len(skipped)} skipped:")
        for why, n in sorted(reasons.items(), key=lambda x: -x[1]):
            print(f"  {n:4d}  {why}")
    elif args.cmd == "cycle":
        asyncio.run(ap.cycle(args.refresh))
    elif args.cmd == "run-one":
        specs, _ = ap.candidate_jobs(ap.plan(args.refresh))
        spec = next((s for s in specs if s["key"] == args.key), None)
        if spec is None:
            raise SystemExit(f"no runnable suggestion with key {args.key} (see 'plan')")
        asyncio.run(ap.run_job(spec))
    elif args.cmd == "status":
        for row in ap.ledger.db.execute("SELECT status, COUNT(*) n, SUM(cost_usd) c FROM jobs GROUP BY status"):
            print(f"jobs {row['status']:<16} {row['n']:4d}  ${row['c'] or 0:.2f}")
        for row in ap.ledger.db.execute("SELECT key, status, pr_url FROM maintenance ORDER BY updated DESC LIMIT 20"):
            print(f"maintenance {row['key']:<24} {row['status']:<12} {row['pr_url'] or ''}")
        print(f"spent today: ${ap.ledger.spent_today():.2f}")


if __name__ == "__main__":
    main()
