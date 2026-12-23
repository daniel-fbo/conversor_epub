"""Prepara cada página para a tela e-ink: cinza, sem margem, no tamanho exato do aparelho."""

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from statistics import median

from PIL import Image, ImageChops, ImageOps

DEVICES = {
    "kindle11": (1072, 1448),  # Kindle básico 11ª geração (2022), 6", 300 ppi
    "paperwhite11": (1236, 1648),  # Paperwhite 11ª geração (2021), 6.8", 300 ppi
}

# Corte de margem limitado por lado: tira a borda branca do scan sem dar zoom
# absurdo em páginas quase vazias.
MAX_CROP = 0.12
INK_THRESHOLD = 200


@dataclass(frozen=True)
class PageOptions:
    size: tuple[int, int]
    rtl: bool = True
    spreads: str = "ambos"
    crop: bool = True
    gamma: float = 1.0
    quality: int = 85


def _flatten(im: Image.Image) -> Image.Image:
    if im.mode.startswith("I"):  # PNG de 16 bits: sem reduzir, tudo estoura pra branco
        im = im.point(lambda value: value / 256).convert("L")
    if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        im = Image.alpha_composite(Image.new("RGBA", im.size, "white"), im)
    return im.convert("RGB")


def page_ratio(pages: list[Path], default: float = 0.68) -> float:
    """Proporção largura/altura de uma página simples, medida nas primeiras do volume."""
    ratios = []
    for page in pages[1:12]:
        try:
            with Image.open(page) as im:
                if im.width < im.height:
                    ratios.append(im.width / im.height)
        except OSError:  # ilegível: o aviso sai quando a página for processada
            continue
    return median(ratios) if ratios else default


def _column_means(im: Image.Image) -> list[int]:
    return list(im.resize((im.width, 1), Image.Resampling.BOX).tobytes())


def _front_cover(im: Image.Image, ratio: float) -> Image.Image:
    """Acha a capa da frente num scan de sobrecapa aberta (orelha + capa + lombada).

    Os cortes candidatos são as linhas verticais que atravessam a imagem inteira
    (dobras e bordas). Ganha o par com largura perto da de uma página em que a cor
    começa logo depois do corte esquerdo e acaba logo depois do direito.
    """
    width = im.width
    r, g, b = im.split()
    chroma = ImageChops.subtract(
        ImageChops.lighter(r, ImageChops.lighter(g, b)),
        ImageChops.darker(r, ImageChops.darker(g, b)),
    )
    color = [0]
    for value in _column_means(chroma):
        color.append(color[-1] + value)
    gray = im.convert("L")
    edge = _column_means(ImageChops.difference(gray, ImageChops.offset(gray, 2, 0)))

    peaks: list[int] = []
    for x in sorted(range(5, width - 5), key=lambda x: -edge[x]):
        if all(abs(x - p) > width // 50 for p in peaks):
            peaks.append(x)
        if len(peaks) == 6:
            break

    strip = width // 20

    def colorfulness(start: int, end: int) -> float:
        start, end = max(start, 0), min(end, width)
        return (color[end] - color[start]) / (end - start)

    def score(cut: int, side: int) -> float:
        # A borda da própria imagem não diz nada: nem salto de cor, nem dobra.
        if cut in (0, width):
            return 0.0
        inside = colorfulness(cut, cut + strip) if side > 0 else colorfulness(cut - strip, cut)
        outside = colorfulness(cut - strip, cut) if side > 0 else colorfulness(cut, cut + strip)
        return inside - outside + 0.25 * edge[cut]

    expected = min(width, round(im.height * ratio))
    cuts = sorted({0, width, *peaks})
    pairs = [
        (a, b) for a in cuts for b in cuts if 0.85 * expected <= b - a <= 1.2 * expected
    ]
    if pairs:
        left, right = max(pairs, key=lambda ab: score(ab[0], 1) + score(ab[1], -1))
    else:
        left = max(range(width - expected + 1), key=lambda x: color[x + expected] - color[x])
        right = left + expected
    return im.crop((left, 0, right, im.height))


def _spread_parts(im: Image.Image, opts: PageOptions) -> list[Image.Image]:
    if im.width <= im.height:
        return [im]
    whole = im.rotate(90, expand=True)
    if opts.spreads == "girar":
        return [whole]
    middle = im.width // 2
    left = im.crop((0, 0, middle, im.height))
    right = im.crop((middle, 0, im.width, im.height))
    halves = [right, left] if opts.rtl else [left, right]
    # "ambos": a dupla inteira deitada pra ver a composição, depois as metades pra ler.
    return halves if opts.spreads == "dividir" else [whole, *halves]


def _crop_margins(im: Image.Image) -> Image.Image:
    # Reduzir por média some com sujeira isolada do scan antes de medir a caixa.
    factor = max(1, im.width // 300)
    small = im.reduce(factor) if factor > 1 else im
    bbox = small.point(lambda p: 255 if p < INK_THRESHOLD else 0).getbbox()
    if not bbox:
        return im
    pad_x, pad_y = round(im.width * 0.01), round(im.height * 0.01)
    max_x, max_y = round(im.width * MAX_CROP), round(im.height * MAX_CROP)
    left = min(max(bbox[0] * factor - pad_x, 0), max_x)
    top = min(max(bbox[1] * factor - pad_y, 0), max_y)
    right = max(min(bbox[2] * factor + pad_x, im.width), im.width - max_x)
    bottom = max(min(bbox[3] * factor + pad_y, im.height), im.height - max_y)
    return im.crop((left, top, right, bottom))


def _fit(im: Image.Image, size: tuple[int, int]) -> Image.Image:
    scale = min(size[0] / im.width, size[1] / im.height)
    target = (
        min(size[0], max(1, round(im.width * scale))),
        min(size[1], max(1, round(im.height * scale))),
    )
    if target == im.size:
        return im
    return im.resize(target, Image.Resampling.LANCZOS, reducing_gap=3.0)


def _levels(im: Image.Image, gamma: float) -> Image.Image:
    hist = im.histogram()
    cutoff = sum(hist) * 0.005

    def percentile(indices) -> int:
        seen = 0
        for i in indices:
            seen += hist[i]
            if seen > cutoff:
                return i
        return 0

    # Limites travados: página toda clara ou toda escura não pode ser esticada
    # até virar ruído.
    lo = min(percentile(range(256)), 60)
    hi = max(percentile(range(255, -1, -1)), 195)
    if lo == 0 and hi == 255 and gamma == 1.0:
        return im
    span = hi - lo
    lut = [
        round(255 * (min(max((i - lo) / span, 0.0), 1.0) ** gamma)) for i in range(256)
    ]
    return im.point(lut)


def _render(path: Path, opts: PageOptions, cover_ratio: float | None):
    with Image.open(path) as source:
        rgb = _flatten(ImageOps.exif_transpose(source))
    im = rgb.convert("L")

    if cover_ratio and im.width > im.height:
        parts = [_front_cover(rgb, cover_ratio).convert("L"), im.rotate(90, expand=True)]
    else:
        parts = _spread_parts(im, opts)

    pages = []
    for part in parts:
        if opts.crop:
            part = _crop_margins(part)
        part = _levels(_fit(part, opts.size), opts.gamma)
        buffer = BytesIO()
        part.save(buffer, "JPEG", quality=opts.quality, optimize=True)
        pages.append((buffer.getvalue(), part.width, part.height))
    return pages


def process_page(
    task: tuple[Path, PageOptions, float | None],
) -> tuple[list[tuple[bytes, int, int]], str | None]:
    """Uma imagem de origem vira 1 página (ou mais, se for página dupla).

    cover_ratio vem preenchido só quando a primeira imagem do volume faz as vezes
    de capa: se ela for larga, a capa da frente é recortada e a imagem inteira
    segue deitada logo depois.

    Retorna (páginas, erro). Arquivo corrompido vira erro em vez de derrubar o
    volume inteiro.
    """
    try:
        return _render(*task), None
    except Exception as exc:
        return [], f"{type(exc).__name__}: {exc}"
