"""Testes unitários para o módulo Google Drive Uploader (Shared Drive + hierarquia anual)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from google.auth.exceptions import DefaultCredentialsError

from src.drive_uploader import (
    FOLDER_MIME_TYPE,
    DriveAuthError,
    DriveUploader,
    DriveUploadError,
    build_drive_service,
)
from src.pdf_composer import BulletinArtifacts


def _make_dummy_artifacts(base_dir: Path, target_date: date) -> BulletinArtifacts:
    prefix = target_date.isoformat()
    fv = base_dir / f"{prefix}_frente_verso.pdf"
    comp = base_dir / f"{prefix}_compacto.pdf"
    kr = base_dir / f"{prefix}_impresso_kr.pdf"
    wa = base_dir / f"{prefix}_boletim_whatsapp.png"

    fv.write_bytes(b"%PDF-1.7 frente_verso")
    comp.write_bytes(b"%PDF-1.7 compacto")
    kr.write_bytes(b"%PDF-1.7 impresso_kr")
    wa.write_bytes(b"\x89PNG whatsapp")

    return BulletinArtifacts(
        target_date=target_date,
        frente_verso_pdf=fv,
        compacto_pdf=comp,
        impresso_kr_pdf=kr,
        whatsapp_png=wa,
    )


def _exec_result(payload: dict[str, Any]) -> MagicMock:
    req = MagicMock()
    req.execute.return_value = payload
    return req


class TestDriveAuth:
    def test_missing_adc_raises_drive_auth_error(self) -> None:
        with patch(
            "src.drive_uploader.google.auth.default",
            side_effect=DefaultCredentialsError("No ADC"),
        ):
            with pytest.raises(DriveAuthError, match="Credenciais ADC"):
                build_drive_service()


class TestDriveHierarchyAndPublish:
    def test_publish_creates_year_and_week_folders_when_missing(
        self, tmp_path: Path
    ) -> None:
        target = date(2027, 1, 3)
        artifacts = _make_dummy_artifacts(tmp_path, target)

        service = MagicMock()
        files_resource = service.files.return_value

        # 6 listagens vazias: ano 2027, semana 2027-01-03 e 4 arquivos novos
        files_resource.list.side_effect = [
            _exec_result({"files": []}) for _ in range(6)
        ]

        # 6 criações: pasta 2027, pasta 2027-01-03 e os 4 artefatos
        files_resource.create.side_effect = [
            _exec_result(
                {
                    "id": "folder-2027",
                    "name": "2027",
                    "webViewLink": "https://drive.google.com/drive/folders/folder-2027",
                }
            ),
            _exec_result(
                {
                    "id": "folder-week",
                    "name": "2027-01-03",
                    "webViewLink": "https://drive.google.com/drive/folders/folder-week",
                }
            ),
            _exec_result(
                {
                    "id": "file-fv",
                    "name": artifacts.frente_verso_pdf.name,
                    "webViewLink": "https://drive.google.com/file/d/file-fv/view",
                }
            ),
            _exec_result(
                {
                    "id": "file-comp",
                    "name": artifacts.compacto_pdf.name,
                    "webViewLink": "https://drive.google.com/file/d/file-comp/view",
                }
            ),
            _exec_result(
                {
                    "id": "file-kr",
                    "name": artifacts.impresso_kr_pdf.name,
                    "webViewLink": "https://drive.google.com/file/d/file-kr/view",
                }
            ),
            _exec_result(
                {
                    "id": "file-wa",
                    "name": artifacts.whatsapp_png.name,
                    "webViewLink": "https://drive.google.com/file/d/file-wa/view",
                }
            ),
        ]

        # 1 update in-place para o boletim.pdf do site
        files_resource.update.return_value = _exec_result(
            {
                "id": "site-boletim-id",
                "name": "boletim.pdf",
                "webViewLink": "https://drive.google.com/file/d/site-boletim-id/view",
            }
        )

        uploader = DriveUploader(service=service)
        result = uploader.publish_bulletin(
            artifacts=artifacts,
            history_root_id="root-boletim-id",
            site_file_id="site-boletim-id",
        )

        assert result.year_folder.id == "folder-2027"
        assert result.year_folder.name == "2027"
        assert result.week_folder.id == "folder-week"
        assert (
            result.week_folder.web_view_link
            == "https://drive.google.com/drive/folders/folder-week"
        )
        assert len(result.history_files) == 4
        assert all(not f.updated_existing for f in result.history_files)
        assert result.site_file.id == "site-boletim-id"
        assert result.site_file.name == "boletim.pdf"

        # Confere encadeamento de parents: root -> 2027 -> 2027-01-03 -> arquivos
        year_create_body = files_resource.create.call_args_list[0].kwargs["body"]
        week_create_body = files_resource.create.call_args_list[1].kwargs["body"]
        first_file_body = files_resource.create.call_args_list[2].kwargs["body"]
        assert year_create_body == {
            "name": "2027",
            "mimeType": FOLDER_MIME_TYPE,
            "parents": ["root-boletim-id"],
        }
        assert week_create_body == {
            "name": "2027-01-03",
            "mimeType": FOLDER_MIME_TYPE,
            "parents": ["folder-2027"],
        }
        assert first_file_body["parents"] == ["folder-week"]

        # Confere que update do site NÃO envia body (preserva nome e pasta do embed)
        site_update_kwargs = files_resource.update.call_args.kwargs
        assert site_update_kwargs["fileId"] == "site-boletim-id"
        assert site_update_kwargs["supportsAllDrives"] is True
        assert "body" not in site_update_kwargs

        # Confere flags de Shared Drive em todas as listagens e criações
        for list_call in files_resource.list.call_args_list:
            assert list_call.kwargs["supportsAllDrives"] is True
            assert list_call.kwargs["includeItemsFromAllDrives"] is True
            assert list_call.kwargs["corpora"] == "allDrives"
        for create_call in files_resource.create.call_args_list:
            assert create_call.kwargs["supportsAllDrives"] is True

    def test_publish_reuses_existing_year_and_creates_only_week(
        self, tmp_path: Path
    ) -> None:
        target = date(2026, 12, 6)
        artifacts = _make_dummy_artifacts(tmp_path, target)

        service = MagicMock()
        files_resource = service.files.return_value

        files_resource.list.side_effect = [
            # Ano 2026 já existe
            _exec_result(
                {
                    "files": [
                        {
                            "id": "existing-2026",
                            "name": "2026",
                            "webViewLink": "https://drive.google.com/drive/folders/existing-2026",
                        }
                    ]
                }
            ),
            # Semana ainda não existe + 4 arquivos ainda não existem
            _exec_result({"files": []}),
            _exec_result({"files": []}),
            _exec_result({"files": []}),
            _exec_result({"files": []}),
            _exec_result({"files": []}),
        ]

        # Apenas 5 criações: pasta da semana + 4 arquivos (NÃO recria a pasta 2026)
        files_resource.create.side_effect = [
            _exec_result(
                {
                    "id": "week-1206",
                    "name": "2026-12-06",
                    "webViewLink": "https://drive.google.com/drive/folders/week-1206",
                }
            ),
            *[
                _exec_result(
                    {"id": f"f-{idx}", "name": p.name, "webViewLink": f"https://d/{idx}"}
                )
                for idx, p in enumerate(artifacts.all_files())
            ],
        ]
        files_resource.update.return_value = _exec_result(
            {"id": "site-id", "name": "boletim.pdf", "webViewLink": "https://d/site"}
        )

        uploader = DriveUploader(service=service)
        result = uploader.publish_bulletin(artifacts, "root-id", "site-id")

        assert result.year_folder.id == "existing-2026"
        assert result.week_folder.id == "week-1206"
        assert files_resource.create.call_count == 5
        week_create_body = files_resource.create.call_args_list[0].kwargs["body"]
        assert week_create_body["parents"] == ["existing-2026"]

    def test_publish_updates_existing_files_on_saturday_rerun(
        self, tmp_path: Path
    ) -> None:
        target = date(2026, 12, 6)
        artifacts = _make_dummy_artifacts(tmp_path, target)

        service = MagicMock()
        files_resource = service.files.return_value

        files_resource.list.side_effect = [
            _exec_result(
                {"files": [{"id": "yr-2026", "name": "2026", "webViewLink": "u1"}]}
            ),
            _exec_result(
                {
                    "files": [
                        {"id": "wk-1206", "name": "2026-12-06", "webViewLink": "u2"}
                    ]
                }
            ),
            *[
                _exec_result(
                    {
                        "files": [
                            {"id": f"existing-{i}", "name": p.name, "webViewLink": "u"}
                        ]
                    }
                )
                for i, p in enumerate(artifacts.all_files())
            ],
        ]

        files_resource.update.side_effect = [
            *[
                _exec_result(
                    {"id": f"existing-{i}", "name": p.name, "webViewLink": "u"}
                )
                for i, p in enumerate(artifacts.all_files())
            ],
            _exec_result(
                {"id": "site-id", "name": "boletim.pdf", "webViewLink": "usite"}
            ),
        ]

        uploader = DriveUploader(service=service)
        result = uploader.publish_bulletin(artifacts, "root-id", "site-id")

        assert files_resource.create.call_count == 0
        assert files_resource.update.call_count == 5
        assert all(f.updated_existing for f in result.history_files)


class TestDriveVerifyAndValidation:
    def test_verify_access_checks_folder_and_optional_site_parent(self) -> None:
        service = MagicMock()
        files_resource = service.files.return_value
        files_resource.get.side_effect = [
            _exec_result(
                {
                    "id": "hist-root",
                    "name": "Boletim",
                    "mimeType": FOLDER_MIME_TYPE,
                }
            ),
            _exec_result(
                {
                    "id": "site-file",
                    "name": "boletim.pdf",
                    "mimeType": "application/pdf",
                    "parents": ["site-folder"],
                }
            ),
            _exec_result(
                {
                    "id": "site-folder",
                    "name": "Site",
                    "mimeType": FOLDER_MIME_TYPE,
                }
            ),
        ]

        uploader = DriveUploader(service=service)
        report = uploader.verify_access(
            history_root_id="hist-root",
            site_file_id="site-file",
            site_folder_id="site-folder",
        )
        assert report["history_root"]["name"] == "Boletim"
        assert report["site_file"]["name"] == "boletim.pdf"
        assert report["site_folder"]["name"] == "Site"

    def test_verify_access_detects_wrong_site_folder_parent(self) -> None:
        service = MagicMock()
        files_resource = service.files.return_value
        files_resource.get.side_effect = [
            _exec_result(
                {"id": "hist-root", "name": "Boletim", "mimeType": FOLDER_MIME_TYPE}
            ),
            _exec_result(
                {
                    "id": "site-file",
                    "name": "boletim.pdf",
                    "mimeType": "application/pdf",
                    "parents": ["outra-pasta"],
                }
            ),
            _exec_result(
                {"id": "site-folder", "name": "Site", "mimeType": FOLDER_MIME_TYPE}
            ),
        ]

        uploader = DriveUploader(service=service)
        with pytest.raises(DriveUploadError, match="não pertence à pasta"):
            uploader.verify_access("hist-root", "site-file", "site-folder")

    def test_missing_local_artifact_aborts_before_any_api_call(
        self, tmp_path: Path
    ) -> None:
        target = date(2026, 12, 6)
        artifacts = _make_dummy_artifacts(tmp_path, target)
        artifacts.whatsapp_png.unlink()

        service = MagicMock()
        uploader = DriveUploader(service=service)
        with pytest.raises(FileNotFoundError):
            uploader.publish_bulletin(artifacts, "root-id", "site-id")

        service.files.assert_not_called()

    def test_missing_required_ids_raise_drive_upload_error(
        self, tmp_path: Path
    ) -> None:
        artifacts = _make_dummy_artifacts(tmp_path, date(2026, 12, 6))
        uploader = DriveUploader(service=MagicMock())

        with pytest.raises(DriveUploadError, match="DRIVE_HISTORY_FOLDER_ID"):
            uploader.publish_bulletin(artifacts, "", "site-id")

        with pytest.raises(DriveUploadError, match="DRIVE_SITE_FILE_ID"):
            uploader.publish_bulletin(artifacts, "root-id", "")
