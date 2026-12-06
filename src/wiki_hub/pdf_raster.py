"""Render one bounded PDF page in an isolated process; never rewrite the PDF."""

import math
import sys

import pypdfium2 as pdfium
from pypdf import PdfReader
from pypdf.generic import NullObject

MAX_EDGE = 3900
MAX_DPI = 300


def render(source, page_number, output):
    reader = PdfReader(source)
    if not 1 <= page_number <= len(reader.pages):
        raise ValueError("Invalid PDF page number.")
    page = reader.pages[page_number - 1]
    unit = page["/UserUnit"] if "/UserUnit" in page else None
    unit = 1 if unit is None or isinstance(unit, NullObject) else float(unit)
    if not math.isfinite(unit) or not 0 < unit <= 75000:
        raise ValueError("Invalid PDF user unit.")
    del reader, page
    with pdfium.PdfDocument(source) as document:
        if not 1 <= page_number <= len(document):
            raise ValueError("Invalid PDF page number.")
        document.init_forms()
        page = document[page_number - 1]
        try:
            width, height = page.get_size()
            if any(not math.isfinite(size) or size <= 0 for size in (width, height)):
                raise ValueError("Invalid PDF page dimensions.")
            # PDFium rounds each dimension upwards; leave a pixel for float rounding.
            # PDFium reports canvas units without applying the physical /UserUnit.
            scale = min(MAX_DPI * unit / 72, (MAX_EDGE - 1) / max(width, height))
            bitmap = page.render(scale=scale, grayscale=True)
            try:
                image = bitmap.to_pil()
                try:
                    image.save(output, "PNG")
                finally:
                    image.close()
            finally:
                bitmap.close()
        finally:
            page.close()


if __name__ == "__main__":
    render(sys.argv[1], int(sys.argv[2]), sys.argv[3])
