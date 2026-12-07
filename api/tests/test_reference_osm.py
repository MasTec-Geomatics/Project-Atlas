"""Tests for reading OpenStreetMap files with the loader's GDAL OSM settings.

``osmconf.ini`` lists the tags the loader keeps as their own fields, such as ``power``
for ``energy.transmission_lines_osm``. GDAL reads each setting only when it's written
``key=value``, with no spaces around ``=``.
"""

from pathlib import Path

from sqlalchemy import Engine, MetaData, Table, select

from src.reference.load import STAGING_SCHEMA, Load, drop_staged, stage

# One power line: two nodes and a way tagged as a 138 kV line.
POWER_LINE_OSM = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="atlas-tests">
  <node id="1" version="1" lat="30.0" lon="-97.0"/>
  <node id="2" version="1" lat="30.1" lon="-97.1"/>
  <way id="10" version="1">
    <nd ref="1"/>
    <nd ref="2"/>
    <tag k="power" v="line"/>
    <tag k="voltage" v="138000"/>
  </way>
</osm>
"""


def test_osm_lines_keep_power_tags_as_fields(tmp_path: Path, clean_engine: Engine) -> None:
    """A staged OSM line has ``power`` and ``voltage`` as fields, not only in ``other_tags``."""
    dataset = tmp_path / "power.osm"
    dataset.write_text(POWER_LINE_OSM)
    source = Load(
        layer="energy.transmission_lines_osm",
        state="TX",
        url="https://example.com/texas-latest.osm.pbf",
        access_type="file",
        format="OSM",
        source_layer="lines",
        keep={"power": ["line"]},
        clip_to_state=False,
    )
    staged_name = "energy_transmission_lines_osm_tx_test"

    try:
        stage(clean_engine, source, str(dataset), staged_name)
        with clean_engine.connect() as connection:
            staged = Table(staged_name, MetaData(), schema=STAGING_SCHEMA, autoload_with=connection)
            row = connection.execute(select(staged.c.power, staged.c.voltage)).one()
    finally:
        drop_staged(clean_engine, {staged_name})

    assert tuple(row) == ("line", "138000")
