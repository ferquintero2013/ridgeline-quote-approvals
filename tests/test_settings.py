from app.settings import PROJECT_ROOT, load_settings


def test_defaults_point_at_the_data_pack(monkeypatch):
    for name in ("STOCK_API_URL", "REPORTING_DB_DIR", "PROCESSING_NOW", "RULES_PATH"):
        monkeypatch.delenv(name, raising=False)
    s = load_settings()
    assert s.stock_api_url == "http://127.0.0.1:8080"
    assert (s.reporting_db_dir / "products.csv").exists()
    assert s.drafts_path.exists()
    assert s.processing_now == "2026-10-12T09:30:00-05:00"


def test_relative_env_paths_resolve_from_project_root(monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", "var/test.db")
    assert load_settings().database_path == PROJECT_ROOT / "var" / "test.db"
