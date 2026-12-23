"""Linha de comando: pasta com capítulos -> um EPUB por volume."""

import argparse
import math
import os
import re
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from . import volumes as vol
from .chapters import COVERS_DIR, IMAGE_EXTS, Chapter, fmt_num, scan
from .epub import EpubWriter
from .images import DEVICES, PageOptions, page_ratio, process_page

SEND_TO_KINDLE_LIMIT = 200 * 1024 * 1024

EPILOG = f"""\
A divisão em volumes vem do MangaDex e fica salva em volumes.json dentro da pasta
do mangá; edite esse arquivo se algo vier errado ("1": "1-7") e rode de novo.

As capas ficam em {COVERS_DIR}/ dentro da pasta do mangá, uma por volume ({COVERS_DIR}/1.jpg,
{COVERS_DIR}/2.jpg...). O que faltar é baixado do MangaDex; para usar outra capa, troque
o arquivo.
"""

MANUAL_HELP = """\
Crie o arquivo {path} à mão dizendo quais capítulos entram em cada volume:

{{
  "title": "{title}",
  "volumes": {{
    "1": "1-7",
    "2": "8-16"
  }}
}}
"""


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="conversor_epub",
        description="Junta os capítulos de um mangá em um EPUB por volume, pronto pro Kindle.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("pasta", type=Path, help="pasta do mangá (uma subpasta por capítulo)")
    parser.add_argument("-o", "--saida", type=Path, help="onde salvar os EPUBs")
    parser.add_argument("-t", "--titulo", help="título do mangá (padrão: nome da pasta)")
    parser.add_argument("--mangadex-id", help="ID do mangá no MangaDex, pulando a busca")
    parser.add_argument(
        "--atualizar", action="store_true", help="refaz o volumes.json consultando o MangaDex"
    )
    parser.add_argument(
        "--plano", action="store_true", help="só mostra a divisão em volumes, sem gerar nada"
    )
    parser.add_argument("--aparelho", choices=DEVICES, default="kindle11")
    parser.add_argument(
        "--ltr", action="store_true", help="leitura da esquerda pra direita (manhwa, HQ)"
    )
    parser.add_argument(
        "--duplas",
        choices=("ambos", "dividir", "girar"),
        default="ambos",
        help="páginas duplas: inteira deitada e depois as duas metades (padrão),"
        " só as metades, ou só a inteira deitada",
    )
    parser.add_argument(
        "--sem-capas", action="store_true", help="não baixa as capas dos volumes do MangaDex"
    )
    parser.add_argument("--sem-corte", action="store_true", help="não corta as margens brancas")
    parser.add_argument(
        "--gamma", type=float, default=1.0, help="acima de 1 escurece os meios-tons (ex.: 1.6)"
    )
    parser.add_argument("--qualidade", type=int, default=85, help="qualidade JPEG (padrão: 85)")
    parser.add_argument("-j", "--processos", type=int, default=os.cpu_count() or 1)
    args = parser.parse_args(argv)
    if args.gamma <= 0:
        parser.error("--gamma precisa ser maior que zero")
    if not 1 <= args.qualidade <= 95:
        parser.error("--qualidade vai de 1 a 95")
    if args.processos < 1:
        parser.error("--processos precisa ser pelo menos 1")
    return args


def warn(message: str) -> None:
    sys.stdout.flush()  # mantém o aviso na ordem certa quando a saída vai pra um arquivo
    print(f"aviso: {message}", file=sys.stderr, flush=True)


def choose_manga(title: str) -> dict:
    candidates = vol.search(title)
    if not candidates:
        raise vol.VolumeLookupError(
            f'nenhum mangá encontrado no MangaDex para "{title}".'
            ' Se o nome da pasta não é o título, passe -t "Título Certo"'
        )
    if len(candidates) == 1 or not sys.stdin.isatty():
        return candidates[0]

    print(f'\nResultados no MangaDex para "{title}":')
    for i, c in enumerate(candidates, 1):
        details = ", ".join(str(x) for x in (c["author"], c["year"]) if x)
        print(f"  {i}. {c['title']}" + (f"  ({details})" if details else ""))
    while True:
        answer = input(f"Qual é o certo? [1-{len(candidates)}, Enter = 1] ").strip() or "1"
        if answer.isdigit() and 1 <= int(answer) <= len(candidates):
            return candidates[int(answer) - 1]


def resolve_plan(args, title: str, chapters: list[Chapter]) -> tuple[vol.VolumePlan, str]:
    plan_path = args.pasta / vol.PLAN_FILE
    if plan_path.exists() and not args.atualizar:
        return vol.VolumePlan.load(plan_path), str(plan_path)

    if all(c.volume for c in chapters) and not (args.atualizar or args.mangadex_id):
        return vol.VolumePlan(title=title), "nomes das pastas"

    candidate = vol.get_manga(args.mangadex_id) if args.mangadex_id else choose_manga(title)
    plan = vol.from_mangadex(candidate)
    plan.save(plan_path)
    return plan, f"{plan.source} (salvo em {plan_path})"


def group_by_volume(chapters: list[Chapter], plan: vol.VolumePlan):
    groups: dict[str, list[Chapter]] = {}
    loose: list[list[Chapter]] = []
    previous = object()
    for chapter in chapters:
        # O volumes.json manda; o nome da pasta só vale quando ele não diz nada.
        label = (plan.assign(chapter.number) if plan.volumes else None) or chapter.volume
        if label is not None:
            groups.setdefault(label, []).append(chapter)
        elif previous is None:
            loose[-1].append(chapter)
        else:
            # Cada trecho seguido de capítulos sem volume vira um arquivo próprio.
            loose.append([chapter])
        previous = label
    ordered = [(label, groups[label]) for label in sorted(groups, key=vol.volume_key)]
    return ordered + [(None, run) for run in loose]


def chapter_span(chapters: list[Chapter]) -> str:
    first, last = fmt_num(chapters[0].number), fmt_num(chapters[-1].number)
    return first if first == last else f"{first}-{last}"


def volume_name(label: str | None, chapters: list[Chapter]) -> str:
    if label is None:
        return f"Caps. {chapter_span(chapters)} (sem volume)"
    return f"Vol. {label.zfill(2) if label.isdigit() else label}"


def safe_filename(name: str) -> str:
    return re.sub(r'[/\\:*?"<>|]', "_", name).strip()


def compact(numbers: list[int]) -> str:
    """[21, 22, 23, 27] -> "21-23, 27"."""
    runs: list[list[int]] = []
    for n in numbers:
        if runs and n == runs[-1][-1] + 1:
            runs[-1].append(n)
        else:
            runs.append([n])
    return ", ".join(str(r[0]) if len(r) == 1 else f"{r[0]}-{r[-1]}" for r in runs)


def missing_chapters(label: str | None, group: list[Chapter], plan: vol.VolumePlan) -> list[int]:
    """Capítulos inteiros que o volume deveria ter (pelo plano ou pela sequência) e não tem."""
    numbers = [c.number for c in group]
    spans = [(min(numbers), max(numbers)), *plan.volumes.get(label or "", [])]
    expected = {n for lo, hi in spans for n in range(math.ceil(lo), math.floor(hi) + 1)}
    return sorted(expected - {int(n) for n in numbers if n == int(n)})


def report_problems(chapters: list[Chapter], groups, plan: vol.VolumePlan) -> None:
    by_number: dict[float, list[Chapter]] = {}
    for chapter in chapters:
        by_number.setdefault(chapter.number, []).append(chapter)
    for number, same in by_number.items():
        if len(same) > 1:
            names = ", ".join(f'"{c.path.name}"' for c in same)
            warn(f"capítulo {fmt_num(number)} aparece em {len(same)} pastas ({names}); entram todas")

    for label, group in groups:
        if missing := missing_chapters(label, group, plan):
            warn(f"{volume_name(label, group)} incompleto: faltam os caps. {compact(missing)}")

    for note in plan.notes:
        warn(f"{note}. Confira o {vol.PLAN_FILE} e apague a nota de lá quando estiver certo")

    if absent := plan.missing():
        warn(
            f"a fonte não informa os volumes {compact(absent)};"
            f' os capítulos deles ficaram como "sem volume".'
            f" Para corrigir, edite {vol.PLAN_FILE}"
        )


def find_cover(folder: Path, label: str) -> Path | None:
    covers = folder / COVERS_DIR
    if not covers.is_dir():
        return None
    for path in sorted(covers.iterdir()):
        if path.suffix.lower() not in IMAGE_EXTS:
            continue
        try:
            same = float(path.stem) == float(label)
        except ValueError:
            same = path.stem == label
        if same:
            return path
    return None


def fetch_covers(folder: Path, plan: vol.VolumePlan, labels: list[str]) -> None:
    wanted = [label for label in labels if not find_cover(folder, label)]
    if not wanted or not plan.mangadex_id:
        return
    try:
        available = vol.cover_files(plan.mangadex_id)
    except vol.VolumeLookupError as exc:
        warn(f"não deu pra baixar as capas ({exc}); os volumes saem sem elas")
        return
    found = [label for label in wanted if label in available]
    if not found:
        return
    print(f"Baixando {len(found)} capas para {folder / COVERS_DIR}")
    for label in found:
        url = available[label]
        try:
            vol.download(url, folder / COVERS_DIR / f"{label}{Path(url).suffix.lower()}")
        except (vol.VolumeLookupError, OSError) as exc:
            warn(f"capa do vol. {label} não baixou ({exc})")


def build_volume(
    path: Path, title: str, plan, label, chapters, cover: Path | None, opts, pool
) -> tuple[int, list[tuple[Path, str]]]:
    try:
        index = float(label) if label is not None else None
    except ValueError:
        index = None
    writer = EpubWriter(
        path, title, plan.title, opts.size, index=index, author=plan.author, rtl=opts.rtl
    )

    sources = [page for chapter in chapters for page in chapter.pages]
    starts = {}
    position = 0
    for chapter in chapters:
        starts[position] = chapter.label
        position += len(chapter.pages)

    tasks = [(page, opts, None) for page in sources]
    if cover:
        tasks.insert(0, (cover, opts, None))
        starts = {0: "Capa", **{i + 1: text for i, text in starts.items()}}
    else:
        # Sem capa própria, a primeira imagem faz as vezes de capa.
        tasks[0] = (sources[0], opts, page_ratio(sources))

    failures = []
    show_progress = sys.stdout.isatty()
    try:
        results = pool.map(process_page, tasks, chunksize=4)
        for i, (pages, error) in enumerate(results):
            if error:
                failures.append((tasks[i][0], error))
                continue
            toc_label = starts.get(i)
            for data, width, height in pages:
                writer.add_page(data, width, height, toc_label)
                toc_label = None
            if show_progress:
                print(f"\r  {path.name}: {i + 1}/{len(tasks)} imagens", end="", flush=True)
    except BaseException:
        writer.abort()
        raise
    finally:
        if show_progress:
            print("\r" + " " * (len(path.name) + 30) + "\r", end="")

    if not writer.pages:
        writer.abort()
        return 0, failures
    writer.close()
    return len(writer.pages), failures


def main(argv=None) -> int:
    args = parse_args(argv)
    if not args.pasta.is_dir():
        print(f"erro: {args.pasta} não é uma pasta", file=sys.stderr)
        return 1
    args.pasta = args.pasta.resolve()

    chapters, skipped = scan(args.pasta)
    for path in skipped:
        warn(f"pasta ignorada, sem número de capítulo: {path.name}")
    if not chapters:
        print("erro: nenhuma pasta de capítulo com imagens foi encontrada", file=sys.stderr)
        return 1

    title = args.titulo or args.pasta.name
    try:
        plan, origin = resolve_plan(args, title, chapters)
    except vol.VolumeLookupError as exc:
        print(f"erro: {exc}\n", file=sys.stderr)
        print(
            MANUAL_HELP.format(path=args.pasta / vol.PLAN_FILE, title=title), file=sys.stderr
        )
        return 1
    if args.titulo:
        plan.title = args.titulo

    groups = group_by_volume(chapters, plan)
    print(f"\n{plan.title}: {len(chapters)} capítulos em {len(groups)} arquivos")
    print(f"Divisão dos volumes: {origin}\n")
    for label, group in groups:
        pages = sum(len(c.pages) for c in group)
        print(
            f"  {volume_name(label, group):<28} caps. {chapter_span(group):<10}"
            f" {len(group):>3} caps, {pages:>4} imagens"
        )
    print()
    report_problems(chapters, groups, plan)
    if args.plano:
        return 0

    if not args.sem_capas:
        fetch_covers(args.pasta, plan, [label for label, _ in groups if label is not None])

    out_dir = args.saida or args.pasta.with_name(args.pasta.name + " [EPUB]")
    out_dir.mkdir(parents=True, exist_ok=True)
    opts = PageOptions(
        size=DEVICES[args.aparelho],
        rtl=not args.ltr,
        spreads=args.duplas,
        crop=not args.sem_corte,
        gamma=args.gamma,
        quality=args.qualidade,
    )

    failed = False
    with ProcessPoolExecutor(max_workers=args.processos) as pool:
        for label, group in groups:
            book_title = f"{plan.title} - {volume_name(label, group)}"
            path = out_dir / (safe_filename(book_title) + ".epub")
            cover = find_cover(args.pasta, label) if label is not None else None
            count, failures = build_volume(
                path, book_title, plan, label, group, cover, opts, pool
            )
            for source, error in failures:
                failed = True
                warn(f"imagem ilegível, ficou de fora: {source} ({error})")
            if not count:
                warn(f"{path.name} não foi gerado: nenhuma imagem legível")
                continue
            size = path.stat().st_size
            print(f"  {path.name}: {count} páginas, {size / 1024 / 1024:.1f} MB")
            if size > SEND_TO_KINDLE_LIMIT:
                warn(
                    f"{path.name} passou de 200 MB, o Send to Kindle recusa."
                    " Tente --qualidade 75"
                )

    print(f"\nPronto: {out_dir}")
    return 2 if failed else 0
