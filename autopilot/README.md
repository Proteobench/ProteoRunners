# ProteoBench autopilot

Runs the submissions ProteoBench's recommender suggests, using ProteoRunners, on your own server and without supervision. When a suggestion needs a tool version ProteoRunners doesn't have yet, it adds that version and opens a pull request. **It never submits anything to ProteoBench.** Each finished job leaves a review folder, and a person decides whether to upload it.

```
 nightly timer
     │
     ▼
 1. plan       pb_helper.py plan  (ProteoBench env)   recommender + the newest same-tool submission per suggestion
 2. map        mapping.py                             module→dataset, tool→runner, parameter→search_params; drop what can't run
 3. gate       does ProteoRunners have the version?   no → queue a maintenance task
 4. maintain   maintenance agent (git worktree)       find/build image → verify entry → edit repo → tests → PR
 5. run        run agent  ⇄  orchestrator             agent writes config → orchestrator runs docker → local check → agent fixes or finishes
 6. review     jobs/<date>_<key>_<module>_<runner>/   REPORT.md, config.yaml, results/, check_N.json, transcript.jsonl
```

## Who does what

| Step | Done by | Why |
|---|---|---|
| Fetch suggestions, map them, gate, schedule, budget | Plain Python | Deterministic. No reason to spend tokens or risk mistakes here |
| Pick concrete values ("higher" → 15 ppm), translate a baseline, read logs, fix a failing config, write the report | **Run agent** | The suggestion leaves these choices open. Tool errors need reading, not pattern matching |
| Start the docker run | Orchestrator | A run takes hours. The agent's session ends, and it is resumed with the result, so no tokens are spent while it waits |
| Check the result | `pb_helper.py check` (ProteoBench's own `load_params_file` + `benchmarking`, token=None) | The same code path the upload tab uses. It also confirms the requested change shows up in the parsed parameters, and compares precursor count and median abs(epsilon) with earlier runs of the same tool |
| Add a missing tool version and open a PR | **Maintenance agent** | Find a tag, check the binary path and version inside the image, edit template/README, run the tests |

## Safety model

Every agent runs with `permission_mode="dontAsk"` and `setting_sources=[]`: any action that isn't explicitly allowed is denied, and settings or CLAUDE.md files on the host are ignored.

**Run agent**: no shell, no file writes, no web.
- It reads files inside its own job folder (that needs no approval).
- Everything else goes through 5 tools: `get_brief`, `preview_config`, `submit_config`, `request_version`, `finish`.
- `submit_config` accepts only search parameters from an allowlist, an `extra_args` string and a version id that is already configured. Paths, images and threads always come from your config.
- ProteoRunners' own validator runs before anything is queued.

**Maintenance agent**: may edit files inside its worktree (`Edit(/**)`), and may use WebFetch on github.com, hub.docker.com, quay.io and pypi.org. It has no shell. Docker is mediated:
- `pull_image` only pulls from per-tool repositories listed in `IMAGE_ALLOWLIST`.
- `run_in_image` runs a command with `--network none --read-only --cap-drop ALL`, 2 CPUs, 2 GB and a 120 s limit, again only for allowlisted images.
- `open_pull_request` is refused until `check_version_entry` has passed.
- `open_pull_request` is also refused if the change touches anything outside `PR_PATH_ALLOWLIST` (template, README, setup.nf, runners/, nextflow/, tests/). The point is to keep the agent out of `.github/`: a branch in the main repository runs CI with the repository's secrets.

**Untrusted text.** The agents read text they don't control:
- tool logs;
- parameter values from community submissions;
- release pages.

A prompt injected into any of these can at most steer what the agent does with its own tools. That is why those tools are narrow, and why every PR waits for a human review.

**Credentials**
- The agents never see the GitHub token. The orchestrator reads it from a file only inside `open_pull_request`, passes it as a one-off git header (never written to `.git/config`), and strips it from every subprocess environment.
- Use a fine-grained token for ProteoRunners only, with Contents and Pull requests read/write. Protect `main` so a PR needs a review before it merges.
- Results repositories get no token at all, and every ProteoBench module is created with `token=None`. That is what makes "never submits" hold by construction, not just because the agent was asked not to.

**Limits** (all in `autopilot.yaml`)
- Turns and dollars per session, a dollar budget per job, a daily dollar budget across all agents.
- Docker runs per job, a wall-clock limit per run.
- Jobs and maintenance tasks per cycle, and a cooldown before the same suggestion is tried again.

**Remaining trust:** the orchestrator user is in the `docker` group, which is root-equivalent on that host. Only the orchestrator's code issues docker commands, never agent text passed through, but run it on a host or VM you'd be fine giving to that user.

## Setup

1. **ProteoRunners working by hand.** Clone this repo (with `autopilot/`) to e.g. `/srv/proteobench/ProteoRunners`. Run `nextflow run proteobench.nf --setup` once and get a `config.yaml` with the tools you want enabled and their datasets downloaded. Run one job by hand. The autopilot copies from this config per job and never edits it.
2. **Two Python environments.**
   - `venvs/proteobench`: `pip install -e /path/to/ProteoBench` from a checkout that includes the recommender (PR #1193).
   - `venvs/autopilot`: `pip install pyyaml claude-agent-sdk pytest`. Also needs `git`, `gh`, `docker`, and `nextflow` (for DIA-NN image builds).
3. **A dedicated user** `pbauto` in the `docker` group. Make `/srv/proteobench` writable by it.
4. **Secrets.**
   - `/etc/proteobench-autopilot/env` contains `ANTHROPIC_API_KEY=...` and nothing else.
   - `/etc/proteobench-autopilot/github_token` holds the fine-grained token.
   - Both files: `chmod 600`, owned by `pbauto`.
5. **Settings.** Copy `autopilot.example.yaml` to `/etc/proteobench-autopilot/autopilot.yaml` and fill in the paths.
6. **Dry look.**
   ```bash
   python autopilot/orchestrator.py --config /etc/proteobench-autopilot/autopilot.yaml plan
   ```
   This lists the runnable suggestions with their keys, marks those that need a new version, and counts what was skipped and why. No agents are started.
7. **One job, watched.**
   ```bash
   python autopilot/orchestrator.py --config ... run-one <key>
   ```
   Read `jobs/*/transcript.jsonl` and `REPORT.md`. Set `maintenance.enabled: false` until you're happy with run jobs.
8. **Unattended.** Copy `deploy/*.service` and `*.timer` to `/etc/systemd/system/`, then `systemctl enable --now proteobench-autopilot.timer`. Use `status` to see the ledger.

## Reviewing results

Each `jobs/<...>/REPORT.md` says:
- what was run and which value was chosen and why;
- the result compared with earlier submissions of the same tool;
- which files to upload.

`check_N.json` holds the full local check. Uploading is the normal web-app flow: Upload New Results, then Submit New Results.

Statuses in the ledger:
- `done_ok`: ran, and the check passed.
- `done_flagged`: ran, but something needs a human look.
- `failed`
- `not_runnable`: e.g. the parameter has no ProteoRunners key and no known flag.
- `blocked_version`: retried automatically once the version exists.

## Not covered yet

- **Tools:** ProteoRunners has no runner for commercial tools (Spectronaut, PEAKS, MSAID, Proteome Discoverer) or for the de novo tools, so those suggestions are skipped.
- **Modules:** there is no ProteoRunners dataset yet for `quant_lfq_DIA_ion_ZenoTOF`, the peptidoform modules or de novo.
- **New DIA-NN versions** need a recipe in bigbio/quantms-containers. Without one, the maintenance agent reports what is missing instead of guessing.
- `check_version_entry` proves the entry is wired up correctly (image, paths, preflight, command), not that a search works. The first real job on that version is what tests that, and its report says so.
- **Running jobs in parallel:** jobs run one after another. MaxQuant writes `combined/` next to the raw files, so two MaxQuant jobs on the same dataset must never run at the same time.
