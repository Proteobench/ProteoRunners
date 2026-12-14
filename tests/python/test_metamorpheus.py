"""MetaMorpheus protease handling with and without a shipped proteases.tsv."""
from runners.metamorpheus import MetaMorpheusRunner

TRYPSIN_NO_P = "trypsin (don't cleave before proline)"


def _runner(tmp_path):
    return MetaMorpheusRunner(
        tool_cfg={},
        dataset_name="HYE_DDA_Orbitrap",
        dataset_cfg={"acquisition": "DDA"},
        version_cfg={"id": "latest", "image": "smithchemwisc/metamorpheus:latest"},
        global_cfg={"output_dir": str(tmp_path)},
        search_params={"enzyme": "trypsin"},
    )


def test_missing_proteases_tsv_is_tolerated(tmp_path):
    # Newer images embed the protease list and ship no ProteolyticDigestion dir.
    _runner(tmp_path)._ensure_custom_trypsin_protease(tmp_path)
    assert not (tmp_path / "ProteolyticDigestion").exists()


def test_custom_trypsin_appended_to_shipped_proteases_tsv(tmp_path):
    tsv = tmp_path / "ProteolyticDigestion" / "proteases.tsv"
    tsv.parent.mkdir()
    tsv.write_text("Name\tSequence\ntrypsin\tK|,R|\n")
    runner = _runner(tmp_path)
    runner._ensure_custom_trypsin_protease(tmp_path)
    runner._ensure_custom_trypsin_protease(tmp_path)
    assert tsv.read_text().count(TRYPSIN_NO_P) == 1


def test_search_task_protease_name(tmp_path):
    runner = _runner(tmp_path)
    old = runner._write_search_task(tmp_path, normalize=False).read_text()
    assert f'Protease = "{TRYPSIN_NO_P}"' in old
    new = runner._write_search_task(tmp_path, normalize=False, embedded_proteases=True).read_text()
    assert 'Protease = "trypsin|P"' in new


def test_search_task_uses_only_deconvoluted_charges(tmp_path):
    # With UseProvidedPrecursorInfo = true, MetaMorpheus also searches the charge from the scan
    # header, which can fall outside MinAssumedChargeState..MaxAssumedChargeState.
    task = _runner(tmp_path)._write_search_task(tmp_path, normalize=False).read_text()
    assert "UseProvidedPrecursorInfo = false" in task
    assert "DoPrecursorDeconvolution = true" in task
