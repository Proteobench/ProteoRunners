"""Build the one-job ProteoRunners config.yaml an agent runs.

Each job gets its own folder with its own config: one tool, one version entry, one
dataset, with the agent's overrides written straight into search_params (and
extra_args on the version entry). Because the config is private to the job, no
sweep section is needed and MaxQuant works the same as every other tool.
"""

from __future__ import annotations

import copy
import subprocess
import sys
from pathlib import Path

import yaml

RUNNERS_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RUNNERS_ROOT))

# Keys the agent may set. Anything else (paths, images, threads) stays as the base config has it.
ALLOWED_OVERRIDES = {
    "enzyme", "missed_cleavages", "min_peptide_length", "max_peptide_length",
    "precursor_mass_tolerance_ppm", "fragment_mass_tolerance_ppm", "min_charge", "max_charge",
    "precursor_mz_range", "fragment_mz_range", "fixed_mods", "variable_mods", "max_mods_per_peptide",
    "fdr_psm", "fdr_peptide", "fdr_protein", "match_between_runs", "normalize",
}


def load_yaml(path: Path) -> dict:
    with open(path) as f:
        return yaml.safe_load(f) or {}


def merged_versions(base_cfg: dict, overlay: dict, runner: str) -> list[dict]:
    """Version entries of a tool: the base config's plus those the fixer added locally."""
    versions = list(((base_cfg.get("tools") or {}).get(runner) or {}).get("versions") or [])
    known = {str(v.get("id")) for v in versions}
    for v in ((overlay or {}).get("versions") or {}).get(runner, []):
        if str(v.get("id")) not in known:
            versions.append(v)
    return versions


def merged_datasets(base_cfg: dict, overlay: dict) -> dict:
    """Datasets: the base config's, with the fixer's local entries on top.

    The fixer only registers a dataset when the base config has no usable entry for it,
    so an overlay entry always wins.
    """
    datasets = copy.deepcopy(base_cfg.get("datasets") or {})
    datasets.update(copy.deepcopy((overlay or {}).get("datasets") or {}))
    return datasets


def dataset_problem(base_cfg: dict, overlay: dict, dataset: str) -> str | None:
    """Why a dataset can't be used as configured, or None when it can."""
    entry = merged_datasets(base_cfg, overlay).get(dataset)
    if not entry:
        return f"dataset {dataset} is not configured"
    path, fasta = Path(str(entry.get("path", ""))), Path(str(entry.get("fasta", "")))
    if "CHANGE_ME" in str(path):
        return f"dataset {dataset}: path is still CHANGE_ME"
    try:  # in a child process: a stalled network mount must not hang the caller
        probe = subprocess.run(["sh", "-c", 'test -d "$1" && test -n "$(ls -A "$1" | head -1)"', "_", str(path)],
                               capture_output=True, timeout=20)
        ok = probe.returncode == 0
    except subprocess.TimeoutExpired:
        return f"dataset {dataset}: folder {path} does not respond (network mount dropped?)"
    if not ok:
        return f"dataset {dataset}: folder {path} is missing or empty"
    if "CHANGE_ME" in str(fasta) or not fasta.is_file():
        return f"dataset {dataset}: FASTA {fasta} is missing"
    return None


def build_job_config(
    base_cfg: dict,
    overlay: dict,
    runner: str,
    dataset: str,
    version_id: str,
    overrides: dict,
    extra_args: str | list | None,
    output_dir: Path,
    threads: int | None = None,
) -> tuple[dict, list[str]]:
    """Return (config, errors). Errors are agent-facing and say what to fix."""
    errors = []
    bad = sorted(set(overrides) - ALLOWED_OVERRIDES)
    if bad:
        errors.append(f"these keys cannot be overridden: {bad}. Allowed: {sorted(ALLOWED_OVERRIDES)}")
    versions = merged_versions(base_cfg, overlay, runner)
    ver = next((v for v in versions if str(v.get("id")) == str(version_id)), None)
    if ver is None:
        errors.append(f"version {version_id!r} is not configured for {runner}; known: {[str(v.get('id')) for v in versions]}")
    datasets = merged_datasets(base_cfg, overlay)
    if dataset not in datasets:
        errors.append(f"dataset {dataset!r} is not configured (neither in your config.yaml nor added by the fixer)")
    if errors:
        return {}, errors

    tool_cfg = copy.deepcopy((base_cfg.get("tools") or {}).get(runner) or {})
    tool_cfg.pop("sweep", None)
    ver = copy.deepcopy(ver)
    ver["enabled"] = True
    if extra_args:
        ver["extra_args"] = extra_args
    tool_cfg["versions"] = [ver]
    tool_cfg["datasets"] = [dataset]

    search_params = copy.deepcopy(base_cfg.get("search_params") or {})
    search_params.update(overrides)

    glob = copy.deepcopy(base_cfg.get("global") or {})
    glob.update({"output_dir": str(output_dir), "max_parallel_jobs": 1, "overwrite": True})
    if threads:
        glob["threads_per_job"] = threads

    cfg = {
        "global": glob,
        "search_params": search_params,
        "datasets": {dataset: copy.deepcopy(datasets[dataset])},
        "tools": {runner: tool_cfg},
    }
    return cfg, []


def validate(cfg: dict, config_path: Path) -> list[str]:
    """ProteoRunners' own checks (paths, FASTA, images, extra_args syntax)."""
    from config_validator import validate_config

    return validate_config(cfg, config_path)


def dry_run_command(cfg: dict, runner: str, dataset: str) -> str:
    """The exact docker command the job would run, without running it."""
    import shlex

    from runners import RUNNER_MAP

    tool_cfg = cfg["tools"][runner]
    r = RUNNER_MAP[runner](
        tool_cfg=tool_cfg,
        dataset_name=dataset,
        dataset_cfg=cfg["datasets"][dataset],
        version_cfg=tool_cfg["versions"][0],
        global_cfg=cfg["global"],
        search_params=cfg["search_params"],
    )
    if not r.is_compatible():
        return f"(not compatible: {runner} {tool_cfg['versions'][0]['id']} cannot run {r.acquisition} data)"
    # Same as run_proteobench.py --dry-run: build_command may write a tool config file
    # (Sage) into the output folder, which the agent can then read.
    try:
        files = r.get_input_files()
        fasta = Path(cfg["datasets"][dataset]["fasta"])
        cmd = list(r.build_command(files, fasta, r.make_output_dir())) + r.extra_args()
        return shlex.join(str(c) for c in cmd)
    except Exception as e:  # noqa: BLE001 - surfaced to the agent as text
        return f"(could not build the command: {e})"
