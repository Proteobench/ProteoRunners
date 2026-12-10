"""Agent SDK sessions for the two agents, and the permission set each one gets.

Run agent: no shell, no file writes, no web. Its only effects go through the `job`
tools (run_tools.py). Reads inside its own job folder need no approval; anything
else that would prompt is denied (permission_mode="dontAsk").

Fixer agent: repairs local setup (datasets, tool versions, images) when a job is blocked.
No shell and no file writes of its own; everything goes through the `fix` tools
(fixer_tools.py), plus WebFetch on a few registry sites to find image tags.

Contribution agent (optional, maintenance.open_prs): may edit files inside its git worktree and fetch a few release
pages; Docker, git push and GitHub go through the `maint` tools (maint_tools.py).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock, ToolUseBlock, query

PROMPTS = Path(__file__).resolve().parent / "prompts"

# Built-in tools neither agent should have. A bare name removes the tool from the model's context.
_NO_SHELL_NO_WEB = ["Bash", "NotebookEdit", "WebSearch", "Agent", "Task", "Skill"]

# In-process MCP tool calls (a DIA-NN image build, a docker pull) can take far longer than an
# ordinary tool call; raise Claude Code's MCP tool timeout (milliseconds) for these sessions.
_SESSION_ENV = {"MCP_TOOL_TIMEOUT": str(2 * 3600 * 1000)}


@dataclass
class SessionResult:
    session_id: str | None
    subtype: str | None
    cost_usd: float
    turns: int
    final_text: str


def run_agent_options(job_dir: Path, server, model: str, max_turns: int, budget: float, resume: str | None,
                      extra_dirs: list[Path] | None = None):
    return ClaudeAgentOptions(
        add_dirs=[str(d) for d in extra_dirs or []],  # e.g. a results folder outside the job folder: readable
        system_prompt=(PROMPTS / "run_job.md").read_text(),
        model=model,
        cwd=str(job_dir),
        mcp_servers={"job": server},
        allowed_tools=["mcp__job__*"],
        disallowed_tools=[*_NO_SHELL_NO_WEB, "Write", "Edit", "WebFetch"],
        permission_mode="dontAsk",
        setting_sources=[],  # ignore any settings/CLAUDE.md on the host
        max_turns=max_turns,
        max_budget_usd=budget,
        env=_SESSION_ENV,
        resume=resume,
    )


_REGISTRY_FETCH = [
    "WebFetch(domain:github.com)",
    "WebFetch(domain:hub.docker.com)",
    "WebFetch(domain:quay.io)",
    "WebFetch(domain:pypi.org)",
]


def fix_agent_options(workdir: Path, server, model: str, max_turns: int, budget: float):
    return ClaudeAgentOptions(
        system_prompt=(PROMPTS / "fix_setup.md").read_text(),
        model=model,
        cwd=str(workdir),
        mcp_servers={"fix": server},
        allowed_tools=["mcp__fix__*", *_REGISTRY_FETCH],
        disallowed_tools=[*_NO_SHELL_NO_WEB, "Write", "Edit"],
        permission_mode="dontAsk",
        setting_sources=[],
        max_turns=max_turns,
        max_budget_usd=budget,
        env=_SESSION_ENV,
    )


def maint_agent_options(worktree: Path, server, model: str, max_turns: int, budget: float):
    return ClaudeAgentOptions(
        system_prompt=(PROMPTS / "maintain_runners.md").read_text(),
        model=model,
        cwd=str(worktree),
        mcp_servers={"maint": server},
        allowed_tools=[
            "mcp__maint__*",
            "Edit(/**)",  # writes inside the worktree only ('/' = relative to cwd)
            *_REGISTRY_FETCH,
        ],
        disallowed_tools=_NO_SHELL_NO_WEB,
        permission_mode="dontAsk",
        setting_sources=[],
        max_turns=max_turns,
        max_budget_usd=budget,
        env=_SESSION_ENV,
    )


async def run_session(prompt: str, options: ClaudeAgentOptions, transcript: Path) -> SessionResult:
    """One query(); every assistant text and tool call is appended to transcript (JSONL) for audit."""
    result: ResultMessage | None = None
    last_text = ""
    with transcript.open("a", buffering=1) as log:  # line-buffered, so tail -f shows progress live
        log.write(json.dumps({"t": time.time(), "role": "user", "text": prompt}) + "\n")
        async for msg in query(prompt=prompt, options=options):
            if isinstance(msg, AssistantMessage):
                for block in msg.content:
                    if isinstance(block, TextBlock):
                        last_text = block.text
                        log.write(json.dumps({"t": time.time(), "role": "assistant", "text": block.text}) + "\n")
                    elif isinstance(block, ToolUseBlock):
                        log.write(json.dumps({"t": time.time(), "role": "tool_use", "name": block.name,
                                              "input": block.input}, default=str) + "\n")
            elif isinstance(msg, ResultMessage):
                result = msg
                log.write(json.dumps({"t": time.time(), "role": "result", "subtype": msg.subtype,
                                      "cost_usd": msg.total_cost_usd, "turns": msg.num_turns,
                                      "denials": [str(d) for d in (msg.permission_denials or [])]}) + "\n")
    return SessionResult(
        session_id=getattr(result, "session_id", None),
        subtype=getattr(result, "subtype", None),
        cost_usd=float(getattr(result, "total_cost_usd", 0) or 0),
        turns=int(getattr(result, "num_turns", 0) or 0),
        final_text=last_text,
    )
