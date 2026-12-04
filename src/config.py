"""Configuração do projeto, carregamento de variáveis de ambiente e cálculo da data alvo."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

DEFAULT_TIMEZONE = "America/Sao_Paulo"


def get_target_sunday(
    override_date: str | date | None = None,
    reference_date: date | None = None,
    timezone_name: str = DEFAULT_TIMEZONE,
) -> date:
    """Retorna a data do domingo de referência para o boletim.

    Regras:
    - Se ``override_date`` for informado (``YYYY-MM-DD`` ou ``date``), usa essa data diretamente.
    - Se a data de referência já for domingo, retorna a própria data.
    - Se for de segunda a sábado, avança para o domingo imediatamente seguinte.
    """
    if override_date is not None:
        if isinstance(override_date, date) and not isinstance(override_date, datetime):
            return override_date
        if isinstance(override_date, str):
            try:
                return date.fromisoformat(override_date.strip())
            except ValueError as exc:
                raise ValueError(
                    f"Formato de data inválido: '{override_date}'. Use YYYY-MM-DD."
                ) from exc
        raise TypeError("override_date deve ser str (YYYY-MM-DD), date ou None.")

    ref = reference_date
    if ref is None:
        ref = datetime.now(ZoneInfo(timezone_name)).date()

    # Python weekday(): Segunda=0 ... Sábado=5, Domingo=6
    days_until_sunday = (6 - ref.weekday()) % 7
    return ref + timedelta(days=days_until_sunday)


def get_secret(
    secret_name: str,
    project_id: str | None = None,
    version: str = "latest",
) -> str | None:
    """Obtém um segredo via variável de ambiente ou Google Cloud Secret Manager.

    Prioriza a variável de ambiente ``secret_name``; se não definida e ``project_id``
    estiver disponível, tenta buscar no Secret Manager.
    """
    env_value = os.getenv(secret_name)
    if env_value:
        return env_value

    resolved_project = project_id or os.getenv("GCP_PROJECT_ID")
    if not resolved_project:
        return None

    from google.cloud import secretmanager

    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{resolved_project}/secrets/{secret_name}/versions/{version}"
    response = client.access_secret_version(request={"name": name})
    return response.payload.data.decode("utf-8")


def update_secret(
    secret_name: str,
    secret_value: str,
    project_id: str | None = None,
) -> None:
    """Adiciona uma nova versão de segredo no Google Cloud Secret Manager.

    Útil para persistir tokens rotativos (como o ``CANVA_REFRESH_TOKEN``).
    """
    resolved_project = project_id or os.getenv("GCP_PROJECT_ID")
    if not resolved_project:
        raise ValueError("GCP_PROJECT_ID não definido para atualizar o Secret Manager.")

    from google.cloud import secretmanager

    client = secretmanager.SecretManagerServiceClient()
    parent = f"projects/{resolved_project}/secrets/{secret_name}"
    client.add_secret_version(
        request={
            "parent": parent,
            "payload": {"data": secret_value.encode("utf-8")},
        }
    )


@dataclass(frozen=True)
class Settings:
    """Configurações centralizadas da aplicação."""

    gcp_project_id: str = ""
    gcp_region: str = "southamerica-east1"

    # Canva Connect API
    canva_client_id: str = ""
    canva_client_secret: str = ""
    canva_refresh_token: str = ""
    canva_design_id: str = ""
    canva_page_kr: int = 1
    canva_page_pt: int = 2
    canva_export_quality: str = "regular"
    canva_export_width: int | None = None

    # Google Drive (Shared Drive)
    drive_history_folder_id: str = ""
    drive_site_folder_id: str = ""
    drive_site_file_id: str = ""

    # Notificação por E-mail (Gmail API + Domain-Wide Delegation)
    notify_email_to: str = "ypcom.tech@igrejayonhap.com.br"
    sender_email: str = "ypcom@igrejayonhap.com.br"
    gcp_service_account_email: str = ""

    # Execução e caminhos
    timezone: str = DEFAULT_TIMEZONE
    raw_dir: Path = Path(tempfile.gettempdir()) / "canva_raw"
    output_dir: Path = Path(tempfile.gettempdir()) / "output"

    @classmethod
    def from_env(cls, env_file: str | Path | None = None) -> "Settings":
        """Carrega configurações a partir de arquivo ``.env`` (se existir) e env vars."""
        if env_file is not None:
            load_dotenv(dotenv_path=env_file, override=False)
        else:
            load_dotenv(override=False)

        tmp_root = Path(tempfile.gettempdir())
        return cls(
            gcp_project_id=os.getenv("GCP_PROJECT_ID", ""),
            gcp_region=os.getenv("GCP_REGION", "southamerica-east1"),
            canva_client_id=os.getenv("CANVA_CLIENT_ID", ""),
            canva_client_secret=os.getenv("CANVA_CLIENT_SECRET", ""),
            canva_refresh_token=os.getenv("CANVA_REFRESH_TOKEN", ""),
            canva_design_id=os.getenv("CANVA_DESIGN_ID", ""),
            canva_page_kr=int(os.getenv("CANVA_PAGE_KR", "1")),
            canva_page_pt=int(os.getenv("CANVA_PAGE_PT", "2")),
            canva_export_quality=os.getenv("CANVA_EXPORT_QUALITY", "regular"),
            canva_export_width=(
                int(os.getenv("CANVA_EXPORT_WIDTH"))
                if os.getenv("CANVA_EXPORT_WIDTH")
                else None
            ),
            drive_history_folder_id=os.getenv("DRIVE_HISTORY_FOLDER_ID", ""),
            drive_site_folder_id=os.getenv("DRIVE_SITE_FOLDER_ID", ""),
            drive_site_file_id=os.getenv("DRIVE_SITE_FILE_ID", ""),
            notify_email_to=os.getenv(
                "NOTIFY_EMAIL_TO", "ypcom.tech@igrejayonhap.com.br"
            ),
            sender_email=os.getenv(
                "SENDER_EMAIL",
                os.getenv("SMTP_SENDER_EMAIL", "ypcom@igrejayonhap.com.br"),
            ),
            gcp_service_account_email=os.getenv("GCP_SERVICE_ACCOUNT_EMAIL", ""),
            timezone=os.getenv("TZ", DEFAULT_TIMEZONE),
            raw_dir=Path(os.getenv("RAW_DIR", str(tmp_root / "canva_raw"))),
            output_dir=Path(os.getenv("OUTPUT_DIR", str(tmp_root / "output"))),
        )
