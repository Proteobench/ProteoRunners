"""MaxQuant mqpar patching."""
import xml.etree.ElementTree as ET

from runners.maxquant import MaxQuantRunner

MQPAR = """<?xml version="1.0" encoding="utf-8"?>
<MaxQuantParams>
   <fastaFiles><FastaFileInfo><fastaFilePath>x</fastaFilePath></FastaFileInfo></fastaFiles>
   <includeContaminants>True</includeContaminants>
   <peptideFdr>0.01</peptideFdr>
   <numThreads>1</numThreads>
</MaxQuantParams>
"""


def test_patch_mqpar_excludes_maxquant_contaminants(tmp_path):
    mqpar = tmp_path / "mqpar.xml"
    mqpar.write_text(MQPAR)
    runner = MaxQuantRunner(
        tool_cfg={},
        dataset_name="HYE_Astral",
        dataset_cfg={"acquisition": "DIA"},
        version_cfg={"id": "2.8.1.0", "image": "mq:2.8.1.0", "maxquant_dll": "/d"},
        global_cfg={},
        search_params={},
    )
    runner._patch_mqpar(mqpar, [tmp_path / "a.raw"], tmp_path / "db.fasta")
    assert ET.parse(mqpar).getroot().findtext("includeContaminants") == "False"
