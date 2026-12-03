"""Keep the researcher guide's mapping example aligned with the shared contract."""

from pathlib import Path

from endoreg_db.services.studies.table_parser import parse_table_mapping


def test_guide_block_mapping_validates() -> None:
    guide = Path(__file__).resolve().parents[2] / "docs" / "study_table_import.md"
    _, example = guide.read_text(encoding="utf-8").split(
        "<!-- table-block-mapping-example -->\n```yaml\n", maxsplit=1
    )
    mapping = parse_table_mapping(example.split("```", maxsplit=1)[0])
    assert mapping.schema_version == "1.1"
    assert mapping.source.block is not None
    assert mapping.source.block.anchor == "A5"
    assert mapping.source.record_shape.kind == "grouped"
