# ProteoBench autopilot

Runs the submissions ProteoBench's recommender suggests, using ProteoRunners, on your own server and without supervision. When a job is blocked by local setup (the dataset isn't configured, the requested tool version isn't set up), a fixer agent repairs it and the job continues. **It never submits anything to ProteoBench.** Each finished job leaves a review folder, and a person decides whether to upload it.

```
 nightly timer
     │
     ▼
 1. plan       pb_helper.py plan  (ProteoBench env)   recommender + the newest same-tool submission per suggestion
 2. map        mapping.py                             module→dataset, tool→runner, parameter→search_params; drop what can't run
 3. fix        fixer agent (when setup is missing)    find dataset on data roots or download → prepare FASTA → add tool version → local_setup.yaml
 4. run        run agent  ⇄  orchestrator             agent writes config → orchestrator runs docker → local check → agent fixes, asks the fixer, or finishes
 5. review     jobs/<date>_<key>_<module>_<runner>/   REPORT.md, config.yaml, results/, check_N.json, transcript.jsonl
 6. PR         PR agent (git worktree, maintenance.open_prs)   fix ProteoRunners bugs the agents reported, add versions → tests → PR
```

## Who does what

| Step | Done by | Why |
|---|---|---|
| Fetch suggestions, map them, gate, schedule, budget | Plain Python | Deterministic. No reason to spend tokens or risk mistakes here |
| Pick concrete values ("higher" → 15 ppm), translate a baseline, read logs, fix a failing config, write the report | **Run agent** | The suggestion leaves these choices open. Tool errors need reading, not pattern matching |
| Start the docker run | Orchestrator | A run takes hours. The agent's session ends, and it is resumed with the result, so no tokens are spent while it waits |
| Check the result | `pb_helper.py check` (ProteoBench's own `load_params_file` + `benchmarking`, token=None) | The same code path the upload tab uses. It also confirms the requested change shows up in the parsed parameters, and compares precursor count and median abs(epsilon) with earlier runs of the same tool |
| Make a blocked job runnable: locate or download the dataset, prepare the FASTA, find and verify the image for a version | **Fixer agent** | Data layouts and image tags vary; matching files to a module and checking an image's real version needs judgment |
| Fix a bug in ProteoRunners itself that an agent ran into, or contribute a version back | **PR agent** (`maintenance.open_prs`) | Agents report bugs with evidence (`report_runners_bug`) and work around them locally; the PR agent reads the code, makes the smallest fix, adds a test, and opens a PR once the tests pass |

### Local setup
The fixer writes to `<state_dir>/local_setup.yaml`, which jobs layer over your ProteoRunners `config.yaml`; your `config.yaml` is never edited. To make a fix permanent for manual runs too, copy the entry over. Delete an entry to undo it.

## Safety model

Every agent runs with `permission_mode="dontAsk"` and `setting_sources=[]`: any action that isn't explicitly allowed is denied, and settings or CLAUDE.md files on the host are ignored.

**Run agent**: no shell, no file writes, no web.
- It reads files inside its own job folder (that needs no approval).
- Everything else goes through 5 tools: `get_brief`, `preview_config`, `submit_config`, `request_fix`, `finish`.
- `submit_config` accepts only search parameters from an allowlist, an `extra_args` string and a version id that is already configured. Paths, images and threads always come from your config.
- ProteoRunners' own validator runs before anything is queued.

**Fixer agent**: no shell and no file writes of its own; WebFetch only on github.com, hub.docker.com, quay.io and pypi.org (to find image tags).
- Every path it names must lie under `fixer.data_roots` (searched, never written) or `fixer.data_dir` (where FASTAs are prepared and downloads go).
- `register_dataset` checks the folder holds MS files and the FASTA starts with `>`; `register_version` runs ProteoRunners' validation and preflight on the job's dataset before anything is recorded.
- Downloads only when `fixer.allow_downloads: true`, and only from ProteoRunners' dataset catalog.
- A fix that failed is not retried until the cooldown has passed.

Both the fixer and the PR agent go through the same mediated Docker tools:
- `pull_image` only pulls from per-tool repositories listed in `IMAGE_ALLOWLIST`.
- `run_in_image` runs a command with `--network none --read-only --cap-drop ALL`, 2 CPUs, 2 GB and a 120 s limit, again only for allowlisted images.

**PR agent** (`maintenance.open_prs`): may also edit files inside its git worktree (`Edit(/**)`).
- Bug fixes: `open_pull_request` is refused unless `run_tests` (pytest, plus nf-test when installed) passed on exactly the changes being proposed.
- Versions: `open_pull_request` is refused until `check_version_entry` has passed.
- With PRs off, bug reports are still recorded: `status` and each cycle summary list them, and `pr [KEY]` runs one on demand.
- `open_pull_request` is also refused if the change touches anything outside `PR_PATH_ALLOWLIST` (template, README, the Nextflow scripts, runners/, nextflow/, the validator, tests/). The point is to keep the agent out of `.github/`: a branch in the main repository runs CI with the repository's secrets.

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
- Jobs per cycle, fixer calls per job, PR tasks per cycle, and a cooldown before the same suggestion or failed fix is tried again.

**Remaining trust:** the orchestrator user is in the `docker` group, which is root-equivalent on that host. Only the orchestrator's code issues docker commands, never agent text passed through, but run it on a host or VM you'd be fine giving to that user.

## Setup

1. **ProteoRunners working by hand.** Clone this repo (with `autopilot/`) to e.g. `/srv/proteobench/ProteoRunners`. Run `nextflow run proteobench.nf --setup` once and get a `config.yaml` with the tools you want enabled and their datasets downloaded. Run one job by hand. The autopilot copies from this config per job and never edits it.
2. **Two Python environments.**
   - `venvs/proteobench`: `pip install -e /path/to/ProteoBench` from a checkout that includes the recommender (PR #1193).
   - `venvs/autopilot`: `pip install pyyaml claude-agent-sdk pytest`. Also needs `git`, `gh`, `docker`, and `nextflow` (for DIA-NN image builds).
3. **A dedicated user** `pbauto` in the `docker` group. Make `/srv/proteobench` writable by it.
4. **Secrets.**
   - `/etc/proteobench-autopilot/env` contains `CLAUDE_CODE_OAUTH_TOKEN=...` (from `claude setup-token`, uses your Claude subscription) or `ANTHROPIC_API_KEY=...`, and nothing else.
   - Only for optional PRs: `/etc/proteobench-autopilot/github_token` holds the fine-grained token.
   - Both files: `chmod 600`, owned by `pbauto`.
5. **Settings.** Copy `autopilot.example.yaml` to `/etc/proteobench-autopilot/autopilot.yaml` and fill in the paths. Set `fixer.data_roots` to where your ProteoBench data lives.
6. **Dry look.**
   ```bash
   python autopilot/orchestrator.py --config /etc/proteobench-autopilot/autopilot.yaml plan
   ```
   This lists the runnable suggestions with their keys, marks those where the fixer will first set up a dataset or version, and counts what was skipped and why. No agents are started.
7. **One job, watched.**
   ```bash
   python autopilot/orchestrator.py --config ... run-one <key>
   ```
   Read `jobs/*/transcript.jsonl` and `REPORT.md`, and `fixes/*/REPORT.md` if the fixer ran.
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
- `blocked`: the fixer couldn't make the setup work; its report says what is missing. Retried after the cooldown.

## Not covered yet

- **Tools:** ProteoRunners has no runner for commercial tools (Spectronaut, PEAKS, MSAID, Proteome Discoverer) or for the de novo tools, so those suggestions are skipped.
- **Modules:** there is no ProteoRunners dataset yet for `quant_lfq_DIA_ion_ZenoTOF`, the peptidoform modules or de novo.
- **New DIA-NN versions** need a recipe in bigbio/quantms-containers. Without one, the fixer reports what is missing instead of guessing.
- `register_version` proves the entry is wired up correctly (image, paths, preflight, command), not that a search works. The first real job on that version is what tests that.
- **Running jobs in parallel:** jobs run one after another. MaxQuant writes `combined/` next to the raw files, so two MaxQuant jobs on the same dataset must never run at the same time.
