"""Orquestrador principal e CLI do pipeline semanal do boletim (Cloud Run Job entrypoint)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Sequence

from src.canva_client import CanvaClient, ExportedPages
from src.config import Settings, get_secret, get_target_sunday
from src.drive_uploader import DrivePublishResult, DriveUploader
from src.email_notifier import EmailNotifier, EmailSendResult
from src.pdf_composer import BulletinArtifacts, compose_bulletin_artifacts

logger = logging.getLogger("boletim.main")


class CloudLoggingJsonFormatter(logging.Formatter):
    """Formata logs em JSON estruturado compatível com Google Cloud Logging."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(),
            "severity": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(*, json_logs: bool | None = None, verbose: bool = False) -> None:
    """Configura logging legível localmente ou JSON estruturado no Cloud Run."""
    use_json = (
        json_logs
        if json_logs is not None
        else bool(os.getenv("CLOUD_RUN_JOB") or os.getenv("K_SERVICE"))
    )
    level = logging.DEBUG if verbose else logging.INFO

    handler = logging.StreamHandler(sys.stdout)
    if use_json:
        handler.setFormatter(CloudLoggingJsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    root.addHandler(handler)

    # Reduz ruído de bibliotecas HTTP verbosas
    logging.getLogger("googleapiclient.discovery").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


@dataclass(frozen=True)
class PipelineResult:
    """Resumo estruturado da execução do pipeline."""

    target_date: date
    dry_run: bool
    artifacts: BulletinArtifacts
    drive_result: DrivePublishResult | None = None
    email_result: EmailSendResult | None = None
    email_error: str | None = None
    elapsed_seconds: float = 0.0


def _resolve_runtime_settings(base_settings: Settings) -> Settings:
    """Em Cloud Run, busca sempre a versão ``latest`` de segredos críticos caso necessário."""
    is_cloud_run = bool(os.getenv("CLOUD_RUN_JOB") or os.getenv("K_SERVICE"))
    project_id = base_settings.gcp_project_id

    if not project_id or project_id == "seu-projeto-gcp":
        return base_settings

    # No Cloud Run, garante leitura fresca do CANVA_REFRESH_TOKEN (rotativo) no Secret Manager
    refresh_token = base_settings.canva_refresh_token
    if is_cloud_run or not refresh_token:
        # Ignora env var estática no Cloud Run para buscar sempre a versão latest rotacionada
        if is_cloud_run and project_id:
            try:
                from google.cloud import secretmanager

                sm_client = secretmanager.SecretManagerServiceClient()
                secret_path = (
                    f"projects/{project_id}/secrets/CANVA_REFRESH_TOKEN/versions/latest"
                )
                resp = sm_client.access_secret_version(request={"name": secret_path})
                refresh_token = resp.payload.data.decode("utf-8").strip()
            except Exception as exc:  # pragma: no cover - fallback seguro para env var
                logger.warning(
                    "Não foi possível ler CANVA_REFRESH_TOKEN direto do Secret Manager "
                    "(usando variável de ambiente): %s",
                    exc,
                )
        elif not refresh_token:
            fetched = get_secret("CANVA_REFRESH_TOKEN", project_id=project_id)
            if fetched:
                refresh_token = fetched.strip()

    client_id = base_settings.canva_client_id or (
        get_secret("CANVA_CLIENT_ID", project_id=project_id) or ""
    )
    client_secret = base_settings.canva_client_secret or (
        get_secret("CANVA_CLIENT_SECRET", project_id=project_id) or ""
    )

    return Settings(
        gcp_project_id=base_settings.gcp_project_id,
        gcp_region=base_settings.gcp_region,
        canva_client_id=client_id,
        canva_client_secret=client_secret,
        canva_refresh_token=refresh_token,
        canva_design_id=base_settings.canva_design_id,
        canva_page_kr=base_settings.canva_page_kr,
        canva_page_pt=base_settings.canva_page_pt,
        canva_export_quality=base_settings.canva_export_quality,
        canva_export_width=base_settings.canva_export_width,
        drive_history_folder_id=base_settings.drive_history_folder_id,
        drive_site_folder_id=base_settings.drive_site_folder_id,
        drive_site_file_id=base_settings.drive_site_file_id,
        notify_email_to=base_settings.notify_email_to,
        sender_email=base_settings.sender_email,
        gcp_service_account_email=base_settings.gcp_service_account_email,
        timezone=base_settings.timezone,
        raw_dir=base_settings.raw_dir,
        output_dir=base_settings.output_dir,
    )


def run_pipeline(
    settings: Settings,
    *,
    override_date: str | date | None = None,
    dry_run: bool = False,
    skip_email: bool = False,
    recipient_override: str | None = None,
    local_images: tuple[Path, Path] | None = None,
    output_dir_override: Path | None = None,
    canva_client: CanvaClient | None = None,
    drive_uploader: DriveUploader | None = None,
    email_notifier: EmailNotifier | None = None,
) -> PipelineResult:
    """Executa o fluxo ponta a ponta de geração e distribuição do boletim semanal."""
    started_at = time.monotonic()
    effective_settings = _resolve_runtime_settings(settings)

    # Etapa 0: Resolução da Data Alvo (Domingo de Referência)
    target_sunday = get_target_sunday(
        override_date=override_date,
        timezone_name=effective_settings.timezone,
    )
    output_dir = output_dir_override or effective_settings.output_dir
    raw_dir = effective_settings.raw_dir

    mode_label = "DRY-RUN (sem Drive/E-mail)" if dry_run else "PRODUÇÃO"
    logger.info(
        "Iniciando pipeline do boletim | domingo=%s (%s) | modo=%s",
        target_sunday.isoformat(),
        target_sunday.strftime("%d/%m/%Y"),
        mode_label,
    )

    # Etapa 1: Extração do Canva (ou imagens locais de teste)
    if local_images is not None:
        kr_img, pt_img = local_images
        logger.info(
            "[Etapa 1/4] Usando imagens locais informadas: KR=%s | PT=%s",
            kr_img,
            pt_img,
        )
        exported = ExportedPages(kr_path=Path(kr_img), pt_path=Path(pt_img))
    else:
        logger.info(
            "[Etapa 1/4] Exportando páginas KR (pág. %d) e PT (pág. %d) do design '%s' no Canva...",
            effective_settings.canva_page_kr,
            effective_settings.canva_page_pt,
            effective_settings.canva_design_id,
        )
        active_canva = canva_client or CanvaClient.from_settings(effective_settings)
        exported = active_canva.export_bulletin_pages(
            design_id=effective_settings.canva_design_id,
            output_dir=raw_dir,
            page_kr=effective_settings.canva_page_kr,
            page_pt=effective_settings.canva_page_pt,
            export_quality=effective_settings.canva_export_quality,
            width=effective_settings.canva_export_width,
        )
        logger.info(
            "[Etapa 1/4] Páginas baixadas: KR=%s | PT=%s",
            exported.kr_path,
            exported.pt_path,
        )

    # Etapa 2: Diagramação Geométrica e Artefatos
    logger.info("[Etapa 2/4] Compondo os 4 artefatos em %s...", output_dir)
    artifacts = compose_bulletin_artifacts(
        kr_image_path=exported.kr_path,
        pt_image_path=exported.pt_path,
        target_date=target_sunday,
        output_dir=output_dir,
    )
    for artifact_file in artifacts.all_files():
        size_kb = artifact_file.stat().st_size / 1024.0
        logger.info(" - Artefato gerado: %s (%.1f KB)", artifact_file, size_kb)

    if dry_run:
        elapsed = time.monotonic() - started_at
        logger.info(
            "Execução DRY-RUN concluída em %.1fs. Etapas 3 (Google Drive) e 4 (E-mail) ignoradas.",
            elapsed,
        )
        return PipelineResult(
            target_date=target_sunday,
            dry_run=True,
            artifacts=artifacts,
            elapsed_seconds=elapsed,
        )

    # Etapa 3: Upload e Atualização no Google Drive (Shared Drive + Site)
    logger.info("[Etapa 3/4] Publicando artefatos no Google Drive e atualizando site...")
    active_drive = drive_uploader or DriveUploader.from_default_credentials()
    drive_result = active_drive.publish_bulletin(
        artifacts=artifacts,
        history_root_id=effective_settings.drive_history_folder_id,
        site_file_id=effective_settings.drive_site_file_id,
    )
    logger.info(
        "[Etapa 3/4] Publicação concluída | pasta=%s/%s (%s) | site=%s (id=%s)",
        drive_result.year_folder.name,
        drive_result.week_folder.name,
        drive_result.week_folder.web_view_link,
        drive_result.site_file.name,
        drive_result.site_file.id,
    )

    # Etapa 4: Notificação por E-mail (isolada com try/except para resiliência)
    email_result: EmailSendResult | None = None
    email_error: str | None = None

    if skip_email:
        logger.info("[Etapa 4/4] Envio de e-mail ignorado por flag --skip-email.")
    else:
        recipients = recipient_override or effective_settings.notify_email_to
        logger.info("[Etapa 4/4] Disparando notificação por e-mail para %s...", recipients)
        try:
            active_notifier = email_notifier or EmailNotifier.from_settings(
                effective_settings
            )
            email_result = active_notifier.send_bulletin_ready(
                recipients=recipients,
                target_date=target_sunday,
                drive_folder_url=drive_result.week_folder.web_view_link,
                whatsapp_png_path=artifacts.whatsapp_png,
            )
            logger.info(
                "[Etapa 4/4] Notificação enviada com sucesso (messageId=%s).",
                email_result.message_id,
            )
        except Exception as exc:
            email_error = str(exc)
            logger.exception(
                "[Etapa 4/4] Falha ao enviar e-mail de notificação (uploads no Drive e "
                "atualização do site foram preservados): %s",
                exc,
            )

    elapsed = time.monotonic() - started_at
    logger.info("Pipeline finalizado com sucesso em %.1fs.", elapsed)
    return PipelineResult(
        target_date=target_sunday,
        dry_run=False,
        artifacts=artifacts,
        drive_result=drive_result,
        email_result=email_result,
        email_error=email_error,
        elapsed_seconds=elapsed,
    )


def build_cli_parser() -> argparse.ArgumentParser:
    """Constrói o parser de argumentos de linha de comando do orquestrador."""
    parser = argparse.ArgumentParser(
        prog="yp-boletim-auto",
        description="Pipeline automático semanal do boletim de culto da Igreja Yonhap.",
    )
    parser.add_argument(
        "--date",
        dest="override_date",
        default=None,
        help="Sobrescreve a data alvo do domingo no formato YYYY-MM-DD.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Executa extração e diagramação local sem enviar ao Google Drive nem disparar e-mail.",
    )
    parser.add_argument(
        "--skip-email",
        action="store_true",
        help="Atualiza Google Drive e site normalmente, mas não envia o e-mail de notificação.",
    )
    parser.add_argument(
        "--to",
        dest="recipient_override",
        default=None,
        help="Sobrescreve o destinatário do e-mail (padrão: NOTIFY_EMAIL_TO).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Sobrescreve o diretório de saída dos 4 artefatos (útil em --dry-run local).",
    )
    parser.add_argument(
        "--local-images",
        nargs=2,
        metavar=("KR_PNG", "PT_PNG"),
        type=Path,
        default=None,
        help="Usa arquivos locais KR e PT em vez de baixar da API do Canva.",
    )
    parser.add_argument(
        "--json-logs",
        action="store_true",
        default=None,
        help="Força saída de logs em JSON estruturado (ativado automaticamente no Cloud Run).",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Ativa logs detalhados em nível DEBUG.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint CLI e do Cloud Run Job (retorna 0 em sucesso, 1 em erro crítico)."""
    args = build_cli_parser().parse_args(argv)
    configure_logging(json_logs=args.json_logs, verbose=args.verbose)

    try:
        settings = Settings.from_env()
        local_imgs = (
            (args.local_images[0], args.local_images[1])
            if args.local_images is not None
            else None
        )
        run_pipeline(
            settings=settings,
            override_date=args.override_date,
            dry_run=args.dry_run,
            skip_email=args.skip_email,
            recipient_override=args.recipient_override,
            local_images=local_imgs,
            output_dir_override=args.output_dir,
        )
        return 0
    except Exception as exc:
        logger.exception("Execução abortada por falha crítica: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
