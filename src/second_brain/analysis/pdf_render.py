"""Render one validated PDF page to a bounded greyscale raster."""

import math
import sys
from contextlib import closing
from io import BytesIO

from second_brain.analysis.pdf import MAX_PDF_BYTES
from second_brain.analysis.pdf_limits import limit_memory

MAX_RASTER_SIDE = 2200
MAX_RASTER_PIXELS = 4_000_000
MAX_RASTER_BYTES = 5 * 1024 * 1024


def render_page(data: bytes, index: int, expected_pages: int) -> bytes | None:
    import pypdfium2
    import pypdfium2.raw

    with closing(pypdfium2.PdfDocument(data)) as document:
        if len(document) != expected_pages or pypdfium2.raw.FPDF_GetSecurityHandlerRevision(document.raw) != -1:
            return None
        with closing(document[index]) as page:
            width, height = page.get_size()
            if not all(math.isfinite(side) and side > 0 for side in (width, height)):
                return None
            scale = min(2.5, (MAX_RASTER_SIDE - 1) / max(width, height),
                        math.sqrt((MAX_RASTER_PIXELS - 2 * MAX_RASTER_SIDE) / width / height))
            if not math.isfinite(scale) or scale <= 0:
                return None
            w, h = math.ceil(width * scale), math.ceil(height * scale)
            if min(w, h) < 1 or max(w, h) > MAX_RASTER_SIDE or w * h > MAX_RASTER_PIXELS:
                return None
            with closing(page.render(
                scale=scale, may_draw_forms=False, draw_annots=False, grayscale=True, limit_image_cache=True,
            )) as bitmap:
                if (bitmap.width, bitmap.height) != (w, h):
                    return None
                with bitmap.to_pil() as image, BytesIO() as output:
                    image.save(output, format="PNG")
                    return output.getvalue() if output.tell() <= MAX_RASTER_BYTES else None


def main() -> None:
    limit_memory()
    index, expected_pages = map(int, sys.argv[1:])
    data = sys.stdin.buffer.read(MAX_PDF_BYTES + 1)
    if not data.startswith(b"%PDF-") or len(data) > MAX_PDF_BYTES or not 0 <= index < expected_pages:
        return
    raster = render_page(data, index, expected_pages)
    if raster is not None:
        sys.stdout.buffer.write(raster)


if __name__ == "__main__":
    main()
