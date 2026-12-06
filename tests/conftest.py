"""pytest 公共夹具：定位样例、构造带临时 SQLite 的 Flask 测试客户端。"""

from pathlib import Path

import pytest

from app import create_app
from app.csvio import decode_csv_bytes, parse_csv_text
from app.datumcore import Comparison

ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = ROOT / "samples"
SAMPLE_CSV = SAMPLES_DIR / "comparisons_sample.csv"
MINIMAL_CSV = SAMPLES_DIR / "comparisons_minimal.csv"
BAD_CSV = SAMPLES_DIR / "comparisons_bad.csv"

OLD_DATUM = "老港站冻结基面"
UNIFIED_DATUM = "1985国家高程基准"


@pytest.fixture(scope="session")
def sample_text() -> str:
    return decode_csv_bytes(SAMPLE_CSV.read_bytes())


@pytest.fixture(scope="session")
def sample_rows(sample_text):
    parsed = parse_csv_text(sample_text)
    assert parsed.ok, [e.message for e in parsed.errors]
    return parsed.rows


@pytest.fixture(scope="session")
def sample_comparisons(sample_rows) -> list[Comparison]:
    return [
        Comparison(
            id=i + 1,
            datum_a=r.datum_a,
            datum_b=r.datum_b,
            delta_mm=r.delta_mm,
            valid_from=r.valid_from,
            valid_to=r.valid_to,
            source="comparisons_sample.csv",
        )
        for i, r in enumerate(sample_rows)
    ]


@pytest.fixture()
def client(tmp_path):
    db_path = tmp_path / "data" / "test-datum.db"
    app = create_app(
        {
            "DB_PATH": str(db_path),
            "SAMPLE_CSV": str(SAMPLE_CSV),
            "SAMPLE_DIR": str(SAMPLES_DIR),
            "UNIFIED_DATUM": UNIFIED_DATUM,
            "SECRET_KEY": "test-secret",
        }
    )
    app.config["TESTING"] = True
    with app.test_client() as client:
        yield client
