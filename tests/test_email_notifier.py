"""Testes unitários para o notificador de e-mail via Gmail API v1 (keyless DWD)."""

from __future__ import annotations

import base64
from datetime import date
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from google.auth.exceptions import DefaultCredentialsError, RefreshError

from src.email_notifier import (
    GMAIL_SEND_SCOPES,
    EmailAuthError,
    EmailNotifier,
    build_bulletin_email_message,
    build_gmail_service,
    parse_recipients,
)


class TestRecipientsParser:
    def test_single_and_multiple_recipients(self) -> None:
        assert parse_recipients("ypcom.tech@igrejayonhap.com.br") == [
            "ypcom.tech@igrejayonhap.com.br"
        ]
        assert parse_recipients("a@x.com, b@x.com ; c@x.com ") == [
            "a@x.com",
            "b@x.com",
            "c@x.com",
        ]

    def test_empty_recipients_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="NOTIFY_EMAIL_TO"):
            parse_recipients(" , ; ")


class TestMessageBuilder:
    def test_builds_multipart_message_with_html_drive_link_and_png_attachment(
        self, tmp_path: Path
    ) -> None:
        png_path = tmp_path / "2026-12-06_boletim_whatsapp.png"
        png_bytes = b"\x89PNG\r\n\x1a\nFAKE_WHATSAPP_PNG"
        png_path.write_bytes(png_bytes)

        drive_url = "https://drive.google.com/drive/folders/1k8a2FhnZ6q9"
        msg = build_bulletin_email_message(
            sender_email="tecnologia@igrejayonhap.com.br",
            recipients="ypcom.tech@igrejayonhap.com.br",
            target_date=date(2026, 12, 6),
            drive_folder_url=drive_url,
            whatsapp_png_path=png_path,
        )

        assert msg["Subject"] == "[Boletim Dominical] Arquivos prontos - 06/12/2026"
        assert "tecnologia@igrejayonhap.com.br" in msg["From"]
        assert msg["To"] == "ypcom.tech@igrejayonhap.com.br"

        plain_part = msg.get_body(preferencelist=("plain",))
        html_part = msg.get_body(preferencelist=("html",))
        assert plain_part is not None
        assert html_part is not None

        plain_text = plain_part.get_content()
        html_text = html_part.get_content()
        assert (
            "Arquivos diagramados salvos no Shared Drive: Boletim jubo/2026/2026-12-06"
            in plain_text
        )
        assert "Boletim do site atualizado." in plain_text
        assert drive_url in plain_text
        assert "WhatsApp" in plain_text
        assert (
            "Arquivos diagramados salvos no Shared Drive: <code>Boletim jubo/2026/2026-12-06</code>"
            in html_text
        )
        assert "Boletim do site atualizado." in html_text
        assert drive_url in html_text

        attachments = list(msg.iter_attachments())
        assert len(attachments) == 1
        att = attachments[0]
        assert att.get_filename() == "2026-12-06_boletim_whatsapp.png"
        assert att.get_content_type() == "image/png"
        assert att.get_payload(decode=True) == png_bytes

    def test_missing_png_raises_file_not_found(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            build_bulletin_email_message(
                sender_email="tecnologia@igrejayonhap.com.br",
                recipients="ypcom.tech@igrejayonhap.com.br",
                target_date=date(2026, 12, 6),
                drive_folder_url="https://drive.google.com/drive/folders/abc",
                whatsapp_png_path=tmp_path / "nao_existe.png",
            )


class TestGmailKeylessAuth:
    def test_builds_delegated_credentials_via_iam_signer(self) -> None:
        fake_source_creds = MagicMock()
        fake_source_creds.valid = False
        fake_source_creds.service_account_email = (
            "boletim-auto@proj-123.iam.gserviceaccount.com"
        )

        with (
            patch(
                "src.email_notifier.google.auth.default",
                return_value=(fake_source_creds, "proj-123"),
            ),
            patch("src.email_notifier.google.auth.iam.Signer") as mock_signer_cls,
            patch("src.email_notifier.build") as mock_build,
        ):
            build_gmail_service("tecnologia@igrejayonhap.com.br")

            fake_source_creds.refresh.assert_called_once()
            mock_signer_cls.assert_called_once()
            assert (
                mock_signer_cls.call_args.args[2]
                == "boletim-auto@proj-123.iam.gserviceaccount.com"
            )

            mock_build.assert_called_once()
            assert mock_build.call_args.args == ("gmail", "v1")
            delegated_creds = mock_build.call_args.kwargs["credentials"]
            assert (
                delegated_creds.service_account_email
                == "boletim-auto@proj-123.iam.gserviceaccount.com"
            )
            assert delegated_creds.scopes == list(GMAIL_SEND_SCOPES)
            assert delegated_creds._subject == "tecnologia@igrejayonhap.com.br"

    def test_missing_service_account_email_raises_auth_error(self) -> None:
        fake_user_creds = MagicMock(spec=["valid", "refresh"])
        fake_user_creds.valid = True

        with patch(
            "src.email_notifier.google.auth.default",
            return_value=(fake_user_creds, "proj-123"),
        ):
            with pytest.raises(EmailAuthError, match="Service Account"):
                build_gmail_service("tecnologia@igrejayonhap.com.br")

    def test_missing_adc_raises_auth_error(self) -> None:
        with patch(
            "src.email_notifier.google.auth.default",
            side_effect=DefaultCredentialsError("No ADC"),
        ):
            with pytest.raises(EmailAuthError, match="Credenciais ADC"):
                build_gmail_service("tecnologia@igrejayonhap.com.br")


class TestEmailNotifierSend:
    def test_send_bulletin_ready_encodes_raw_mime_and_calls_gmail_api(
        self, tmp_path: Path
    ) -> None:
        png_path = tmp_path / "2026-12-06_boletim_whatsapp.png"
        png_path.write_bytes(b"\x89PNG-REAL-BYTES")

        service = MagicMock()
        send_req = MagicMock()
        send_req.execute.return_value = {"id": "msg-999", "threadId": "thr-111"}
        service.users.return_value.messages.return_value.send.return_value = send_req

        notifier = EmailNotifier(
            service=service,
            sender_email="tecnologia@igrejayonhap.com.br",
        )
        result = notifier.send_bulletin_ready(
            recipients="ypcom.tech@igrejayonhap.com.br",
            target_date=date(2026, 12, 6),
            drive_folder_url="https://drive.google.com/drive/folders/week123",
            whatsapp_png_path=png_path,
        )

        assert result.message_id == "msg-999"
        assert result.thread_id == "thr-111"
        assert result.subject == "[Boletim Dominical] Arquivos prontos - 06/12/2026"
        assert result.recipients == ["ypcom.tech@igrejayonhap.com.br"]

        send_kwargs = service.users.return_value.messages.return_value.send.call_args.kwargs
        assert send_kwargs["userId"] == "me"
        decoded_bytes = base64.urlsafe_b64decode(send_kwargs["body"]["raw"])
        parsed = BytesParser(policy=policy.default).parsebytes(decoded_bytes)
        assert parsed["Subject"] == "[Boletim Dominical] Arquivos prontos - 06/12/2026"
        attachments = list(parsed.iter_attachments())
        assert len(attachments) == 1
        assert attachments[0].get_payload(decode=True) == b"\x89PNG-REAL-BYTES"

    def test_dwd_refresh_error_raises_helpful_email_auth_error(
        self, tmp_path: Path
    ) -> None:
        png_path = tmp_path / "2026-12-06_boletim_whatsapp.png"
        png_path.write_bytes(b"\x89PNG")

        service = MagicMock()
        service.users.return_value.messages.return_value.send.return_value.execute.side_effect = (
            RefreshError("unauthorized_client: Client is unauthorized")
        )

        notifier = EmailNotifier(
            service=service,
            sender_email="tecnologia@igrejayonhap.com.br",
        )
        with pytest.raises(EmailAuthError, match="Domain-Wide Delegation"):
            notifier.send_bulletin_ready(
                recipients="ypcom.tech@igrejayonhap.com.br",
                target_date=date(2026, 12, 6),
                drive_folder_url="https://drive.google.com/drive/folders/week123",
                whatsapp_png_path=png_path,
            )
