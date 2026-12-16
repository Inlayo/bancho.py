from __future__ import annotations

from collections.abc import Callable

import pytest

import app.services.email_auth as email_auth
from app import settings
from app.discord import Embed


async def test_send_restriction_notice_includes_discord_status_and_appeal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, str, str]] = []

    async def capture_email(recipient: str, subject: str, body: str) -> None:
        sent.append((recipient, subject, body))

    monkeypatch.setattr(email_auth, "_send_email", capture_email)

    await email_auth.send_restriction_notice(
        "player@example.com",
        "test-player",
        "suspicious activity",
    )

    assert len(sent) == 1
    recipient, subject, body = sent[0]
    assert recipient == "player@example.com"
    assert subject == "Account restriction notice"
    assert "Hello test-player" in body
    assert "Reason: suspicious activity" in body
    assert "Our Discord server is currently offline." in body
    assert "We plan to bring it back in the future." in body
    assert "contact the server staff" in body
    assert (subject, body) == email_auth.build_restriction_notice(
        "test-player",
        "suspicious activity",
    )


async def test_send_email_audits_recipient_subject_and_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_PORT", 465)
    monkeypatch.setattr(settings, "SMTP_FROM_NAME", "bancho.py")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@example.com")
    sent_messages = []
    audit_events: list[tuple[Embed, str]] = []

    class _FakeSMTP:
        def __init__(
            self,
            host: str,
            port: int,
            *,
            timeout: int,
        ) -> None:
            assert (host, port, timeout) == ("smtp.example.com", 465, 15)

        def __enter__(self) -> _FakeSMTP:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def send_message(self, message: object) -> None:
            sent_messages.append(message)

    async def run_in_thread(
        func: Callable[..., object],
        *args: object,
        **kwargs: object,
    ) -> None:
        func(*args, **kwargs)

    def capture_audit(embed: Embed, *, category: str) -> None:
        audit_events.append((embed, category))

    monkeypatch.setattr(email_auth.smtplib, "SMTP_SSL", _FakeSMTP)
    monkeypatch.setattr(email_auth.asyncio, "to_thread", run_in_thread)
    monkeypatch.setattr(email_auth, "send_audit_log", capture_audit)

    await email_auth._send_email(
        "player@example.com",
        "Verify your email address",
        "Use token:\n\nsecret-token\n\n"
        "https://example.com/register?token=secret-token",
    )

    assert len(sent_messages) == 1
    assert len(audit_events) == 1
    embed, category = audit_events[0]
    assert category == "email"
    assert embed.description is None
    assert [(field.name, field.value) for field in embed.fields] == [
        ("Sender", '"bancho.py" <noreply@example.com>'),
        ("Recipient", "player@example.com"),
        ("Email Subject", "Verify your email address"),
        (
            "Email Body",
            "Use token:\n\nsecret-token\n\n"
            "https://example.com/register?token=secret-token",
        ),
    ]


async def test_send_email_audits_failure_with_message_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", "")
    monkeypatch.setattr(settings, "SMTP_FROM_NAME", "bancho.py")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@example.com")
    audit_events: list[tuple[Embed, str]] = []

    def capture_audit(embed: Embed, *, category: str) -> None:
        audit_events.append((embed, category))

    monkeypatch.setattr(email_auth, "send_audit_log", capture_audit)

    with pytest.raises(RuntimeError, match="SMTP is not configured"):
        await email_auth._send_email(
            "player@example.com",
            "Reset your password",
            "Open https://example.com/reset?token=secret-token",
        )

    assert len(audit_events) == 1
    embed, category = audit_events[0]
    assert category == "email"
    assert embed.title == "Email delivery failed"
    assert [(field.name, field.value) for field in embed.fields] == [
        ("Sender", '"bancho.py" <noreply@example.com>'),
        ("Recipient", "player@example.com"),
        ("Email Subject", "Reset your password"),
        (
            "Email Body",
            "Open https://example.com/reset?token=secret-token",
        ),
        ("Error", "SMTP is not configured."),
    ]
