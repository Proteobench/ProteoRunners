"""Tools for the fixer agent, which repairs local setup so a blocked job can run.

Typical problems: a dataset isn't configured, or its folder or FASTA is missing; the
tool version a suggestion asks for isn't configured; the image isn't pulled. Fixes go
into local_setup.yaml (overlay.py), never into your config.yaml or the ProteoRunners repo.

No shell. Every filesystem path the agent names must lie under one of the configured
data roots or the autopilot's own data folder. Docker only touches images from
IMAGE_ALLOWLIST, and containers started for inspection have no network and no mounts.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import re
import shlex
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from claude_agent_sdk import create_sdk_mcp_server, tool

from mapping import DATASET_FASTA
from overlay import LocalSetup

SERVER = "fix"
RUNNERS_ROOT = Path(__file__).resolve().parent.parent
CATALOG = RUNNERS_ROOT / "nextflow" / "datasets_catalog.yaml"

MS_SUFFIXES = {".raw", ".mzml", ".wiff", ".wiff2", ".mgf"}
FASTA_HINTS = (".fasta", ".fa", ".fasta.gz", ".fasta.zip", ".zip")
ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar", ".zip")

# Image repositories each runner may use (prefix match on the image reference without tag).
IMAGE_ALLOWLIST = {
    "diann": ("diann", "biocontainers/diann", "ghcr.io/bigbio/diann"),
    "alphadia": ("mannlabs/alphadia",),
    "sage": ("ghcr.io/lazear/sage",),
    "maxquant": ("quay.io/medbioinf/maxquant",),
    "fragpipe": ("fcyucn/fragpipe",),
    "metamorpheus": ("smithchemwisc/metamorpheus",),
}
_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]*(:[A-Za-z0-9._-]+)?$")


@dataclass
class FixContext:
    problems: list[dict]  # [{kind: dataset|version|other, dataset, runner, version, details}]
    runner: str
    dataset: str
    base_cfg: dict
    setup: LocalSetup
    data_roots: list[Path]
    data_dir: Path  # writable: downloads, prepared FASTAs
    allow_downloads: bool
    workdir: Path
    outcome: dict | None = None
    fixed: list = field(default_factory=list)
    bug_reports: list = field(default_factory=list)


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
    return proc.returncode, out.decode(errors="replace")[-6000:]


def _clean_env() -> dict:
    """Environment for subprocesses: no tokens, no keys."""
    drop = ("TOKEN", "KEY", "SECRET", "PASSWORD")
    return {k: v for k, v in os.environ.items() if not any(d in k.upper() for d in drop)}


def image_allowed(runner: str, image: str) -> bool:
    if not _IMAGE_RE.match(image):
        return False
    last = image.split("/")[-1]
    repo = image.rsplit(":", 1)[0] if ":" in last else image
    return repo in IMAGE_ALLOWLIST.get(runner, ())


class DownloadError(Exception):
    pass


def download_and_unpack(url: str, dest: Path, margin: float = 2.2) -> dict:
    """Stream `url` to dest/<archive>, check free space first (archive + unpacked ~ `margin` x size),
    unpack .tar.gz/.tar/.zip safely into dest, delete the archive. Returns what landed where."""
    import tarfile
    import urllib.request

    dest.mkdir(parents=True, exist_ok=True)
    name = url.rstrip("/").split("/")[-1] or "download"
    archive = dest / name
    req = urllib.request.Request(url, headers={"User-Agent": "proteobench-autopilot"})
    with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - URL comes from the ProteoRunners catalog
        size = int(resp.headers.get("Content-Length") or 0)
        free = shutil.disk_usage(dest).free
        if size and size * margin > free:
            raise DownloadError(f"not enough disk space: archive {size / 1e9:.1f} GB needs about "
                                f"{size * margin / 1e9:.1f} GB with unpacking, {free / 1e9:.1f} GB free in {dest}")
        with open(archive, "wb") as f:
            shutil.copyfileobj(resp, f, length=8 * 1024 * 1024)

    root = dest.resolve()

    def _safe(target: Path) -> bool:
        t = target.resolve()
        return t == root or root in t.parents

    low = name.lower()
    try:
        if low.endswith((".tar.gz", ".tgz", ".tar")):
            with tarfile.open(archive) as tar:
                for m in tar.getmembers():
                    if not (m.isfile() or m.isdir()) or not _safe(dest / m.name):
                        raise DownloadError(f"refusing unsafe archive entry {m.name!r}")
                tar.extractall(dest)  # entries checked above: only files/dirs inside dest
        elif low.endswith(".zip"):
            with zipfile.ZipFile(archive) as z:
                for m in z.namelist():
                    if not _safe(dest / m):
                        raise DownloadError(f"refusing unsafe archive entry {m!r}")
                z.extractall(dest)
        else:
            return {"downloaded": str(archive), "gb": round(archive.stat().st_size / 1e9, 2), "unpacked": False}
    except (tarfile.TarError, zipfile.BadZipFile) as e:
        raise DownloadError(f"could not unpack {name}: {e}") from e
    gb = archive.stat().st_size / 1e9
    archive.unlink()
    folders = sorted({str(p.parent) for p in dest.rglob("*") if p.suffix.lower() in MS_SUFFIXES or
                      (p.is_dir() and p.suffix.lower() == ".d")})
    fastas = sorted(str(p) for p in dest.rglob("*") if p.is_file() and
                    p.name.lower().endswith((".fasta", ".fa", ".fasta.gz", ".zip", ".txt")) and "fasta" in p.name.lower())
    return {"downloaded_gb": round(gb, 2), "unpacked_into": str(dest), "ms_folders": folders, "fasta_candidates": fastas}


def catalog() -> dict:
    return (yaml.safe_load(CATALOG.read_text()) if CATALOG.exists() else None) or {}


def build_tools(ctx: FixContext) -> list:
    # os.path.abspath, not Path.resolve(): resolving touches the filesystem, and a stalled network
    # mount would hang the orchestrator here before any agent starts.
    allowed_roots = [Path(os.path.abspath(r)) for r in ctx.data_roots] + [Path(os.path.abspath(ctx.data_dir))]

    def _inside(p: str | Path) -> Path | None:
        path = Path(p).expanduser().resolve()
        return path if any(path == r or r in path.parents for r in allowed_roots) else None

    # ------------------------------------------------------------------ look
    @tool("get_task", "The problems blocking the job, the catalog entry for the dataset, what is configured "
          "now, and where you may look for or put data.", {})
    async def get_task(_args):
        from jobconfig import merged_datasets, merged_versions

        overlay = ctx.setup.load()
        return _text({
            "problems": ctx.problems,
            "runner": ctx.runner,
            "dataset": ctx.dataset,
            "catalog_entry": catalog().get(ctx.dataset),
            "current_dataset_entry": merged_datasets(ctx.base_cfg, overlay).get(ctx.dataset),
            "configured_versions": [{k: v for k, v in e.items() if k in {"id", "image", "enabled"}}
                                    for e in merged_versions(ctx.base_cfg, overlay, ctx.runner)],
            "data_roots": [str(r) for r in ctx.data_roots],
            "data_dir": str(ctx.data_dir),
            "downloads_allowed": ctx.allow_downloads,
            "image_repositories_allowed": IMAGE_ALLOWLIST.get(ctx.runner),
        })

    @tool("scan_data_roots", "Find folders under the data roots that contain MS files (.raw, .mzML, .d, .wiff), "
          "and FASTA files or archives. Depth-limited (default 5); can take a minute on a network mount.",
          {"type": "object", "properties": {"max_depth": {"type": "integer"}}})
    async def scan_data_roots(args):
        depth = max(1, min(int(args.get("max_depth") or 5), 8))

        def walk():
            ms_dirs, fastas, archives = [], [], []
            for root in ctx.data_roots:
                root = Path(os.path.abspath(root))
                base_depth = len(root.parts)
                for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                    here = Path(dirpath)
                    if len(here.parts) - base_depth >= depth:
                        dirnames[:] = []
                    bruker = [d for d in dirnames if d.lower().endswith(".d")]
                    ms = [f for f in filenames if Path(f).suffix.lower() in MS_SUFFIXES]
                    if ms or bruker:
                        size = sum((here / f).stat().st_size for f in ms[:500]) if ms else 0
                        ms_dirs.append({"path": str(here), "files": len(ms) + len(bruker),
                                        "example": (ms or bruker)[0], "gb": round(size / 1e9, 1)})
                    dirnames[:] = [d for d in dirnames if not d.lower().endswith(".d") and not d.startswith(".")]
                    for f in filenames:
                        low = f.lower()
                        if low.endswith((".fasta", ".fa", ".fasta.gz")) or \
                                ("fasta" in low and low.endswith((".zip", ".txt"))):
                            fastas.append(str(here / f))
                        elif low.endswith(ARCHIVE_SUFFIXES):
                            archives.append(str(here / f))
            return {"ms_folders": ms_dirs[:200], "fasta_files": fastas[:200], "archives": archives[:200]}

        try:
            result = await asyncio.wait_for(asyncio.to_thread(walk), timeout=600)
        except asyncio.TimeoutError:
            return _error("scan took longer than 10 minutes; use list_dir on a narrower path")
        return _text(result)

    @tool("list_dir", "List a folder under the data roots or data_dir: names, sizes, kinds (first 300 entries).",
          {"path": str})
    async def list_dir(args):
        path = _inside(args["path"])
        if path is None or not path.is_dir():
            return _error("not a folder under the data roots or data_dir")
        entries = []
        for p in sorted(path.iterdir())[:300]:
            try:
                entries.append({"name": p.name, "dir": p.is_dir(), "mb": None if p.is_dir() else round(p.stat().st_size / 1e6, 1)})
            except OSError as e:
                entries.append({"name": p.name, "error": str(e)})
        return _text(entries)

    # ------------------------------------------------------------------ datasets
    @tool("prepare_fasta", "Make a writable copy of a FASTA under data_dir/fasta/<dataset>/: from a .fasta/.fa, "
          ".fasta.gz, a FASTA shipped as .txt, or a .zip containing one. Tools write decoys next to the FASTA, so always use the copy.",
          {"source": str})
    async def prepare_fasta(args):
        src = _inside(args["source"])
        if src is None or not src.is_file():
            return _error("source must be a file under the data roots or data_dir")
        dest_dir = ctx.data_dir / "fasta" / ctx.dataset
        dest_dir.mkdir(parents=True, exist_ok=True)
        name = src.name.lower()
        try:
            if name.endswith(".zip"):
                with zipfile.ZipFile(src) as z:
                    members = [m for m in z.namelist() if m.lower().endswith((".fasta", ".fa")) and not m.endswith("/")]
                    if not members:
                        return _error(f"no .fasta inside {src.name}: {z.namelist()[:20]}")
                    out = []
                    for m in members:
                        target = dest_dir / Path(m).name
                        with z.open(m) as fin, open(target, "wb") as fout:
                            shutil.copyfileobj(fin, fout)
                        out.append(str(target))
            elif name.endswith(".gz"):
                target = dest_dir / src.name[:-3]
                with gzip.open(src, "rb") as fin, open(target, "wb") as fout:
                    shutil.copyfileobj(fin, fout)
                out = [str(target)]
            else:
                # ProteoBench ships some FASTAs as .txt (e.g. the entrapment one); tools expect .fasta.
                stem = src.name[:-4] if name.endswith(".txt") else src.name
                target = dest_dir / (stem if stem.lower().endswith((".fasta", ".fa")) else stem + ".fasta")
                shutil.copyfile(src, target)
                out = [str(target)]
        except (OSError, zipfile.BadZipFile) as e:
            return _error(f"could not prepare {src}: {e}")
        return _text({"fasta_files": out, "note": "If there are several (e.g. a decoy), register the target FASTA."})

    @tool("download_dataset", "Download the dataset's archive from the ProteoBench server (the URL in ProteoRunners' "
          "catalog) into data_dir/datasets/<dataset>/ and unpack it. Checks free disk space first. Can be tens of GB "
          "and take hours. Only when the data is not on the data roots. Afterwards: list_dir, prepare_fasta, "
          "register_dataset.", {})
    async def download_dataset(_args):
        if not ctx.allow_downloads:
            return _error("downloads are switched off (fixer.allow_downloads: false)")
        url = (catalog().get(ctx.dataset) or {}).get("url")
        if not url:
            return _error(f"{ctx.dataset} has no download URL in ProteoRunners' catalog")
        dest = ctx.data_dir / "datasets" / ctx.dataset
        try:
            result = await asyncio.wait_for(asyncio.to_thread(download_and_unpack, url, dest), timeout=12 * 3600)
        except asyncio.TimeoutError:
            return _error("download did not finish within 12 hours")
        except DownloadError as e:
            return _error(str(e))
        return _text(result)

    @tool("register_dataset", "Add the dataset to local setup so jobs can use it. path: the folder that directly "
          "contains the MS files. fasta: a prepared FASTA (from prepare_fasta, or download_dataset's entry). "
          "acquisition/format/instrument default to the catalog entry.",
          {"type": "object",
           "properties": {"path": {"type": "string"}, "fasta": {"type": "string"},
                          "acquisition": {"type": "string", "enum": ["DDA", "DIA"]},
                          "format": {"type": "string", "enum": ["raw", "mzml", "d", "mgf", "wiff"]},
                          "instrument": {"type": "string"}},
           "required": ["path", "fasta"]})
    async def register_dataset(args):
        path, fasta = _inside(args["path"]), _inside(args["fasta"])
        if path is None or not path.is_dir():
            return _error("path must be a folder under the data roots or data_dir")
        if fasta is None or not fasta.is_file():
            return _error("fasta must be a file under the data roots or data_dir (use prepare_fasta)")
        with open(fasta, "rb") as f:
            if not f.read(1) == b">":
                return _error(f"{fasta.name} does not start with '>', so it is not a FASTA")
        expected = DATASET_FASTA.get(ctx.dataset)
        if expected and fasta.name.split(".")[0] != expected:
            return _error(f"{fasta.name} is not this dataset's FASTA: its ProteoBench module prescribes {expected} "
                          f"(https://proteobench.cubimed.rub.de/fasta/{expected}.zip). Never substitute a variant. "
                          "Find that file on the data roots or in the dataset archive; if it is not there, "
                          "leave the dataset problem unfixed and say so.")
        cat = catalog().get(ctx.dataset) or {}
        fmt = (args.get("format") or cat.get("format") or "raw").lower()
        suffix = {"raw": ".raw", "mzml": ".mzml", "d": ".d", "mgf": ".mgf", "wiff": ".wiff"}.get(fmt, "." + fmt)
        # Count what a job will actually use: only files of the dataset's format (see BaseRunner.get_input_files).
        n_ms = sum(1 for p in path.iterdir() if p.suffix.lower() == suffix)
        if n_ms == 0:
            return _error(f"no {suffix} files directly inside {path} (format {fmt})")
        entry = {
            "path": str(path),
            "fasta": str(fasta),
            "acquisition": args.get("acquisition") or cat.get("acquisition"),
            "format": args.get("format") or cat.get("format"),
            "instrument": args.get("instrument") or cat.get("instrument"),
        }
        missing = [k for k, v in entry.items() if not v]
        if missing:
            return _error(f"give {missing}: there is no catalog entry to take them from")
        ctx.setup.add_dataset(ctx.dataset, entry)
        ctx.fixed.append({"dataset": ctx.dataset, **entry})
        return _text({"registered": entry, "ms_files": n_ms})

    # ------------------------------------------------------------------ versions and images
    @tool("pull_image", "docker pull an image from this runner's allowed repositories.", {"image": str})
    async def pull_image(args):
        image = args["image"]
        if not image_allowed(ctx.runner, image):
            return _error(f"{image} is not in the allowed repositories {IMAGE_ALLOWLIST.get(ctx.runner)}")
        # A missing or private tag makes `docker pull` hang (seen: an hour on ghcr.io/bigbio/diann:2.6.1);
        # the manifest lookup fails in seconds.
        code, out = await _run(["docker", "manifest", "inspect", image], timeout=120, env=_clean_env())
        if code != 0:
            return _error(f"{image} is not in its registry (or not public), so it was not pulled: {out[-500:]}")
        code, out = await _run(["docker", "pull", image], timeout=3600, env=_clean_env())
        return _text(f"exit {code}\n{out}") if code == 0 else _error(f"exit {code}\n{out}")

    @tool("build_diann_image", "Build a DIA-NN 2.x image with ProteoRunners' setup (bigbio/quantms-containers "
          "recipes). Fails if no recipe exists for that version.", {"version": str})
    async def build_diann_image(args):
        if ctx.runner != "diann":
            return _error("only for DIA-NN")
        v = args["version"]
        if not re.fullmatch(r"\d+(\.\d+){1,3}", v):
            return _error("version must look like 2.5.1")
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.yaml"
            cmd = ["nextflow", "run", str(RUNNERS_ROOT / "setup.nf"), "--non_interactive", "--config", str(cfg),
                   "--setup_tools", "diann", "--build_diann_v2", "--diann_version", v, "--skip_datasets"]
            code, out = await _run(cmd, timeout=3600, cwd=Path(tmp), env={**_clean_env(), "NXF_SYNTAX_PARSER": "v1"})
            entry = None
            if cfg.exists():
                versions = (((yaml.safe_load(cfg.read_text()) or {}).get("tools") or {}).get("diann") or {}).get("versions") or []
                entry = next((e for e in versions if str(e.get("id")) == v), None)
        result = {"exit": code, "log_tail": out[-3000:], "version_entry": entry}
        return _text(result) if code == 0 and entry else _error(json.dumps(result, indent=2))

    @tool("run_in_image", "Run a short command inside an allowed image (find the binary, print its version). "
          "No network, no mounts, read-only, 2 CPUs, 2 GB, 120 s.", {"image": str, "command": str})
    async def run_in_image(args):
        image = args["image"]
        if not image_allowed(ctx.runner, image):
            return _error(f"{image} is not in the allowed repositories")
        argv = shlex.split(args["command"])
        if not argv:
            return _error("empty command")
        cmd = ["docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--cpus", "2", "--memory", "2g",
               "--pids-limit", "256", "--entrypoint", argv[0], image, *argv[1:]]
        code, out = await _run(cmd, timeout=120, env=_clean_env())
        return _text(f"exit {code}\n{out}")

    @tool("register_version", "Check a tool version entry the way a job would use it (config validation, image "
          "present, preflight on this job's dataset, the command it would run) and, if it passes, add it to local "
          "setup. Entry as YAML, e.g. 'id: \"2.7.0\"\\nimage: mannlabs/alphadia:2.7.0'.",
          {"version_entry_yaml": str})
    async def register_version(args):
        from jobconfig import build_job_config, dataset_problem, dry_run_command, validate

        try:
            entry = yaml.safe_load(args["version_entry_yaml"])
            assert isinstance(entry, dict) and entry.get("id") and entry.get("image")
        except Exception:  # noqa: BLE001
            return _error("version_entry_yaml must be a YAML mapping with at least id and image")
        entry = {k: v for k, v in entry.items() if k != "enabled"}
        entry["id"] = str(entry["id"])
        if not image_allowed(ctx.runner, str(entry["image"])):
            return _error("image not in the allowed repositories")
        overlay = ctx.setup.load()
        overlay["versions"][ctx.runner] = [e for e in overlay["versions"].get(ctx.runner, []) if str(e.get("id")) != entry["id"]]
        overlay["versions"][ctx.runner].append({**entry, "enabled": True})
        if dataset_problem(ctx.base_cfg, overlay, ctx.dataset):
            return _error(f"fix the dataset first ({dataset_problem(ctx.base_cfg, overlay, ctx.dataset)}); "
                          "the version is checked against it")
        with tempfile.TemporaryDirectory() as tmp:
            cfg, errors = build_job_config(ctx.base_cfg, overlay, ctx.runner, ctx.dataset, entry["id"], {}, None,
                                           Path(tmp) / "results")
            if not errors:
                path = Path(tmp) / "config.yaml"
                path.write_text(yaml.safe_dump(cfg))
                errors = validate(cfg, path)
            if errors:
                return _error("Problems:\n- " + "\n- ".join(errors))
            from runners import RUNNER_MAP

            tcfg = cfg["tools"][ctx.runner]
            r = RUNNER_MAP[ctx.runner](tool_cfg=tcfg, dataset_name=ctx.dataset, dataset_cfg=cfg["datasets"][ctx.dataset],
                                       version_cfg=tcfg["versions"][0], global_cfg=cfg["global"],
                                       search_params=cfg["search_params"])
            if not r.is_compatible():
                return _error(f"{ctx.runner} {entry['id']} cannot run {r.acquisition} data")
            pre = r.preflight_check()
            if pre:
                return _error("Preflight failed:\n- " + "\n- ".join(pre))
            command = dry_run_command(cfg, ctx.runner, ctx.dataset)
        ctx.setup.add_version(ctx.runner, entry)
        ctx.fixed.append({"version": entry})
        return _text({"registered": entry, "command": command})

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

    @tool("finish", "End the fix. status: fixed (every problem solved), partly_fixed, cannot_fix. report: markdown "
          "saying what you found, what you changed in local setup, and what is still missing and why.",
          {"type": "object",
           "properties": {"status": {"type": "string", "enum": ["fixed", "partly_fixed", "cannot_fix"]},
                          "report": {"type": "string"}},
           "required": ["status", "report"]})
    async def finish(args):
        ctx.outcome = {"status": args["status"], "report": args["report"]}
        (ctx.workdir / "REPORT.md").write_text(args["report"])
        return _text("Recorded. End your turn.")

    return [get_task, scan_data_roots, list_dir, prepare_fasta, download_dataset, register_dataset,
            pull_image, build_diann_image, run_in_image, register_version, report_runners_bug, finish]


def build_server(ctx: FixContext):
    return create_sdk_mcp_server(name=SERVER, version="1.0.0", tools=build_tools(ctx))
