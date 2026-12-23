"""Rodar com: venv/bin/python -m unittest discover tests"""

import contextlib
import io
import json
import re
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageStat

from conversor_epub import cli, volumes
from conversor_epub.chapters import Chapter, scan
from conversor_epub.images import PageOptions, _flatten, _front_cover, process_page

KINDLE = (1072, 1448)


def make_page(path: Path, size=(700, 1000), fill="white") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, fill)
    draw = ImageDraw.Draw(im)
    draw.rectangle((60, 60, size[0] - 60, size[1] - 60), outline="black", width=6)
    draw.rectangle((150, 200, size[0] - 150, size[1] - 300), fill=(90, 90, 90))
    im.save(path)
    return path


def touch(path: Path) -> None:
    """O scan só olha nome e extensão; não precisa de imagem de verdade."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def decode(pages):
    return [Image.open(io.BytesIO(data)) for data, _, _ in pages]


def brightness(im: Image.Image) -> float:
    return ImageStat.Stat(im).mean[0]


class ScanTest(unittest.TestCase):
    def parse(self, names):
        with tempfile.TemporaryDirectory() as tmp:
            for name in names:
                touch(Path(tmp, name, "1.jpg"))
            chapters, skipped = scan(Path(tmp))
            return [(c.number, c.volume) for c in chapters], [p.name for p in skipped]

    def test_folder_name_styles(self):
        cases = {
            ("001", "002", "010.5"): [(1, None), (2, None), (10.5, None)],
            ("Chapter 1", "Chapter 10", "Chapter 2"): [(1, None), (2, None), (10, None)],
            ("20th Century Boys 001", "20th Century Boys 013"): [(1, None), (13, None)],
            ("Kaiju No. 8 - Capítulo 1", "Kaiju No. 8 - Capítulo 12"): [(1, None), (12, None)],
            ("Vol.01 Ch.001 - Início", "Vol.02 Ch.010"): [(1, "1"), (10, "2")],
            ("[Scan] Título c012 (v02)", "[Scan] Título c013 (v02)"): [(12, "2"), (13, "2")],
            ("Volume 3/Chapter 21", "Volume 4/Chapter 30"): [(21, "3"), (30, "4")],
            ("Volume 1", "Volume 5.5"): [(1, "1"), (5.5, "5.5")],
            ("Volume 2", "Extras"): [(2, "2")],
            ("Prologue 1", "Prologue 16", "Chapter 1"): [(0.01, None), (0.16, None), (1, None)],
        }
        for names, expected in cases.items():
            with self.subTest(names=names):
                self.assertEqual(self.parse(names)[0], expected)

    def test_unnumbered_and_cover_folders(self):
        chapters, skipped = self.parse(["Cap 1", "Cap 2", "extras", "capas"])
        self.assertEqual(chapters, [(1, None), (2, None)])
        self.assertEqual(skipped, ["extras"])

    def test_pages_in_natural_order_and_volume_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("1.jpg", "10.jpg", "2.jpg"):
                touch(Path(tmp, "Volume 3", name))
            (chapter,), _ = scan(Path(tmp))
            self.assertEqual([p.name for p in chapter.pages], ["1.jpg", "2.jpg", "10.jpg"])
            self.assertEqual(chapter.label, "Volume 3")


class PlanTest(unittest.TestCase):
    def test_assign(self):
        plan = volumes.VolumePlan("T", volumes={"1": [(1, 7)], "2": [(8, 16)], "3": [(17, 25)]})
        cases = {0: "1", 1: "1", 7.5: "1", 8: "2", 16.5: "2", 25: "3", 25.5: "3", 26: None}
        for number, expected in cases.items():
            with self.subTest(number=number):
                self.assertEqual(plan.assign(number), expected)

    def test_assign_does_not_guess_across_missing_volumes(self):
        plan = volumes.VolumePlan("T", volumes={"3": [(17, 25)], "6": [(44, 52)]})
        self.assertIsNone(plan.assign(5))  # volumes 1-2 desconhecidos
        self.assertIsNone(plan.assign(30))  # volumes 4-5 desconhecidos
        self.assertEqual(plan.assign(44), "6")
        self.assertEqual(plan.missing(), [1, 2, 4, 5])

    def test_whole_chapter_in_a_gap_stays_unassigned(self):
        plan = volumes.VolumePlan("T", volumes={"38": [(391, 400)], "39": [(409, 409)]})
        self.assertEqual(plan.assign(400.5), "38")
        self.assertIsNone(plan.assign(401))
        self.assertIsNone(plan.assign(408))
        self.assertEqual(plan.assign(409), "39")
        self.assertIsNone(plan.assign(410))

    def from_votes(self, votes):
        original = volumes._chapter_votes
        volumes._chapter_votes = lambda _id: votes
        try:
            return volumes.from_mangadex({"id": "x", "title": "T", "author": None})
        finally:
            volumes._chapter_votes = original

    def test_unlabeled_chapters_between_volumes_are_shared_out(self):
        votes = {float(n): 1.0 for n in range(1, 6)}  # vol. 1 curto: só 1-5 rotulados
        votes |= {float(n): 2.0 for n in range(8, 18)}
        votes |= {float(n): 3.0 for n in range(18, 28)}
        votes |= {float(n): 4.0 for n in range(28, 38)}
        votes |= {46.0: 5.0}  # vol. 5 com um rótulo só, lá na frente
        plan = self.from_votes(votes)
        self.assertEqual(
            plan.volumes,
            {"1": [(1, 7)], "2": [(8, 17)], "3": [(18, 27)], "4": [(28, 37)], "5": [(38, 46)]},
        )
        self.assertEqual(len(plan.notes), 2)
        self.assertIn("caps. 6-7", plan.notes[0])
        self.assertIn("38-45 no vol. 5", plan.notes[1])

    def test_gap_is_split_when_the_previous_volume_has_room(self):
        votes = {float(n): 1.0 for n in range(1, 11)}
        votes |= {float(n): 2.0 for n in range(11, 17)} | {float(n): 3.0 for n in range(25, 31)}
        votes |= {float(n): 4.0 for n in range(31, 41)}
        plan = self.from_votes(votes)  # tamanhos 10, 6, 6, 10 -> típico 6: vol. 2 já está cheio
        self.assertEqual(plan.volumes["2"], [(11, 16)])
        self.assertEqual(plan.volumes["3"], [(17, 30)])

    def test_save_load_roundtrip(self):
        plan = volumes.VolumePlan(
            "Título", "Autora", volumes.SITE + "abc", {"2": [(8, 16.5)], "1": [(1, 7)]}, ["nota"]
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, volumes.PLAN_FILE)
            plan.save(path)
            self.assertEqual(json.loads(path.read_text("utf-8"))["volumes"], {"1": "1-7", "2": "8-16.5"})
            loaded = volumes.VolumePlan.load(path)
        self.assertEqual(loaded.volumes, {"1": [(1, 7)], "2": [(8, 16.5)]})
        self.assertEqual(loaded.mangadex_id, "abc")
        self.assertEqual(loaded.notes, ["nota"])

    def test_hand_written_ranges(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, volumes.PLAN_FILE)
            path.write_text('{"volumes": {"1": "1-3, 4.5", "2": "5 - 9"}}', "utf-8")
            plan = volumes.VolumePlan.load(path)
        self.assertEqual(plan.volumes, {"1": [(1, 3), (4.5, 4.5)], "2": [(5, 9)]})
        self.assertEqual(plan.assign(4), "1")
        self.assertIsNone(plan.mangadex_id)

    def test_from_mangadex_ignores_mislabeled_uploads(self):
        votes = {float(n): 1.0 for n in range(1, 8)}
        votes |= {float(n): 2.0 for n in range(8, 17)}
        votes |= {float(n): 3.0 for n in range(17, 26)}
        votes |= {5.0: 9.0, 40.0: 3.0, 60.0: 7.0}  # rótulo errado, perdido, volume solto
        plan = self.from_votes(votes)
        self.assertEqual(
            plan.volumes,
            {"1": [(1, 7)], "2": [(8, 16)], "3": [(17, 25)], "7": [(60, 60)]},
        )
        self.assertIsNone(plan.assign(40))
        self.assertEqual(plan.assign(5), "1")


class GroupingTest(unittest.TestCase):
    def chapters(self, *numbers, volume=None):
        return [Chapter(float(n), Path(f"c{n}"), volume, [Path("a")]) for n in numbers]

    def test_loose_runs_become_separate_files(self):
        plan = volumes.VolumePlan("T", volumes={"1": [(1, 3)], "4": [(20, 22)]})
        groups = cli.group_by_volume(self.chapters(1, 2, 3, 10, 11, 20, 23, 24), plan)
        self.assertEqual(
            [(cli.volume_name(l, g), cli.chapter_span(g)) for l, g in groups],
            [
                ("Vol. 01", "1-3"),
                ("Vol. 04", "20"),
                ("Caps. 10-11 (sem volume)", "10-11"),
                ("Caps. 23-24 (sem volume)", "23-24"),
            ],
        )

    def test_plan_file_wins_over_folder_names(self):
        plan = volumes.VolumePlan("T", volumes={"1": [(1, 2)]})
        groups = cli.group_by_volume(self.chapters(1, 2, volume="9"), plan)
        self.assertEqual([label for label, _ in groups], ["1"])
        groups = cli.group_by_volume(self.chapters(1, 2, volume="9"), volumes.VolumePlan("T"))
        self.assertEqual([label for label, _ in groups], ["9"])

    def test_missing_chapters(self):
        plan = volumes.VolumePlan("T", volumes={"3": [(17, 25.5)]})
        group = self.chapters(17, 18, 20, 20.5)
        self.assertEqual(cli.missing_chapters("3", group, plan), [19, 21, 22, 23, 24, 25])
        self.assertEqual(cli.missing_chapters(None, self.chapters(30, 33), plan), [31, 32])
        self.assertEqual(cli.compact([19, 21, 22, 23, 25]), "19, 21-23, 25")


class ImageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def spread(self) -> Path:
        im = Image.new("L", (1400, 1000), 255)
        im.paste(40, (0, 0, 700, 1000))  # metade esquerda escura, direita clara
        path = self.dir / "spread.png"
        im.save(path)
        return path

    def test_single_page_fills_the_screen(self):
        pages, error = process_page((make_page(self.dir / "p.jpg"), PageOptions(KINDLE), None))
        self.assertIsNone(error)
        (page,) = decode(pages)
        self.assertEqual(page.mode, "L")
        self.assertTrue(page.height == 1448 or page.width == 1072)
        self.assertLessEqual(page.width, 1072)
        self.assertLessEqual(page.height, 1448)

    def test_spread_modes(self):
        path = self.spread()
        whole, right, left = decode(process_page((path, PageOptions(KINDLE, crop=False), None))[0])
        self.assertGreater(whole.height, whole.width)
        self.assertGreater(brightness(right), 200)  # mangá: a metade direita vem primeiro
        self.assertLess(brightness(left), 80)

        opts = PageOptions(KINDLE, rtl=False, spreads="dividir", crop=False)
        first, second = decode(process_page((path, opts, None))[0])
        self.assertLess(brightness(first), 80)
        self.assertGreater(brightness(second), 200)

        opts = PageOptions(KINDLE, spreads="girar", crop=False)
        self.assertEqual(len(process_page((path, opts, None))[0]), 1)

    def test_margins_are_trimmed_but_bounded(self):
        im = Image.new("L", (1000, 1500), 255)
        im.paste(0, (400, 600, 600, 900))  # desenho pequeno no meio de muito branco
        path = self.dir / "m.png"
        im.save(path)
        (cropped,) = decode(process_page((path, PageOptions(KINDLE), None))[0])
        (plain,) = decode(process_page((path, PageOptions(KINDLE, crop=False), None))[0])
        ink = lambda page: 1 - brightness(page) / 255
        self.assertGreater(ink(cropped), ink(plain))
        self.assertLess(ink(cropped), ink(plain) * 2)  # no máximo 12% por lado

    def test_washed_out_scan_gets_real_black_and_white(self):
        im = Image.new("L", (700, 1000), 225)
        im.paste(45, (100, 100, 600, 500))
        path = self.dir / "w.png"
        im.save(path)
        (page,) = decode(process_page((path, PageOptions(KINDLE, crop=False), None))[0])
        low, high = page.getextrema()
        self.assertLess(low, 8)
        self.assertGreater(high, 247)

    def test_blank_page_is_not_stretched_into_noise(self):
        path = self.dir / "b.png"
        Image.new("L", (700, 1000), 243).save(path)
        (page,) = decode(process_page((path, PageOptions(KINDLE), None))[0])
        self.assertGreater(page.getextrema()[0], 235)

    def test_transparent_and_16bit_images(self):
        rgba = self.dir / "t.png"
        Image.new("RGBA", (700, 1000), (0, 0, 0, 0)).save(rgba)
        (page,) = decode(process_page((rgba, PageOptions(KINDLE, crop=False), None))[0])
        self.assertGreater(brightness(page), 250)  # transparente vira papel branco

        deep = self.dir / "d.png"
        Image.new("I;16", (700, 1000), 128 * 256).save(deep)
        with Image.open(deep) as im:
            self.assertAlmostEqual(brightness(_flatten(im).convert("L")), 128, delta=2)

    def test_corrupt_file_is_reported_not_raised(self):
        path = self.dir / "x.jpg"
        path.write_bytes(b"isto nao e uma imagem")
        pages, error = process_page((path, PageOptions(KINDLE), None))
        self.assertEqual(pages, [])
        self.assertIn("UnidentifiedImageError", error)

    def jacket(self) -> Image.Image:
        """Sobrecapa aberta: orelha clara com texto | capa colorida | lombada."""
        im = Image.new("RGB", (1400, 1200), (238, 234, 222))
        draw = ImageDraw.Draw(im)
        for y in range(150, 1050, 60):
            draw.line((80, y, 400, y), fill=(60, 60, 60), width=8)
        draw.rectangle((480, 0, 1400, 1200), fill=(40, 70, 200))
        draw.ellipse((600, 300, 1150, 900), fill=(220, 60, 50))
        draw.line((1290, 0, 1290, 1200), fill=(15, 15, 40), width=4)
        return im

    def test_front_cover_is_found_in_a_jacket_scan(self):
        cover = _front_cover(self.jacket(), 0.65)
        self.assertAlmostEqual(cover.width, 810, delta=12)
        left_edge = cover.getpixel((6, 600))
        self.assertGreater(left_edge[2] - left_edge[0], 100)  # começa no azul, não na orelha

    def test_wide_first_image_becomes_cover_plus_whole_jacket(self):
        path = self.dir / "jacket.png"
        self.jacket().save(path)
        cover, whole = decode(process_page((path, PageOptions(KINDLE), 0.65))[0])
        self.assertGreater(cover.height, cover.width)
        self.assertGreater(whole.height, whole.width)


class EndToEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.manga = Path(self.tmp.name, "Meu Mangá")
        for chapter in (1, 2, 3, 5):
            for page in (1, 2, 3):
                make_page(self.manga / f"Capítulo {chapter}" / f"{page}.jpg")
        make_page(self.manga / "Capítulo 2" / "4.png", size=(1400, 1000))
        (self.manga / volumes.PLAN_FILE).write_text(
            '{"title": "Meu Mangá", "author": "A & B", "volumes": {"1": "1-2", "2": "3-4"}}',
            "utf-8",
        )
        self.out = Path(self.tmp.name, "saida")

    def run_cli(self, *extra):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main([str(self.manga), "-o", str(self.out), "-j", "2", *extra])
        return code, stdout.getvalue(), stderr.getvalue()

    def read(self, name):
        book = zipfile.ZipFile(self.out / name)
        self.addCleanup(book.close)
        return book

    def test_builds_one_valid_epub_per_volume(self):
        code, stdout, stderr = self.run_cli()
        self.assertEqual(code, 0, stderr)
        self.assertEqual(
            sorted(p.name for p in self.out.iterdir()),
            [
                "Meu Mangá - Caps. 5 (sem volume).epub",
                "Meu Mangá - Vol. 01.epub",
                "Meu Mangá - Vol. 02.epub",
            ],
        )
        self.assertIn("Vol. 02 incompleto: faltam os caps. 4", stderr)

        book = self.read("Meu Mangá - Vol. 01.epub")
        first = book.infolist()[0]
        self.assertEqual((first.filename, first.compress_type), ("mimetype", zipfile.ZIP_STORED))
        self.assertEqual(book.read("mimetype"), b"application/epub+zip")

        opf = book.read("OEBPS/content.opf").decode()
        self.assertIn("<dc:title>Meu Mangá - Vol. 01</dc:title>", opf)
        self.assertIn("<dc:creator>A &amp; B</dc:creator>", opf)
        self.assertIn('page-progression-direction="rtl"', opf)
        self.assertIn('<meta name="cover" content="img-p0001"/>', opf)
        self.assertRegex(opf, r'<item id="img-p0001"[^>]*properties="cover-image"')
        # 3 + 3 páginas simples + 1 dupla (inteira + 2 metades)
        self.assertEqual(len(re.findall(r"<itemref ", opf)), 9)

        nav = book.read("OEBPS/nav.xhtml").decode()
        self.assertEqual(
            re.findall(r'<a href="Text/(p\d+)\.xhtml">([^<]+)</a>', nav),
            [("p0001", "Capítulo 1"), ("p0004", "Capítulo 2")],
        )
        for name in book.namelist():
            if name.endswith(".jpg"):
                with Image.open(io.BytesIO(book.read(name))) as im:
                    self.assertLessEqual(im.width, 1072)
                    self.assertLessEqual(im.height, 1448)

    def test_plan_only_writes_nothing(self):
        code, stdout, _ = self.run_cli("--plano")
        self.assertEqual(code, 0)
        self.assertIn("Vol. 01", stdout)
        self.assertFalse(self.out.exists())

    def test_cover_file_becomes_first_page(self):
        make_page(self.manga / "capas" / "01.jpg", fill=(200, 30, 30))
        code, _, stderr = self.run_cli("--sem-capas")
        self.assertEqual(code, 0, stderr)
        book = self.read("Meu Mangá - Vol. 01.epub")
        nav = book.read("OEBPS/nav.xhtml").decode()
        self.assertEqual(
            re.findall(r'<a href="Text/(p\d+)\.xhtml">([^<]+)</a>', nav),
            [("p0001", "Capa"), ("p0002", "Capítulo 1"), ("p0005", "Capítulo 2")],
        )
        other = self.read("Meu Mangá - Vol. 02.epub").read("OEBPS/nav.xhtml").decode()
        self.assertNotIn("Capa", other)

    def test_corrupt_page_is_skipped_and_reported(self):
        (self.manga / "Capítulo 1" / "2.jpg").write_bytes(b"lixo")
        code, _, stderr = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("imagem ilegível", stderr)
        opf = self.read("Meu Mangá - Vol. 01.epub").read("OEBPS/content.opf").decode()
        self.assertEqual(len(re.findall(r"<itemref ", opf)), 8)

    def test_duplicate_chapter_folders_are_reported(self):
        make_page(self.manga / "Cap 1 (outro scan)" / "1.jpg")
        _, _, stderr = self.run_cli("--plano")
        self.assertIn("capítulo 1 aparece em 2 pastas", stderr)

    def test_lookup_failure_explains_the_manual_file(self):
        (self.manga / volumes.PLAN_FILE).unlink()
        original = volumes.search

        def offline(title):
            raise volumes.VolumeLookupError("sem rede")

        volumes.search = offline
        try:
            code, _, stderr = self.run_cli()
        finally:
            volumes.search = original
        self.assertEqual(code, 1)
        self.assertIn("sem rede", stderr)
        self.assertIn('"volumes"', stderr)


if __name__ == "__main__":
    unittest.main()
