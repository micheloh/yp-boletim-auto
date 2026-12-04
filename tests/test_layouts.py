"""Testes unitários e gerador local de validação visual dos layouts do boletim."""

from __future__ import annotations

import hashlib
import io
import math
from datetime import date
from pathlib import Path

import pymupdf
import pytest
from PIL import Image

from src.config import get_target_sunday
from src.pdf_composer import (
    A4_LANDSCAPE_HEIGHT,
    A4_LANDSCAPE_WIDTH,
    A4_PORTRAIT_HEIGHT,
    A4_PORTRAIT_WIDTH,
    DEFAULT_MARGIN_PT,
    WHATSAPP_DPI,
    compose_bulletin_artifacts,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
KR_FIXTURE = FIXTURES_DIR / "KR.png"
PT_FIXTURE = FIXTURES_DIR / "PT.png"


class TestTargetSunday:
    def test_sunday_returns_same_day(self) -> None:
        sunday = date(2026, 12, 6)  # Domingo
        assert get_target_sunday(reference_date=sunday) == sunday

    @pytest.mark.parametrize(
        ("ref", "expected"),
        [
            (date(2026, 11, 30), date(2026, 12, 6)),  # Segunda
            (date(2026, 12, 1), date(2026, 12, 6)),   # Terça
            (date(2026, 12, 2), date(2026, 12, 6)),   # Quarta
            (date(2026, 12, 3), date(2026, 12, 6)),   # Quinta
            (date(2026, 12, 4), date(2026, 12, 6)),   # Sexta (gatilho agendado 21h)
            (date(2026, 12, 5), date(2026, 12, 6)),   # Sábado (gatilho manual)
        ],
    )
    def test_weekday_advances_to_next_sunday(
        self, ref: date, expected: date
    ) -> None:
        assert get_target_sunday(reference_date=ref) == expected

    def test_override_date_string(self) -> None:
        assert get_target_sunday(override_date="2026-12-20") == date(2026, 12, 20)

    def test_override_date_object(self) -> None:
        assert get_target_sunday(override_date=date(2026, 12, 25)) == date(2026, 12, 25)

    def test_invalid_override_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="Formato de data inválido"):
            get_target_sunday(override_date="06/12/2026")


def _image_fingerprint(source: Path | bytes) -> str:
    """Calcula um hash rápido dos pixels de uma imagem para verificar ordem KR vs PT."""
    img = Image.open(io.BytesIO(source)) if isinstance(source, bytes) else Image.open(source)
    with img:
        thumb = img.convert("RGB").resize((64, 64))
        return hashlib.sha256(thumb.tobytes()).hexdigest()


class TestPdfComposer:
    def test_compose_generates_all_four_artifacts_with_expected_geometry(
        self, tmp_path: Path
    ) -> None:
        assert KR_FIXTURE.is_file(), f"Fixture ausente: {KR_FIXTURE}"
        assert PT_FIXTURE.is_file(), f"Fixture ausente: {PT_FIXTURE}"

        target_sunday = get_target_sunday()
        prefix = target_sunday.isoformat()

        artifacts = compose_bulletin_artifacts(
            kr_image_path=KR_FIXTURE,
            pt_image_path=PT_FIXTURE,
            target_date=target_sunday,
            output_dir=tmp_path,
        )

        # Nomes prefixados e arquivos criados
        assert artifacts.frente_verso_pdf.name == f"{prefix}_frente_verso.pdf"
        assert artifacts.compacto_pdf.name == f"{prefix}_compacto.pdf"
        assert artifacts.impresso_kr_pdf.name == f"{prefix}_impresso_kr.pdf"
        assert artifacts.whatsapp_png.name == f"{prefix}_boletim_whatsapp.png"
        for file_path in artifacts.all_files():
            assert file_path.is_file()
            assert file_path.stat().st_size > 0

        # Proporção original das fixtures
        with Image.open(KR_FIXTURE) as kr_img:
            kr_ratio = kr_img.width / kr_img.height
        with Image.open(PT_FIXTURE) as pt_img:
            pt_ratio = pt_img.width / pt_img.height

        # 1. frente_verso.pdf: A4 Landscape, 2 páginas (pág. 1 KR, pág. 2 PT)
        kr_fp = _image_fingerprint(KR_FIXTURE)
        pt_fp = _image_fingerprint(PT_FIXTURE)
        assert kr_fp != pt_fp
        with pymupdf.open(artifacts.frente_verso_pdf) as doc:
            assert len(doc) == 2
            for page, expected_ratio, expected_fp in zip(
                doc, (kr_ratio, pt_ratio), (kr_fp, pt_fp)
            ):
                assert math.isclose(page.rect.width, A4_LANDSCAPE_WIDTH, abs_tol=0.5)
                assert math.isclose(page.rect.height, A4_LANDSCAPE_HEIGHT, abs_tol=0.5)
                imgs = page.get_image_info(xrefs=True)
                assert len(imgs) == 1
                bbox = pymupdf.Rect(imgs[0]["bbox"])
                assert bbox.x0 >= DEFAULT_MARGIN_PT - 0.5
                assert bbox.y0 >= DEFAULT_MARGIN_PT - 0.5
                assert bbox.x1 <= A4_LANDSCAPE_WIDTH - DEFAULT_MARGIN_PT + 0.5
                assert bbox.y1 <= A4_LANDSCAPE_HEIGHT - DEFAULT_MARGIN_PT + 0.5
                assert math.isclose(bbox.width, A4_LANDSCAPE_WIDTH, abs_tol=1.0)
                assert math.isclose(
                    bbox.width / bbox.height, expected_ratio, rel_tol=0.01
                )
                extracted = doc.extract_image(imgs[0]["xref"])["image"]
                assert _image_fingerprint(extracted) == expected_fp

        # 2. compacto.pdf: A4 Portrait, 1 página, 2 imagens (KR topo, PT base)
        with pymupdf.open(artifacts.compacto_pdf) as doc:
            assert len(doc) == 1
            page = doc[0]
            assert math.isclose(page.rect.width, A4_PORTRAIT_WIDTH, abs_tol=0.5)
            assert math.isclose(page.rect.height, A4_PORTRAIT_HEIGHT, abs_tol=0.5)
            imgs = sorted(page.get_image_info(xrefs=True), key=lambda i: i["bbox"][1])
            assert len(imgs) == 2
            top_bbox = pymupdf.Rect(imgs[0]["bbox"])
            bottom_bbox = pymupdf.Rect(imgs[1]["bbox"])
            assert top_bbox.y0 >= DEFAULT_MARGIN_PT - 0.5
            assert top_bbox.y1 <= (A4_PORTRAIT_HEIGHT / 2.0) - DEFAULT_MARGIN_PT + 0.5
            assert bottom_bbox.y0 >= (A4_PORTRAIT_HEIGHT / 2.0) + DEFAULT_MARGIN_PT - 0.5
            assert bottom_bbox.y1 <= A4_PORTRAIT_HEIGHT - DEFAULT_MARGIN_PT + 0.5
            assert math.isclose(top_bbox.width / top_bbox.height, kr_ratio, rel_tol=0.01)
            assert math.isclose(bottom_bbox.width / bottom_bbox.height, pt_ratio, rel_tol=0.01)
            assert _image_fingerprint(doc.extract_image(imgs[0]["xref"])["image"]) == kr_fp
            assert _image_fingerprint(doc.extract_image(imgs[1]["xref"])["image"]) == pt_fp

        # 3. impresso_kr.pdf: A4 Landscape, 2 páginas (pág. 1 KR, pág. 2 KR)
        with pymupdf.open(artifacts.impresso_kr_pdf) as doc:
            assert len(doc) == 2
            xrefs = []
            for page in doc:
                assert math.isclose(page.rect.width, A4_LANDSCAPE_WIDTH, abs_tol=0.5)
                assert math.isclose(page.rect.height, A4_LANDSCAPE_HEIGHT, abs_tol=0.5)
                imgs = page.get_image_info(xrefs=True)
                assert len(imgs) == 1
                bbox = pymupdf.Rect(imgs[0]["bbox"])
                assert bbox.x0 >= DEFAULT_MARGIN_PT - 0.5
                assert bbox.y0 >= DEFAULT_MARGIN_PT - 0.5
                assert bbox.x1 <= A4_LANDSCAPE_WIDTH - DEFAULT_MARGIN_PT + 0.5
                assert bbox.y1 <= A4_LANDSCAPE_HEIGHT - DEFAULT_MARGIN_PT + 0.5
                assert math.isclose(bbox.width, A4_LANDSCAPE_WIDTH, abs_tol=1.0)
                assert math.isclose(bbox.width / bbox.height, kr_ratio, rel_tol=0.01)
                xrefs.append(imgs[0]["xref"])
            assert xrefs[0] == xrefs[1]  # imagem deduplicada entre as 2 páginas

        # 4. boletim_whatsapp.png: renderização 300 DPI do A4 Portrait
        expected_w = round(A4_PORTRAIT_WIDTH * WHATSAPP_DPI / 72.0)
        expected_h = round(A4_PORTRAIT_HEIGHT * WHATSAPP_DPI / 72.0)
        with Image.open(artifacts.whatsapp_png) as wa_img:
            assert abs(wa_img.width - expected_w) <= 2
            assert abs(wa_img.height - expected_h) <= 2

    def test_missing_image_raises_file_not_found(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            compose_bulletin_artifacts(
                kr_image_path=tmp_path / "inexistente.png",
                pt_image_path=PT_FIXTURE,
                target_date=date(2026, 12, 6),
                output_dir=tmp_path,
            )


def generate_local_preview(output_dir: Path | None = None) -> None:
    """Gera os 4 artefatos em ``output/`` usando as fixtures reais para validação visual."""
    target_sunday = get_target_sunday()
    dest = output_dir or (REPO_ROOT / "output")
    artifacts = compose_bulletin_artifacts(
        kr_image_path=KR_FIXTURE,
        pt_image_path=PT_FIXTURE,
        target_date=target_sunday,
        output_dir=dest,
    )
    print(f"Domingo alvo: {target_sunday.isoformat()}")
    for path in artifacts.all_files():
        size_kb = path.stat().st_size / 1024
        print(f" - {path} ({size_kb:.1f} KB)")


if __name__ == "__main__":
    generate_local_preview()
