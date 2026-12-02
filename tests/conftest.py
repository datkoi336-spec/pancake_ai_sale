"""
pytest configuration
"""
import os

# Phải set env vars TRƯỚC khi import bất kỳ app module nào
os.environ["DATABASE_URL"] = "sqlite:///./test_pancake.db"
os.environ["DEBUG"] = "False"
os.environ["PANCAKE_PAGE_ACCESS_TOKEN"] = "test_token"
os.environ["PANCAKE_PAGE_ID"] = "test_page_id"
os.environ["OPENAI_API_KEY"] = "sk-test-key"
os.environ["TELEGRAM_BOT_TOKEN"] = "123:test-token"
os.environ["TELEGRAM_STAFF_CHAT_ID"] = "-1001234567"
os.environ["SECRET_KEY"] = "test-secret-key-for-testing-only-32chars"
os.environ["DASHBOARD_PASSWORD"] = "testpass"
os.environ["AI_ENABLED_GLOBAL"] = "True"
os.environ["USE_WEBHOOK"] = "False"
os.environ["STAFF_TAKEOVER_TIMEOUT"] = "120"
os.environ["MIN_REPLY_INTERVAL"] = "0"  # Không rate limit trong test

# Reset lru_cache của settings sau khi set env vars
from app.config import reset_settings_cache
reset_settings_cache()

import pytest

pytest_plugins = ['pytest_asyncio']

def pytest_configure(config):
    config.addinivalue_line("markers", "asyncio: mark test as async")
