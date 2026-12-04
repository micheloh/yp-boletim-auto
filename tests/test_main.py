"""Testes unitários e de integração local para o orquestrador principal (`src/main.py`)."""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.canva_client import CanvaExportError, ExportedPages
from src.config import Settings
from src.drive_uploader import DriveFolderInfo, DrivePublishResult, DriveUploadedFile
from src.email_notifier import EmailSendError, EmailSendResult
from src.main import CloudLoggingJsonFormatter, main, run_pipeline

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
KR_FIXTURE = FIXTURES_DIR / "KR.png"
PT_FIXTURE = FIXTURES_DIR / "PT.png"


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        gcp_project_id="",
        canva_client_id="cid",
        canva_client_secret="csec",
        canva_refresh_token="rtok",
        canva_design_id="DAG_TEST",
        canva_page_kr=1,
        canva_page_pt=2,
        canva_export_quality="pro",
        canva_export_width=5000,
        drive_history_folder_id="hist-root-id",
        drive_site_file_id="site-file-id",
        notify_email_to="ypcom.tech@igrejayonhap.com.br",
        sender_email="ypcom@igrejayonhap.com.br",
        raw_dir=tmp_path / "raw",
        output_dir=tmp_path / "out",
    )


def _fake_drive_result(target_date: date) -> DrivePublishResult:
    week_str = target_date.isoformat()
    return DrivePublishResult(
        year_folder=DriveFolderInfo(
            id="yr-id", name=f"{target_date.year:04d}", web_view_link="https://drive/yr"
        ),
        week_folder=DriveFolderInfo(
            id="wk-id",
            name=week_str,
            web_view_link=f"https://drive.google.com/drive/folders/{week_str}",
        ),
        history_files=[
            DriveUploadedFile("f1", f"{week_str}_frente_verso.pdf", "u1", False),
            DriveUploadedFile("f2", f"{week_str}_compacto.pdf", "u2", False),
            DriveUploadedFile("f3", f"{week_str}_impresso_kr.pdf", "u3", False),
            DriveUploadedFile("f4", f"{week_str}_boletim_whatsapp.png", "u4", False),
        ],
        site_file=DriveUploadedFile("site-file-id", "boletim.pdf", "usite", True),
    )


class TestRunPipeline:
    def test_full_pipeline_executes_all_four_stages(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path)
        canva_mock = MagicMock()
        canva_mock.export_bulletin_pages.return_value = ExportedPages(
            kr_path=KR_FIXTURE, pt_path=PT_FIXTURE
        )

        drive_mock = MagicMock()
        drive_mock.publish_bulletin.return_value = _fake_drive_result(date(2026, 12, 20))

        email_mock = MagicMock()
        email_mock.send_bulletin_ready.return_value = EmailSendResult(
            message_id="msg-001",
            thread_id="thr-001",
            subject="[Boletim Dominical] Arquivos prontos - 20/12/2026",
            recipients=["ypcom.tech@igrejayonhap.com.br"],
        )

        result = run_pipeline(
            settings,
            override_date="2026-12-20",
            canva_client=canva_mock,
            drive_uploader=drive_mock,
            email_notifier=email_mock,
        )

        assert result.target_date == date(2026, 12, 20)
        assert result.dry_run is False
        assert result.drive_result is not None
        assert result.email_result is not None
        assert result.email_error is None
        assert result.artifacts.compacto_pdf.name == "2026-12-20_compacto.pdf"

        canva_mock.export_bulletin_pages.assert_called_once()
        drive_mock.publish_bulletin.assert_called_once()
        email_mock.send_bulletin_ready.assert_called_once_with(
            recipients="ypcom.tech@igrejayonhap.com.br",
            target_date=date(2026, 12, 20),
            drive_folder_url="https://drive.google.com/drive/folders/2026-12-20",
            whatsapp_png_path=result.artifacts.whatsapp_png,
        )

    def test_dry_run_skips_drive_and_email(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path)
        canva_mock = MagicMock()
        canva_mock.export_bulletin_pages.return_value = ExportedPages(
            kr_path=KR_FIXTURE, pt_path=PT_FIXTURE
        )
        drive_mock = MagicMock()
        email_mock = MagicMock()

        result = run_pipeline(
            settings,
            override_date="2026-12-06",
            dry_run=True,
            canva_client=canva_mock,
            drive_uploader=drive_mock,
            email_notifier=email_mock,
        )

        assert result.dry_run is True
        assert result.drive_result is None
        assert result.email_result is None
        for path in result.artifacts.all_files():
            assert path.is_file()

        drive_mock.publish_bulletin.assert_not_called()
        email_mock.send_bulletin_ready.assert_not_called()

    def test_skip_email_flag_publishes_to_drive_without_sending_email(
        self, tmp_path: Path
    ) -> None:
        settings = _make_settings(tmp_path)
        drive_mock = MagicMock()
        drive_mock.publish_bulletin.return_value = _fake_drive_result(date(2026, 12, 6))
        email_mock = MagicMock()

        result = run_pipeline(
            settings,
            override_date="2026-12-06",
            skip_email=True,
            local_images=(KR_FIXTURE, PT_FIXTURE),
            drive_uploader=drive_mock,
            email_notifier=email_mock,
        )

        assert result.drive_result is not None
        assert result.email_result is None
        assert result.email_error is None
        drive_mock.publish_bulletin.assert_called_once()
        email_mock.send_bulletin_ready.assert_not_called()

    def test_email_failure_is_isolated_and_preserves_drive_success(
        self, tmp_path: Path
    ) -> None:
        settings = _make_settings(tmp_path)
        drive_mock = MagicMock()
        drive_mock.publish_bulletin.return_value = _fake_drive_result(date(2026, 12, 6))

        email_mock = MagicMock()
        email_mock.send_bulletin_ready.side_effect = EmailSendError(
            "Quota exceeded temporário"
        )

        result = run_pipeline(
            settings,
            override_date="2026-12-06",
            local_images=(KR_FIXTURE, PT_FIXTURE),
            drive_uploader=drive_mock,
            email_notifier=email_mock,
        )

        assert result.drive_result is not None
        assert result.email_result is None
        assert result.email_error == "Quota exceeded temporário"


class TestMainCliAndLogging:
    def test_cli_dry_run_with_local_images_returns_zero(self, tmp_path: Path) -> None:
        out_dir = tmp_path / "cli_out"
        exit_code = main(
            [
                "--dry-run",
                "--date",
                "2026-12-27",
                "--local-images",
                str(KR_FIXTURE),
                str(PT_FIXTURE),
                "--output-dir",
                str(out_dir),
            ]
        )
        assert exit_code == 0
        assert (out_dir / "2026-12-27_frente_verso.pdf").is_file()
        assert (out_dir / "2026-12-27_compacto.pdf").is_file()
        assert (out_dir / "2026-12-27_impresso_kr.pdf").is_file()
        assert (out_dir / "2026-12-27_boletim_whatsapp.png").is_file()

    def test_cli_invalid_date_returns_nonzero_exit_code(self) -> None:
        exit_code = main(["--dry-run", "--date", "06-12-2026"])
        assert exit_code == 1

    def test_critical_canva_error_propagates(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path)
        canva_mock = MagicMock()
        canva_mock.export_bulletin_pages.side_effect = CanvaExportError("Canva offline")

        with pytest.raises(CanvaExportError, match="Canva offline"):
            run_pipeline(settings, dry_run=True, canva_client=canva_mock)

    def test_cloud_logging_json_formatter_outputs_valid_json(self) -> None:
        formatter = CloudLoggingJsonFormatter()
        record = logging.LogRecord(
            name="boletim.main",
            level=logging.INFO,
            pathname=__file__,
            lineno=10,
            msg="Teste %s",
            args=("ok",),
            exc_info=None,
        )
        rendered = formatter.format(record)
        parsed = json.loads(rendered)
        assert parsed["severity"] == "INFO"
        assert parsed["logger"] == "boletim.main"
        assert parsed["message"] == "Teste ok"
        assert "timestamp" in parsed
