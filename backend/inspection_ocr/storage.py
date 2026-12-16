"""Store uploads under server-owned names and check their declared formats."""
import shutil
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from fastapi import HTTPException
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from PIL import Image
from pypdf import PdfReader
from pypdf.errors import PyPdfError


def invalid(field, message, status=422):
    return HTTPException(status, detail=[{"loc": ["body", field], "msg": message}])


def save_upload(upload, directory, field, extensions, limit):
    suffix = Path(upload.filename or "").suffix.lower()
    if suffix not in extensions:
        raise invalid(field, "Choose a file with one of these extensions: " + ", ".join(extensions))
    if upload.size is None or upload.size == 0:
        raise invalid(field, "Choose a nonempty file.")
    if upload.size > limit:
        raise invalid(field, f"Maximum file size is {limit // (1024 * 1024)} MiB.", 413)
    target = directory / (field + suffix)
    with target.open("xb") as output:
        shutil.copyfileobj(upload.file, output, length=256 * 1024)
    return target


def validate_report(path):
    if path.suffix == ".pdf":
        try:
            with path.open("rb") as stream:
                if stream.read(5) != b"%PDF-":
                    raise ValueError()
                stream.seek(0)
                reader = PdfReader(stream)
                if reader.is_encrypted or not len(reader.pages):
                    raise ValueError()
        except (PyPdfError, ValueError, KeyError, TypeError, IndexError, RecursionError) as exc:
            raise invalid("report", "Choose a readable, unencrypted PDF with at least one page.") from exc
        return
    expected = "PNG" if path.suffix == ".png" else "JPEG"
    try:
        with Image.open(path) as image:
            if image.format != expected:
                raise ValueError()
            image.verify()
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise invalid("report", f"Choose a readable {expected} image.") from exc


def validate_workbook(path, sheet_name):
    try:
        with ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > 10000 or sum(item.file_size for item in members) > 128 * 1024 * 1024:
                raise invalid("workbook", "The expanded workbook is too large.", 413)
            if "xl/workbook.xml" not in archive.namelist():
                raise ValueError()
        book = load_workbook(path, read_only=True, keep_links=False)
        try:
            if sheet_name not in book.sheetnames:
                raise invalid("profile", "The mapped worksheet does not exist in the workbook.")
        finally:
            book.close()
    except (BadZipFile, InvalidFileException, ParseError, KeyError, ValueError, OSError, EOFError,
            IndexError, TypeError, RuntimeError) as exc:
        raise invalid("workbook", "Choose a readable XLSX workbook.") from exc


def artifact_path(directory, ref):
    """Resolve a job-relative file before returning a public download link."""
    if not ref:
        return None
    directory = directory.resolve()
    candidate = (directory / ref).resolve()
    if candidate.is_relative_to(directory) and candidate.is_file():
        return candidate
    return None
