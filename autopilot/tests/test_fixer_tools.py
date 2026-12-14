"""The fixer agent's tools on a fake data root in the original ProteoBench archive layout."""

import asyncio
import json
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from fixer_tools import FixContext, build_tools  # noqa: E402
from jobconfig import dataset_problem, merged_versions  # noqa: E402
from overlay import LocalSetup  # noqa: E402

RUNNERS_ROOT = HERE.parent.parent
RAWS = ["LFQ_Astral_DIA_15min_50ng_Condition_A_REP1", "LFQ_Astral_DIA_15min_50ng_Condition_B_REP1"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    import config_validator

    import runners.base

    monkeypatch.setattr(config_validator, "_docker_image_present", lambda image: True)
    monkeypatch.setattr(runners.base, "docker_image_present", lambda image: True)
    root = tmp_path / "thestral"
    ds = root / "ProteoBench" / "DIA_Astral"
    (ds / "raws" / "DIA").mkdir(parents=True)
    for r in RAWS:
        (ds / "raws" / "DIA" / f"{r}.raw").write_bytes(b"x" * 10)
    (ds / "fasta").mkdir()
    with zipfile.ZipFile(ds / "fasta" / "ProteoBenchFASTA_HYE.zip", "w") as z:
        z.writestr("ProteoBenchFASTA_MixedSpecies_HYE.fasta", ">sp|P1|A_HUMAN\nPEPTIDEK\n")
    cfg = yaml.safe_load((RUNNERS_ROOT / "config.template.yaml").read_text())
    cfg["datasets"] = {}
    for t in cfg["tools"].values():
        t["datasets"] = []
    setup = LocalSetup(tmp_path / "state" / "local_setup.yaml")
    ctx = FixContext(problems=[{"kind": "dataset", "details": "dataset HYE_Astral is not configured"}],
                     runner="alphadia", dataset="HYE_Astral", base_cfg=cfg, setup=setup, data_roots=[root],
                     data_dir=tmp_path / "state" / "data", allow_downloads=False, workdir=tmp_path)
    ctx.data_dir.mkdir(parents=True)
    tools = {t.name: t for t in build_tools(ctx)}
    return ctx, tools, ds


def call(tools, name, args=None):
    res = asyncio.run(tools[name].handler(args or {}))
    text = res["content"][0]["text"]
    return res.get("is_error", False), (json.loads(text) if text.startswith(("{", "[")) else text)


def test_find_prepare_register_dataset(env):
    ctx, tools, ds = env
    err, task = call(tools, "get_task")
    assert not err and task["catalog_entry"]["instrument"] == "Astral" and task["downloads_allowed"] is False

    err, scan = call(tools, "scan_data_roots", {})
    assert not err
    assert scan["ms_folders"][0]["path"] == str(ds / "raws" / "DIA") and scan["ms_folders"][0]["files"] == 2
    assert scan["fasta_files"] == [str(ds / "fasta" / "ProteoBenchFASTA_HYE.zip")]

    err, prepared = call(tools, "prepare_fasta", {"source": scan["fasta_files"][0]})
    assert not err
    fasta = prepared["fasta_files"][0]
    assert fasta.startswith(str(ctx.data_dir)) and Path(fasta).read_text().startswith(">")

    err, reg = call(tools, "register_dataset", {"path": str(ds / "raws" / "DIA"), "fasta": fasta})
    assert not err and reg["ms_files"] == 2 and reg["registered"]["acquisition"] == "DIA"
    assert dataset_problem(ctx.base_cfg, ctx.setup.load(), "HYE_Astral") is None


def test_paths_outside_roots_are_refused(env, tmp_path):
    _, tools, _ = env
    outside = tmp_path / "elsewhere.fasta"
    outside.write_text(">x\nPEPTIDE\n")
    assert call(tools, "prepare_fasta", {"source": str(outside)})[0]
    assert call(tools, "list_dir", {"path": "/etc"})[0]
    assert call(tools, "register_dataset", {"path": "/etc", "fasta": str(outside)})[0]


def test_register_rejects_non_fasta_and_empty_folder(env):
    ctx, tools, ds = env
    bogus = ctx.data_dir / "not_a.fasta"
    bogus.write_text("hello")
    assert call(tools, "register_dataset", {"path": str(ds / "raws" / "DIA"), "fasta": str(bogus)})[0]
    empty = ctx.data_dir / "empty"
    empty.mkdir()
    good = ctx.data_dir / "ProteoBenchFASTA_MixedSpecies_HYE.fasta"
    good.write_text(">x\nPEPTIDE\n")
    assert call(tools, "register_dataset", {"path": str(empty), "fasta": str(good)})[0]


def test_downloads_respect_setting(env):
    _, tools, _ = env
    err, msg = call(tools, "download_dataset")
    assert err and "switched off" in msg


def test_register_version_after_dataset(env):
    ctx, tools, ds = env
    entry = 'id: "2.7.0"\nimage: mannlabs/alphadia:2.7.0'
    err, msg = call(tools, "register_version", {"version_entry_yaml": entry})
    assert err and "fix the dataset first" in msg

    _, prepared = call(tools, "prepare_fasta", {"source": str(ds / "fasta" / "ProteoBenchFASTA_HYE.zip")})
    call(tools, "register_dataset", {"path": str(ds / "raws" / "DIA"), "fasta": prepared["fasta_files"][0]})
    err, out = call(tools, "register_version", {"version_entry_yaml": entry})
    assert not err, out
    assert "mannlabs/alphadia:2.7.0" in out["command"]
    ids = [str(v["id"]) for v in merged_versions(ctx.base_cfg, ctx.setup.load(), "alphadia")]
    assert "2.7.0" in ids

    assert call(tools, "register_version", {"version_entry_yaml": 'id: "x"\nimage: evil/alphadia:1'})[0]
    assert call(tools, "pull_image", {"image": "evil/alphadia:1"})[0]


def test_register_counts_only_files_of_the_format(env):
    ctx, tools, ds = env
    for r in RAWS:
        (ds / "raws" / "DIA" / f"{r}_uncalibrated.mzML").write_text("<mzML/>")
    _, prepared = call(tools, "prepare_fasta", {"source": str(ds / "fasta" / "ProteoBenchFASTA_HYE.zip")})
    err, reg = call(tools, "register_dataset", {"path": str(ds / "raws" / "DIA"), "fasta": prepared["fasta_files"][0]})
    assert not err and reg["ms_files"] == 2  # the .raw files; the mzML next to them are not used


def _archive(tmp_path, members: dict) -> Path:
    import io
    import tarfile

    path = tmp_path / "all_data_TEST.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def test_download_and_unpack(tmp_path):
    from fixer_tools import download_and_unpack

    arc = _archive(tmp_path, {"raws/DIA/LFQ_A_01.raw": b"x" * 100, "raws/DIA/LFQ_B_01.raw": b"x" * 100,
                              "fasta/ProteoBenchFASTA_HYE.zip": b"PK", "fasta/ProteoBenchFASTA_pep.txt": b">p\nPEP\n"})
    out = download_and_unpack(arc.as_uri(), tmp_path / "dl" / "TEST")
    assert out["ms_folders"] == [str(tmp_path / "dl" / "TEST" / "raws" / "DIA")]
    assert len(out["fasta_candidates"]) == 2
    assert not (tmp_path / "dl" / "TEST" / arc.name).exists()  # archive removed after unpacking


def test_download_refuses_unsafe_archive_and_full_disk(tmp_path, monkeypatch):
    import fixer_tools
    from fixer_tools import DownloadError, download_and_unpack

    evil = _archive(tmp_path, {"../escape.txt": b"boom"})
    with pytest.raises(DownloadError, match="unsafe"):
        download_and_unpack(evil.as_uri(), tmp_path / "dl" / "EVIL")
    assert not (tmp_path / "dl" / "escape.txt").exists()

    ok = _archive(tmp_path, {"raws/x.raw": b"x" * 1000})
    monkeypatch.setattr(fixer_tools.shutil, "disk_usage", lambda p: type("U", (), {"free": 10})())
    with pytest.raises(DownloadError, match="disk space"):
        download_and_unpack(ok.as_uri(), tmp_path / "dl" / "FULL")


def test_fixer_reports_runners_bug(env):
    ctx, tools, _ = env
    call(tools, "report_runners_bug", {"title": "setup.nf ignores --download_datasets without tools",
                                       "what_happened": "x", "evidence": "No datasets to download for this run"})
    assert ctx.bug_reports[0]["title"].startswith("setup.nf ignores")


def test_register_refuses_a_fasta_the_module_does_not_prescribe(env):
    ctx, tools, ds = env
    wrong = ctx.data_dir / "ProteoBenchFASTA_DDAQuantification_noecoli.fasta"
    wrong.write_text(">x\nPEPTIDE\n")
    err, msg = call(tools, "register_dataset", {"path": str(ds / "raws" / "DIA"), "fasta": str(wrong)})
    assert err and "ProteoBenchFASTA_MixedSpecies_HYE" in msg and not ctx.setup.load().get("datasets")


def test_pull_image_checks_the_manifest_before_pulling(env, monkeypatch):
    import fixer_tools

    _, tools, _ = env
    calls = []

    async def fake_run(cmd, timeout, cwd=None, env=None):
        calls.append(cmd[:3])
        return (1, "unauthorized") if cmd[1] == "manifest" else (0, "pulled")

    monkeypatch.setattr(fixer_tools, "_run", fake_run)
    err, msg = call(tools, "pull_image", {"image": "mannlabs/alphadia:9.9.9"})
    assert err and "not in its registry" in msg and calls == [["docker", "manifest", "inspect"]]
