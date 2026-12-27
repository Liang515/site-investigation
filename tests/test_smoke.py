import subprocess
import sys
from pathlib import Path

import pytest

SERVE = Path(__file__).resolve().parent.parent / "data" / "serve"


@pytest.mark.skipif(not SERVE.exists(), reason="沒有部署用 Parquet（先跑 sitefloor.export）")
def test_parquet_smoke():
    # 另開行程：Parquet 模式由環境變數決定，不影響其他測試
    r = subprocess.run([sys.executable, "-m", "sitefloor.smoke"], capture_output=True, text=True, check=False,
                       timeout=100)
    assert r.returncode == 0, r.stdout + r.stderr


def _write_row_groups(dest: Path, lats: list[list[float]]) -> None:
    """每個子串列寫成一個 row group（lat 欄位，FLOAT 與匯出一致）。"""
    import pyarrow as pa
    import pyarrow.parquet as pq

    dest.mkdir()
    schema = pa.schema([("lat", pa.float32())])
    with pq.ParquetWriter(dest / "data_0.parquet", schema) as w:
        for g in lats:
            w.write_table(pa.table({"lat": pa.array(g, pa.float32())}))


def test_tiled_row_groups_are_not_overlap(tmp_path):
    # export 依 floor(lat / 0.02)、floor(lon / 0.02) 分格排序：同一條緯度帶內 lat 值域會重疊，不算亂序
    from sitefloor.smoke import overlapping_row_groups

    _write_row_groups(tmp_path / "pillars", [[25.001, 25.019], [25.000, 25.018], [25.02, 25.039], [25.021, 25.059]])
    assert overlapping_row_groups(tmp_path, "pillars", "lat", band=0.02) == 0


def test_band_edge_rounded_by_float32_is_not_overlap(tmp_path):
    # 格內最後一筆 25.0399999 存成 FLOAT 變 25.04，看起來像下一格，但下一塊仍在同一格
    from sitefloor.smoke import overlapping_row_groups

    _write_row_groups(tmp_path / "pillars", [[25.0, 25.03999999], [25.021, 25.05]])
    assert overlapping_row_groups(tmp_path, "pillars", "lat", band=0.02) == 0


def test_shuffled_bands_are_overlap(tmp_path):
    # 平行寫檔打亂順序：後面的 row group 回到前一條緯度帶
    from sitefloor.smoke import overlapping_row_groups

    _write_row_groups(tmp_path / "pillars", [[25.02, 25.059], [25.001, 25.019]])
    assert overlapping_row_groups(tmp_path, "pillars", "lat", band=0.02) == 1


def test_plain_sorted_column_overlap(tmp_path):
    from sitefloor.smoke import overlapping_row_groups

    _write_row_groups(tmp_path / "pillars", [[25.0, 25.1], [25.05, 25.2]])
    assert overlapping_row_groups(tmp_path, "pillars", "lat") == 1


def test_missing_counties():
    import duckdb

    from sitefloor.risk import ALL_COUNTIES
    from sitefloor.smoke import missing_counties

    con = duckdb.connect()
    con.execute("CREATE TABLE addresses AS SELECT unnest(?) AS county", [[c for c in ALL_COUNTIES if c != "金門縣"]])
    assert missing_counties(con) == ["金門縣"]
    con.execute("INSERT INTO addresses VALUES ('金門縣')")
    assert missing_counties(con) == []
