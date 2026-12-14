"""Shared fixtures for maxBridge tests."""

import logging
import os
import tempfile

import pytest

from maxbridge.auth.encryption import TokenEncryptor
from maxbridge.utils.logger import setup_error_logging


@pytest.fixture(autouse=True)
def restore_maxbridge_logger():
    logger = logging.getLogger("maxbridge")
    original_handlers = list(logger.handlers)
    original_level = logger.level  # Preserve NOTSET so inherited levels still work.
    try:
        yield
    finally:
        added_handlers = [
            handler for handler in logger.handlers if handler not in original_handlers
        ]
        logger.handlers[:] = original_handlers
        logger.setLevel(original_level)
        for handler in added_handlers:
            handler.close()


@pytest.fixture(autouse=True)
def isolate_cli_error_log(monkeypatch, tmp_path):
    """Keep CLI lifecycle tests from writing errors into the checkout."""

    def setup_test_error_logging(_runtime_root):
        return setup_error_logging(tmp_path)

    monkeypatch.setattr("maxbridge.main.setup_error_logging", setup_test_error_logging)


@pytest.fixture
def tmp_dir():
    with tempfile.TemporaryDirectory() as td:
        yield td


@pytest.fixture
def encryptor(tmp_dir):
    enc = TokenEncryptor(os.path.join(tmp_dir, "test.key"))
    enc.ensure_key()
    return enc


@pytest.fixture
def sample_packet():
    return {
        "opcode": 128,
        "payload": {
            "chatId": 12345,
            "message": {
                "id": "msg001",
                "text": "Hello test",
                "cid": 1711234567000,
                "sender": {"userId": 67890},
                "status": None,
                "attaches": [
                    {"_type": "PHOTO", "url": "https://example.com/photo.jpg"},
                ],
            },
        },
    }
