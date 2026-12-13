import pytest


@pytest.fixture(autouse=True)
def never_contact_jaxa(monkeypatch):
    """The tests use fakes. Without this, the default `--source auto` would probe JAXA's real HTTPS service first, and JAXA
    asks users not to load it. Tests that want HTTPS pass --source and --http-root (a local server) themselves."""
    monkeypatch.setenv("GSMAP_SOURCE", "ftp")
    monkeypatch.setenv("GSMAP_HTTP_ROOT", "http://127.0.0.1:9/rainmap")      # nothing listens there
