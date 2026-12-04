"""Motor de diagramação geométrica dos artefatos do boletim semanal usando PyMuPDF."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pymupdf
from PIL import Image

# Dimensões padrão A4 ISO 216 em pontos PDF (210 x 297 mm; 72 pt = 25,4 mm)
A4_PORTRAIT_WIDTH = 595.28
A4_PORTRAIT_HEIGHT = 841.89
A4_LANDSCAPE_WIDTH = 841.89
A4_LANDSCAPE_HEIGHT = 595.28

# Margem externa padrão zerada (o próprio design do Canva já possui área segura interna)
DEFAULT_MARGIN_PT = 0.0
WHATSAPP_DPI = 300


@dataclass(frozen=True)
class BulletinArtifacts:
    """Caminhos dos 4 artefatos finais gerados para um domingo de referência."""

    target_date: date
    frente_verso_pdf: Path
    compacto_pdf: Path
    impresso_kr_pdf: Path
    whatsapp_png: Path

    def all_files(self) -> list[Path]:
        """Retorna a lista ordenada com os 4 arquivos gerados."""
        return [
            self.frente_verso_pdf,
            self.compacto_pdf,
            self.impresso_kr_pdf,
            self.whatsapp_png,
        ]


def _get_image_size(image_path: Path) -> tuple[int, int]:
    """Lê largura e altura (em pixels) de uma imagem com Pillow."""
    with Image.open(image_path) as img:
        return img.size


def _fit_rect_centered(
    box: pymupdf.Rect,
    image_width: int,
    image_height: int,
    margin_pt: float = DEFAULT_MARGIN_PT,
    rotate: int = 0,
) -> pymupdf.Rect:
    """Calcula um ``pymupdf.Rect`` centralizado dentro de ``box`` respeitando proporção e margem."""
    if image_width <= 0 or image_height <= 0:
        raise ValueError(f"Dimensões inválidas de imagem: {image_width}x{image_height}")

    avail_x0 = box.x0 + margin_pt
    avail_y0 = box.y0 + margin_pt
    avail_x1 = box.x1 - margin_pt
    avail_y1 = box.y1 - margin_pt
    avail_w = avail_x1 - avail_x0
    avail_h = avail_y1 - avail_y0

    if avail_w <= 0 or avail_h <= 0:
        raise ValueError(
            f"Margem ({margin_pt} pt) excede as dimensões da caixa {box}."
        )

    eff_w, eff_h = (
        (image_height, image_width) if rotate % 180 != 0 else (image_width, image_height)
    )
    scale = min(avail_w / eff_w, avail_h / eff_h)
    draw_w = eff_w * scale
    draw_h = eff_h * scale

    x0 = avail_x0 + (avail_w - draw_w) / 2.0
    y0 = avail_y0 + (avail_h - draw_h) / 2.0
    return pymupdf.Rect(x0, y0, x0 + draw_w, y0 + draw_h)


def _insert_centered_image(
    page: pymupdf.Page,
    box: pymupdf.Rect,
    image_path: Path,
    margin_pt: float = DEFAULT_MARGIN_PT,
    rotate: int = 0,
) -> pymupdf.Rect:
    """Insere uma imagem centralizada e sem distorção dentro da região ``box``."""
    img_w, img_h = _get_image_size(image_path)
    target_rect = _fit_rect_centered(
        box=box,
        image_width=img_w,
        image_height=img_h,
        margin_pt=margin_pt,
        rotate=rotate,
    )
    page.insert_image(
        target_rect,
        filename=str(image_path),
        keep_proportion=True,
        rotate=rotate,
    )
    return target_rect


def _compose_multi_page_pdf(
    output_path: Path,
    page_width: float,
    page_height: float,
    images: list[Path],
    margin_pt: float = DEFAULT_MARGIN_PT,
    rotate: int = 0,
) -> Path:
    """Cria um PDF A4 com uma página inteira dedicada para cada imagem da lista."""
    doc = pymupdf.open()
    full_page_box = pymupdf.Rect(0.0, 0.0, page_width, page_height)
    try:
        for image_path in images:
            page = doc.new_page(width=page_width, height=page_height)
            _insert_centered_image(
                page,
                full_page_box,
                image_path,
                margin_pt=margin_pt,
                rotate=rotate,
            )
        doc.save(str(output_path), garbage=3, deflate=True)
    finally:
        doc.close()
    return output_path


def _compose_two_panel_pdf(
    output_path: Path,
    page_width: float,
    page_height: float,
    first_box: pymupdf.Rect,
    first_image: Path,
    second_box: pymupdf.Rect,
    second_image: Path,
    margin_pt: float = DEFAULT_MARGIN_PT,
    rotate: int = 0,
) -> Path:
    """Cria um PDF A4 de página única com duas imagens posicionadas em caixas distintas."""
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=page_width, height=page_height)
        _insert_centered_image(
            page, first_box, first_image, margin_pt=margin_pt, rotate=rotate
        )
        _insert_centered_image(
            page, second_box, second_image, margin_pt=margin_pt, rotate=rotate
        )
        doc.save(str(output_path), garbage=3, deflate=True)
    finally:
        doc.close()
    return output_path


def render_pdf_to_png(
    pdf_path: Path,
    png_path: Path,
    dpi: int = WHATSAPP_DPI,
) -> Path:
    """Renderiza a primeira página de um PDF em imagem PNG com o DPI especificado."""
    doc = pymupdf.open(str(pdf_path))
    try:
        if len(doc) == 0:
            raise ValueError(f"PDF vazio: {pdf_path}")
        page = doc[0]
        scale = dpi / 72.0
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        pixmap.save(str(png_path))
    finally:
        doc.close()
    return png_path


def compose_bulletin_artifacts(
    kr_image_path: str | Path,
    pt_image_path: str | Path,
    target_date: date,
    output_dir: str | Path,
    margin_pt: float = DEFAULT_MARGIN_PT,
    whatsapp_dpi: int = WHATSAPP_DPI,
) -> BulletinArtifacts:
    """Gera os 4 artefatos finais do boletim semanal prefixados com ``YYYY-MM-DD_``.

    Artefatos gerados:
    1. ``{YYYY-MM-DD}_frente_verso.pdf``: A4 Landscape (842x595), 2 páginas (pág. 1 KR, pág. 2 PT).
    2. ``{YYYY-MM-DD}_compacto.pdf``: A4 Portrait (595x842), 1 página (KR em cima, PT embaixo).
    3. ``{YYYY-MM-DD}_impresso_kr.pdf``: A4 Landscape (842x595), 2 páginas (pág. 1 KR, pág. 2 KR).
    4. ``{YYYY-MM-DD}_boletim_whatsapp.png``: renderização 300 DPI do ``compacto.pdf``.
    """
    kr_path = Path(kr_image_path)
    pt_path = Path(pt_image_path)
    out_dir = Path(output_dir)

    if not kr_path.is_file():
        raise FileNotFoundError(f"Imagem KR não encontrada: {kr_path}")
    if not pt_path.is_file():
        raise FileNotFoundError(f"Imagem PT não encontrada: {pt_path}")

    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = target_date.isoformat()

    frente_verso_path = out_dir / f"{prefix}_frente_verso.pdf"
    compacto_path = out_dir / f"{prefix}_compacto.pdf"
    impresso_kr_path = out_dir / f"{prefix}_impresso_kr.pdf"
    whatsapp_png_path = out_dir / f"{prefix}_boletim_whatsapp.png"

    half_portrait_h = A4_PORTRAIT_HEIGHT / 2.0  # 421.0 pt
    top_half = pymupdf.Rect(0.0, 0.0, A4_PORTRAIT_WIDTH, half_portrait_h)
    bottom_half = pymupdf.Rect(
        0.0, half_portrait_h, A4_PORTRAIT_WIDTH, A4_PORTRAIT_HEIGHT
    )

    # 1. Frente e verso bilíngue (A4 Horizontal, 2 páginas: pág. 1 KR, pág. 2 PT)
    _compose_multi_page_pdf(
        output_path=frente_verso_path,
        page_width=A4_LANDSCAPE_WIDTH,
        page_height=A4_LANDSCAPE_HEIGHT,
        images=[kr_path, pt_path],
        margin_pt=margin_pt,
    )

    # 2. Versão digital compacta / site (A4 Vertical, 1 página: KR topo, PT base)
    _compose_two_panel_pdf(
        output_path=compacto_path,
        page_width=A4_PORTRAIT_WIDTH,
        page_height=A4_PORTRAIT_HEIGHT,
        first_box=top_half,
        first_image=kr_path,
        second_box=bottom_half,
        second_image=pt_path,
        margin_pt=margin_pt,
    )

    # 3. Impressão exclusiva Coreano (A4 Horizontal, 2 páginas: pág. 1 KR, pág. 2 KR)
    _compose_multi_page_pdf(
        output_path=impresso_kr_path,
        page_width=A4_LANDSCAPE_WIDTH,
        page_height=A4_LANDSCAPE_HEIGHT,
        images=[kr_path, kr_path],
        margin_pt=margin_pt,
    )

    # 4. Imagem WhatsApp (200 DPI a partir do compacto.pdf)
    render_pdf_to_png(
        pdf_path=compacto_path,
        png_path=whatsapp_png_path,
        dpi=whatsapp_dpi,
    )

    return BulletinArtifacts(
        target_date=target_date,
        frente_verso_pdf=frente_verso_path,
        compacto_pdf=compacto_path,
        impresso_kr_pdf=impresso_kr_path,
        whatsapp_png=whatsapp_png_path,
    )
