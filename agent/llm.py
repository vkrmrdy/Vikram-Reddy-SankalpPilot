import os
from typing import Protocol


class ChatModel(Protocol):
    def invoke(self, messages: list[dict]) -> str:
        ...


class PlaceholderModel:
    def invoke(self, messages: list[dict]) -> str:
        return "I can help answer policy questions."


def get_model() -> ChatModel:
    """Create the configured model provider in one place."""
    provider = os.getenv("MODEL_PROVIDER", "placeholder").lower()
    if provider == "placeholder":
        return PlaceholderModel()
    raise ValueError(f"Unsupported MODEL_PROVIDER: {provider}")
