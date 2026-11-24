"""Tests run offline: the placeholder model, whatever keys are in .env."""

import pytest


@pytest.fixture(autouse=True)
def placeholder_model(monkeypatch):
    monkeypatch.setenv("MODEL_PROVIDER", "placeholder")
