"""Descobre os capítulos dentro da pasta do mangá e extrai número/volume do nome."""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
COVERS_DIR = "capas"  # capas por volume (1.jpg, 2.jpg...), não é capítulo

# (?<![^\W\d_]) = não precedido por letra, pra "c12" casar mas "comic12" não.
_VOL_RE = re.compile(
    r"(?<![^\W\d_])(?:(?:volume|vol)[\s._-]*|v)(\d+(?:\.\d+)?)", re.I
)
_CH_RE = re.compile(
    r"(?<![^\W\d_])(?:(?:chapter|chap|ch|cap[ií]tulo|cap|episode|ep)[\s._-]*|c|#\s*)"
    r"(\d+(?:[.,]\d+)?)",
    re.I,
)
_NUM_RE = re.compile(r"\d+(?:[.,]\d+)?")
# Prólogos têm numeração própria e vêm antes do capítulo 1; viram 0.01, 0.02...
# (como no MangaDex), senão "Prologue 3" colidiria com "Chapter 3".
_PROLOGUE_RE = re.compile(r"(?<![^\W\d_])(?:prologue|pr[oó]logo)[\s._-]*(\d+)", re.I)


@dataclass
class Chapter:
    number: float
    path: Path
    volume: str | None = None
    pages: list[Path] = field(default_factory=list)
    label: str = ""


def natural_key(text: str):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", text)]


def fmt_num(n: float) -> str:
    return f"{n:g}"


def _to_float(text: str) -> float:
    return float(text.replace(",", "."))


def _chapter_dirs(root: Path) -> list[tuple[Path, list[Path]]]:
    """Toda pasta que contém imagens diretamente é um capítulo."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != COVERS_DIR]
        images = [f for f in filenames if Path(f).suffix.lower() in IMAGE_EXTS]
        if images:
            base = Path(dirpath)
            found.append((base, [base / f for f in sorted(images, key=natural_key)]))
    return found


def scan(root: Path) -> tuple[list[Chapter], list[Path]]:
    """Retorna (capítulos ordenados, pastas ignoradas por não terem número)."""
    dirs = [(p, imgs) for p, imgs in _chapter_dirs(root) if p != root]
    names = [p.name for p, _ in dirs]

    # Prefixo comum (normalmente o título) sai antes de procurar um número solto,
    # senão "20th Century Boys 003" viraria capítulo 20.
    prefix = os.path.commonprefix(names).rstrip("0123456789.,")

    chapters, skipped = [], []
    for path, images in dirs:
        rel = path.relative_to(root).as_posix()
        prologue = _PROLOGUE_RE.search(path.name)
        match = prologue or _CH_RE.search(path.name)
        # Pasta que já é um volume inteiro ("Volume 3"): o número dela é o do volume.
        whole_volume = None if match else _VOL_RE.search(path.name)
        if not match:
            rest = _VOL_RE.sub(" ", path.name[len(prefix):])
            match = whole_volume or _NUM_RE.search(rest)
        if not match:
            skipped.append(path)
            continue
        vol = _VOL_RE.search(rel)
        number = _to_float(match.group(match.lastindex or 0))
        if prologue:
            label = f"Prólogo {fmt_num(number)}"
            number /= 100
        elif whole_volume:
            label = path.name
        else:
            label = f"Capítulo {fmt_num(number)}"
        chapters.append(
            Chapter(
                number=number,
                path=path,
                volume=fmt_num(float(vol.group(1))) if vol else None,
                pages=images,
                label=label,
            )
        )

    chapters.sort(key=lambda c: (c.number, natural_key(c.path.name)))
    return chapters, skipped
