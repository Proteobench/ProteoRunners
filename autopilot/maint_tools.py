"""Tools for the PR agent, which improves ProteoRunners itself through pull requests.

Two kinds of task:
- version: add a tool version the fixer already set up locally, so everyone gets it;
- bug: fix a problem in ProteoRunners that an agent ran into and reported (report_runners_bug).

The agent edits files in a fresh git worktree (built-in Edit/Write, limited to that
folder) and calls these tools for everything else. Docker, git and GitHub run here,
in the orchestrator's process: the agent never sees the GitHub token and never gets
a shell on the host.

Containers the agent asks to inspect run with no network, no mounts, a read-only
filesystem and no capabilities, and only for images from IMAGE_ALLOWLIST.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from claude_agent_sdk import create_sdk_mcp_server, tool

SERVER = "maint"

from fixer_tools import IMAGE_ALLOWLIST  # noqa: E402  (one allowlist for both agents)
from fixer_tools import image_allowed as _image_allowed  # noqa: E402

PR_PATH_ALLOWLIST = ("config.template.yaml", "README.md", "setup.nf", "proteobench.nf", "runners/", "nextflow/",
                     "config_validator.py", "run_proteobench.py", "tests/python/", "tests/nextflow/",
                     "tests/fixtures/", "tests/lib/")


@dataclass
class MaintContext:
    runner: str | None
    version: str | None
    reason: str
    worktree: Path
    branch: str
    repo_slug: str  # where the PR goes, e.g. Proteobench/ProteoRunners
    token_file: Path
    base_cfg_path: Path
    dataset_for_preflight: str | None
    verified_entries: dict = field(default_factory=dict)  # version id -> entry that passed check_version_entry
    pr_url: str | None = None
    outcome: dict | None = None
    new_entry: dict | None = None
    kind: str = "version"  # version | bug
    title: str = ""
    tested_state: str | None = None  # tree state on which run_tests last passed
    push_slug: str | None = None  # where the branch is pushed; a fork such as you/ProteoRunners, or None = repo_slug


def _text(obj) -> dict:
    body = obj if isinstance(obj, str) else json.dumps(obj, indent=2, default=str)
    return {"content": [{"type": "text", "text": body}]}


def _error(msg: str) -> dict:
    return {"content": [{"type": "text", "text": msg}], "is_error": True}


async def _run(cmd: list[str], timeout: int, cwd: Path | None = None, env: dict | None = None) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, f"timed out after {timeout}s"
    text = out.decode(errors="replace")
    return proc.returncode, text[-6000:]


def _clean_env() -> dict:
    """Environment for subprocesses: no tokens, no API keys."""
    drop = ("TOKEN", "KEY", "SECRET", "PASSWORD")
    return {k: v for k, v in os.environ.items() if not any(d in k.upper() for d in drop)}


def build_tools(ctx: MaintContext) -> list:
    async def tree_state() -> str:
        _, status = await _run(["git", "status", "--porcelain", "--untracked-files=all"], timeout=30, cwd=ctx.worktree)
        _, diff = await _run(["git", "diff", "HEAD"], timeout=30, cwd=ctx.worktree)
        untracked = [ln[3:] for ln in status.splitlines() if ln.startswith("??")]
        blob = status + diff + "".join((ctx.worktree / u).read_text(errors="replace") for u in untracked
                                       if (ctx.worktree / u).is_file())
        return hashlib.sha1(blob.encode()).hexdigest()

    @tool("get_task", "The task (kind version or bug), its details and evidence, and where you are working.", {})
    async def get_task(_args):
        task = {"kind": ctx.kind, "title": ctx.title, "details": ctx.reason,
                "worktree": str(ctx.worktree), "branch": ctx.branch,
                "files_you_may_change": PR_PATH_ALLOWLIST,
                "nf_test_available": shutil.which("nf-test") is not None}
        if ctx.kind == "version":
            task.update({"runner": ctx.runner, "version": ctx.version,
                         "image_repositories_allowed": IMAGE_ALLOWLIST.get(ctx.runner),
                         "hint": "Read README.md ('Adding a new tool version', 'Tool overview') and "
                                 "config.template.yaml first."})
        else:
            task["hint"] = ("Reproduce from the evidence by reading the code, make the smallest fix, add or adjust "
                            "a test where the suite can cover it, run_tests, then open_pull_request.")
        return _text(task)

    @tool("pull_image", "docker pull an image from this runner's allowed repositories.", {"image": str})
    async def pull_image(args):
        image = args["image"]
        if not _image_allowed(ctx.runner, image):
            return _error(f"{image} is not in the allowed repositories {IMAGE_ALLOWLIST.get(ctx.runner)}")
        # A missing or private tag makes `docker pull` hang (seen: an hour on ghcr.io/bigbio/diann:2.6.1);
        # the manifest lookup fails in seconds.
        code, out = await _run(["docker", "manifest", "inspect", image], timeout=120, env=_clean_env())
        if code != 0:
            return _error(f"{image} is not in its registry (or not public), so it was not pulled: {out[-500:]}")
        code, out = await _run(["docker", "pull", image], timeout=1800, env=_clean_env())
        return _text(f"exit {code}\n{out}") if code == 0 else _error(f"exit {code}\n{out}")

    @tool("build_diann_image", "Build a DIA-NN 2.x image with ProteoRunners' own setup (bigbio/quantms-containers "
          "recipes). Fails if no recipe exists for that version.", {"version": str})
    async def build_diann_image(args):
        if ctx.runner != "diann":
            return _error("only for DIA-NN")
        v = args["version"]
        if not re.fullmatch(r"\d+(\.\d+){1,3}", v):
            return _error("version must look like 2.5.1")
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.yaml"
            cmd = ["nextflow", "run", str(ctx.worktree / "setup.nf"), "--non_interactive", "--config", str(cfg),
                   "--setup_tools", "diann", "--build_diann_v2", "--diann_version", v, "--skip_datasets"]
            code, out = await _run(cmd, timeout=3600, cwd=Path(tmp), env=_clean_env())
            entry = None
            if cfg.exists():
                versions = ((yaml.safe_load(cfg.read_text()) or {}).get("tools", {}).get("diann", {}) or {}).get("versions", [])
                entry = next((e for e in versions if str(e.get("id")) == v), None)
        result = {"exit": code, "log_tail": out[-3000:], "version_entry_written_by_setup": entry}
        return _text(result) if code == 0 and entry else _error(json.dumps(result, indent=2))

    @tool("run_in_image", "Run a short command inside an allowed image, to find the binary path or read its "
          "version. No network, no mounts, read-only, 2 CPUs, 2 GB, 120 s.", {"image": str, "command": str})
    async def run_in_image(args):
        image = args["image"]
        if not _image_allowed(ctx.runner, image):
            return _error(f"{image} is not in the allowed repositories")
        argv = shlex.split(args["command"])
        if not argv:
            return _error("empty command")
        cmd = ["docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--cpus", "2", "--memory", "2g",
               "--pids-limit", "256", "--entrypoint", argv[0], image, *argv[1:]]
        code, out = await _run(cmd, timeout=120, env=_clean_env())
        return _text(f"exit {code}\n{out}")

    @tool("check_version_entry", "Check a version entry the way a job would use it: ProteoRunners' config "
          "validation (image present, binary path keys) and preflight on a real dataset, plus the "
          "command it would run. Pass the entry as YAML, e.g. 'id: \"2.6.0\"\\nimage: diann:2.6.0\\n...'.",
          {"version_entry_yaml": str})
    async def check_version_entry(args):
        if ctx.kind != "version":
            return _error("only for version tasks")
        from jobconfig import build_job_config, dry_run_command, load_yaml, validate

        try:
            entry = yaml.safe_load(args["version_entry_yaml"])
            assert isinstance(entry, dict) and entry.get("id") and entry.get("image")
        except Exception:  # noqa: BLE001
            return _error("version_entry_yaml must be a YAML mapping with at least id and image")
        if not _image_allowed(ctx.runner, str(entry["image"])):
            return _error("image not in the allowed repositories")
        base = load_yaml(ctx.base_cfg_path)
        dataset = ctx.dataset_for_preflight
        if not dataset:
            return _error("no dataset configured for preflight; ask the operator to set maintenance.preflight_dataset")
        with tempfile.TemporaryDirectory() as tmp:
            cfg, errors = build_job_config(base, {"versions": {ctx.runner: [entry]}}, ctx.runner, dataset, str(entry["id"]),
                                           {}, None, Path(tmp) / "results")
            if not errors:
                path = Path(tmp) / "config.yaml"
                path.write_text(yaml.safe_dump(cfg))
                errors = validate(cfg, path)
            if errors:
                return _error("Problems:\n- " + "\n- ".join(errors))
            from runners import RUNNER_MAP

            tcfg = cfg["tools"][ctx.runner]
            runner = RUNNER_MAP[ctx.runner](tool_cfg=tcfg, dataset_name=dataset, dataset_cfg=cfg["datasets"][dataset],
                                            version_cfg=tcfg["versions"][0], global_cfg=cfg["global"],
                                            search_params=cfg["search_params"])
            pre = runner.preflight_check()
            if pre:
                return _error("Preflight failed:\n- " + "\n- ".join(pre))
            command = dry_run_command(cfg, ctx.runner, dataset)
        entry.pop("enabled", None)
        ctx.verified_entries[str(entry["id"])] = entry
        return _text({"ok": True, "command": command,
                      "note": "Passing this does not prove the search works; the first real job on it does."})

    @tool("run_tests", "Run ProteoRunners' tests in your worktree: pytest (tests/python) and, when nf-test is "
          "installed, the Nextflow tests (tests/nextflow, a few minutes). A bug-fix PR needs this to pass on "
          "exactly the changes you open the PR with.", {})
    async def run_tests(_args):
        env = {**_clean_env(), "NXF_SYNTAX_PARSER": "v1"}
        # sys.executable: the autopilot's own Python (with pytest and ProteoRunners' requirements). A bare
        # `python3` can be the system Python, which may be too old or lack pytest.
        code, out = await _run([sys.executable, "-m", "pytest", "-q", "tests/python"], timeout=900,
                               cwd=ctx.worktree, env=env)
        report = f"pytest: exit {code}\n{out[-3000:]}"
        nf_code = 0
        if shutil.which("nf-test"):
            nf_code, nf_out = await _run(["nf-test", "test", "tests/nextflow"], timeout=1800, cwd=ctx.worktree, env=env)
            report += f"\n\nnf-test: exit {nf_code}\n{nf_out[-3000:]}"
        else:
            report += "\n\nnf-test is not installed here, so setup.nf/proteobench.nf changes are only checked by CI."
        ctx.tested_state = await tree_state() if code == 0 and nf_code == 0 else None
        return _text(report)

    @tool("git_diff", "Show your changes so far.", {})
    async def git_diff(_args):
        code, out = await _run(["git", "diff", "--stat", "HEAD"], timeout=30, cwd=ctx.worktree)
        _, full = await _run(["git", "diff", "HEAD"], timeout=30, cwd=ctx.worktree)
        return _text(out + "\n" + full)

    @tool("open_pull_request", "Commit everything in the worktree, push the branch and open a PR. Version tasks: "
          "only after check_version_entry passed for version_id. Bug tasks: only after run_tests passed on "
          "exactly the current changes (leave version_id empty).",
          {"type": "object",
           "properties": {"version_id": {"type": "string"}, "title": {"type": "string"}, "body": {"type": "string"}},
           "required": ["title", "body"]})
    async def open_pull_request(args):
        if ctx.pr_url:
            return _error(f"already opened: {ctx.pr_url}")
        entry = None
        if ctx.kind == "version":
            entry = ctx.verified_entries.get(args.get("version_id") or "")
            if entry is None:
                return _error("run check_version_entry for this version first")
        elif ctx.tested_state is None or ctx.tested_state != await tree_state():
            return _error("run_tests has not passed on exactly these changes; run it (again) first")
        # A branch in the main repo runs its CI with the repo's secrets, so the agent may only touch
        # the files a version bump needs, never workflows or anything outside these paths.
        _, status = await _run(["git", "status", "--porcelain", "--untracked-files=all"], timeout=30, cwd=ctx.worktree)
        changed = [line[3:].split(" -> ")[-1].strip('"') for line in status.splitlines() if line.strip()]
        outside = [p for p in changed if not p.startswith(PR_PATH_ALLOWLIST)]
        if not changed:
            return _error("nothing to commit")
        if outside:
            return _error(f"these paths may not be changed by the autopilot: {outside}. Revert them first.")
        token = ctx.token_file.read_text().strip()
        git =["git", "-c", "user.name=ProteoBench autopilot", "-c", "user.email=autopilot@users.noreply.github.com"]
        for cmd in (["git", "add", "-A"], [*git, "commit", "-m", args["title"]]):
            code, out = await _run(cmd, timeout=60, cwd=ctx.worktree)
            if code != 0:
                return _error(f"{' '.join(cmd)} failed:\n{out}")
        # The token goes into this one process's arguments only, never into .git/config.
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        auth = ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"]
        push_slug = ctx.push_slug or ctx.repo_slug
        code, out = await _run(["git", *auth, "push", "-u", f"https://github.com/{push_slug}.git",
                                f"HEAD:refs/heads/{ctx.branch}"], timeout=300, cwd=ctx.worktree)
        if code != 0:
            return _error(f"push failed:\n{out.replace(token, '***')}")
        head = ctx.branch if push_slug == ctx.repo_slug else f"{push_slug.split('/')[0]}:{ctx.branch}"
        body = args["body"] + "\n\n---\nOpened by the ProteoBench autopilot PR agent. Please review before merging."
        env = {**_clean_env(), "GH_TOKEN": token}
        base = ["gh", "pr", "create", "--repo", ctx.repo_slug, "--head", head, "--title", args["title"], "--body", body]
        code, out = await _run([*base, "--label", "autopilot"], timeout=120, cwd=ctx.worktree, env=env)
        if code != 0:  # the label may not exist yet; retry without it
            code, out = await _run(base, timeout=120, cwd=ctx.worktree, env=env)
        if code != 0:
            # A token scoped to a fork may not be allowed to open PRs on the upstream repo. The branch is
            # pushed, so a person can open the PR with one click.
            compare = f"https://github.com/{ctx.repo_slug}/compare/main...{head}?expand=1"
            ctx.pr_url = compare
            ctx.new_entry = entry
            (ctx.worktree.parent / "PR_BODY.md").write_text(f"# {args['title']}\n\n{body}")
            return _text(f"Branch pushed, but the token may not open the PR ({out.replace(token, '***')[-300:]}). "
                         f"Open it here: {compare} (title and body saved in PR_BODY.md). Finish with pr_opened and "
                         "give this link in the report.")
        ctx.pr_url = out.strip().splitlines()[-1]
        ctx.new_entry = entry
        return _text(f"Opened {ctx.pr_url}")

    @tool("finish", "End the task. status: pr_opened; cannot_add (version: no image or recipe exists); "
          "not_a_bug (the report was mistaken, or it is already fixed on main); failed. "
          "report: markdown for the maintainers.",
          {"type": "object",
           "properties": {"status": {"type": "string", "enum": ["pr_opened", "cannot_add", "not_a_bug", "failed"]},
                          "report": {"type": "string"}},
           "required": ["status", "report"]})
    async def finish(args):
        ctx.outcome = {"status": args["status"], "report": args["report"]}
        return _text("Recorded. End your turn.")

    tools = [get_task, pull_image, build_diann_image, run_in_image, check_version_entry,
             run_tests, git_diff, open_pull_request, finish]
    return tools


def build_server(ctx):
    return create_sdk_mcp_server(name=SERVER, version="1.0.0", tools=build_tools(ctx))
