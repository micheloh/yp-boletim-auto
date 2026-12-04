"""Cliente Google Drive API v3 para publicação do boletim no Shared Drive e atualização do site."""

from __future__ import annotations

import argparse
import logging
import mimetypes
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import google.auth
from google.auth.exceptions import DefaultCredentialsError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from src.config import Settings, get_target_sunday
from src.pdf_composer import BulletinArtifacts

logger = logging.getLogger(__name__)

DRIVE_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/drive",)
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"

_EXPLICIT_MIME_TYPES: dict[str, str] = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


class DriveError(RuntimeError):
    """Erro genérico nas operações com a Google Drive API."""


class DriveAuthError(DriveError):
    """Erro ao obter credenciais ADC para a Google Drive API."""


class DriveUploadError(DriveError):
    """Erro ao criar/buscar pastas ou enviar/atualizar arquivos no Google Drive."""


@dataclass(frozen=True)
class DriveFolderInfo:
    """Metadados essenciais de uma pasta no Google Drive."""

    id: str
    name: str
    web_view_link: str


@dataclass(frozen=True)
class DriveUploadedFile:
    """Resultado do upload ou atualização de um arquivo no Google Drive."""

    id: str
    name: str
    web_view_link: str
    updated_existing: bool


@dataclass(frozen=True)
class DrivePublishResult:
    """Resultado completo da etapa de publicação no Google Drive."""

    year_folder: DriveFolderInfo
    week_folder: DriveFolderInfo
    history_files: list[DriveUploadedFile]
    site_file: DriveUploadedFile


def _escape_query_literal(value: str) -> str:
    """Escapa barras invertidas e aspas simples para queries ``q`` da Drive API v3."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _guess_mime_type(file_path: Path) -> str:
    suffix = file_path.suffix.lower()
    if suffix in _EXPLICIT_MIME_TYPES:
        return _EXPLICIT_MIME_TYPES[suffix]
    guessed, _ = mimetypes.guess_type(str(file_path))
    return guessed or "application/octet-stream"


def build_drive_service(scopes: tuple[str, ...] = DRIVE_SCOPES) -> Any:
    """Constrói o serviço ``drive v3`` usando Application Default Credentials (keyless)."""
    try:
        credentials, _ = google.auth.default(scopes=list(scopes))
    except DefaultCredentialsError as exc:
        raise DriveAuthError(
            "Credenciais ADC do Google Cloud não encontradas. "
            "Localmente, execute: gcloud auth application-default login "
            "--impersonate-service-account=<SERVICE_ACCOUNT_EMAIL> "
            '--scopes="https://www.googleapis.com/auth/cloud-platform,'
            'https://www.googleapis.com/auth/drive"'
        ) from exc

    return build("drive", "v3", credentials=credentials, cache_discovery=False)


class DriveUploader:
    """Gerencia pastas históricas ``{YYYY}/{YYYY-MM-DD}`` e atualização in-place do ``boletim.pdf``."""

    def __init__(self, service: Any) -> None:
        if service is None:
            raise ValueError("Instância de service da Google Drive API é obrigatória.")
        self._service = service

    @classmethod
    def from_default_credentials(cls) -> "DriveUploader":
        """Instancia ``DriveUploader`` usando Application Default Credentials."""
        return cls(service=build_drive_service())

    def _list_items(self, query: str, fields: str = "files(id, name, webViewLink)") -> list[dict[str, Any]]:
        try:
            response = (
                self._service.files()
                .list(
                    q=query,
                    fields=fields,
                    corpora="allDrives",
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                    pageSize=10,
                )
                .execute()
            )
        except HttpError as exc:
            raise DriveUploadError(f"Erro ao listar itens no Google Drive: {exc}") from exc
        return list(response.get("files") or [])

    def ensure_folder(self, name: str, parent_id: str) -> DriveFolderInfo:
        """Busca uma subpasta ativa pelo nome dentro de ``parent_id`` ou a cria caso não exista."""
        if not name or not name.strip():
            raise ValueError("Nome da pasta não pode ser vazio.")
        if not parent_id or not parent_id.strip():
            raise DriveUploadError("ID da pasta pai (parent_id) não informado.")

        safe_name = _escape_query_literal(name.strip())
        safe_parent = _escape_query_literal(parent_id.strip())
        query = (
            f"mimeType = '{FOLDER_MIME_TYPE}' "
            f"and trashed = false "
            f"and name = '{safe_name}' "
            f"and '{safe_parent}' in parents"
        )

        existing = self._list_items(query)
        if existing:
            folder = existing[0]
            logger.info(
                "Pasta existente reutilizada no Drive: '%s' (id=%s).",
                folder["name"],
                folder["id"],
            )
            return DriveFolderInfo(
                id=folder["id"],
                name=folder["name"],
                web_view_link=folder.get("webViewLink", ""),
            )

        logger.info("Criando nova pasta '%s' dentro de parent_id=%s.", name, parent_id)
        try:
            created = (
                self._service.files()
                .create(
                    body={
                        "name": name.strip(),
                        "mimeType": FOLDER_MIME_TYPE,
                        "parents": [parent_id.strip()],
                    },
                    fields="id, name, webViewLink",
                    supportsAllDrives=True,
                )
                .execute()
            )
        except HttpError as exc:
            raise DriveUploadError(
                f"Falha ao criar pasta '{name}' em '{parent_id}': {exc}"
            ) from exc

        return DriveFolderInfo(
            id=created["id"],
            name=created["name"],
            web_view_link=created.get("webViewLink", ""),
        )

    def ensure_week_folder(
        self,
        history_root_id: str,
        target_date: date,
    ) -> tuple[DriveFolderInfo, DriveFolderInfo]:
        """Garante a hierarquia ``{YYYY}/{YYYY-MM-DD}`` dentro da pasta raiz de boletins."""
        if not history_root_id or not history_root_id.strip():
            raise DriveUploadError("DRIVE_HISTORY_FOLDER_ID não configurado.")

        year_name = f"{target_date.year:04d}"
        week_name = target_date.isoformat()

        year_folder = self.ensure_folder(name=year_name, parent_id=history_root_id)
        week_folder = self.ensure_folder(name=week_name, parent_id=year_folder.id)
        return year_folder, week_folder

    def upsert_file(
        self,
        local_path: str | Path,
        parent_id: str,
        *,
        mime_type: str | None = None,
    ) -> DriveUploadedFile:
        """Cria ou atualiza (se já existir com o mesmo nome em ``parent_id``) um arquivo no Drive."""
        path = Path(local_path)
        if not path.is_file():
            raise FileNotFoundError(f"Arquivo local não encontrado para upload: {path}")
        if not parent_id or not parent_id.strip():
            raise DriveUploadError("parent_id não informado para upload de arquivo.")

        resolved_mime = mime_type or _guess_mime_type(path)
        media = MediaFileUpload(str(path), mimetype=resolved_mime, resumable=True)

        safe_name = _escape_query_literal(path.name)
        safe_parent = _escape_query_literal(parent_id.strip())
        query = (
            f"mimeType != '{FOLDER_MIME_TYPE}' "
            f"and trashed = false "
            f"and name = '{safe_name}' "
            f"and '{safe_parent}' in parents"
        )

        existing = self._list_items(query)
        try:
            if existing:
                target_id = existing[0]["id"]
                logger.info(
                    "Atualizando arquivo existente '%s' (id=%s) na pasta %s.",
                    path.name,
                    target_id,
                    parent_id,
                )
                result = (
                    self._service.files()
                    .update(
                        fileId=target_id,
                        media_body=media,
                        fields="id, name, webViewLink",
                        supportsAllDrives=True,
                    )
                    .execute()
                )
                updated_existing = True
            else:
                logger.info(
                    "Enviando novo arquivo '%s' para a pasta %s.",
                    path.name,
                    parent_id,
                )
                result = (
                    self._service.files()
                    .create(
                        body={
                            "name": path.name,
                            "parents": [parent_id.strip()],
                        },
                        media_body=media,
                        fields="id, name, webViewLink",
                        supportsAllDrives=True,
                    )
                    .execute()
                )
                updated_existing = False
        except HttpError as exc:
            raise DriveUploadError(
                f"Falha ao enviar/atualizar '{path.name}' no Google Drive: {exc}"
            ) from exc

        return DriveUploadedFile(
            id=result["id"],
            name=result["name"],
            web_view_link=result.get("webViewLink", ""),
            updated_existing=updated_existing,
        )

    def update_site_bulletin(
        self,
        site_file_id: str,
        compacto_pdf_path: str | Path,
    ) -> DriveUploadedFile:
        """Substitui in-place o conteúdo binário do ``boletim.pdf`` do site preservando nome e ID."""
        if not site_file_id or not site_file_id.strip():
            raise DriveUploadError("DRIVE_SITE_FILE_ID não configurado.")

        pdf_path = Path(compacto_pdf_path)
        if not pdf_path.is_file():
            raise FileNotFoundError(
                f"PDF compacto não encontrado para atualizar o site: {pdf_path}"
            )

        media = MediaFileUpload(
            str(pdf_path), mimetype="application/pdf", resumable=True
        )
        logger.info(
            "Atualizando in-place o boletim do site (fileId=%s) com '%s'.",
            site_file_id,
            pdf_path.name,
        )
        try:
            # Nenhum body (name/parents) é enviado: preserva nome `boletim.pdf` e link embedado
            result = (
                self._service.files()
                .update(
                    fileId=site_file_id.strip(),
                    media_body=media,
                    fields="id, name, webViewLink",
                    supportsAllDrives=True,
                )
                .execute()
            )
        except HttpError as exc:
            raise DriveUploadError(
                f"Falha ao atualizar in-place o boletim do site (fileId={site_file_id}): {exc}"
            ) from exc

        return DriveUploadedFile(
            id=result["id"],
            name=result["name"],
            web_view_link=result.get("webViewLink", ""),
            updated_existing=True,
        )

    def publish_bulletin(
        self,
        artifacts: BulletinArtifacts,
        history_root_id: str,
        site_file_id: str,
    ) -> DrivePublishResult:
        """Publica os 4 artefatos em ``{YYYY}/{YYYY-MM-DD}`` e atualiza o ``boletim.pdf`` do site."""
        if not history_root_id or not history_root_id.strip():
            raise DriveUploadError("DRIVE_HISTORY_FOLDER_ID não configurado.")
        if not site_file_id or not site_file_id.strip():
            raise DriveUploadError("DRIVE_SITE_FILE_ID não configurado.")

        for artifact_path in artifacts.all_files():
            if not artifact_path.is_file():
                raise FileNotFoundError(
                    f"Artefato obrigatório ausente antes do upload: {artifact_path}"
                )

        year_folder, week_folder = self.ensure_week_folder(
            history_root_id=history_root_id,
            target_date=artifacts.target_date,
        )

        uploaded_history = [
            self.upsert_file(file_path, parent_id=week_folder.id)
            for file_path in artifacts.all_files()
        ]
        updated_site = self.update_site_bulletin(
            site_file_id=site_file_id,
            compacto_pdf_path=artifacts.compacto_pdf,
        )

        return DrivePublishResult(
            year_folder=year_folder,
            week_folder=week_folder,
            history_files=uploaded_history,
            site_file=updated_site,
        )

    def verify_access(
        self,
        history_root_id: str,
        site_file_id: str,
        site_folder_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Verifica permissões de leitura nos recursos configurados no Shared Drive (sem escrita)."""
        if not history_root_id or not history_root_id.strip():
            raise DriveUploadError("DRIVE_HISTORY_FOLDER_ID não configurado.")
        if not site_file_id or not site_file_id.strip():
            raise DriveUploadError("DRIVE_SITE_FILE_ID não configurado.")

        try:
            history_meta = (
                self._service.files()
                .get(
                    fileId=history_root_id.strip(),
                    fields="id, name, mimeType, webViewLink, driveId",
                    supportsAllDrives=True,
                )
                .execute()
            )
            if history_meta.get("mimeType") != FOLDER_MIME_TYPE:
                raise DriveUploadError(
                    f"DRIVE_HISTORY_FOLDER_ID ({history_root_id}) não é uma pasta "
                    f"(mimeType={history_meta.get('mimeType')})."
                )

            site_file_meta = (
                self._service.files()
                .get(
                    fileId=site_file_id.strip(),
                    fields="id, name, mimeType, parents, webViewLink, driveId",
                    supportsAllDrives=True,
                )
                .execute()
            )

            report: dict[str, dict[str, Any]] = {
                "history_root": history_meta,
                "site_file": site_file_meta,
            }

            if site_folder_id and site_folder_id.strip():
                site_folder_meta = (
                    self._service.files()
                    .get(
                        fileId=site_folder_id.strip(),
                        fields="id, name, mimeType, webViewLink, driveId",
                        supportsAllDrives=True,
                    )
                    .execute()
                )
                parents = site_file_meta.get("parents") or []
                if parents and site_folder_id.strip() not in parents:
                    raise DriveUploadError(
                        f"O arquivo do site '{site_file_meta.get('name')}' ({site_file_id}) "
                        f"não pertence à pasta DRIVE_SITE_FOLDER_ID ({site_folder_id})."
                    )
                report["site_folder"] = site_folder_meta

            return report
        except HttpError as exc:
            raise DriveUploadError(
                f"Falha na verificação de acesso ao Google Drive: {exc}"
            ) from exc


def _resolve_local_artifacts(input_dir: Path, target_date: date) -> BulletinArtifacts:
    prefix = target_date.isoformat()
    return BulletinArtifacts(
        target_date=target_date,
        frente_verso_pdf=input_dir / f"{prefix}_frente_verso.pdf",
        compacto_pdf=input_dir / f"{prefix}_compacto.pdf",
        impresso_kr_pdf=input_dir / f"{prefix}_impresso_kr.pdf",
        whatsapp_png=input_dir / f"{prefix}_boletim_whatsapp.png",
    )


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Utilitário CLI do Google Drive Uploader (verificação de acesso e upload)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser(
        "check",
        help="Valida autenticação ADC e permissões de leitura nos IDs do Drive sem alterar arquivos.",
    )

    upload_cmd = sub.add_parser(
        "upload",
        help="Publica os 4 artefatos locais no Shared Drive ({YYYY}/{YYYY-MM-DD}) e atualiza o site.",
    )
    upload_cmd.add_argument(
        "--date",
        dest="override_date",
        default=None,
        help="Data do domingo alvo no formato YYYY-MM-DD (padrão: próximo domingo).",
    )
    upload_cmd.add_argument(
        "--input-dir",
        type=Path,
        default=Path("output"),
        help="Diretório contendo os 4 artefatos gerados (padrão: output/).",
    )
    return parser


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = _build_cli_parser().parse_args()
    settings = Settings.from_env()
    uploader = DriveUploader.from_default_credentials()

    if args.command == "check":
        report = uploader.verify_access(
            history_root_id=settings.drive_history_folder_id,
            site_file_id=settings.drive_site_file_id,
            site_folder_id=settings.drive_site_folder_id or None,
        )
        print("Acesso ao Google Drive validado com sucesso:")
        print(
            f" - Pasta Boletim (histórico): {report['history_root']['name']} "
            f"(id={report['history_root']['id']})"
        )
        print(
            f" - Arquivo do site: {report['site_file']['name']} "
            f"(id={report['site_file']['id']})"
        )
        if "site_folder" in report:
            print(
                f" - Pasta do site: {report['site_folder']['name']} "
                f"(id={report['site_folder']['id']})"
            )
    elif args.command == "upload":
        target_sunday = get_target_sunday(
            override_date=args.override_date,
            timezone_name=settings.timezone,
        )
        artifacts = _resolve_local_artifacts(args.input_dir, target_sunday)
        result = uploader.publish_bulletin(
            artifacts=artifacts,
            history_root_id=settings.drive_history_folder_id,
            site_file_id=settings.drive_site_file_id,
        )
        print(f"Pasta do ano: {result.year_folder.name} (id={result.year_folder.id})")
        print(
            f"Pasta da semana: {result.week_folder.name} "
            f"-> {result.week_folder.web_view_link}"
        )
        for item in result.history_files:
            action = "atualizado" if item.updated_existing else "criado"
            print(f" - [{action}] {item.name} (id={item.id})")
        print(
            f"Site atualizado in-place: {result.site_file.name} "
            f"(id={result.site_file.id})"
        )


if __name__ == "__main__":
    main()
