"""Startup and event-loop guarantees that once failed silently."""

import asyncio
import os
import time

import pytest

from arc.app import require_production_config
from arc.db.connection import ArcDatabase
from arc.services.llm import LlmUsageReport, _current_llm_usage, call_llm


async def test_restart_survives_every_webhook_status():
    """A dead-lettered webhook used to abort every later startup."""
    database = ArcDatabase(os.environ["DATABASE_URL"])
    await database.connect()
    try:
        async with database._connection_pool.acquire() as conn:
            await conn.execute("INSERT INTO tenants (id, name) VALUES ('t-restart', 'Restart')")
            for status in ("retrying", "dead_letter"):
                await conn.execute(
                    "INSERT INTO webhook_events"
                    " (id, tenant_id, endpoint_id, event_id, event_type, status)"
                    " VALUES ($1, 't-restart', 'e', $1, 'x', $1)",
                    status,
                )
            await conn.execute("DELETE FROM schema_migrations WHERE name = '0001_initial'")
        await database.ensure_schema()
    finally:
        async with database._connection_pool.acquire() as conn:
            await conn.execute("DELETE FROM tenants WHERE id = 't-restart'")
        await database.disconnect()


async def test_model_call_leaves_the_event_loop_free_and_returns_usage():
    report = LlmUsageReport("p", "m", 1, 2, 3, 4)

    def slow(prompt):
        time.sleep(0.3)
        _current_llm_usage.set(report)
        return prompt.upper()

    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(tick())
    answer = await call_llm(slow, "hi")
    ticker.cancel()

    assert answer == "HI"
    assert ticks >= 5
    assert _current_llm_usage.get() is report


@pytest.mark.parametrize("app_env", [None, "production"])
def test_refuses_fake_providers_outside_development(monkeypatch, app_env):
    for name in ("LLM_PROVIDER", "EMBEDDING_PROVIDER", "CONNECTOR_PROVIDER_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    if app_env:
        monkeypatch.setenv("APP_ENV", app_env)
    with pytest.raises(RuntimeError) as error:
        require_production_config()
    for name in ("LLM_PROVIDER", "EMBEDDING_PROVIDER", "CONNECTOR_PROVIDER_MODE"):
        assert name in str(error.value)

    monkeypatch.setenv("APP_ENV", "development")
    require_production_config()


@pytest.mark.parametrize(
    "name, example",
    [
        ("JWT_SECRET", "arc-dev-jwt-secret-change-me-please-32chars"),
        ("CONNECTOR_ENCRYPTION_KEY", "YXJjLWRldi1rZXktY2hhbmdlLW1lLTMyLWJ5dGVzISE="),
    ],
)
def test_accepts_real_providers_and_rejects_the_example_secrets(monkeypatch, name, example):
    for setting, value in {
        "APP_ENV": "production",
        "LLM_PROVIDER": "openrouter",
        "LLM_MODEL": "some/model",
        "OPENROUTER_API_KEY": "placeholder",
        "EMBEDDING_PROVIDER": "openai",
        "OPENAI_API_KEY": "placeholder",
        "CONNECTOR_PROVIDER_MODE": "live",
    }.items():
        monkeypatch.setenv(setting, value)
    require_production_config()

    monkeypatch.setenv(name, example)
    with pytest.raises(RuntimeError, match=name):
        require_production_config()
