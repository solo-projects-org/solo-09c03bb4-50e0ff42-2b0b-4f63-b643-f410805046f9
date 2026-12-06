"""交付物完整性检查：Docker Compose / Dockerfile / 样例 / README 齐备且相互引用正确。"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_required_files_exist():
    for name in [
        "app/__init__.py",
        "app/datumcore.py",
        "app/csvio.py",
        "app/db.py",
        "app/web.py",
        "wsgi.py",
        "templates/base.html",
        "templates/index.html",
        "templates/import.html",
        "templates/records.html",
        "static/style.css",
        "Dockerfile",
        "docker-compose.yml",
        ".dockerignore",
        "requirements.txt",
        "README.md",
        "samples/comparisons_sample.csv",
        "samples/comparisons_minimal.csv",
        "samples/comparisons_bad.csv",
    ]:
        assert (ROOT / name).is_file(), f"缺少交付文件：{name}"


def test_dockerfile_runs_flask_app_and_copies_samples():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "python:3.11-slim" in dockerfile
    assert "COPY app ./app" in dockerfile
    assert "COPY samples ./samples" in dockerfile
    assert "COPY requirements.txt ." in dockerfile
    assert "CMD [\"python\", \"wsgi.py\"]" in dockerfile
    assert "EXPOSE 8000" in dockerfile


def test_compose_references_build_and_volume_and_port():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "dockerfile: Dockerfile" in compose
    assert '"8000:8000"' in compose
    assert "DATUM_DB: /data/datum.db" in compose
    assert "datum-data:/data" in compose
    assert "/api/health" in compose  # 健康检查
    # 环境里指定的样例路径与镜像内 COPY 位置一致
    assert "/app/samples/comparisons_sample.csv" in compose


def test_requirements_pin_flask():
    req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "Flask" in req


def test_sample_csvs_have_required_header():
    header = "基准1,基准2,毫米差,生效起,生效止"
    for name in ["comparisons_sample.csv", "comparisons_minimal.csv", "comparisons_bad.csv"]:
        first = (ROOT / "samples" / name).read_text(encoding="utf-8-sig").splitlines()[0]
        assert first == header, (name, first)
