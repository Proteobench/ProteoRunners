"""Tools that write next to their inputs run on links in the output folder."""
import os

from runners.maxquant import MaxQuantRunner
from runners.metamorpheus import MetaMorpheusRunner


def _runner(cls, tmp_path, dataset):
    return cls(
        tool_cfg={},
        dataset_name="HYE_Astral",
        dataset_cfg={"path": str(dataset), "fasta": str(tmp_path / "db.fasta"),
                     "format": "raw", "acquisition": "DDA"},
        version_cfg={"id": "1", "image": "img:1", "maxquant_dll": "/d"},
        global_cfg={"output_dir": str(tmp_path / "results")},
        search_params={},
    )


def _readonly_dataset(tmp_path):
    ds = tmp_path / "dataset"
    ds.mkdir()
    for name in ("run_Condition_A_REP1.raw", "run_Condition_B_REP1.raw"):
        (ds / name).write_bytes(b"raw")
    ds.chmod(0o555)
    return ds


def test_stage_inputs_makes_placeholders_and_mounts(tmp_path):
    ds = _readonly_dataset(tmp_path)
    out = tmp_path / "out"
    runner = _runner(MaxQuantRunner, tmp_path, ds)
    files = sorted(ds.glob("*.raw"))
    staged = runner.stage_inputs(files, out)
    assert [p.parent for p in staged] == [out / "inputs"] * 2
    # Empty placeholders, not symlinks: the real files are bind-mounted onto them.
    assert all(p.is_file() and not p.is_symlink() and p.stat().st_size == 0 for p in staged)
    cmd = runner.docker_run_prefix("img:1")
    for f, p in zip(files, staged):
        assert f"{f}:{p}:ro" in cmd
    # Staging twice (a rerun) works, and an old symlink is replaced without
    # writing through it into the dataset.
    staged[0].unlink()
    staged[0].symlink_to(files[0])
    assert runner.stage_inputs(files, out) == staged
    assert not staged[0].is_symlink()
    assert files[0].read_bytes() == b"raw"


def test_maxquant_post_run_moves_combined_and_removes_links(tmp_path):
    ds = _readonly_dataset(tmp_path)
    out = tmp_path / "out"
    runner = _runner(MaxQuantRunner, tmp_path, ds)
    files = sorted(ds.glob("*.raw"))
    staged = runner.stage_inputs(files, out)
    runner._raw_folder = staged[0].parent
    txt = out / "inputs" / "combined" / "txt"
    txt.mkdir(parents=True)
    (txt / "peptides.txt").write_text("x\n")
    assert runner.post_run_hook(files, out, True, "") == (True, "")
    assert (out / "combined" / "txt" / "peptides.txt").exists()
    assert not (out / "inputs").exists()
    assert sorted(os.listdir(ds)) == [f.name for f in files]


def test_metamorpheus_design_file_goes_to_staged_folder(tmp_path):
    ds = _readonly_dataset(tmp_path)
    out = tmp_path / "out"
    runner = _runner(MetaMorpheusRunner, tmp_path, ds)
    staged = runner.stage_inputs(sorted(ds.glob("*.raw")), out)
    assert runner._write_experimental_design(staged)
    assert (out / "inputs" / "ExperimentalDesign.tsv").exists()
    assert not (ds / "ExperimentalDesign.tsv").exists()
