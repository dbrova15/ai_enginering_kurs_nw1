"""Побудова серверних клієнтів провайдерів для браузерного агента."""

from hardware_agent.model import ChatModel

from .config import Settings


def cloud_models(settings: Settings) -> dict[str, ChatModel]:
    """Створює клієнти лише для повністю налаштованих браузерних профілів."""
    if not settings.web_username:
        return {}
    profiles = (
        ("openai", "https://api.openai.com/v1", settings.openai_model, settings.openai_api_key),
        ("openrouter", "https://openrouter.ai/api/v1", settings.openrouter_model, settings.openrouter_api_key),
    )
    return {provider: ChatModel(provider, name, endpoint, key.get_secret_value(), streaming=True)
            for provider, endpoint, name, key in profiles if name and key and key.get_secret_value()}
