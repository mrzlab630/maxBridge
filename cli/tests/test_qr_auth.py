"""Tests for MAX QR authentication flow."""

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from maxbridge.auth.identity import MaxIdentityUnavailableError
from maxbridge.auth.qr_auth import (
    QrAuthSession,
    _sanitize_password,
    complete_qr_auth,
    render_qr_png,
)
from maxbridge.auth.session import Session
from maxbridge.protocol.errors import MaxApiError


def test_sanitize_password_removes_paste_artifacts_but_preserves_spaces():
    raw = "\r\n\x1b[200~  pass\u200b\u200c\u200d\u2060\ufeff word  \x1b[201~\r\n"

    assert _sanitize_password(raw) == "  pass word  "


def test_sanitize_password_removes_only_boundary_line_endings():
    assert _sanitize_password("\r\npass\r\nword\r\n") == "pass\r\nword"


@pytest.mark.parametrize("raw", ["", " \t ", "\r\n\x1b[200~\u200b\x1b[201~\r\n"])
def test_sanitize_password_rejects_empty_or_whitespace_only_input(raw):
    with pytest.raises(RuntimeError, match="MAX account password was empty"):
        _sanitize_password(raw)


@pytest.fixture
def qr_password_flow(tmp_dir, encryptor):
    session = Session(os.path.join(tmp_dir, "qr-retry.session"), encryptor)
    qr_session = QrAuthSession("https://example.com/qr", "track-2", 120, 5)
    challenge = {"trackId": "challenge-1"}
    client = MagicMock()
    client.device_id = "dev456"
    client.login_by_qr = AsyncMock(return_value={
        "payload": {"passwordChallenge": challenge},
    })
    client.extract_password_challenge.return_value = challenge
    client.check_password = AsyncMock()
    client.extract_login_token.return_value = "tok456"
    return client, qr_session, session, challenge


class TestQrAuth:
    def test_render_qr_png_returns_png_bytes(self):
        png = render_qr_png("https://example.com/qr")

        assert png is not None
        assert png.startswith(b"\x89PNG\r\n\x1a\n")

    @pytest.mark.asyncio
    async def test_complete_qr_auth_saves_session_from_direct_token(self, tmp_dir, encryptor):
        session = Session(os.path.join(tmp_dir, "qr.session"), encryptor)
        qr_session = QrAuthSession(
            qr_link="https://example.com/qr",
            track_id="track-1",
            ttl=120,
            poll_interval=5,
        )

        client = MagicMock()
        client.device_id = "dev123"
        client.login_by_qr = AsyncMock(return_value={
            "payload": {
                "tokenAttrs": {"LOGIN": {"token": "tok123"}},
                "profile": {"contact": {"id": 123}},
            },
        })
        client.extract_password_challenge.return_value = None
        client.extract_login_token.return_value = "tok123"
        client.check_password = AsyncMock()

        result = await complete_qr_auth(client, qr_session, session)

        assert result["payload"]["tokenAttrs"]["LOGIN"]["token"] == "tok123"
        assert session.exists()
        assert session.device_id == "dev123"
        assert session.token == "tok123"
        assert session.max_contact_id == "123"
        client.check_password.assert_not_called()
        client.login_by_token.assert_not_called()

    @pytest.mark.asyncio
    async def test_complete_qr_auth_handles_password_challenge(self, tmp_dir, encryptor):
        session = Session(os.path.join(tmp_dir, "qr-challenge.session"), encryptor)
        qr_session = QrAuthSession(
            qr_link="https://example.com/qr",
            track_id="track-2",
            ttl=120,
            poll_interval=5,
        )
        challenge = {"trackId": "challenge-1", "hint": "pet", "email": "st***@mail.test"}

        client = MagicMock()
        client.device_id = "dev456"
        client.login_by_qr = AsyncMock(return_value={
            "payload": {"passwordChallenge": challenge},
        })
        client.extract_password_challenge.return_value = challenge
        client.check_password = AsyncMock(return_value={
            "payload": {
                "tokenAttrs": {"LOGIN": {"token": "tok456"}},
                "profile": {"contact": {"id": "456"}},
            },
        })
        client.extract_login_token.return_value = "tok456"
        password_provider = AsyncMock(return_value="super-secret")

        result = await complete_qr_auth(
            client,
            qr_session,
            session,
            password_provider=password_provider,
        )

        password_provider.assert_awaited_once_with(challenge)
        client.check_password.assert_awaited_once_with("challenge-1", "super-secret")
        assert result["payload"]["tokenAttrs"]["LOGIN"]["token"] == "tok456"
        assert session.exists()
        assert session.device_id == "dev456"
        assert session.token == "tok456"
        assert session.max_contact_id == "456"

    @pytest.mark.asyncio
    async def test_complete_qr_auth_retries_on_same_challenge(self, qr_password_flow, capsys):
        client, qr_session, session, challenge = qr_password_flow
        auth_response = {"payload": {"profile": {"contact": {"id": "456"}}}}
        client.check_password.side_effect = [
            MaxApiError("password2fa.wrong", "Invalid password"),
            auth_response,
        ]
        password_provider = AsyncMock(side_effect=["first try", "  second try  "])

        result = await complete_qr_auth(client, qr_session, session, password_provider)

        assert result is auth_response
        assert session.exists()
        client.login_by_qr.assert_awaited_once_with(qr_session.track_id)
        assert password_provider.await_args_list == [call(challenge), call(challenge)]
        assert client.check_password.await_args_list == [
            call(challenge["trackId"], "first try"),
            call(challenge["trackId"], "  second try  "),
        ]
        assert not capsys.readouterr().out

    @pytest.mark.asyncio
    async def test_complete_qr_auth_reprompts_in_terminal(
        self, qr_password_flow, monkeypatch, capsys, caplog,
    ):
        client, qr_session, session, challenge = qr_password_flow
        client.check_password.side_effect = [
            MaxApiError("password2fa.wrong", "Invalid password"),
            {"payload": {"profile": {"contact": {"id": "456"}}}},
        ]
        prompt = AsyncMock(side_effect=["first try", "\x1b[200~\r\n  second try  \x1b[201~"])
        monkeypatch.setattr("maxbridge.auth.qr_auth._prompt_password_in_terminal", prompt)

        await complete_qr_auth(client, qr_session, session)

        assert prompt.await_args_list == [call(challenge), call(challenge)]
        assert client.check_password.await_args_list == [
            call(challenge["trackId"], "first try"),
            call(challenge["trackId"], "  second try  "),
        ]
        assert "Неверный пароль MAX. Осталось попыток: 2." in capsys.readouterr().out
        assert "Retrying (2 attempts remaining)" in caplog.text
        assert "first try" not in caplog.text
        assert "second try" not in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("attempt_kwargs", "expected_attempts"),
        [({}, 3), ({"max_password_attempts": 2}, 2), ({"max_password_attempts": 0}, 1)],
    )
    async def test_complete_qr_auth_does_not_save_session_after_exhausting_attempts(
        self, qr_password_flow, attempt_kwargs, expected_attempts,
    ):
        client, qr_session, session, challenge = qr_password_flow
        errors = [
            MaxApiError("password2fa.wrong", "Invalid password") for _ in range(expected_attempts)
        ]
        client.check_password.side_effect = errors
        password_provider = AsyncMock(return_value="incorrect")

        with pytest.raises(MaxApiError) as caught:
            await complete_qr_auth(client, qr_session, session, password_provider, **attempt_kwargs)

        assert caught.value is errors[-1]
        assert password_provider.await_args_list == [call(challenge)] * expected_attempts
        assert client.check_password.await_args_list == [
            call(challenge["trackId"], "incorrect"),
        ] * expected_attempts
        assert not session.exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [
        MaxApiError("auth.rate_limit", "Too many auth attempts"),
        RuntimeError("Not connected"),
        asyncio.CancelledError(),
    ])
    async def test_complete_qr_auth_does_not_retry_other_errors(self, qr_password_flow, error):
        client, qr_session, session, challenge = qr_password_flow
        client.check_password.side_effect = error
        password_provider = AsyncMock(return_value="password")

        with pytest.raises(type(error)) as caught:
            await complete_qr_auth(client, qr_session, session, password_provider)

        assert caught.value is error
        password_provider.assert_awaited_once_with(challenge)
        client.check_password.assert_awaited_once_with(challenge["trackId"], "password")
        assert not session.exists()

    @pytest.mark.asyncio
    async def test_missing_qr_profile_is_resolved_by_token_login(self, tmp_dir, encryptor):
        session = Session(os.path.join(tmp_dir, "qr-fallback.session"), encryptor)
        qr_session = QrAuthSession("https://example.com/qr", "track-3", 120, 5)
        client = MagicMock()
        client.device_id = "dev789"
        client.login_by_qr = AsyncMock(return_value={
            "payload": {"tokenAttrs": {"LOGIN": {"token": "tok789"}}},
        })
        client.extract_password_challenge.return_value = None
        client.extract_login_token.return_value = "tok789"
        client.login_by_token = AsyncMock(return_value={
            "payload": {"profile": {"contact": {"id": 789}}},
        })

        await complete_qr_auth(client, qr_session, session)

        client.login_by_token.assert_awaited_once_with("tok789", "dev789")
        assert session.max_contact_id == "789"

    @pytest.mark.asyncio
    async def test_unknown_qr_identity_is_not_saved(self, tmp_dir, encryptor):
        session = Session(os.path.join(tmp_dir, "qr-unknown.session"), encryptor)
        qr_session = QrAuthSession("https://example.com/qr", "track-4", 120, 5)
        client = MagicMock()
        client.device_id = "dev000"
        client.login_by_qr = AsyncMock(return_value={"payload": {"token": "tok000"}})
        client.extract_password_challenge.return_value = None
        client.extract_login_token.return_value = "tok000"
        client.login_by_token = AsyncMock(return_value={"payload": {}})

        with pytest.raises(MaxIdentityUnavailableError):
            await complete_qr_auth(client, qr_session, session)

        assert session.exists() is False
