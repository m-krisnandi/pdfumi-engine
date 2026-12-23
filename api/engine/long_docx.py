"""
Runs pdf2docx one page at a time. By itself it reads all pages, then lays out all pages, then writes
all pages, so a long PDF needs more memory than the server has.
"""
import logging
from io import BytesIO

import numpy as np
import pymupdf
from docx.document import Document
from docx.oxml.ns import qn
from docx.shared import Pt
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from pdf2docx import Converter
from pdf2docx.common.Collection import Collection
from pdf2docx.common.algorithm import graph_bfs
from pdf2docx.common.constants import FACTOR_ALMOST, TINY_DIST
from pdf2docx.common.Element import Element
from pdf2docx.common.share import RectType
from pdf2docx.font.Fonts import Fonts
from pdf2docx.page.Page import Page
from pdf2docx.page.Pages import Pages as PagesOfPdf2docx
from pdf2docx.shape.Shapes import Shapes

# Pages between two moments of emptying MuPDF's cache
CACHE_PAGES = 20
PICTURE_DPI = 150
EPS = 1e-3  # As in pdf2docx
MANY_BOXES = 24


class Paragraphs:
    """The paragraphs of a document. python-docx makes an object for each of them at every look."""

    def __init__(self, document):
        self.body = document.element.body
        self.parent = document._body

    def __len__(self):
        return int(self.body.xpath("count(w:p)"))

    def __bool__(self):
        return self.body.find(qn("w:p")) is not None

    def __getitem__(self, index):
        if index < 0:
            found = self.body.xpath(f"w:p[last(){index + 1 or ''}]")
        else:
            found = self.body.xpath(f"w:p[{index + 1}]")
        if not found:
            raise IndexError(index)
        return Paragraph(found[0], self.parent)

    def __iter__(self):
        return (Paragraph(element, self.parent) for element in self.body.iterchildren(qn("w:p")))


Document.paragraphs = property(Paragraphs)


def read_element(self, raw=None, parent=None):
    """Each character is an element, and turning its box by nothing took a third of the time."""
    self.bbox = pymupdf.Rect()
    self._parent = parent
    if "bbox" in (raw or {}):
        box = raw["bbox"]
        if tuple(Element.ROTATION_MATRIX) != (1, 0, 0, 1, 0, 0):
            box = pymupdf.Rect(box) * Element.ROTATION_MATRIX
        self.update_bbox(box)


def update_bbox(self, rect):
    x0, y0, x1, y1 = rect
    self.bbox = pymupdf.Rect(round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1))
    return self


def is_real(self):
    box = self.bbox
    return not (box.x0 == box.y0 == box.x1 == box.y1 == 0)


def aligned(across):
    """Whether two boxes share enough of their width (across) or height. pdf2docx asks this for every pair on a page."""
    def check(self, other, factor=0.0, text_direction=True):
        if not other or not self:
            return False
        a, b = self.bbox, other.bbox
        if (text_direction and self.is_vertical_text) != across:
            a0, a1, b0, b1 = a.x0, a.x1, b.x0, b.x1
        else:
            a0, a1, b0, b1 = a.y0, a.y1, b.y0, b.y1
        one, two = a1 - a0, b1 - b0
        return one + two - (max(a1, b1) - min(a0, b0)) + EPS >= factor * min(one, two)
    return check


def contains(self, other, threshold=1.0):
    a, b = self.bbox, other.bbox
    if threshold > 0 and (a.x0 >= b.x1 or b.x0 >= a.x1 or a.y0 >= b.y1 or b.y0 >= a.y1):
        return False
    return slow_contains(self, other, threshold)


def grouped(first, last, slow):
    """The groups of boxes that overlap in one direction, with all pairs compared at once."""
    def group(self, factor=0.0, sorted=True, text_direction=False):
        count = len(self._instances)
        if count < MANY_BOXES or text_direction:
            return slow(self, factor, sorted, text_direction)
        boxes = np.array([tuple(item.bbox) for item in self._instances])
        low, high, real = boxes[:, first], boxes[:, last], boxes.any(axis=1)
        wide = high - low
        union = np.maximum(high[:, None], high) - np.minimum(low[:, None], low)
        near = wide[:, None] + wide - union + EPS >= factor * np.minimum(wide[:, None], wide)
        near &= real[:, None] & real
        np.fill_diagonal(near, False)
        groups = graph_bfs([set(np.flatnonzero(row).tolist()) for row in near])
        groups = [self.__class__([self._instances[index] for index in group]) for group in groups]
        if sorted:
            groups.sort(key=lambda group: group.bbox[first])
        return groups
    return group


def main_box(self, other, threshold=0.95):
    a, b = self.bbox, other.bbox if hasattr(other, "bbox") else pymupdf.Rect(other)
    if a.x0 >= b.x1 or b.x0 >= a.x1 or a.y0 >= b.y1 or b.y0 >= a.y1:
        return None if threshold > 1e-6 else slow_main_box(self, other, threshold)
    return slow_main_box(self, other, threshold)


def merge_shapes(shapes):
    """Joins shapes of one color that touch, as pdf2docx does, with all pairs compared at once."""
    loose = [shape for shape in shapes if not shape.is_determined]
    merged = []
    if loose:
        boxes = np.array([tuple(shape.bbox) for shape in loose])
        wider = boxes + np.array([-TINY_DIST, -TINY_DIST, TINY_DIST, TINY_DIST])
        colors = {}
        color = np.array([colors.setdefault(shape.color, len(colors)) for shape in loose])
        near = color[:, None] == color
        for low, high in ((0, 2), (1, 3)):
            near &= (boxes[:, low][:, None] < wider[:, high]) & (wider[:, low] < boxes[:, high][:, None])
            near &= (boxes[:, low] < boxes[:, high])[:, None] & (wider[:, low] < wider[:, high])
        near = np.triu(near, 1)
        near |= near.T
        for indexes in graph_bfs([set(np.flatnonzero(row).tolist()) for row in near]):
            group = Collection([loose[index] for index in indexes])
            if sum(shape.bbox.get_area() for shape in group) / group.bbox.get_area() >= FACTOR_ALMOST:
                merged.append(group[0].update_bbox(group.bbox))
            else:
                merged.extend(group)
    return merged + [shape for shape in shapes if shape.equal_to_type(RectType.HYPERLINK)]


def remembered_cells(self):
    """python-docx lists all cells of a table again for every cell that is asked for."""
    if getattr(self, "known_cells", None) is None:
        self.known_cells = list_cells(self)
    return self.known_cells


def merge(self, other):
    self._parent.known_cells = None
    return merge_cells(self, other)


slow_main_box, slow_contains, list_cells, merge_cells = (
    Element.get_main_bbox, Element.contains, Table._cells.fget, _Cell.merge,
)
Element.__init__ = read_element
Element.update_bbox = update_bbox
Element.__bool__ = is_real
Element.contains = contains
Element.get_main_bbox = main_box
Shapes._merge_shapes = staticmethod(merge_shapes)
Element.vertically_align_with = aligned(across=True)
Element.horizontally_align_with = aligned(across=False)
Collection.group_by_columns = grouped(0, 2, Collection.group_by_columns)
Collection.group_by_rows = grouped(1, 3, Collection.group_by_rows)
Table._cells = property(remembered_cells)
_Cell.merge = merge


def write_page(converter, number, document, settings):
    page = Page(id=number, skip_parsing=False)
    pages = PagesOfPdf2docx()
    pages.reset([page])
    pages.parse(converter.fitz_doc, **settings)
    page.parse(**settings)
    page.make_docx(document)


def write_picture(converter, number, document):
    """A page that pdf2docx cannot lay out. It would leave the page out without a word."""
    page = converter.fitz_doc[number]
    section = document.add_section() if document.paragraphs else document.sections[0]
    section.page_width, section.page_height = Pt(page.rect.width), Pt(page.rect.height)
    section.left_margin = section.right_margin = section.top_margin = section.bottom_margin = 0
    picture = page.get_pixmap(dpi=PICTURE_DPI).tobytes("jpeg")
    paragraph = document.add_paragraph()
    paragraph.paragraph_format.space_after = Pt(0)
    # A little smaller than the page, so that its line does not run on to another page
    paragraph.add_run().add_picture(BytesIO(picture), width=Pt(page.rect.width * 0.97))


class Pages:
    """The pages of a PDF, written to a Word file one by one."""

    def __init__(self, path):
        self.converter = Converter(path)
        self.settings = self.converter.default_settings
        self.count = 0
        fonts = Fonts.extract(self.converter.fitz_doc)
        # Reads the fonts of the whole document, so once is enough
        self.original, Fonts.extract = Fonts.extract, lambda _: fonts

    def __enter__(self):
        return self

    def __exit__(self, *_):
        Fonts.extract = self.original
        self.converter.close()

    def write(self, number, document):
        body = document.element.body
        before = len(body)
        try:
            write_page(self.converter, number, document, self.settings)
        except Exception as error:
            logging.error("Page %d becomes a picture: %s", number + 1, error)
            # Whatever was written of the page is before the section properties at the end
            for element in list(body)[max(before - 1, 0):-1]:
                body.remove(element)
            write_picture(self.converter, number, document)
        self.count += 1
        if self.count % CACHE_PAGES == 0:
            pymupdf.TOOLS.store_shrink(100)
