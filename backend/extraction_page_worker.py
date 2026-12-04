"""Render one private PDF page in a bounded process for coordinate review."""
from pathlib import Path
import sys
from time import sleep
from uuid import uuid4

REPLACE_RETRY_ATTEMPTS = 5
REPLACE_RETRY_BASE_DELAY = 0.05


def replace_with_retry(
    temp: Path,
    output: Path,
    *,
    attempts: int = REPLACE_RETRY_ATTEMPTS,
    base_delay: float = REPLACE_RETRY_BASE_DELAY,
) -> None:
    for attempt in range(attempts):
        try:
            temp.replace(output)
            return
        except PermissionError:
            if output.is_file() and output.stat().st_size > 0:
                return
            if attempt + 1 >= attempts:
                raise
            sleep(base_delay * (attempt + 1))


def render_page(pdf_path, page_no: int, output_path) -> None:
    import pypdfium2 as pdfium

    pdf = None
    page = None
    bitmap = None
    pil_image = None
    temp = None
    try:
        pdf = pdfium.PdfDocument(str(pdf_path))
        page_no = int(page_no)
        if not 1 <= page_no <= len(pdf) <= 200:
            raise ValueError('invalid_page')
        page = pdf[page_no - 1]
        if page.get_width() > 3000 or page.get_height() > 3000:
            raise ValueError('unsupported_page_size')
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        temp = output.with_name(uuid4().hex + '.png')
        bitmap = page.render(scale=1.5)
        pil_image = bitmap.to_pil()
        pil_image.save(temp)
        replace_with_retry(temp, output)
    finally:
        for resource in (pil_image, bitmap, page, pdf):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    pass
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


def main():
    render_page(sys.argv[1], int(sys.argv[2]), sys.argv[3])


if __name__ == '__main__':
    main()
