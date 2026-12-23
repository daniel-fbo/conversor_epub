"""Mapa capítulo -> volume: vem do MangaDex e fica salvo num volumes.json editável."""

import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median_low

from .chapters import fmt_num

API = "https://api.mangadex.org"
COVERS = "https://uploads.mangadex.org/covers"
SITE = "https://mangadex.org/title/"
RETRIES = 3
# Capa da edição original primeiro; as traduzidas costumam ter outra arte.
COVER_LOCALES = ("ja", "ko", "zh", "zh-hk", "en")
USER_AGENT = "conversor_epub/1.0 (uso pessoal)"
PLAN_FILE = "volumes.json"
MAX_GAP = 4  # capítulos de distância que ainda contam como o mesmo volume

_RANGE_RE = re.compile(r"(\d+(?:\.\d+)?)(?:\s*-\s*(\d+(?:\.\d+)?))?")


class VolumeLookupError(Exception):
    pass


def volume_key(label: str):
    try:
        return (0, float(label), label)
    except ValueError:
        return (1, 0.0, label)


def _skips(label: str, following: str) -> bool:
    """Há pelo menos um volume inteiro faltando entre os dois rótulos?"""
    try:
        return float(following) - float(label) > 1
    except ValueError:
        return False


@dataclass
class VolumePlan:
    title: str
    author: str | None = None
    source: str | None = None
    volumes: dict[str, list[tuple[float, float]]] = field(default_factory=dict)
    # Trechos decididos por aproximação; viram aviso até serem apagados do arquivo.
    notes: list[str] = field(default_factory=list)

    def assign(self, number: float) -> str | None:
        for label, ranges in self.volumes.items():
            if any(lo <= number <= hi for lo, hi in ranges):
                return label

        # Fora de qualquer intervalo: só o extra colado no fim de um volume (7.5
        # depois do 7) entra nele. Capítulo inteiro sem volume conhecido fica sem
        # volume; adivinhar aqui montaria um volume errado sem ninguém perceber.
        ordered = sorted(
            (min(lo for lo, _ in r), max(hi for _, hi in r), label)
            for label, r in self.volumes.items()
            if r
        )
        if not ordered:
            return None
        before = [v for v in ordered if v[0] <= number]
        if not before:
            first = ordered[0][2]
            return None if _skips("0", first) else first
        _, end, label = before[-1]
        return label if number < math.floor(end) + 1 else None

    @property
    def mangadex_id(self) -> str | None:
        if self.source and self.source.startswith(SITE):
            return self.source[len(SITE):].split("/")[0] or None
        return None

    def missing(self) -> list[int]:
        """Volumes inteiros que a fonte não informou (buracos na numeração)."""
        known = {int(float(l)) for l in self.volumes if volume_key(l)[0] == 0}
        return [n for n in range(1, max(known, default=0)) if n not in known]

    def save(self, path: Path) -> None:
        data = {
            "title": self.title,
            "author": self.author,
            "source": self.source,
            "notes": self.notes,
            "volumes": {
                label: ", ".join(_span(lo, hi) for lo, hi in self.volumes[label])
                for label in sorted(self.volumes, key=volume_key)
            },
        }
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")

    @classmethod
    def load(cls, path: Path) -> "VolumePlan":
        data = json.loads(path.read_text("utf-8"))
        volumes = {}
        for label, spec in data.get("volumes", {}).items():
            volumes[str(label)] = [
                (float(lo), float(hi or lo)) for lo, hi in _RANGE_RE.findall(str(spec))
            ]
        return cls(
            title=data.get("title") or path.parent.name,
            author=data.get("author"),
            source=data.get("source"),
            volumes=volumes,
            notes=[str(note) for note in data.get("notes") or []],
        )


def _fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(RETRIES):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            code = getattr(exc, "code", None)
            permanent = code is not None and code != 429 and code < 500
            if permanent or attempt == RETRIES - 1:
                raise VolumeLookupError(f"falha ao consultar o MangaDex: {exc}") from exc
            time.sleep(2**attempt)
    raise AssertionError("inalcançável")


def _get(path: str, params: dict | None = None) -> dict:
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    try:
        return json.loads(_fetch(url))
    except json.JSONDecodeError as exc:
        raise VolumeLookupError(f"resposta inválida do MangaDex: {exc}") from exc


def _candidate(item: dict) -> dict:
    attrs = item["attributes"]
    titles = attrs.get("title") or {}
    authors = [
        rel["attributes"]["name"]
        for rel in item.get("relationships", [])
        if rel.get("type") == "author" and rel.get("attributes")
    ]
    return {
        "id": item["id"],
        "title": titles.get("en") or next(iter(titles.values()), "?"),
        "year": attrs.get("year"),
        "author": ", ".join(authors) or None,
    }


def search(title: str, limit: int = 5) -> list[dict]:
    data = _get(
        "/manga",
        {
            "title": title,
            "limit": limit,
            "includes[]": ["author"],
            "contentRating[]": ["safe", "suggestive", "erotica", "pornographic"],
            "order[relevance]": "desc",
        },
    )
    return [_candidate(item) for item in data.get("data", [])]


def get_manga(manga_id: str) -> dict:
    data = _get(f"/manga/{manga_id}", {"includes[]": ["author"]})
    return _candidate(data["data"])


def _values(node) -> list:
    # A API devolve [] em vez de {} quando o objeto está vazio.
    return list(node.values()) if isinstance(node, dict) else list(node or [])


def _chapter_votes(manga_id: str) -> dict[float, float]:
    """Capítulo -> volume mais votado entre os uploads (cada upload informa o seu)."""
    data = _get(f"/manga/{manga_id}/aggregate")
    votes: dict[float, dict[float, int]] = {}
    for volume in _values(data.get("volumes")):
        try:
            vol = float(volume["volume"])
        except (KeyError, TypeError, ValueError):
            continue
        for chapter in _values(volume.get("chapters")):
            try:
                number = float(chapter["chapter"])
            except (KeyError, TypeError, ValueError):
                continue
            tally = votes.setdefault(number, {})
            tally[vol] = tally.get(vol, 0) + int(chapter.get("count") or 1)
    return {n: max(tally, key=tally.get) for n, tally in votes.items()}


def _monotonic(pairs: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Maior subsequência em que o volume nunca diminui; descarta uploads mal rotulados."""
    if not pairs:
        return []
    best = [1] * len(pairs)
    prev = [-1] * len(pairs)
    for i in range(len(pairs)):
        for j in range(i):
            if pairs[j][1] <= pairs[i][1] and best[j] + 1 > best[i]:
                best[i], prev[i] = best[j] + 1, j
    i = max(range(len(pairs)), key=best.__getitem__)
    kept = []
    while i != -1:
        kept.append(pairs[i])
        i = prev[i]
    return kept[::-1]


def _main_cluster(numbers: list[float]) -> list[float]:
    """Maior bloco contíguo de capítulos; um capítulo perdido lá longe é rótulo errado."""
    clusters = [[numbers[0]]]
    for number in numbers[1:]:
        if number - clusters[-1][-1] > MAX_GAP:
            clusters.append([])
        clusters[-1].append(number)
    return max(clusters, key=len)


def _whole_chapters(lo: float, hi: float) -> int:
    return math.floor(hi) - math.ceil(lo) + 1


def _fill_gaps(spans: dict[float, list[float]]) -> list[str]:
    """Reparte capítulos sem rótulo que ficaram entre dois volumes seguidos.

    Eles só podem ser de um dos dois. O anterior leva até chegar no tamanho típico
    de um volume da série; o resto vai pro seguinte. É um palpite, então cada
    trecho repartido volta como nota pra ser conferido.
    """
    typical = median_low(_whole_chapters(lo, hi) for lo, hi in spans.values())
    notes = []
    labels = sorted(spans)
    for current, following in zip(labels, labels[1:]):
        first = math.floor(spans[current][1]) + 1
        last = math.ceil(spans[following][0]) - 1
        if following - current != 1 or last < first:
            continue
        room = max(0, typical - _whole_chapters(*spans[current]))
        split = min(first + room, last + 1)  # primeiro capítulo que vai pro seguinte
        placed = []
        if split > first:
            spans[current][1] = split - 1
            placed.append(f"{_span(first, split - 1)} no vol. {fmt_num(current)}")
        if split <= last:
            spans[following][0] = split
            placed.append(f"{_span(split, last)} no vol. {fmt_num(following)}")
        notes.append(
            f"caps. {_span(first, last)} não têm volume na fonte;"
            f" entraram por aproximação: {' e '.join(placed)}"
        )
    return notes


def _span(lo: float, hi: float) -> str:
    return fmt_num(lo) if lo == hi else f"{fmt_num(lo)}-{fmt_num(hi)}"


def from_mangadex(candidate: dict) -> VolumePlan:
    votes = _chapter_votes(candidate["id"])
    by_volume: dict[float, list[float]] = {}
    for number, volume in _monotonic(sorted(votes.items())):
        by_volume.setdefault(volume, []).append(number)
    spans = {}
    for volume, numbers in by_volume.items():
        cluster = _main_cluster(numbers)
        spans[volume] = [cluster[0], cluster[-1]]
    if not spans:
        raise VolumeLookupError(
            f"o MangaDex não tem informação de volumes para \"{candidate['title']}\""
        )
    notes = _fill_gaps(spans)
    return VolumePlan(
        title=candidate["title"],
        author=candidate.get("author"),
        source=SITE + candidate["id"],
        volumes={fmt_num(volume): [(lo, hi)] for volume, (lo, hi) in spans.items()},
        notes=notes,
    )


def cover_files(manga_id: str) -> dict[str, str]:
    """Volume -> URL da capa, preferindo a edição original."""
    chosen: dict[str, tuple[int, str]] = {}
    offset = 0
    while True:
        data = _get(
            "/cover",
            {"manga[]": [manga_id], "limit": 100, "offset": offset, "order[volume]": "asc"},
        )
        items = data.get("data", [])
        for item in items:
            attrs = item["attributes"]
            try:
                label = fmt_num(float(attrs["volume"]))
            except (TypeError, ValueError):
                continue
            locale = attrs.get("locale")
            rank = (
                COVER_LOCALES.index(locale) if locale in COVER_LOCALES else len(COVER_LOCALES)
            )
            if label not in chosen or rank < chosen[label][0]:
                chosen[label] = (rank, attrs["fileName"])
        offset += len(items)
        if not items or offset >= data.get("total", 0):
            break
    return {label: f"{COVERS}/{manga_id}/{name}" for label, (_, name) in chosen.items()}


def download(url: str, dest: Path) -> None:
    data = _fetch(url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".part")
    partial.write_bytes(data)
    partial.replace(dest)
