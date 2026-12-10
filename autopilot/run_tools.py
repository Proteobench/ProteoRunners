"""Tools the run agent gets. They are its only way to affect anything.

The run agent has no shell. It can read files in its own job folder (built-in
Read/Glob/Grep, which need no approval inside the working directory) and call
these tools. The orchestrator, not the agent, starts the docker job, so a run
that takes hours costs no tokens while it runs.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from claude_agent_sdk import create_sdk_mcp_server, tool

from jobconfig import ALLOWED_OVERRIDES, build_job_config, dry_run_command, merged_datasets, merged_versions, validate

SERVER = "job"
FINISH_STATES = {"success", "flagged", "failed", "not_runnable", "blocked"}


@dataclass
class JobContext:
    spec: dict
    job_dir: Path
    base_cfg: dict
    overlay: dict
    max_attempts: int
    attempts_used: int = 0
    pending: dict | None = None  # config the agent submitted, for the orchestrator to run
    outcome: dict | None = None  # set by finish()
    results_dir: Path | None = None  # where the tool writes its output; default <job_dir>/results
    fix_requests: list = field(default_factory=list)  # setup problems for the fixer agent
    bug_reports: list = field(default_factory=list)  # ProteoRunners bugs, for the PR agent

    @property
    def config_path(self) -> Path:
        return self.job_dir / "config.yaml"

    @property
    def results(self) -> Path:
        return self.results_dir or self.job_dir / "results"


def _text(obj) -> dict:
    body = obj if isinstance(obj, str) else json.dumps(obj, indent=2, default=str)
    return {"content": [{"type": "text", "text": body}]}


def _error(msg: str) -> dict:
    return {"content": [{"type": "text", "text": msg}], "is_error": True}


_CONFIG_SCHEMA = {
    "type": "object",
    "properties": {
        "version_id": {"type": "string", "description": "id of a configured version entry (see get_brief)"},
        "overrides": {
            "type": "object",
            "description": f"search_params to set for this job. Allowed keys: {sorted(ALLOWED_OVERRIDES)}",
        },
        "extra_args": {
            "type": "string",
            "description": "tool flags ProteoRunners does not model, appended to the command. Empty for none.",
        },
        "rationale": {
            "type": "string",
            "description": "why these values, in particular the value chosen for the suggested change",
        },
    },
    "required": ["version_id", "overrides"],
}


def build_tools(ctx: JobContext) -> list:
    spec = ctx.spec

    def _build(args):
        overrides = args.get("overrides") or {}
        cfg, errors = build_job_config(
            ctx.base_cfg, ctx.overlay, spec["runner"], spec["dataset"], args["version_id"],
            overrides, args.get("extra_args") or None, ctx.results,
        )
        if errors:
            return None, errors
        ctx.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False))
        errors = validate(cfg, ctx.config_path)
        return cfg, errors

    @tool("get_brief", "The suggestion, the dataset, configured tool versions, a draft of search_params "
          "copied from an earlier submission, and how many run attempts are left.", {})
    async def get_brief(_args):
        versions = merged_versions(ctx.base_cfg, ctx.overlay, spec["runner"])
        return _text({
            "suggestion": spec["rec"],
            "module_id": spec["module_id"],
            "dataset": spec["dataset"],
            "dataset_config": merged_datasets(ctx.base_cfg, ctx.overlay).get(spec["dataset"]),
            "tool": spec["tool"],
            "runner": spec["runner"],
            "target_version": spec.get("target_version"),
            "search_param_to_change": spec.get("search_param"),
            "configured_versions": [{k: v for k, v in ver.items() if k in {"id", "image", "enabled", "supports_dda", "extra_args"}}
                                    for ver in versions],
            "pipeline_default_search_params": ctx.base_cfg.get("search_params"),
            "baseline_search_params": spec.get("baseline"),
            "baseline_submissions": spec["rec"].get("baselines", []),
            "mapping_notes": spec.get("notes", []),
            "attempts_left": ctx.max_attempts - ctx.attempts_used,
            "results_folder": str(ctx.results),
        })

    @tool("preview_config", "Build and validate the job config without running it. Returns ProteoRunners' "
          "validation problems, or the exact docker command that would run.", _CONFIG_SCHEMA)
    async def preview_config(args):
        cfg, errors = _build(args)
        if errors:
            return _error("Config problems:\n- " + "\n- ".join(errors))
        return _text({"command": dry_run_command(cfg, spec["runner"], spec["dataset"]),
                      "config_file": str(ctx.config_path)})

    @tool("submit_config", "Queue this config to run. The run starts after you end your turn; you are "
          "resumed with the result and ProteoBench's local check. Uses one attempt.", _CONFIG_SCHEMA)
    async def submit_config(args):
        if ctx.attempts_used >= ctx.max_attempts:
            return _error("No attempts left. Call finish().")
        cfg, errors = _build(args)
        if errors:
            return _error("Config problems, nothing queued:\n- " + "\n- ".join(errors))
        ctx.pending = {**args, "config": cfg}
        return _text("Queued. End your turn now; you will be resumed when the run and the check are done.")

    @tool("request_fix", "Hand a setup problem to the fixer agent: dataset not configured or files/FASTA "
          "missing, tool version not configured, image missing. It repairs the local setup; then you are "
          "resumed with its report and can continue. End your turn right after calling this.",
          {"type": "object",
           "properties": {"kind": {"type": "string", "enum": ["dataset", "version", "other"]},
                          "version": {"type": "string", "description": "for kind=version: the version needed"},
                          "details": {"type": "string", "description": "the exact error and what you need"}},
           "required": ["kind", "details"]})
    async def request_fix(args):
        ctx.fix_requests.append({"kind": args["kind"], "runner": spec["runner"], "dataset": spec["dataset"],
                                 "version": args.get("version"), "details": args["details"]})
        return _text("Queued for the fixer. End your turn now; you will be resumed with its report.")

    @tool("report_runners_bug", "Report a bug in ProteoRunners itself (its scripts, runners or catalog), as "
          "opposed to a problem with this machine's setup. It becomes a pull-request task for the PR agent. "
          "Report it, then work around it if you can and carry on.",
          {"type": "object",
           "properties": {"title": {"type": "string", "description": "one line: what is wrong"},
                          "what_happened": {"type": "string", "description": "what you did and what went wrong"},
                          "evidence": {"type": "string", "description": "exact error output, log lines, file and line"},
                          "suggested_fix": {"type": "string"}},
           "required": ["title", "what_happened", "evidence"]})
    async def report_runners_bug(args):
        ctx.bug_reports.append({k: args.get(k, "") for k in ("title", "what_happened", "evidence", "suggested_fix")})
        return _text("Reported. Continue with a local workaround if there is one.")

    @tool("finish", "End the job. status: success (ran, check ok), flagged (ran, but the check or your own "
          "review found something a person should look at), failed, not_runnable (the suggestion itself can't be "
          "run with ProteoRunners), blocked (a setup problem the fixer could not solve). "
          "report: markdown for the reviewer: what was run, value chosen and why, result vs baseline, caveats.",
          {"type": "object",
           "properties": {"status": {"type": "string", "enum": sorted(FINISH_STATES)},
                          "report": {"type": "string"}},
           "required": ["status", "report"]})
    async def finish(args):
        ctx.outcome = {"status": args["status"], "report": args["report"]}
        (ctx.job_dir / "REPORT.md").write_text(args["report"])
        return _text("Recorded. End your turn.")

    tools = [get_brief, preview_config, submit_config, request_fix, finish]
    return tools


def build_server(ctx):
    return create_sdk_mcp_server(name=SERVER, version="1.0.0", tools=build_tools(ctx))
