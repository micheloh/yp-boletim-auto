"""Notificador de e-mail via Gmail API v1 (keyless com Domain-Wide Delegation)."""

from __future__ import annotations

import argparse
import base64
import html
import logging
from dataclasses import dataclass
from datetime import date
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any

import google.auth
import google.auth.iam
import google.auth.transport.requests
from google.auth.exceptions import DefaultCredentialsError, RefreshError, TransportError
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from src.config import Settings, get_target_sunday

logger = logging.getLogger(__name__)

GMAIL_SEND_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/gmail.send",)
IAM_CLOUD_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/cloud-platform",)
GOOGLE_OAUTH_TOKEN_URI = "https://oauth2.googleapis.com/token"
DEFAULT_SENDER_DISPLAY_NAME = "Automação Boletim - Igreja Yonhap"
DEFAULT_HISTORY_ROOT_NAME = "Boletim jubo"


class EmailError(RuntimeError):
    """Erro genérico no módulo de notificação por e-mail."""


class EmailAuthError(EmailError):
    """Erro de autenticação ADC ou delegação Domain-Wide Delegation para a Gmail API."""


class EmailSendError(EmailError):
    """Erro ao montar ou enviar a mensagem via Gmail API."""


@dataclass(frozen=True)
class EmailSendResult:
    """Metadados retornados pela Gmail API após o envio com sucesso."""

    message_id: str
    thread_id: str
    subject: str
    recipients: list[str]


def parse_recipients(raw_recipients: str | list[str]) -> list[str]:
    """Normaliza uma string (separada por vírgula ou ponto e vírgula) ou lista de e-mails."""
    if isinstance(raw_recipients, str):
        normalized = raw_recipients.replace(";", ",")
        items = [part.strip() for part in normalized.split(",")]
    else:
        items = [str(part).strip() for part in raw_recipients]

    recipients = [addr for addr in items if addr]
    if not recipients:
        raise ValueError("Nenhum endereço de e-mail destinatário informado (NOTIFY_EMAIL_TO).")
    return recipients


def build_gmail_service(
    sender_email: str,
    *,
    service_account_email: str | None = None,
    scopes: tuple[str, ...] = GMAIL_SEND_SCOPES,
) -> Any:
    """Constrói o cliente ``gmail v1`` com Domain-Wide Delegation sem chave JSON (IAM Signer)."""
    if not sender_email or not sender_email.strip():
        raise EmailAuthError("SENDER_EMAIL não configurado para delegação da Gmail API.")

    clean_sender = sender_email.strip()
    try:
        source_creds, _ = google.auth.default(scopes=list(IAM_CLOUD_SCOPES))
    except DefaultCredentialsError as exc:
        raise EmailAuthError(
            "Credenciais ADC do Google Cloud não encontradas. "
            "Execute `gcloud auth application-default login --impersonate-service-account=...`."
        ) from exc

    # Caso já seja credencial direta de Service Account (ex.: ambiente de teste com signer local)
    if isinstance(source_creds, service_account.Credentials):
        delegated_creds = source_creds.with_scopes(list(scopes)).with_subject(clean_sender)
        return build("gmail", "v1", credentials=delegated_creds, cache_discovery=False)

    request = google.auth.transport.requests.Request()
    try:
        if not source_creds.valid:
            source_creds.refresh(request)
    except (RefreshError, TransportError) as exc:
        raise EmailAuthError(
            f"Falha ao atualizar credenciais ADC antes de assinar JWT para Gmail API: {exc}"
        ) from exc

    resolved_sa_email = (
        service_account_email.strip()
        if service_account_email and service_account_email.strip()
        else getattr(source_creds, "service_account_email", None)
    )
    if not resolved_sa_email or resolved_sa_email == "default":
        raise EmailAuthError(
            "Não foi possível identificar o e-mail da Service Account nas credenciais ADC. "
            "Autentique-se com `--impersonate-service-account=<SA_EMAIL>` ou defina "
            "`GCP_SERVICE_ACCOUNT_EMAIL` no `.env`."
        )

    signer = google.auth.iam.Signer(request, source_creds, resolved_sa_email)
    delegated_creds = service_account.Credentials(
        signer=signer,
        service_account_email=resolved_sa_email,
        token_uri=GOOGLE_OAUTH_TOKEN_URI,
        scopes=list(scopes),
        subject=clean_sender,
    )
    return build("gmail", "v1", credentials=delegated_creds, cache_discovery=False)


def build_bulletin_email_message(
    *,
    sender_email: str,
    recipients: str | list[str],
    target_date: date,
    drive_folder_url: str,
    whatsapp_png_path: str | Path,
    history_root_name: str = DEFAULT_HISTORY_ROOT_NAME,
    sender_display_name: str = DEFAULT_SENDER_DISPLAY_NAME,
) -> EmailMessage:
    """Monta o ``EmailMessage`` multipart (texto + HTML + anexo PNG do WhatsApp)."""
    if not sender_email or not sender_email.strip():
        raise ValueError("sender_email é obrigatório.")
    if not drive_folder_url or not drive_folder_url.strip():
        raise ValueError("drive_folder_url é obrigatório.")

    png_path = Path(whatsapp_png_path)
    if not png_path.is_file():
        raise FileNotFoundError(
            f"Imagem do WhatsApp não encontrada para anexar ao e-mail: {png_path}"
        )

    to_list = parse_recipients(recipients)
    date_br = target_date.strftime("%d/%m/%Y")
    date_iso = target_date.isoformat()
    subject = f"[Boletim Dominical] Arquivos prontos - {date_br}"

    text_body = (
        f"Olá, equipe de comunicação!\n\n"
        f"O boletim dominical referente a {date_br} foi gerado automaticamente:\n"
        f"- Arquivos diagramados salvos no Shared Drive: {history_root_name}/{target_date.year}/{date_iso}\n"
        f"- Boletim do site atualizado.\n\n"
        f"Pasta no Google Drive (arquivos para impressão frente_verso.pdf e impresso_kr.pdf):\n"
        f"{drive_folder_url.strip()}\n\n"
        f"Ação necessária (WhatsApp):\n"
        f"A imagem '{png_path.name}' está em anexo neste e-mail pronta para ser publicada "
        f"no Canal do WhatsApp da Igreja Yonhap.\n\n"
        f"--\n"
        f"Automação Semanal do Boletim — Igreja Yonhap"
    )

    safe_root = html.escape(history_root_name.strip())
    safe_date_br = html.escape(date_br)
    safe_date_iso = html.escape(date_iso)
    safe_url = html.escape(drive_folder_url.strip(), quote=True)
    safe_png_name = html.escape(png_path.name)

    html_body = f"""<!DOCTYPE html>
<html lang="pt-BR">
<body style="font-family: Arial, Helvetica, sans-serif; color: #1f2937; line-height: 1.6; max-width: 640px;">
  <h2 style="color: #0284c7; margin-bottom: 8px;">Boletim Dominical pronto — {safe_date_br}</h2>
  <p>Olá, equipe de comunicação!</p>
  <p>O pipeline automático concluiu a diagramação e publicação do boletim de <strong>{safe_date_br}</strong>:</p>
  <ul>
    <li>Arquivos diagramados salvos no Shared Drive: <code>{safe_root}/{target_date.year}/{safe_date_iso}</code></li>
    <li>Boletim do site atualizado.</li>
  </ul>
  <p style="margin: 20px 0;">
    <a href="{safe_url}"
       style="background-color: #0284c7; color: #ffffff; padding: 10px 18px; text-decoration: none; border-radius: 6px; font-weight: bold; display: inline-block;">
      Abrir pasta {safe_date_iso} no Google Drive
    </a>
  </p>
  <p style="font-size: 13px; color: #4b5563;">
    Link direto: <a href="{safe_url}">{safe_url}</a><br>
    <em>(Contém <code>frente_verso.pdf</code> e <code>impresso_kr.pdf</code> prontos para impressão.)</em>
  </p>
  <div style="background-color: #f0fdf4; border-left: 4px solid #16a34a; padding: 12px 16px; margin-top: 20px;">
    <strong>Canal do WhatsApp:</strong><br>
    A imagem <code>{safe_png_name}</code> já segue <strong>anexa a este e-mail</strong> em alta resolução (300 DPI), pronta para baixar no celular e publicar no Canal do WhatsApp da igreja.
  </div>
  <hr style="border: none; border-top: 1px solid #e5e7eb; margin-top: 24px;">
  <p style="font-size: 12px; color: #6b7280;">Automação Semanal do Boletim — Igreja Yonhap (igrejayonhap.com.br)</p>
</body>
</html>"""

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((sender_display_name, sender_email.strip()))
    msg["To"] = ", ".join(to_list)

    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    png_bytes = png_path.read_bytes()
    msg.add_attachment(
        png_bytes,
        maintype="image",
        subtype="png",
        filename=png_path.name,
    )
    return msg


class EmailNotifier:
    """Envia notificações da automação do boletim via Gmail API v1."""

    def __init__(self, service: Any, sender_email: str) -> None:
        if service is None:
            raise ValueError("Instância de service da Gmail API é obrigatória.")
        if not sender_email or not sender_email.strip():
            raise ValueError("sender_email é obrigatório.")
        self._service = service
        self.sender_email = sender_email.strip()

    @classmethod
    def from_settings(cls, settings: Settings) -> "EmailNotifier":
        """Cria ``EmailNotifier`` autenticado via ADC + Domain-Wide Delegation."""
        service = build_gmail_service(
            sender_email=settings.sender_email,
            service_account_email=settings.gcp_service_account_email or None,
        )
        return cls(service=service, sender_email=settings.sender_email)

    def send_bulletin_ready(
        self,
        *,
        recipients: str | list[str],
        target_date: date,
        drive_folder_url: str,
        whatsapp_png_path: str | Path,
        history_root_name: str = DEFAULT_HISTORY_ROOT_NAME,
    ) -> EmailSendResult:
        """Monta e envia o e-mail de boletim pronto com link do Drive e PNG do WhatsApp em anexo."""
        to_list = parse_recipients(recipients)
        message = build_bulletin_email_message(
            sender_email=self.sender_email,
            recipients=to_list,
            target_date=target_date,
            drive_folder_url=drive_folder_url,
            whatsapp_png_path=whatsapp_png_path,
            history_root_name=history_root_name,
        )

        raw_encoded = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
        logger.info(
            "Enviando e-mail '%s' de %s para %s via Gmail API.",
            message["Subject"],
            self.sender_email,
            ", ".join(to_list),
        )

        try:
            response = (
                self._service.users()
                .messages()
                .send(userId="me", body={"raw": raw_encoded})
                .execute()
            )
        except HttpError as exc:
            raise EmailSendError(
                f"Falha ao enviar e-mail via Gmail API (remetente={self.sender_email}): {exc}"
            ) from exc
        except (RefreshError, TransportError) as exc:
            raise EmailAuthError(
                f"Falha na delegação/assinatura para '{self.sender_email}'. "
                "Verifique: (1) se a própria Service Account possui a role "
                "'roles/iam.serviceAccountTokenCreator' sobre si mesma (iam.serviceAccounts.signBlob); "
                "(2) se o Client ID da Service Account está autorizado em admin.google.com "
                "(Domain-Wide Delegation) com o escopo 'https://www.googleapis.com/auth/gmail.send'; e "
                f"(3) se a Gmail API está ativada no projeto GCP. Detalhe: {exc}"
            ) from exc

        msg_id = str(response.get("id", ""))
        thread_id = str(response.get("threadId", ""))
        logger.info("E-mail enviado com sucesso (messageId=%s).", msg_id)
        return EmailSendResult(
            message_id=msg_id,
            thread_id=thread_id,
            subject=str(message["Subject"]),
            recipients=to_list,
        )


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Utilitário CLI para testar o envio de e-mail via Gmail API."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    send_cmd = sub.add_parser(
        "send-test",
        help="Envia um e-mail real de teste com o PNG do WhatsApp em anexo.",
    )
    send_cmd.add_argument(
        "--to",
        dest="recipient_override",
        default=None,
        help="Destinatário do teste (padrão: NOTIFY_EMAIL_TO do .env).",
    )
    send_cmd.add_argument(
        "--date",
        dest="override_date",
        default=None,
        help="Data do domingo alvo YYYY-MM-DD (padrão: próximo domingo).",
    )
    send_cmd.add_argument(
        "--drive-url",
        default="https://drive.google.com/drive/folders/exemplo",
        help="URL da pasta do Drive a exibir no corpo do e-mail de teste.",
    )
    send_cmd.add_argument(
        "--input-dir",
        type=Path,
        default=Path("output"),
        help="Diretório onde está o arquivo {YYYY-MM-DD}_boletim_whatsapp.png (padrão: output/).",
    )
    return parser


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = _build_cli_parser().parse_args()
    settings = Settings.from_env()

    if args.command == "send-test":
        target_sunday = get_target_sunday(
            override_date=args.override_date,
            timezone_name=settings.timezone,
        )
        png_path = args.input_dir / f"{target_sunday.isoformat()}_boletim_whatsapp.png"
        recipients = args.recipient_override or settings.notify_email_to

        notifier = EmailNotifier.from_settings(settings)
        result = notifier.send_bulletin_ready(
            recipients=recipients,
            target_date=target_sunday,
            drive_folder_url=args.drive_url,
            whatsapp_png_path=png_path,
        )
        print(
            f"E-mail enviado com sucesso! messageId={result.message_id} "
            f"| para={', '.join(result.recipients)}"
        )


if __name__ == "__main__":
    main()
