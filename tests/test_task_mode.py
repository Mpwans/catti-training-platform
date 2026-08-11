import importlib


def test_unconfigured_local_mode_uses_embedded_durable_worker():
    app_module = importlib.import_module("backend.app")

    assert app_module.resolved_task_mode(
        None,
        database_url=None,
        enable_embedded_worker=True,
    ) == "embedded"
    assert app_module.resolved_task_mode(
        None,
        database_url=None,
        enable_embedded_worker=False,
    ) == "inline"
    assert app_module.resolved_task_mode(
        None,
        database_url="postgresql://example.test/catti",
        enable_embedded_worker=True,
    ) == "worker"
