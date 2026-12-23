"""EPUB 3 de layout fixo, com os metadados que o Kindle usa para tratar como quadrinho."""

import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

_CONTAINER = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles>
<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
</rootfiles>
</container>
"""

_CSS = """@page { margin: 0; }
html, body { margin: 0; padding: 0; }
div { text-align: center; }
img { display: block; margin: 0 auto; }
"""

_PAGE = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml">
<head>
<meta charset="utf-8"/>
<title>{title}</title>
<link href="../style.css" type="text/css" rel="stylesheet"/>
<meta name="viewport" content="width={width}, height={height}"/>
</head>
<body>
<div><img width="{width}" height="{height}" src="../Images/{name}.jpg" alt=""/></div>
</body>
</html>
"""


class EpubWriter:
    def __init__(
        self,
        path: Path,
        title: str,
        series: str,
        size: tuple[int, int],
        *,
        index: float | None = None,
        author: str | None = None,
        rtl: bool = True,
        language: str = "pt",
    ):
        self.path = path
        self.title = title
        self.series = series
        self.size = size
        self.index = index
        self.author = author
        self.rtl = rtl
        self.language = language
        self.pages: list[str] = []
        self.toc: list[tuple[str, str]] = []
        self._tmp = path.with_name(path.name + ".part")
        self._zip = zipfile.ZipFile(self._tmp, "w", zipfile.ZIP_DEFLATED)
        # O mimetype precisa ser a primeira entrada e sem compressão.
        self._zip.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
        self._zip.writestr("META-INF/container.xml", _CONTAINER)
        self._zip.writestr("OEBPS/style.css", _CSS)

    def add_page(self, data: bytes, width: int, height: int, toc_label: str | None = None):
        name = f"p{len(self.pages) + 1:04d}"
        self._zip.writestr(f"OEBPS/Images/{name}.jpg", data, zipfile.ZIP_STORED)
        self._zip.writestr(
            f"OEBPS/Text/{name}.xhtml",
            _PAGE.format(title=escape(self.title), width=width, height=height, name=name),
        )
        if toc_label:
            self.toc.append((toc_label, name))
        self.pages.append(name)

    def abort(self):
        self._zip.close()
        self._tmp.unlink(missing_ok=True)

    def close(self):
        self._zip.writestr("OEBPS/content.opf", self._opf())
        self._zip.writestr("OEBPS/nav.xhtml", self._nav())
        self._zip.writestr("OEBPS/toc.ncx", self._ncx())
        self._zip.close()
        self._tmp.replace(self.path)

    @property
    def _uid(self) -> str:
        # Determinístico: gerar de novo substitui o mesmo livro na biblioteca.
        return f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, 'conversor_epub:' + self.title)}"

    def _opf(self) -> str:
        modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        meta = [
            f"<dc:title>{escape(self.title)}</dc:title>",
            f"<dc:language>{self.language}</dc:language>",
            f'<dc:identifier id="BookID">{self._uid}</dc:identifier>',
        ]
        if self.author:
            meta.append(f"<dc:creator>{escape(self.author)}</dc:creator>")
        meta += [
            f'<meta property="dcterms:modified">{modified}</meta>',
            f'<meta property="belongs-to-collection" id="series">{escape(self.series)}</meta>',
            '<meta refines="#series" property="collection-type">series</meta>',
        ]
        if self.index is not None:
            meta += [
                f'<meta refines="#series" property="group-position">{self.index:g}</meta>',
                f'<meta name="calibre:series" content="{escape(self.series, {chr(34): "&quot;"})}"/>',
                f'<meta name="calibre:series_index" content="{self.index:g}"/>',
            ]
        meta += [
            '<meta property="rendition:layout">pre-paginated</meta>',
            '<meta property="rendition:orientation">portrait</meta>',
            '<meta property="rendition:spread">none</meta>',
            '<meta name="cover" content="img-p0001"/>',
            '<meta name="fixed-layout" content="true"/>',
            f'<meta name="original-resolution" content="{self.size[0]}x{self.size[1]}"/>',
            '<meta name="book-type" content="comic"/>',
            '<meta name="primary-writing-mode" content="'
            f'{"horizontal-rl" if self.rtl else "horizontal-lr"}"/>',
            '<meta name="zero-gutter" content="true"/>',
            '<meta name="zero-margin" content="true"/>',
            '<meta name="ke-border-color" content="#FFFFFF"/>',
            '<meta name="ke-border-width" content="0"/>',
            '<meta name="orientation-lock" content="portrait"/>',
            '<meta name="region-mag" content="false"/>',
        ]

        manifest = [
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
            '<item id="nav" href="nav.xhtml" properties="nav" media-type="application/xhtml+xml"/>',
            '<item id="css" href="style.css" media-type="text/css"/>',
        ]
        for i, name in enumerate(self.pages):
            cover = ' properties="cover-image"' if i == 0 else ""
            manifest.append(
                f'<item id="img-{name}" href="Images/{name}.jpg" media-type="image/jpeg"{cover}/>'
            )
            manifest.append(
                f'<item id="{name}" href="Text/{name}.xhtml" media-type="application/xhtml+xml"/>'
            )
        spine = [f'<itemref idref="{name}"/>' for name in self.pages]
        direction = "rtl" if self.rtl else "ltr"

        return "\n".join(
            [
                '<?xml version="1.0" encoding="UTF-8"?>',
                '<package version="3.0" unique-identifier="BookID" '
                'xmlns="http://www.idpf.org/2007/opf">',
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">',
                *meta,
                "</metadata>",
                "<manifest>",
                *manifest,
                "</manifest>",
                f'<spine page-progression-direction="{direction}" toc="ncx">',
                *spine,
                "</spine>",
                "</package>",
                "",
            ]
        )

    def _nav(self) -> str:
        items = "\n".join(
            f'<li><a href="Text/{name}.xhtml">{escape(label)}</a></li>'
            for label, name in self.toc
        )
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head>
<meta charset="utf-8"/>
<title>{escape(self.title)}</title>
</head>
<body>
<nav epub:type="toc" id="toc">
<ol>
{items}
</ol>
</nav>
</body>
</html>
"""

    def _ncx(self) -> str:
        points = "\n".join(
            f'<navPoint id="nav{i}" playOrder="{i}"><navLabel><text>{escape(label)}</text>'
            f'</navLabel><content src="Text/{name}.xhtml"/></navPoint>'
            for i, (label, name) in enumerate(self.toc, 1)
        )
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx version="2005-1" xmlns="http://www.daisy.org/z3986/2005/ncx/">
<head>
<meta name="dtb:uid" content="{self._uid}"/>
<meta name="dtb:depth" content="1"/>
<meta name="dtb:totalPageCount" content="0"/>
<meta name="dtb:maxPageNumber" content="0"/>
</head>
<docTitle><text>{escape(self.title)}</text></docTitle>
<navMap>
{points}
</navMap>
</ncx>
"""
