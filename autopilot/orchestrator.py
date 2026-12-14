"""ProteoBench autopilot: run suggested submissions with ProteoRunners, unattended.

    python autopilot/orchestrator.py --config autopilot.yaml plan        # what would run, no agents
    python autopilot/orchestrator.py --config autopilot.yaml cycle       # one full cycle
    python autopilot/orchestrator.py --config autopilot.yaml run-one KEY # one suggestion by its key
    python autopilot/orchestrator.py --config autopilot.yaml status
    python autopilot/orchestrator.py --config autopilot.yaml pr [KEY]    # run one queued ProteoRunners PR task
    python autopilot/orchestrator.py --config autopilot.yaml report-bug TITLE DETAILS
    python autopilot/orchestrator.py --config autopilot.yaml skip KEY      # never run this job (unskip KEY to undo)

A cycle: fetch suggestions (ProteoBench recommender) -> map them to ProteoRunners jobs ->
for each job: fix the local setup if something is missing (fixer agent) -> run it (run agent,
which can call the fixer again) -> check the result with ProteoBench locally -> leave a
review folder. Optionally, offer tool versions the fixer added back to ProteoRunners as PRs.
Nothing is ever submitted to ProteoBench.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
RUNNERS_ROOT = HERE.parent
sys.path.insert(0, str(HERE))

from jobconfig import dataset_problem, load_yaml, merged_versions  # noqa: E402
from ledger import Ledger  # noqa: E402
from mapping import PARAM_TO_SEARCH_PARAM, to_job  # noqa: E402
from overlay import LocalSetup  # noqa: E402

DEFAULTS = {
    "model_run": "claude-sonnet-5-5",
    "model_fix": "claude-sonnet-5-5",
    "model_maintenance": "claude-opus-5-5",
    "plan_max_age_hours": 20,
    "results_dir": None,  # where job outputs go; default inside each job folder under state_dir
    "selection": {"kinds": ["vary_parameter", "new_release", "new_version", "thin_tool", "missing_tool"],
                  "modules": [], "runners": ["sage", "alphadia", "diann", "maxquant", "fragpipe"], "skip": []},
    "limits": {"jobs_per_cycle": 3, "maintenance_per_cycle": 1, "run_attempts": 3, "run_timeout_hours": 12,
               "agent_max_turns": 60, "agent_budget_usd": 3.0, "daily_budget_usd": 25.0, "cooldown_days": 30,
               "fixes_per_job": 2, "threads_per_job": None},
    "fixer": {"enabled": True, "data_roots": [], "data_dir": None, "allow_downloads": False},
    # Optional: offer tool versions the fixer added locally back to ProteoRunners as pull requests.
    "maintenance": {"open_prs": False, "repo": "Proteobench/ProteoRunners", "push_repo": None,
                    "github_token_file": None, "base_branch": "main"},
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
    # Older settings files used maintenance.enabled for PRs.
    if s["maintenance"].get("enabled") and "open_prs" not in (yaml.safe_load(path.read_text()) or {}).get("maintenance", {}):
        s["maintenance"]["open_prs"] = True
    return s


def reachable(path: Path, timeout: int = 20) -> bool:
    """Whether a folder answers within `timeout` seconds. Probed in a child process, so a stalled
    network mount (sshfs, NFS) can only hang that child, never the orchestrator."""
    try:
        return subprocess.run(["ls", "-d", str(path)], capture_output=True, timeout=timeout).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def pr_branch(kind: str, key: str, title: str = "", runner: str | None = None, version: str | None = None) -> str:
    """Branch name for a PR task. Prefixed 'autopilot-pr/' rather than 'autopilot/': git can't create
    'autopilot/x' while a branch named 'autopilot' exists, and that is where this code usually lives."""
    import re

    if kind == "bug":
        slug = re.sub(r"[^a-z0-9]+", "-", (title or "bug").lower()).strip("-")[:40].rstrip("-")
        return f"autopilot-pr/fix-{slug}-{key[4:10]}"
    return f"autopilot-pr/add-{runner}-{version}".replace(" ", "-")


def stop_job_containers(results_dir: Path) -> list[str]:
    """Stop running containers that mount anything under `results_dir` (this job's output).
    ProteoRunners doesn't name its containers, so they're found by their mounts."""
    root = str(Path(results_dir).resolve())
    stopped = []
    try:
        ids = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True, timeout=30).stdout.split()
        for cid in ids:
            mounts = subprocess.run(["docker", "inspect", "-f", "{{range .Mounts}}{{.Source}}\n{{end}}", cid],
                                    capture_output=True, text=True, timeout=30).stdout.split()
            if any(m == root or m.startswith(root + "/") for m in mounts):
                subprocess.run(["docker", "stop", "-t", "30", cid], capture_output=True, timeout=120)
                stopped.append(cid)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass
    return stopped


def skipped_by_rule(rules: list[str], runner: str, module_id: str, version: str | None = None) -> str | None:
    """selection.skip entries are 'runner:module' or 'module' patterns with * wildcards, optionally
    '@version' (the job's target version; jobs without one never match a versioned rule)."""
    from fnmatch import fnmatch

    for rule in rules or []:
        body, _, r_version = rule.partition("@")
        r_runner, _, r_module = body.rpartition(":")
        if (not r_runner or fnmatch(runner, r_runner)) and fnmatch(module_id, r_module) \
                and (not r_version or (version is not None and fnmatch(str(version), r_version))):
            return rule
    return None


def problem_key(problems: list[dict]) -> str:
    ident = sorted((p.get("kind"), p.get("runner"), p.get("dataset"), p.get("version")) for p in problems)
    return hashlib.sha1(json.dumps(ident).encode()).hexdigest()[:12]


class Autopilot:
    def __init__(self, settings: dict):
        self.s = settings
        self.state = settings["state_dir"]
        self.state.mkdir(parents=True, exist_ok=True)
        self.ledger = Ledger(self.state / "ledger.sqlite")
        self.base_cfg_path = Path(settings["proteorunners_config"]).expanduser()
        self.base_cfg = load_yaml(self.base_cfg_path)
        self.setup = LocalSetup(self.state / "local_setup.yaml")
        self.log_lines: list[str] = []

    # ------------------------------------------------------------------ helpers
    def log(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        self.log_lines.append(line)
        print(line, flush=True)

    @property
    def overlay(self) -> dict:
        return self.setup.load()

    def enabled_runners(self) -> set[str]:
        """Runners in the selection that appear in the config (the fixer can add versions to them)."""
        tools = self.base_cfg.get("tools") or {}
        return {t for t in tools if t in set(self.s["selection"]["runners"])}

    def has_version(self, runner: str, version: str) -> bool:
        ids = {str(v.get("id")).lstrip("vV") for v in merged_versions(self.base_cfg, self.overlay, runner)}
        return version.lstrip("vV") in ids

    def budget_left(self) -> float:
        return self.s["limits"]["daily_budget_usd"] - self.ledger.spent_today()

    def setup_problems(self, spec: dict) -> list[dict]:
        """What in the local setup keeps this job from running, before any agent looks at it."""
        problems = []
        base = {"runner": spec["runner"], "dataset": spec["dataset"]}
        why = dataset_problem(self.base_cfg, self.overlay, spec["dataset"])
        if why:
            problems.append({**base, "kind": "dataset", "version": None, "details": why})
        v = spec.get("target_version")
        if v and not self.has_version(spec["runner"], v):
            problems.append({**base, "kind": "version", "version": v,
                             "details": f"{spec['tool']} {v} is not configured (suggestion: {spec['rec']['text']})"})
        if not v and not any(e.get("enabled") for e in merged_versions(self.base_cfg, self.overlay, spec["runner"])):
            problems.append({**base, "kind": "version", "version": None,
                             "details": f"no enabled {spec['tool']} version is configured"})
        return problems

    def queue_bug_reports(self, reports: list[dict], spec: dict, source: str) -> None:
        """Turn reported ProteoRunners bugs into PR tasks (run when maintenance.open_prs is on)."""
        for r in reports:
            details = (f"Reported by the {source} during job {spec['key']} ({spec['tool']} on {spec['module_id']}, "
                       f"dataset {spec['dataset']}).\n\n**What happened**\n{r.get('what_happened', '')}\n\n"
                       f"**Evidence**\n```\n{r.get('evidence', '')}\n```\n")
            if r.get("suggested_fix"):
                details += f"\n**Suggested fix**\n{r['suggested_fix']}\n"
            new = self.ledger.request_bugfix(r["title"], details, spec["runner"], spec["dataset"])
            where = "PR task queued" if self.s["maintenance"]["open_prs"] else "recorded (PRs are off)"
            self.log(f"ProteoRunners bug: {r['title']} -> {where if new else 'already reported'}")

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
            rule = skipped_by_rule(self.s["selection"].get("skip"), spec.runner, spec.module_id, spec.target_version)
            if rule:
                skipped.append((rec, f"selection.skip: {rule}"))
                continue
            runnable.append(spec.to_dict())
        return runnable, skipped

    # ------------------------------------------------------------------ fixer
    async def run_fixer(self, spec: dict, problems: list[dict]) -> dict:
        """Let the fixer agent repair the local setup. Returns {status, report}."""
        from agents import fix_agent_options, run_session
        from fixer_tools import FixContext, build_server

        f = self.s["fixer"]
        key = problem_key(problems)
        if not f["enabled"]:
            return {"status": "cannot_fix", "report": "The fixer is switched off (fixer.enabled: false)."}
        recent = self.ledger.fix(key)
        if recent and recent["status"] == "cannot_fix" and \
                time.time() - recent["updated"] < self.s["limits"]["cooldown_days"] * 86400:
            return {"status": "cannot_fix", "report": f"Tried before and could not fix:\n\n{recent['report']}"}
        if self.budget_left() <= 0:
            return {"status": "cannot_fix", "report": "Daily budget used up."}

        roots = [Path(r).expanduser() for r in f.get("data_roots") or []]
        dead = [str(r) for r in roots if not reachable(r)]
        if dead:
            self.log(f"fixer: data root(s) not responding: {', '.join(dead)}")
            return {"status": "cannot_fix",
                    "report": f"Data root(s) not responding within 20 s: {', '.join(dead)}. If this is a network "
                              "mount (sshfs), it has probably dropped; remount it and run the job again."}
        workdir = self.state / "fixes" / f"{dt.datetime.now():%Y-%m-%d_%H%M}_{key}"
        workdir.mkdir(parents=True, exist_ok=True)
        data_dir = Path(f["data_dir"]).expanduser() if f.get("data_dir") else self.state / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        ctx = FixContext(problems=problems, runner=spec["runner"], dataset=spec["dataset"], base_cfg=self.base_cfg,
                         setup=self.setup, data_roots=roots,
                         data_dir=data_dir, allow_downloads=bool(f.get("allow_downloads")), workdir=workdir)
        self.log(f"fixer: {'; '.join(p['details'] for p in problems)}")
        lim = self.s["limits"]
        opts = fix_agent_options(workdir, build_server(ctx), self.s["model_fix"], lim["agent_max_turns"],
                                 min(lim["agent_budget_usd"], self.budget_left()))
        res = await run_session("Start with get_task.", opts, workdir / "transcript.jsonl")
        self.ledger.add_spend(res.cost_usd)
        outcome = ctx.outcome or {"status": "cannot_fix",
                                  "report": f"The fixer stopped ({res.subtype}) without finishing.\n\n{res.final_text}"}
        self.ledger.record_fix(key, spec["key"], problems, outcome["status"], outcome["report"], res.cost_usd)
        self.queue_bug_reports(ctx.bug_reports, spec, "fixer")
        for item in ctx.fixed:
            if "version" in item and self.s["maintenance"]["open_prs"]:
                v = item["version"]
                if self.ledger.request_version(spec["runner"], str(v["id"]), "added locally by the fixer",
                                               dataset=spec["dataset"]):
                    self.log(f"queued a ProteoRunners PR for {spec['runner']} {v['id']}")
        self.log(f"fixer: {outcome['status']} (${res.cost_usd:.2f}) -> {workdir / 'REPORT.md'}")
        return outcome

    # ------------------------------------------------------------------ optional PRs
    async def run_maintenance(self, task) -> None:
        from agents import maint_agent_options, run_session
        from maint_tools import MaintContext, build_server

        m = self.s["maintenance"]
        key, kind = task["key"], (task["kind"] or "version")
        if kind == "bug":
            title = task["title"] or "ProteoRunners bug"
            label = f"fix: {title}"
        else:
            title = f"Add {task['runner']} {task['version']}"
            label = title
        branch = pr_branch(kind, key, title, task["runner"], task["version"])
        workdir = self.state / "maintenance" / f"{dt.date.today()}_{branch.split('/')[-1]}"
        worktree = workdir / "ProteoRunners"
        workdir.mkdir(parents=True, exist_ok=True)
        self.log(f"PR agent: {label} (worktree {worktree})")
        for cmd in (["git", "-C", str(RUNNERS_ROOT), "fetch", "origin", m["base_branch"]],
                    ["git", "-C", str(RUNNERS_ROOT), "worktree", "prune"],
                    ["git", "-C", str(RUNNERS_ROOT), "worktree", "add", "--force", "-B", branch, str(worktree),
                     f"origin/{m['base_branch']}"]):
            p = subprocess.run(cmd, capture_output=True, text=True)
            if p.returncode != 0:
                msg = f"`{' '.join(cmd[3:])}` failed: {(p.stderr or p.stdout).strip()[-500:]}"
                self.log(f"PR agent {key}: could not prepare the worktree: {msg}")
                self.ledger.update_maintenance(key, status="queued", summary=msg)
                return
        # The config for preflight: yours, plus what the fixer added locally.
        merged_cfg = workdir / "config_for_preflight.yaml"
        cfg = json.loads(json.dumps(self.base_cfg))
        cfg.setdefault("datasets", {}).update(self.overlay["datasets"])
        merged_cfg.write_text(yaml.safe_dump(cfg))
        ctx = MaintContext(
            runner=task["runner"], version=task["version"], reason=task["reason"], worktree=worktree, branch=branch,
            repo_slug=m["repo"], token_file=Path(m["github_token_file"]), base_cfg_path=merged_cfg,
            dataset_for_preflight=task["dataset"], kind=kind, title=title, push_slug=m.get("push_repo"),
        )
        self.ledger.update_maintenance(key, status="running")
        lim = self.s["limits"]
        opts = maint_agent_options(worktree, build_server(ctx), self.s["model_maintenance"],
                                   lim["agent_max_turns"], min(lim["agent_budget_usd"], self.budget_left()))
        res = await run_session("Start with get_task.", opts, workdir / "transcript.jsonl")
        self.ledger.add_spend(res.cost_usd)
        outcome = ctx.outcome or {"status": "failed", "report": f"ended without finish(): {res.subtype}\n{res.final_text}"}
        (workdir / "REPORT.md").write_text(outcome["report"])
        self.ledger.update_maintenance(key, status=outcome["status"], pr_url=ctx.pr_url, summary=outcome["report"][:2000],
                                       cost_usd=res.cost_usd)
        self.log(f"PR agent {key}: {outcome['status']} {ctx.pr_url or ''} (${res.cost_usd:.2f})")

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
            stopped = stop_job_containers(ctx.results)
            result = {"success": False, "error_msg": f"stopped after {timeout_h} h (run_timeout_hours); "
                                                     f"{len(stopped)} container(s) stopped"}
        except BaseException:  # Ctrl+C or a crash: don't leave the tool running in Docker
            stop_job_containers(ctx.results)
            raise
        result["wall_s"] = round(time.time() - t0)
        if result.get("stderr_log") and Path(result["stderr_log"]).exists():
            result["stderr_tail"] = Path(result["stderr_log"]).read_text(errors="replace")[-4000:]
        if result.get("success"):
            result["filter"] = self._filter_outputs(ctx, result)
        return result

    def _filter_outputs(self, ctx, result: dict) -> str:
        """Keep only the files ProteoBench reads on upload, as proteobench.nf's FILTER_OUTPUTS does
        (run_single_job.py alone skips that step). Uses ProteoRunners' own keep-lists."""
        rec = ctx.job_dir / "filter_input.json"
        rec.write_text(json.dumps(result))
        p = subprocess.run([self.s.get("runners_python", sys.executable),
                            str(RUNNERS_ROOT / "nextflow" / "filter_outputs.py"), str(rec)],
                           capture_output=True, text=True, timeout=600)
        rec.unlink()
        return "ok" if p.returncode == 0 else f"failed: {p.stderr[-500:]}"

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

    def _finish_job(self, spec: dict, job_dir: Path, status: str, report: str, cost: float) -> str:
        (job_dir / "REPORT.md").write_text(report)
        self.ledger.upsert_job(spec["key"], spec, status, summary=report[:4000], cost_usd=cost)
        self.log(f"job {spec['key']}: {status} (${cost:.2f}) -> {job_dir / 'REPORT.md'}")
        return status

    async def run_job(self, spec: dict) -> str:
        from agents import run_agent_options, run_session
        from run_tools import JobContext, build_server

        lim = self.s["limits"]
        key = spec["key"]
        job_dir = self.state / "jobs" / f"{dt.date.today()}_{key}_{spec['module_id']}_{spec['runner']}"
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "spec.json").write_text(json.dumps(spec, indent=2, default=str))
        self.ledger.upsert_job(key, spec, "running", job_dir=str(job_dir))
        self.log(f"job {key}: {spec['rec']['kind']} {spec['tool']} on {spec['module_id']}")
        cost, fixes_used = 0.0, 0

        # 1. Setup problems we can see without an agent: fix them first.
        problems = self.setup_problems(spec)
        if problems:
            fix = await self.run_fixer(spec, problems)
            fixes_used += 1
            problems = self.setup_problems(spec)
            if problems:
                report = ("# Blocked: local setup\n\n" + "\n".join(f"- {p['details']}" for p in problems)
                          + f"\n\n## Fixer report ({fix['status']})\n\n{fix['report']}")
                return self._finish_job(spec, job_dir, "blocked", report, cost)

        # 2. The run agent, resumed after each docker run or fix.
        results_root = Path(self.s["results_dir"]).expanduser() if self.s.get("results_dir") else None
        if results_root and not reachable(results_root):
            report = (f"# Not started\n\nThe results folder {results_root} does not respond. If it is a network "
                      "mount (sshfs), it has probably dropped; remount it and run the job again.")
            return self._finish_job(spec, job_dir, "failed", report, cost)
        ctx = JobContext(spec=spec, job_dir=job_dir, base_cfg=self.base_cfg, overlay=self.overlay,
                         max_attempts=lim["run_attempts"],
                         results_dir=results_root / job_dir.name if results_root else None)
        server = build_server(ctx)
        transcript = job_dir / "transcript.jsonl"
        prompt, session, nudged = "Start with get_brief.", None, False
        while True:
            if cost >= lim["agent_budget_usd"] or self.budget_left() <= 0:
                ctx.outcome = ctx.outcome or {"status": "failed", "report": "Stopped: budget used up."}
                break
            opts = run_agent_options(job_dir, server, self.s["model_run"], lim["agent_max_turns"],
                                     lim["agent_budget_usd"] - cost, session,
                                     extra_dirs=[ctx.results] if results_root else None)
            res = await run_session(prompt, opts, transcript)
            session, cost = res.session_id or session, cost + res.cost_usd
            self.ledger.add_spend(res.cost_usd)
            if ctx.bug_reports:
                self.queue_bug_reports(ctx.bug_reports, spec, "run agent")
                ctx.bug_reports = []
            if ctx.outcome:
                break
            if ctx.fix_requests:
                requests, ctx.fix_requests = ctx.fix_requests, []
                if fixes_used >= lim["fixes_per_job"]:
                    prompt = ("No more fixes are allowed for this job. Finish with `blocked` and describe what "
                              "is still missing.")
                    continue
                fix = await self.run_fixer(spec, requests)
                fixes_used += 1
                ctx.overlay = self.overlay  # pick up what the fixer registered
                prompt = (f"The fixer finished with status **{fix['status']}**. Its report:\n\n{fix['report']}\n\n"
                          "Continue: call get_brief again if the setup changed, then preview and submit, or finish.")
                continue
            if ctx.pending:
                ctx.attempts_used += 1
                self.ledger.bump_attempts(key)
                self.log(f"job {key}: attempt {ctx.attempts_used}, running {spec['runner']} {ctx.pending['version_id']}")
                run = self._run_proteorunners(ctx, lim["run_timeout_hours"])
                (job_dir / f"run_{ctx.attempts_used}.json").write_text(json.dumps(run, indent=2))
                check = self._check(ctx, ctx.attempts_used, run.get("output_dir") or str(ctx.results)) \
                    if run.get("success") else None
                ctx.pending = None
                prompt = (
                    f"Attempt {ctx.attempts_used} of {ctx.max_attempts} finished.\n\nRun result:\n"
                    f"```json\n{json.dumps(run, indent=2)[:6000]}\n```\n\n"
                    + (f"ProteoBench local check:\n```json\n{json.dumps(check, indent=2)[:6000]}\n```\n"
                       if check else "No check: the run did not succeed.\n")
                    + "Decide: fix and submit_config again, request_fix for a setup problem, or finish."
                )
                continue
            if nudged or res.subtype != "success":
                ctx.outcome = {"status": "failed",
                               "report": f"Agent stopped ({res.subtype}) without finishing.\n\n{res.final_text}"}
                break
            prompt, nudged = "You ended your turn without submit_config, request_fix or finish. Do one of them now.", True

        status = {"success": "done_ok", "flagged": "done_flagged", "failed": "failed",
                  "not_runnable": "not_runnable", "blocked": "blocked"}[ctx.outcome["status"]]
        return self._finish_job(spec, job_dir, status, ctx.outcome["report"], cost)

    # ------------------------------------------------------------------ cycle
    async def cycle(self, refresh: bool = False) -> None:
        lim = self.s["limits"]
        specs, _ = self.candidate_jobs(self.plan(refresh))

        # Jobs: highest weight first, at most one per (module, tool) per cycle. Each job fixes its own setup.
        seen, done = set(), 0
        for spec in specs:
            if done >= lim["jobs_per_cycle"] or self.budget_left() <= 0:
                break
            if (spec["module_id"], spec["tool"]) in seen or not self.ledger.should_run(spec["key"], lim["cooldown_days"]):
                continue
            seen.add((spec["module_id"], spec["tool"]))
            await self.run_job(spec)
            done += 1

        # Optional: contribute versions the fixer added back to ProteoRunners.
        if self.s["maintenance"]["open_prs"]:
            for task in self.ledger.queued_maintenance()[: lim["maintenance_per_cycle"]]:
                if self.budget_left() <= 0:
                    break
                await self.run_maintenance(task)
        self.write_cycle_summary()

    def write_cycle_summary(self) -> None:
        d = self.state / "cycles"
        d.mkdir(exist_ok=True)
        path = d / f"{dt.datetime.now():%Y-%m-%d_%H%M}.md"
        waiting = self.ledger.queued_maintenance()
        pending = "".join(f"- {r['title'] or ('add ' + str(r['runner']) + ' ' + str(r['version']))}\n" for r in waiting)
        path.write_text("# Autopilot cycle\n\n```\n" + "\n".join(self.log_lines) + "\n```\n"
                        f"\nSpent today: ${self.ledger.spent_today():.2f}\n"
                        + (f"\n## ProteoRunners PR tasks waiting\n{pending}" if pending else ""))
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
    pr = sub.add_parser("pr", help="run one queued ProteoRunners PR task now (the oldest, or by key prefix)")
    pr.add_argument("key", nargs="?")
    sk = sub.add_parser("skip", help="never run this job again (until 'unskip')")
    sk.add_argument("key")
    usk = sub.add_parser("unskip", help="allow a skipped job again")
    usk.add_argument("key")
    rb = sub.add_parser("report-bug", help="queue a ProteoRunners bug for the PR agent by hand")
    rb.add_argument("title")
    rb.add_argument("details", help="what happens, with the exact evidence")
    args = p.parse_args(argv)
    ap = Autopilot(load_settings(args.config))

    if args.cmd == "plan":
        specs, skipped = ap.candidate_jobs(ap.plan(args.refresh))
        for s in specs:
            needs = [pr["kind"] for pr in ap.setup_problems(s)]
            tag = f"  [fixer: {', '.join(needs)}]" if needs else ""
            print(f"{s['key']}  w={s['rec']['weight']:<4} {s['rec']['kind']:<15} {s['module_id']:<36} {s['tool']}{tag}")
            print(f"              {s['rec']['text'][:150]}")
        reasons: dict[str, int] = {}
        for _, why in skipped:
            reasons[why] = reasons.get(why, 0) + 1
        print(f"\n{len(specs)} runnable ([fixer: ...] = the fixer sets up the dataset or version first), "
              f"{len(skipped)} skipped:")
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
        for row in ap.ledger.db.execute("SELECT key, status, problems FROM fixes ORDER BY updated DESC LIMIT 10"):
            print(f"fix  {row['key']}  {row['status']:<12} {row['problems'][:100]}")
        for row in ap.ledger.db.execute("SELECT * FROM maintenance ORDER BY updated DESC LIMIT 10"):
            what = row["title"] or f"add {row['runner']} {row['version']}"
            print(f"PR   {row['status']:<12} {what[:70]:<70} {row['pr_url'] or ''}")
    elif args.cmd in ("skip", "unskip"):
        status, updated = ("skipped", time.time()) if args.cmd == "skip" else ("interrupted", 0)
        n = ap.ledger.db.execute("UPDATE jobs SET status=?, updated=? WHERE key LIKE ?",
                                 (status, updated, args.key + "%")).rowcount
        ap.ledger.db.commit()
        print(f"{args.cmd}: {n} job(s)" + ("" if n else " (no job with that key in the ledger yet)"))
    elif args.cmd == "report-bug":
        new = ap.ledger.request_bugfix(args.title, f"Reported by hand.\n\n{args.details}", None, None)
        print("queued" if new else "already reported")
    elif args.cmd == "pr":
        task = ap.ledger.db.execute("SELECT * FROM maintenance WHERE key LIKE ?", (args.key + "%",)).fetchone() \
            if args.key else (ap.ledger.queued_maintenance() or [None])[0]
        if task is None:
            raise SystemExit("no PR task queued (see 'status')")
        if not ap.s["maintenance"].get("github_token_file"):
            raise SystemExit("set maintenance.github_token_file first")
        asyncio.run(ap.run_maintenance(task))
        print(f"spent today: ${ap.ledger.spent_today():.2f}")


if __name__ == "__main__":
    main()
