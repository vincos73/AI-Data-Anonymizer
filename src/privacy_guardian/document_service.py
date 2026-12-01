from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field, replace
from io import BytesIO, StringIO
from pathlib import Path
from typing import Callable, Iterable
import csv
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile

from privacy_guardian.models import AnonymizationMode, Finding
from privacy_guardian.privacy_engine import PrivacyEngine
from privacy_guardian.reversible import ReversibleAnonymizer, ReversibleMapEntry


BASE_SUPPORTED_EXTENSIONS = {".txt", ".md", ".csv", ".docx", ".pdf"}
LEGACY_DOC_SUPPORTED = sys.platform == "darwin" and Path("/usr/bin/textutil").exists()
SUPPORTED_EXTENSIONS = BASE_SUPPORTED_EXTENSIONS | ({".doc"} if LEGACY_DOC_SUPPORTED else set())
PDF_REDACTION_SCALE = 2.0
PDF_REDACTION_PADDING = 1.75
OCR_RENDER_SCALE = 2.0
OCR_REDACTION_PADDING = 3
DEFAULT_TESSERACT_LANG = "ita+eng"
MAX_EXTRACTED_TEXT_LENGTH = 100_000
MAX_DOCUMENT_INPUT_BYTES = 128 * 1024 * 1024
MAX_DOCX_MEMBERS = 2_000
MAX_DOCX_MEMBER_BYTES = 32 * 1024 * 1024
MAX_DOCX_TOTAL_BYTES = 128 * 1024 * 1024
MAX_DOCX_COMPRESSION_RATIO = 250
MIN_DOCX_RATIO_CHECK_BYTES = 4 * 1024 * 1024
MAX_DOCX_OUTPUT_BYTES = 128 * 1024 * 1024
MAX_DOCX_HIDDEN_TEXT_LENGTH = 1024 * 1024
MAX_PDF_PAGES = 300
MAX_PDF_PAGE_POINTS = 20_000
MAX_PDF_PAGE_PIXELS = 16_000_000
MAX_PDF_TOTAL_PIXELS = 100_000_000
MAX_PDF_OUTPUT_BYTES = 64 * 1024 * 1024
MAX_PDF_VISUAL_OBJECTS = 4_096
MAX_PDF_CONTENT_OPERATIONS = 250_000
DOCUMENT_SUBPROCESS_TIMEOUT_SECONDS = 120
MAX_SUBPROCESS_OUTPUT_BYTES = 8 * 1024 * 1024
ProgressCallback = Callable[[int, str], None]
CancelCheck = Callable[[], None]
REVERSIBLE_DOCUMENT_EXTENSIONS = frozenset({".txt", ".docx"})
OOXML_NAMESPACES = {
    "cp": "http://schemas.openxmlformats.org/package/2006/metadata/core-properties",
    "dc": "http://purl.org/dc/elements/1.1/",
    "dcterms": "http://purl.org/dc/terms/",
    "dcmitype": "http://purl.org/dc/dcmitype/",
    "xsi": "http://www.w3.org/2001/XMLSchema-instance",
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "v": "urn:schemas-microsoft-com:vml",
    "vt": "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes",
}
CONTENT_TYPES_NAMESPACE = "http://schemas.openxmlformats.org/package/2006/content-types"
RELATIONSHIPS_NAMESPACE = "http://schemas.openxmlformats.org/package/2006/relationships"
EXTENDED_PROPERTIES_NAMESPACE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"
)
ALLOWED_DOCX_XML_NAMESPACES = frozenset(
    {
        "",
        "http://schemas.microsoft.com/office/drawing/2010/main",
        "http://schemas.microsoft.com/office/drawing/2010/wordprocessingDrawing",
        "http://schemas.microsoft.com/office/word/2006/wordml",
        "http://schemas.microsoft.com/office/word/2010/wordml",
        "http://schemas.microsoft.com/office/word/2012/wordml",
        "http://schemas.microsoft.com/office/word/2015/wordml/cid",
        "http://schemas.microsoft.com/office/word/2016/wordml/cid",
        "http://schemas.microsoft.com/office/word/2018/wordml/cex",
        "http://schemas.microsoft.com/office/word/2018/wordml",
        "http://schemas.microsoft.com/office/word/2020/wordml/sdtdatahash",
        "http://schemas.microsoft.com/office/word/2023/wordml/word16du",
        "http://schemas.microsoft.com/office/word/2010/wordprocessingCanvas",
        "http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing",
        "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup",
        "http://schemas.microsoft.com/office/word/2010/wordprocessingInk",
        "http://schemas.microsoft.com/office/word/2010/wordprocessingShape",
        "http://schemas.openxmlformats.org/drawingml/2006/main",
        "http://schemas.openxmlformats.org/drawingml/2006/picture",
        "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
        "http://schemas.openxmlformats.org/markup-compatibility/2006",
        "http://schemas.openxmlformats.org/officeDocument/2006/math",
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
        "http://www.w3.org/XML/1998/namespace",
        "urn:schemas-microsoft-com:office:office",
        "urn:schemas-microsoft-com:office:word",
        "urn:schemas-microsoft-com:vml",
    }
)
TEXT_NODE_NAMES = {"t", "delText", "instrText"}
WORD_RUN_CHARACTERS = {"br": "\n", "cr": "\n", "tab": "\t", "noBreakHyphen": "‑", "softHyphen": "\u00ad"}
LOWER_TEXT_NODE_NAMES = frozenset(name.casefold() for name in TEXT_NODE_NAMES)
PERSONAL_ATTRIBUTE_NAMES = {"author", "initials", "lastModifiedBy"}
PDF_PATH_PAINT_OPERATORS = frozenset({b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*"})
DOCX_ALLOWED_RELATIONSHIP_URIS = {
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/comments": "comments",
    "http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties": "core-properties",
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/endnotes": "endnotes",
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/extended-properties": "extended-properties",
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/fonttable": "fonttable",
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/footer": "footer",
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/footnotes": "footnotes",
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/header": "header",
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/numbering": "numbering",
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/officedocument": "officedocument",
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/settings": "settings",
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/styles": "styles",
    "http://schemas.microsoft.com/office/2007/relationships/styleswitheffects": "styleswitheffects",
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/theme": "theme",
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/websettings": "websettings",
}
DOCX_RELATIONSHIP_EXACT_TARGETS = {
    "comments": frozenset({"comments.xml"}),
    "core-properties": frozenset({"docprops/core.xml", "../docprops/core.xml"}),
    "endnotes": frozenset({"endnotes.xml"}),
    "extended-properties": frozenset({"docprops/app.xml", "../docprops/app.xml"}),
    "fonttable": frozenset({"fonttable.xml"}),
    "footnotes": frozenset({"footnotes.xml"}),
    "numbering": frozenset({"numbering.xml"}),
    "officedocument": frozenset({"word/document.xml"}),
    "settings": frozenset({"settings.xml"}),
    "styles": frozenset({"styles.xml"}),
    "styleswitheffects": frozenset({"styleswitheffects.xml"}),
    "theme": frozenset({"theme/theme1.xml"}),
    "websettings": frozenset({"websettings.xml"}),
}
UNSAFE_DOCX_PREFIXES = (
    "word/activex/",
    "word/afchunk/",
    "word/charts/",
    "word/diagrams/",
    "word/embeddings/",
    "word/fonts/",
    "word/ink/",
    "word/media/",
    "word/printersettings/",
)
ALLOWED_DOCX_STRUCTURAL_PARTS = frozenset(
    {
        "[content_types].xml",
        "word/fonttable.xml",
        "word/numbering.xml",
        "word/styles.xml",
        "word/styleswitheffects.xml",
        "word/theme/theme1.xml",
        "word/websettings.xml",
    }
)
DOCX_STRUCTURAL_ROOTS = {
    "word/fonttable.xml": (OOXML_NAMESPACES["w"], "fonts"),
    "word/numbering.xml": (OOXML_NAMESPACES["w"], "numbering"),
    "word/styles.xml": (OOXML_NAMESPACES["w"], "styles"),
    "word/styleswitheffects.xml": (OOXML_NAMESPACES["w"], "styles"),
    "word/theme/theme1.xml": (OOXML_NAMESPACES["a"], "theme"),
    "word/websettings.xml": (OOXML_NAMESPACES["w"], "webSettings"),
}
DOCX_OVERRIDE_CONTENT_TYPES = {
    "docprops/app.xml": "application/vnd.openxmlformats-officedocument.extended-properties+xml",
    "docprops/core.xml": "application/vnd.openxmlformats-package.core-properties+xml",
    "word/comments.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml",
    "word/commentsextended.xml": "application/vnd.ms-word.commentsextended+xml",
    "word/commentsextensible.xml": "application/vnd.ms-word.commentsextensible+xml",
    "word/commentsids.xml": "application/vnd.ms-word.commentsids+xml",
    "word/document.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
    "word/endnotes.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml",
    "word/fonttable.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.fonttable+xml",
    "word/footnotes.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml",
    "word/numbering.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml",
    "word/settings.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml",
    "word/styles.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml",
    "word/styleswitheffects.xml": "application/vnd.ms-word.styleswitheffects+xml",
    "word/theme/theme1.xml": "application/vnd.openxmlformats-officedocument.theme+xml",
    "word/websettings.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.websettings+xml",
}

for prefix, uri in OOXML_NAMESPACES.items():
    ET.register_namespace(prefix, uri)


class OcrUnavailableError(ValueError):
    """Raised when a PDF needs local OCR but Tesseract is not installed."""


class DocumentLimitError(ValueError):
    """Raised before an untrusted document can exceed a processing budget."""


class _PdfVisualInspectionBudget:
    """Bound and memoize one page's recursive PDF visual inspection."""

    def __init__(self) -> None:
        self.seen_objects: set[tuple[object, ...]] = set()
        self.object_count = 0
        self.operation_count = 0

    def visit(self, value) -> bool:
        key = _pdf_object_key(value)
        if key in self.seen_objects:
            return False
        self.seen_objects.add(key)
        self.object_count += 1
        if self.object_count > MAX_PDF_VISUAL_OBJECTS:
            raise DocumentLimitError(
                "Il PDF contiene troppi oggetti visivi per essere ispezionato in sicurezza."
            )
        return True

    def add_operations(self, operations) -> None:
        self.operation_count += len(operations)
        if self.operation_count > MAX_PDF_CONTENT_OPERATIONS:
            raise DocumentLimitError(
                "Il PDF contiene troppe operazioni grafiche per essere ispezionato in sicurezza."
            )


@dataclass(frozen=True)
class LoadedDocument:
    path: Path
    text: str
    extension: str
    ocr_pages: tuple[int, ...] = ()
    _word_review: _DocxReviewText | None = field(default=None, repr=False, compare=False)

    def output_findings(self, findings: list[Finding]) -> list[Finding]:
        if self._word_review is None:
            return findings
        return self._word_review.writable_findings(findings)


@dataclass(frozen=True)
class AnonymizedDocument:
    filename: str
    data: bytes
    text: str
    findings: list[Finding]
    reversible_mapping: tuple[ReversibleMapEntry, ...] = ()


@dataclass(frozen=True)
class PdfRedactionRect:
    left: float
    bottom: float
    right: float
    top: float


@dataclass(frozen=True)
class PdfTextResult:
    text: str
    ocr_pages: tuple[int, ...] = ()


@dataclass(frozen=True)
class OcrWord:
    text: str
    start: int
    end: int
    left: int
    top: int
    right: int
    bottom: int


@dataclass(frozen=True)
class OcrPageText:
    text: str
    words: list[OcrWord]


def _validated_pdf_page_pixels(width: float, height: float, scale: float, page_number: int) -> int:
    if not all(math.isfinite(value) for value in (width, height)) or width <= 0 or height <= 0:
        raise DocumentLimitError(f"La pagina {page_number} del PDF ha dimensioni non valide.")
    if width > MAX_PDF_PAGE_POINTS or height > MAX_PDF_PAGE_POINTS:
        raise DocumentLimitError(f"La pagina {page_number} del PDF supera le dimensioni consentite.")
    pixels = math.ceil(width * scale) * math.ceil(height * scale)
    if pixels > MAX_PDF_PAGE_PIXELS:
        raise DocumentLimitError(f"La pagina {page_number} del PDF richiede troppi pixel per essere elaborata.")
    return pixels


def _validate_pdf_page_count(page_count: int) -> None:
    if page_count > MAX_PDF_PAGES:
        raise DocumentLimitError(f"Il PDF contiene troppe pagine (massimo {MAX_PDF_PAGES}).")


def _report_progress(callback: ProgressCallback | None, value: int, message: str) -> None:
    if callback is not None:
        callback(max(0, min(100, value)), message)


def _check_cancelled(cancel_check: CancelCheck | None) -> None:
    if cancel_check is not None:
        cancel_check()


def load_document(
    path: str | Path,
    *,
    progress_callback: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> LoadedDocument:
    document_path = Path(path)
    extension = document_path.suffix.lower()
    ocr_pages: tuple[int, ...] = ()
    word_review = None
    _check_cancelled(cancel_check)
    _report_progress(progress_callback, 5, "Apertura del documento")

    if extension not in SUPPORTED_EXTENSIONS:
        supported = ", ".join(sorted(SUPPORTED_EXTENSIONS))
        raise ValueError(f"Formato non supportato. Usa uno di questi: {supported}")

    try:
        input_size = document_path.stat().st_size
    except OSError as exc:
        raise ValueError("Non riesco ad aprire il documento selezionato.") from exc
    if not document_path.is_file():
        raise ValueError("Il percorso selezionato non è un documento valido.")
    if input_size > MAX_DOCUMENT_INPUT_BYTES:
        raise DocumentLimitError("Il documento supera il limite di dimensione consentito.")

    if extension in {".txt", ".md", ".csv"}:
        text = document_path.read_text(encoding="utf-8", errors="replace")
    elif extension == ".doc":
        text = _read_legacy_doc(document_path)
    elif extension == ".docx":
        _validate_docx_archive(document_path)
        word_review = _read_docx(document_path)
        text = word_review.text
    else:
        pdf_text = _read_pdf(
            document_path,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
        )
        text = pdf_text.text
        ocr_pages = pdf_text.ocr_pages

    if len(text) > MAX_EXTRACTED_TEXT_LENGTH:
        raise DocumentLimitError("Il documento supera il limite di testo consentito.")

    _check_cancelled(cancel_check)
    _report_progress(progress_callback, 100, "Documento pronto")
    return LoadedDocument(path=document_path, text=text, extension=extension, ocr_pages=ocr_pages, _word_review=word_review)


def normalize_pdf_text_for_llm(text: str) -> str:
    """Recompose PDF/OCR fragments into readable text before LLM-oriented analysis."""
    normalized = unicodedata.normalize("NFKC", text)
    normalized = normalized.replace("\u00ad", "").replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(
        r"(?<=[A-Za-zÀ-ÖØ-öø-ÿ])-\s*\n\s*(?=[a-zà-öø-ÿ])",
        "",
        normalized,
    )

    paragraphs: list[str] = []
    for block in re.split(r"\n\s*\n+", normalized):
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in block.splitlines()]
        paragraph = " ".join(line for line in lines if line)
        paragraph = re.sub(r"\s+([,.;:!?])", r"\1", paragraph)
        paragraph = re.sub(r"(?<=[’'])\s+(?=[A-Za-zÀ-ÖØ-öø-ÿ])", "", paragraph)
        if paragraph:
            paragraphs.append(paragraph)
    return "\n\n".join(paragraphs)


def anonymize_loaded_document(
    document: LoadedDocument,
    engine: PrivacyEngine,
    mode: AnonymizationMode = "standard",
    *,
    reversible_entries: Iterable[ReversibleMapEntry] | None = None,
    findings: list[Finding] | None = None,
    excluded_values: frozenset[tuple[str, str]] | None = None,
    extra_values: frozenset[tuple[str, str]] | None = None,
    progress_callback: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> AnonymizedDocument:
    _check_cancelled(cancel_check)
    _report_progress(progress_callback, 5, "Preparazione del documento")
    if mode == "reversible" and document.extension not in REVERSIBLE_DOCUMENT_EXTENSIONS:
        raise ValueError(
            "La modalità Reversibile è disponibile per testo incollato, file TXT e DOCX. "
            "Per questo formato usa Massima protezione oppure incolla il testo nell’app."
        )

    findings = findings if findings is not None else engine.analyze(document.text, mode)
    _check_cancelled(cancel_check)
    _report_progress(progress_callback, 25, "Dati sensibili analizzati")
    findings = _filter_excluded_findings(document.text, findings, excluded_values)
    word_package = None
    if document.extension == ".docx":
        with document.path.open("rb") as source:
            word_package = source.read(MAX_DOCUMENT_INPUT_BYTES + 1)
        if len(word_package) > MAX_DOCUMENT_INPUT_BYTES:
            raise DocumentLimitError("Il documento supera il limite di dimensione consentito.")
        _validate_docx_archive(word_package)
        with zipfile.ZipFile(BytesIO(word_package)) as archive:
            word_review = _docx_review_text(archive)
        if word_review.text != document.text or (
            document._word_review is not None and word_review != document._word_review
        ):
            raise ValueError("Il testo del documento Word è cambiato. Ricaricalo e rivedi i dati.")
        findings = add_extra_value_findings(document.text, findings, extra_values)
        findings = word_review.writable_findings(findings, reject_empty=True)
    reversible_session = ReversibleAnonymizer(reversible_entries) if mode == "reversible" else None
    anonymized_text = (
        reversible_session.anonymize(document.text, findings)
        if reversible_session
        else engine.anonymize(document.text, findings, mode)
    )
    output_name = f"{document.path.stem}_anonimizzato{_output_extension(document.extension)}"

    if document.extension in {".txt", ".md", ".csv"}:
        data = anonymized_text.encode("utf-8")
    elif document.extension == ".doc":
        data = _anonymize_legacy_doc(
            document.path,
            engine,
            mode,
            reversible_session=reversible_session,
            excluded_values=excluded_values,
            extra_values=extra_values,
        )
    elif word_package is not None:
        _report_progress(progress_callback, 45, "Anonimizzazione del documento Word")
        replacements = _docx_replacements(document.text, findings, engine, mode, reversible_session)
        data = _sanitize_docx_package(
            word_package,
            engine,
            mode,
            reviewed_parts=word_review.part_replacements(replacements),
            reversible_session=reversible_session,
            excluded_values=excluded_values,
            extra_values=extra_values,
        )
    else:
        data = _anonymize_pdf(
            document.path,
            engine,
            mode,
            excluded_values=excluded_values,
            extra_values=extra_values,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
        )

    _check_cancelled(cancel_check)
    _report_progress(progress_callback, 100, "Documento anonimizzato")
    return AnonymizedDocument(
        filename=output_name,
        data=data,
        text=anonymized_text,
        findings=findings,
        reversible_mapping=reversible_session.mapping if reversible_session else (),
    )


def _filter_excluded_findings(
    text: str,
    findings: list[Finding],
    excluded_values: frozenset[tuple[str, str]] | None,
) -> list[Finding]:
    """Drop the findings whose (entity_type, exact value) pair was excluded by the user.

    Confronto esatto e case-sensitive, senza normalizzazioni: se il testo ri-analizzato
    (nodo XML, pagina PDF o OCR) non riproduce il valore alla lettera, il finding NON
    viene escluso e il dato resta anonimizzato (fail-closed)."""
    if not excluded_values:
        return findings
    return [
        finding
        for finding in findings
        if (finding.entity_type, text[finding.start : finding.end]) not in excluded_values
    ]


def add_extra_value_findings(
    text: str,
    findings: list[Finding],
    extra_values: frozenset[tuple[str, str]] | None,
) -> list[Finding]:
    """Aggiunge un finding per ogni variante di casing dei valori inclusi manualmente.

    Il confronto usa ``casefold`` Unicode ma conserva gli indici e la grafia del testo
    originale. Un'occorrenza che si sovrappone a un finding già presente viene saltata
    per non duplicare la redazione. Le esclusioni restano invece esatte e fail-closed."""
    if not extra_values:
        return findings
    result = list(findings)
    occupied = [(finding.start, finding.end) for finding in findings]
    processed: set[tuple[str, str]] = set()
    for entity_type, value in extra_values:
        if not value:
            continue
        normalized_pair = (entity_type, value.casefold())
        if normalized_pair in processed:
            continue
        processed.add(normalized_pair)
        for idx, end in casefolded_literal_spans(text, value):
            if not any(idx < occupied_end and occupied_start < end for occupied_start, occupied_end in occupied):
                result.append(Finding(entity_type, idx, end, 1.0, source="manual"))
                occupied.append((idx, end))
    return result


def casefolded_literal_spans(text: str, value: str) -> list[tuple[int, int]]:
    """Trova equivalenze Unicode case-insensitive restituendo offset del testo originale.

    Una semplice ricerca su ``text.casefold()`` darebbe indici errati quando un carattere
    si espande, per esempio ``ß`` in ``ss``. La mappa delle sole frontiere originali evita
    anche di restituire una corrispondenza che tagli a metà un carattere espanso."""
    folded_value = value.casefold()
    if not folded_value:
        return []

    folded_parts: list[str] = []
    original_boundaries: dict[int, int] = {0: 0}
    folded_length = 0
    for original_index, character in enumerate(text):
        folded_character = character.casefold()
        folded_parts.append(folded_character)
        folded_length += len(folded_character)
        original_boundaries[folded_length] = original_index + 1

    folded_text = "".join(folded_parts)
    spans: list[tuple[int, int]] = []
    search_start = 0
    while True:
        folded_start = folded_text.find(folded_value, search_start)
        if folded_start < 0:
            break
        folded_end = folded_start + len(folded_value)
        original_start = original_boundaries.get(folded_start)
        original_end = original_boundaries.get(folded_end)
        if original_start is not None and original_end is not None:
            spans.append((original_start, original_end))
        search_start = folded_start + 1
    return spans


def excluded_value_pairs(
    text: str,
    findings: list[Finding],
    included_mask: list[bool],
) -> frozenset[tuple[str, str]]:
    """Compute the (entity_type, value) pairs safe to exclude from a per-occurrence mask.

    Fail-closed: una coppia entra nel risultato solo se OGNI occorrenza di quel valore
    con quel tipo è deselezionata; basta una occorrenza selezionata per mantenerla
    anonimizzata ovunque. Gli indici oltre la maschera contano come selezionati."""
    pair_included: dict[tuple[str, str], bool] = {}
    for index, finding in enumerate(findings):
        pair = (finding.entity_type, text[finding.start : finding.end])
        included = index >= len(included_mask) or included_mask[index]
        pair_included[pair] = pair_included.get(pair, False) or included
    return frozenset(pair for pair, included in pair_included.items() if not included)


def _output_extension(extension: str) -> str:
    if extension == ".pdf":
        return ".pdf"
    if extension in {".doc", ".docx"}:
        return ".docx"
    if extension == ".csv":
        return ".csv"
    return ".txt"


@dataclass(frozen=True)
class _DocxReviewText:
    text: str
    part_ranges: dict[str, tuple[int, int]]
    structural_breaks: list[int]

    def writable_findings(self, findings: list[Finding], *, reject_empty: bool = False) -> list[Finding]:
        """Leave physical paragraph and part boundaries in place, including during restore."""
        result = []
        for finding in findings:
            start = finding.start
            first = bisect_left(self.structural_breaks, start)
            last = bisect_left(self.structural_breaks, finding.end)
            if first == last:
                result.append(finding)
                continue
            fragments = []
            for boundary in self.structural_breaks[first:last]:
                if start < boundary:
                    fragments.append(replace(finding, start=start, end=boundary))
                start = boundary + 1
            if start < finding.end:
                fragments.append(replace(finding, start=start))
            if not fragments and reject_empty and finding.source == "manual":
                raise ValueError(
                    "La selezione comprende solo separatori del documento Word. Seleziona il testo da proteggere."
                )
            result.extend(fragments)
        return result

    def part_replacements(self, replacements: list[tuple[int, int, str]]) -> dict[str, list[tuple[int, int, str]]]:
        result = {}
        for name, (offset, end) in self.part_ranges.items():
            first = bisect_right(replacements, offset, key=lambda item: item[1])
            local = []
            for index in range(first, len(replacements)):
                start, stop, replacement = replacements[index]
                if start >= end:
                    break
                local.append((start - offset, stop - offset, replacement))
            result[name] = local
        return result


def _read_docx(path: Path) -> _DocxReviewText:
    from docx import Document

    try:
        # Validate the Office package and its relationships before reading its stories.
        Document(path)
        with zipfile.ZipFile(path) as archive:
            return _docx_review_text(archive)
    except DocumentLimitError:
        raise
    except Exception as exc:
        raise ValueError("Il documento Word è danneggiato o contiene XML non valido.") from exc


def _docx_review_text(archive: zipfile.ZipFile) -> _DocxReviewText:
    """Read the document body first, followed by each header, footer and notes part once."""
    names = sorted(
        (name for name in archive.namelist() if _is_docx_review_part(name)),
        key=lambda name: (name.lower() != "word/document.xml", name),
    )
    parts = []
    ranges = {}
    breaks = []
    offset = 0
    for name in names:
        root = ET.fromstring(archive.read(name))
        text, spans = _docx_text_layout(root)
        if not text:
            continue
        if parts:
            breaks.extend((offset, offset + 1))
            offset += 2
        end = offset + len(text)
        if end > MAX_EXTRACTED_TEXT_LENGTH:
            raise DocumentLimitError("Il documento supera il limite di testo consentito.")
        ranges[name] = (offset, end)
        cursor = offset
        for start, stop, _ in spans:
            breaks.extend(range(cursor, offset + start))
            cursor = offset + stop
        breaks.extend(range(cursor, end))
        parts.append(text)
        offset = end
    return _DocxReviewText("\n\n".join(parts), ranges, breaks)


def _read_legacy_doc(path: Path) -> str:
    result = _run_textutil("-convert", "txt", "-stdout", str(path))
    if len(result.stdout) > MAX_EXTRACTED_TEXT_LENGTH * 8:
        raise DocumentLimitError("Il documento convertito supera il limite di testo consentito.")
    return result.stdout.decode("utf-8", errors="replace").strip()


def _anonymize_legacy_doc(
    path: Path,
    engine: PrivacyEngine,
    mode: AnonymizationMode,
    *,
    reversible_session: ReversibleAnonymizer | None = None,
    excluded_values: frozenset[tuple[str, str]] | None = None,
    extra_values: frozenset[tuple[str, str]] | None = None,
) -> bytes:
    with tempfile.TemporaryDirectory() as tmpdir:
        converted_path = Path(tmpdir) / f"{path.stem}.docx"
        _run_textutil("-convert", "docx", "-output", str(converted_path), str(path))
        if not converted_path.exists() or converted_path.stat().st_size > MAX_DOCX_OUTPUT_BYTES:
            raise DocumentLimitError("Il documento convertito supera il limite di dimensione consentito.")
        return _sanitize_docx_package(
            converted_path.read_bytes(),
            engine,
            mode,
            reversible_session=reversible_session,
            excluded_values=excluded_values,
            extra_values=extra_values,
        )


def _anonymize_pdf(
    path: Path,
    engine: PrivacyEngine,
    mode: AnonymizationMode,
    *,
    excluded_values: frozenset[tuple[str, str]] | None = None,
    extra_values: frozenset[tuple[str, str]] | None = None,
    progress_callback: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> bytes:
    from pypdf import PdfReader
    import pypdfium2 as pdfium
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    source_pdf = pdfium.PdfDocument(str(path))
    source_pdf.init_forms()
    reader = PdfReader(path)
    output = BytesIO()
    redacted_pdf = canvas.Canvas(output)

    try:
        page_count = len(source_pdf)
        _validate_pdf_page_count(page_count)
        total_pixels = 0
        for page_index in range(page_count):
            _check_cancelled(cancel_check)
            _report_progress(
                progress_callback,
                30 + int((page_index / max(1, page_count)) * 65),
                f"Anonimizzazione PDF: pagina {page_index + 1} di {page_count}",
            )
            page = source_pdf[page_index]
            width, height = page.get_size()
            total_pixels += _validated_pdf_page_pixels(width, height, PDF_REDACTION_SCALE, page_index + 1)
            if total_pixels > MAX_PDF_TOTAL_PIXELS:
                raise DocumentLimitError("Il PDF richiede troppi pixel complessivi per essere elaborato.")
            text_page = page.get_textpage()
            bitmap = page.render(scale=PDF_REDACTION_SCALE, draw_annots=True)
            try:
                image = bitmap.to_pil().convert("RGB")
            finally:
                close = getattr(bitmap, "close", None)
                if close:
                    close()

            page_text = text_page.get_text_range()
            if page_text.strip():
                findings = _filter_excluded_findings(page_text, engine.analyze(page_text, mode), excluded_values)
                findings = add_extra_value_findings(page_text, findings, extra_values)
                redaction_rects = _pdf_redaction_rects(text_page, page_text, findings, page_index)
                _draw_pdf_redactions(image, (width, height), redaction_rects)

            # A page can contain extractable text and an embedded image. Redacting only
            # the text would leave any personal data in that image visible.
            page_requires_visual_ocr = _pdf_page_requires_visual_ocr(reader.pages[page_index])
            if page_requires_visual_ocr:
                if not _tesseract_available():
                    raise OcrUnavailableError(_ocr_unavailable_message(str(page_index + 1)))
                ocr_text = _ocr_image(image)
                findings = _filter_excluded_findings(ocr_text.text, engine.analyze(ocr_text.text, mode), excluded_values)
                findings = add_extra_value_findings(ocr_text.text, findings, extra_values)
                _draw_ocr_redactions(image, ocr_text.words, findings)
            elif not page_text.strip():
                if _tesseract_available():
                    ocr_text = _ocr_image(image)
                    findings = _filter_excluded_findings(
                        ocr_text.text, engine.analyze(ocr_text.text, mode), excluded_values
                    )
                    findings = add_extra_value_findings(ocr_text.text, findings, extra_values)
                    _draw_ocr_redactions(image, ocr_text.words, findings)
                else:
                    raise OcrUnavailableError(_ocr_unavailable_message(str(page_index + 1)))

            redacted_pdf.setPageSize((width, height))
            redacted_pdf.drawImage(ImageReader(image), 0, 0, width=width, height=height)
            redacted_pdf.showPage()
            if output.tell() > MAX_PDF_OUTPUT_BYTES:
                raise DocumentLimitError("Il PDF protetto supera il limite di dimensione consentito.")
            _check_cancelled(cancel_check)
    finally:
        close = getattr(source_pdf, "close", None)
        if close:
            close()

    redacted_pdf.save()
    result = output.getvalue()
    if len(result) > MAX_PDF_OUTPUT_BYTES:
        raise DocumentLimitError("Il PDF protetto supera il limite di dimensione consentito.")
    return result


def _pdf_redaction_rects(
    text_page,
    page_text: str,
    findings: list[Finding],
    page_index: int,
) -> list[PdfRedactionRect]:
    rects: list[PdfRedactionRect] = []
    unmapped_findings: list[str] = []

    for finding in findings:
        finding_rects = _pdf_finding_rects(text_page, page_text, finding)
        if not finding_rects:
            unmapped_findings.append(finding.entity_type)
            continue
        rects.extend(finding_rects)

    if unmapped_findings:
        entities = ", ".join(sorted(set(unmapped_findings)))
        raise ValueError(
            "Non riesco a redigere il PDF in modo sicuro: alcuni dati rilevati non hanno coordinate affidabili "
            f"nella pagina {page_index + 1} ({entities})."
        )

    return rects


def _pdf_finding_rects(text_page, page_text: str, finding: Finding) -> list[PdfRedactionRect]:
    char_boxes = []
    expected_boxes = 0
    for index in range(finding.start, finding.end):
        if index >= len(page_text) or page_text[index].isspace():
            continue
        expected_boxes += 1
        try:
            box = text_page.get_charbox(index, loose=True)
        except Exception:
            return []
        if _is_valid_pdf_box(box):
            char_boxes.append(PdfRedactionRect(*box))
        else:
            return []

    if len(char_boxes) != expected_boxes:
        return []
    return _merge_pdf_char_boxes(char_boxes)


def _is_valid_pdf_box(box) -> bool:
    if not box or len(box) != 4:
        return False
    left, bottom, right, top = box
    return right > left and top > bottom


def _merge_pdf_char_boxes(boxes: list[PdfRedactionRect]) -> list[PdfRedactionRect]:
    lines: list[PdfRedactionRect] = []
    for box in sorted(boxes, key=lambda item: (-(item.bottom + item.top) / 2, item.left)):
        box_center = (box.bottom + box.top) / 2
        box_height = box.top - box.bottom
        if lines:
            line = lines[-1]
            line_center = (line.bottom + line.top) / 2
            line_height = line.top - line.bottom
            if abs(box_center - line_center) <= max(box_height, line_height, 1.0) * 0.7:
                lines[-1] = PdfRedactionRect(
                    min(line.left, box.left),
                    min(line.bottom, box.bottom),
                    max(line.right, box.right),
                    max(line.top, box.top),
                )
                continue
        lines.append(box)
    return lines


def _draw_pdf_redactions(image, page_size: tuple[float, float], rects: list[PdfRedactionRect]) -> None:
    from PIL import ImageDraw

    _, page_height = page_size
    draw = ImageDraw.Draw(image)
    image_width, image_height = image.size

    for rect in rects:
        left = max(0, int((rect.left - PDF_REDACTION_PADDING) * PDF_REDACTION_SCALE))
        top = max(0, int((page_height - rect.top - PDF_REDACTION_PADDING) * PDF_REDACTION_SCALE))
        right = min(image_width, int((rect.right + PDF_REDACTION_PADDING) * PDF_REDACTION_SCALE) + 1)
        bottom = min(image_height, int((page_height - rect.bottom + PDF_REDACTION_PADDING) * PDF_REDACTION_SCALE) + 1)
        if right > left and bottom > top:
            draw.rectangle((left, top, right, bottom), fill=(0, 0, 0))


def _run_textutil(*args: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return _run_bounded_subprocess(
            ["/usr/bin/textutil", *args],
            check=True,
            timeout=DOCUMENT_SUBPROCESS_TIMEOUT_SECONDS,
            output_error="La conversione del documento ha prodotto troppi dati.",
        )
    except FileNotFoundError as exc:
        raise RuntimeError("Conversione .doc disponibile solo su macOS con textutil.") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", errors="replace").strip()
        message = f"Conversione documento non riuscita: {detail}" if detail else "Conversione documento non riuscita."
        raise RuntimeError(message) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Conversione documento interrotta perché ha superato il tempo massimo.") from exc


def _run_bounded_subprocess(
    args: list[str],
    *,
    check: bool,
    timeout: float,
    output_error: str,
) -> subprocess.CompletedProcess[bytes]:
    """Run a local helper without buffering attacker-controlled output in memory."""
    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        process = subprocess.Popen(args, stdout=stdout_file, stderr=stderr_file)
        deadline = time.monotonic() + timeout
        try:
            while True:
                stdout_size = stdout_file.tell()
                stderr_size = stderr_file.tell()
                if stdout_size > MAX_SUBPROCESS_OUTPUT_BYTES or stderr_size > MAX_SUBPROCESS_OUTPUT_BYTES:
                    process.kill()
                    process.wait()
                    raise DocumentLimitError(output_error)

                returncode = process.poll()
                if returncode is not None:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    process.kill()
                    process.wait()
                    raise subprocess.TimeoutExpired(args, timeout)
                time.sleep(min(0.05, remaining))
        except BaseException:
            if process.poll() is None:
                process.kill()
                process.wait()
            raise

        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout = stdout_file.read(MAX_SUBPROCESS_OUTPUT_BYTES + 1)
        stderr = stderr_file.read(MAX_SUBPROCESS_OUTPUT_BYTES + 1)
        if len(stdout) > MAX_SUBPROCESS_OUTPUT_BYTES or len(stderr) > MAX_SUBPROCESS_OUTPUT_BYTES:
            raise DocumentLimitError(output_error)

    result = subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr=stderr)
    if check and returncode:
        raise subprocess.CalledProcessError(returncode, args, output=stdout, stderr=stderr)
    return result


def _validate_docx_archive(path_or_data: Path | bytes) -> None:
    """Reject DOCX packages whose expanded structure exceeds conservative budgets."""
    source = BytesIO(path_or_data) if isinstance(path_or_data, bytes) else path_or_data
    try:
        with zipfile.ZipFile(source, "r") as archive:
            members = archive.infolist()
            if len(members) > MAX_DOCX_MEMBERS:
                raise DocumentLimitError(
                    f"Il documento Word contiene troppi elementi interni (massimo {MAX_DOCX_MEMBERS})."
                )

            total_size = 0
            names: set[str] = set()
            for item in members:
                normalized_name = item.filename.replace("\\", "/")
                if (
                    not normalized_name
                    or normalized_name.startswith("/")
                    or "\x00" in normalized_name
                    or any(part in {"", ".", ".."} for part in normalized_name.rstrip("/").split("/"))
                    or (len(normalized_name) >= 2 and normalized_name[1] == ":")
                ):
                    raise DocumentLimitError("Il documento Word contiene un percorso interno non valido.")
                normalized_key = normalized_name.casefold()
                if normalized_key in names:
                    raise DocumentLimitError("Il documento Word contiene elementi interni duplicati.")
                names.add(normalized_key)
                if item.flag_bits & 0x1:
                    raise DocumentLimitError("I documenti Word con elementi interni cifrati non sono supportati.")
                file_mode = item.external_attr >> 16
                if file_mode and stat.S_ISLNK(file_mode):
                    raise DocumentLimitError("Il documento Word contiene collegamenti simbolici non supportati.")
                if item.file_size < 0 or item.compress_size < 0 or item.file_size > MAX_DOCX_MEMBER_BYTES:
                    raise DocumentLimitError("Un elemento interno del documento Word è troppo grande.")
                total_size += item.file_size
                if total_size > MAX_DOCX_TOTAL_BYTES:
                    raise DocumentLimitError("Il documento Word è troppo grande dopo la decompressione.")
                if item.file_size and item.compress_size == 0:
                    raise DocumentLimitError("Il documento Word ha una compressione interna non valida.")
                if (
                    item.file_size >= MIN_DOCX_RATIO_CHECK_BYTES
                    and item.compress_size
                    and item.file_size / item.compress_size > MAX_DOCX_COMPRESSION_RATIO
                ):
                    raise DocumentLimitError("Il documento Word ha una compressione interna sospetta.")
    except (zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise ValueError("Il documento Word non è un file DOCX valido.") from exc


def _read_limited_zip_member(archive: zipfile.ZipFile, item: zipfile.ZipInfo, remaining: int) -> bytes:
    limit = min(MAX_DOCX_MEMBER_BYTES, remaining)
    if limit < 0:
        raise DocumentLimitError("Il documento Word è troppo grande dopo la decompressione.")
    with archive.open(item, "r") as member:
        payload = member.read(limit + 1)
    if len(payload) > limit:
        raise DocumentLimitError("Un elemento interno del documento Word supera il limite consentito.")
    return payload


def _sanitize_docx_package(
    data: bytes,
    engine: PrivacyEngine,
    mode: AnonymizationMode,
    *,
    reviewed_parts: dict[str, list[tuple[int, int, str]]] | None = None,
    reversible_session: ReversibleAnonymizer | None = None,
    excluded_values: frozenset[tuple[str, str]] | None = None,
    extra_values: frozenset[tuple[str, str]] | None = None,
) -> bytes:
    _validate_docx_archive(data)
    source_buffer = BytesIO(data)
    output = BytesIO()
    expanded_bytes = 0
    skipped_parts = _docx_parts_to_remove(source_buffer)
    source_buffer.seek(0)

    with zipfile.ZipFile(source_buffer, "r") as source, zipfile.ZipFile(output, "w") as target:
        for item in source.infolist():
            normalized_name = item.filename.replace("\\", "/").casefold()
            if item.is_dir() or normalized_name in skipped_parts:
                continue
            payload = _read_limited_zip_member(source, item, MAX_DOCX_TOTAL_BYTES - expanded_bytes)
            expanded_bytes += len(payload)
            payload = _sanitize_docx_part(
                item.filename,
                payload,
                engine,
                mode,
                skipped_parts=skipped_parts,
                reviewed_replacements=reviewed_parts.get(item.filename) if reviewed_parts is not None else None,
                reversible_session=reversible_session,
                excluded_values=excluded_values,
                extra_values=extra_values,
            )
            target.writestr(_safe_docx_zipinfo(item), payload)
            if output.tell() > MAX_DOCX_OUTPUT_BYTES:
                raise DocumentLimitError("La copia Word protetta supera il limite di dimensione consentito.")

    return output.getvalue()


def _sanitize_docx_part(
    name: str,
    data: bytes,
    engine: PrivacyEngine,
    mode: AnonymizationMode,
    *,
    skipped_parts: frozenset[str] = frozenset(),
    reviewed_replacements: list[tuple[int, int, str]] | None = None,
    reversible_session: ReversibleAnonymizer | None = None,
    excluded_values: frozenset[tuple[str, str]] | None = None,
    extra_values: frozenset[tuple[str, str]] | None = None,
) -> bytes:
    if _is_unsafe_docx_part(name):
        raise ValueError(
            "Il documento Word contiene immagini, allegati o contenuti incorporati non ispezionabili in sicurezza. "
            "Rimuovili oppure esporta il documento in PDF e riprova."
        )
    if _is_docx_metadata_part(name):
        # Lo scrub dei metadati non è filtrabile: i dati personali lì non passano dal pannello.
        return _scrub_metadata_xml(data, name=name)
    if _is_docx_relationship_part(name):
        return _sanitize_docx_relationships(data, skipped_parts, engine)
    if _is_docx_settings_part(name):
        return _sanitize_docx_settings(data)
    if _is_docx_text_part(name):
        return _anonymize_ooxml_text(
            data,
            engine,
            mode,
            reviewed_replacements=reviewed_replacements,
            reversible_session=reversible_session,
            excluded_values=excluded_values,
            extra_values=extra_values,
        )
    if _is_docx_xml_part(name):
        return _sanitize_structural_ooxml(data, name=name, skipped_parts=skipped_parts, engine=engine)
    raise ValueError(
        "Il documento Word contiene una parte non riconosciuta che non può essere ispezionata in sicurezza. "
        "Rimuovila oppure esporta il documento in PDF e riprova."
    )


def _safe_docx_zipinfo(item: zipfile.ZipInfo) -> zipfile.ZipInfo:
    """Preserve only package semantics, never uninspected ZIP metadata."""
    safe = zipfile.ZipInfo(item.filename, date_time=(1980, 1, 1, 0, 0, 0))
    safe.compress_type = (
        item.compress_type
        if item.compress_type in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
        else zipfile.ZIP_DEFLATED
    )
    safe.external_attr = (0o40755 if item.is_dir() else 0o100644) << 16
    safe.flag_bits = item.flag_bits & 0x800  # UTF-8 filename marker only.
    return safe


def _is_unsafe_docx_part(name: str) -> bool:
    normalized = name.replace("\\", "/").lower()
    if normalized.startswith(UNSAFE_DOCX_PREFIXES):
        return True
    return normalized.endswith(("vbaproject.bin", ".ole", ".bin", ".dat"))


def _is_docx_metadata_part(name: str) -> bool:
    normalized = name.replace("\\", "/").lower()
    return normalized in {"docprops/core.xml", "docprops/app.xml"}


def _is_docx_relationship_part(name: str) -> bool:
    normalized = name.replace("\\", "/").lower()
    return normalized == "_rels/.rels" or bool(
        re.fullmatch(
            r"word/_rels/(?:document|comments(?:extended|ids|extensible)?|header\d+|footer\d+|footnotes|endnotes)\.xml\.rels",
            normalized,
        )
    )


def _is_docx_settings_part(name: str) -> bool:
    return name.replace("\\", "/").lower() == "word/settings.xml"


def _is_docx_xml_part(name: str) -> bool:
    normalized = name.replace("\\", "/").lower()
    return normalized in ALLOWED_DOCX_STRUCTURAL_PARTS


def _is_docx_text_part(name: str) -> bool:
    normalized = name.replace("\\", "/").lower()
    return normalized == "word/document.xml" or bool(
        re.fullmatch(
            r"word/(?:comments(?:extended|ids|extensible)?|header\d+|footer\d+|footnotes|endnotes)\.xml",
            normalized,
        )
    )


def _is_docx_review_part(name: str) -> bool:
    normalized = name.replace("\\", "/").lower()
    return normalized in {"word/document.xml", "word/footnotes.xml", "word/endnotes.xml"} or bool(
        re.fullmatch(r"word/(?:header|footer)\d+\.xml", normalized)
    )


def _docx_parts_to_remove(source_buffer: BytesIO) -> frozenset[str]:
    with zipfile.ZipFile(source_buffer, "r") as archive:
        return frozenset(
            item.filename.replace("\\", "/").casefold()
            for item in archive.infolist()
            if item.filename.replace("\\", "/").casefold().startswith("customxml/")
            or item.filename.replace("\\", "/").casefold().startswith("docprops/thumbnail")
            or item.filename.replace("\\", "/").casefold() == "docprops/custom.xml"
            or item.filename.replace("\\", "/").casefold() == "docprops/meta.xml"
        )


def _sanitize_docx_relationships(
    data: bytes,
    skipped_parts: frozenset[str],
    engine: PrivacyEngine,
) -> bytes:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError("Le relazioni del documento Word non sono XML valido; export annullato.") from exc

    if (
        root.tag != f"{{{RELATIONSHIPS_NAMESPACE}}}Relationships"
        or root.attrib
        or (root.text and root.text.strip())
    ):
        raise ValueError("Le relazioni del documento Word non sono valide; export annullato.")
    for relationship in list(root):
        attribute_names = {_local_name(key) for key in relationship.attrib}
        attributes = {_local_name(key): value for key, value in relationship.attrib.items()}
        if (
            relationship.tag != f"{{{RELATIONSHIPS_NAMESPACE}}}Relationship"
            or any(_namespace_uri(key) for key in relationship.attrib)
            or not {"Id", "Type", "Target"}.issubset(attribute_names)
            or not attribute_names.issubset({"Id", "Type", "Target", "TargetMode"})
            or list(relationship)
            or (relationship.text and relationship.text.strip())
            or (relationship.tail and relationship.tail.strip())
        ):
            raise ValueError("Le relazioni del documento Word non sono valide; export annullato.")
        target_mode = str(attributes.get("TargetMode", ""))
        target = str(attributes.get("Target", "")).replace("\\", "/").lstrip("/").casefold()
        relationship_type = str(attributes.get("Type", "")).casefold()
        if target_mode:
            raise ValueError(
                "Il documento Word contiene collegamenti o risorse esterne non ispezionabili in sicurezza. "
                "Rimuovili e riprova."
            )
        if (
            "customxml" in relationship_type
            or "thumbnail" in relationship_type
            or any(target == part or target.endswith(f"../{part}") for part in skipped_parts)
        ):
            root.remove(relationship)
            continue
        relationship_kind = DOCX_ALLOWED_RELATIONSHIP_URIS.get(relationship_type)
        if relationship_kind is None or not _docx_relationship_target_is_allowed(relationship_kind, target):
            raise ValueError(
                "Il documento Word contiene immagini, allegati, relazioni o contenuti incorporati "
                "non ispezionabili in sicurezza. Rimuovili e riprova."
            )
    _reject_sensitive_ooxml_residue(root, engine, context="relazionale")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _docx_relationship_target_is_allowed(relationship_kind: str, target: str) -> bool:
    if relationship_kind == "header":
        return bool(re.fullmatch(r"header\d+\.xml", target))
    if relationship_kind == "footer":
        return bool(re.fullmatch(r"footer\d+\.xml", target))
    return target in DOCX_RELATIONSHIP_EXACT_TARGETS.get(relationship_kind, frozenset())


def _sanitize_docx_settings(data: bytes) -> bytes:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError("Le impostazioni del documento Word non sono XML valido; export annullato.") from exc

    if root.tag != f"{{{OOXML_NAMESPACES['w']}}}settings":
        raise ValueError("Le impostazioni del documento Word non sono valide; export annullato.")
    # Settings is not visible document content and has a very broad extension
    # surface. A canonical empty part preserves package validity without copying
    # attached templates, variables, compatibility values, or future unknown data.
    root.clear()
    root.text = None
    root.tail = None
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _sanitize_structural_ooxml(
    data: bytes,
    *,
    name: str,
    skipped_parts: frozenset[str],
    engine: PrivacyEngine,
) -> bytes:
    """Parse every remaining XML part and remove human-authored metadata.

    Unsupported binary parts are rejected by the caller. Structural XML is kept so
    standard DOCX layout survives, but malformed XML and personal-description
    attributes never pass through byte-for-byte.
    """
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError("Una parte strutturale del documento Word non è XML valido; export annullato.") from exc
    if name.replace("\\", "/").casefold() not in ALLOWED_DOCX_STRUCTURAL_PARTS:
        raise ValueError("Il documento Word contiene una parte XML non supportata; export annullato.")
    if name.replace("\\", "/").casefold() == "[content_types].xml":
        if (
            root.tag != f"{{{CONTENT_TYPES_NAMESPACE}}}Types"
            or root.attrib
            or (root.text and root.text.strip())
        ):
            raise ValueError("L'indice delle parti del documento Word non è valido; export annullato.")
        for parent in root.iter():
            for child in list(parent):
                child_name = _local_name(child.tag)
                attribute_names = {_local_name(key) for key in child.attrib}
                allowed_attributes = (
                    {"Extension", "ContentType"}
                    if child_name == "Default"
                    else {"PartName", "ContentType"}
                    if child_name == "Override"
                    else set()
                )
                if (
                    parent is not root
                    or child.tag != f"{{{CONTENT_TYPES_NAMESPACE}}}{child_name}"
                    or child_name not in {"Default", "Override"}
                    or any(_namespace_uri(key) for key in child.attrib)
                    or attribute_names != allowed_attributes
                    or (child.text and child.text.strip())
                    or (child.tail and child.tail.strip())
                    or list(child)
                ):
                    raise ValueError("L'indice delle parti del documento Word non è valido; export annullato.")
                attributes = {_local_name(key): value for key, value in child.attrib.items()}
                part_name = str(attributes.get("PartName", "")).lstrip("/").casefold()
                content_type = str(attributes.get("ContentType", "")).casefold()
                extension = str(attributes.get("Extension", "")).casefold()
                if part_name in skipped_parts or "customxml" in content_type:
                    parent.remove(child)
                elif extension in {"jpeg", "jpg", "png", "gif", "bmp", "tiff", "webp"}:
                    parent.remove(child)
                elif child_name == "Default" and (extension, content_type) not in {
                    ("rels", "application/vnd.openxmlformats-package.relationships+xml"),
                    ("xml", "application/xml"),
                }:
                    raise ValueError("L'indice delle parti del documento Word non è valido; export annullato.")
                elif child_name == "Override" and not _docx_override_content_type_is_allowed(
                    part_name,
                    content_type,
                ):
                    raise ValueError("L'indice delle parti del documento Word non è valido; export annullato.")
    else:
        normalized_name = name.replace("\\", "/").casefold()
        if (_namespace_uri(root.tag), _local_name(root.tag)) != DOCX_STRUCTURAL_ROOTS.get(normalized_name):
            raise ValueError("Una parte strutturale del documento Word non è valida; export annullato.")
        _validate_docx_xml_namespaces(root)
    _strip_personal_ooxml_attributes(root)
    if name.replace("\\", "/").casefold() != "[content_types].xml":
        for element in root.iter():
            if element.text and element.text.strip():
                raise ValueError(
                    "Una parte strutturale del documento Word contiene testo non ispezionato; export annullato."
                )
    _reject_sensitive_ooxml_residue(root, engine, context="strutturale")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _docx_override_content_type_is_allowed(part_name: str, content_type: str) -> bool:
    if re.fullmatch(r"word/header\d+\.xml", part_name):
        return content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"
    if re.fullmatch(r"word/footer\d+\.xml", part_name):
        return content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"
    return DOCX_OVERRIDE_CONTENT_TYPES.get(part_name) == content_type


def _scrub_metadata_xml(data: bytes, *, name: str) -> bytes:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError("I metadati del documento Word non sono XML valido; export annullato.") from exc

    normalized_name = name.replace("\\", "/").casefold()
    expected_root = (
        f"{{{OOXML_NAMESPACES['cp']}}}coreProperties"
        if normalized_name == "docprops/core.xml"
        else f"{{{EXTENDED_PROPERTIES_NAMESPACE}}}Properties"
    )
    if root.tag != expected_root:
        raise ValueError("I metadati del documento Word non sono validi; export annullato.")
    # Metadata has no effect on the visible document. Rebuild it as an empty,
    # canonical part so element names, attributes, and extension data cannot leak.
    root.clear()
    root.text = None
    root.tail = None

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _anonymize_ooxml_text(
    data: bytes,
    engine: PrivacyEngine,
    mode: AnonymizationMode,
    *,
    reviewed_replacements: list[tuple[int, int, str]] | None,
    reversible_session: ReversibleAnonymizer | None,
    excluded_values: frozenset[tuple[str, str]] | None = None,
    extra_values: frozenset[tuple[str, str]] | None = None,
) -> bytes:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError("Una parte testuale del documento Word non è XML valido; export annullato.") from exc

    _validate_docx_xml_namespaces(root)
    _strip_personal_ooxml_attributes(root)
    _reject_sensitive_ooxml_residue(root, engine, context="testuale")

    for hidden in (False, True):
        text, spans = _docx_text_layout(root, hidden=hidden)
        if not text:
            continue
        replacements = None if hidden else reviewed_replacements
        if replacements is None:
            # Comments, revisions and field instructions still receive independent inspection.
            findings = _filter_excluded_findings(text, engine.analyze(text, mode), excluded_values)
            findings = add_extra_value_findings(text, findings, extra_values)
            replacements = _docx_replacements(text, findings, engine, mode, reversible_session)
        _apply_docx_replacements(text, spans, replacements)

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _reject_sensitive_ooxml_residue(root: ET.Element, engine: PrivacyEngine, *, context: str) -> None:
    """Fail closed when a non-visible XML field still contains recognizable PII."""
    residue_fields: list[str] = []
    seen_fields: set[str] = set()
    residue_length = 0

    def append_residue(value: str | None) -> None:
        nonlocal residue_length
        if not value or not value.strip() or value in seen_fields:
            return
        seen_fields.add(value)
        residue_length += len(value) + 1
        if residue_length > MAX_DOCX_HIDDEN_TEXT_LENGTH:
            raise DocumentLimitError(
                f"Una parte {context} del documento Word contiene troppi dati non visibili; export annullato."
            )
        residue_fields.append(value)

    for element in root.iter():
        element_name = _local_name(element.tag).casefold()
        append_residue(element_name)
        if element_name not in LOWER_TEXT_NODE_NAMES:
            append_residue(element.text)
        append_residue(element.tail)
        for attribute_name, value in element.attrib.items():
            local_attribute = _local_name(attribute_name).casefold()
            append_residue(local_attribute)
            if not _is_opaque_docx_machine_value(element_name, local_attribute, value):
                append_residue(value)

    if residue_fields and engine.analyze_rules_only("\n".join(residue_fields), "maximum"):
        raise ValueError(
            f"Una parte {context} del documento Word contiene dati non ispezionati; export annullato."
        )


def _is_opaque_docx_machine_value(element_name: str, attribute_name: str, value: str) -> bool:
    """Exclude only fixed-width Word bitmasks that resemble phone numbers."""
    if not re.fullmatch(r"[0-9A-Fa-f]{8}", value):
        return False
    if attribute_name.startswith("rsid"):
        return True
    return element_name == "sig" and attribute_name in {
        "usb0",
        "usb1",
        "usb2",
        "usb3",
        "csb0",
        "csb1",
    }


def _validate_docx_xml_namespaces(root: ET.Element) -> None:
    for element in root.iter():
        if _namespace_uri(element.tag) not in ALLOWED_DOCX_XML_NAMESPACES:
            raise ValueError(
                "Il documento Word contiene un'estensione XML non riconosciuta; export annullato."
            )
        if any(_namespace_uri(attribute_name) not in ALLOWED_DOCX_XML_NAMESPACES for attribute_name in element.attrib):
            raise ValueError(
                "Il documento Word contiene un attributo XML non riconosciuto; export annullato."
            )


def _namespace_uri(name: str) -> str:
    if name.startswith("{") and "}" in name:
        return name[1:].split("}", 1)[0]
    return ""


def _strip_personal_ooxml_attributes(root: ET.Element) -> None:
    for element in root.iter():
        element_name = _local_name(element.tag)
        for attr_name in list(element.attrib):
            attribute_name = _local_name(attr_name)
            if attribute_name in PERSONAL_ATTRIBUTE_NAMES | {
                "descr",
                "title",
                "linkTarget",
            }:
                element.attrib[attr_name] = ""
            elif attribute_name == "name" and element_name not in {"font", "style", "lsdException"}:
                element.attrib[attr_name] = ""
            elif attribute_name == "val" and element_name in {"alias", "aliases", "tag"}:
                # Content-control labels and tags are human-authored but invisible.
                # Font/style names remain intact and are checked by the residue scanner.
                element.attrib[attr_name] = ""
            elif attribute_name in {"instr", "tag"}:
                element.attrib[attr_name] = ""


def _docx_text_layout(
    root: ET.Element, *, hidden: bool = False,
) -> tuple[str, list[tuple[int, int, ET.Element]]]:
    """Map a story's text offsets back to runs, without joining cells, paragraphs or breaks."""
    pieces: list[str] = []
    spans: list[tuple[int, int, ET.Element]] = []
    cursor = 0
    last_paragraph = None
    saw_paragraph = False
    stack = [(root, None, False, False)]
    while stack:
        node, paragraph, concealed, in_run = stack.pop()
        name = _local_name(node.tag)
        if name == "p":
            paragraph = node
            if not hidden and not concealed:
                if saw_paragraph or pieces:
                    pieces.append("\n")
                    cursor += 1
                saw_paragraph = True
        if name in {"del", "moveFrom", "delText", "instrText"}:
            concealed = True
        if concealed == hidden:
            value = ""
            if name in TEXT_NODE_NAMES:
                value = node.text or ""
            elif in_run:
                value = WORD_RUN_CHARACTERS.get(name, "")
            if value:
                if hidden and pieces and paragraph is not last_paragraph:
                    pieces.append("\n")
                    cursor += 1
                pieces.append(value)
                spans.append((cursor, cursor + len(value), node))
                cursor += len(value)
                if cursor > MAX_DOCX_HIDDEN_TEXT_LENGTH:
                    raise DocumentLimitError("Una parte testuale del documento Word supera il limite consentito.")
                last_paragraph = paragraph
        for child in reversed(node):
            stack.append((child, paragraph, concealed, name == "r"))
    return "".join(pieces), spans


def _docx_replacements(
    text: str,
    findings: list[Finding],
    engine: PrivacyEngine,
    mode: AnonymizationMode,
    reversible_session: ReversibleAnonymizer | None,
) -> list[tuple[int, int, str]]:
    if reversible_session:
        reversible_session.reserve_placeholders(text)
    result = []
    cursor = 0
    for finding in sorted(findings, key=lambda item: item.start):
        if finding.start < cursor:
            continue
        value = text[finding.start:finding.end]
        if reversible_session:
            replacement = reversible_session.placeholder_for(finding.entity_type, value)
        else:
            replacement = engine.anonymize(
                value, [Finding(finding.entity_type, 0, len(value), finding.score)], mode,
            )
        end = finding.end
        if not reversible_session and replacement.endswith(".") and text[end:end + 1] == ".":
            end += 1
        result.append((finding.start, end, replacement))
        cursor = end
    return result


def _apply_docx_replacements(
    text: str,
    spans: list[tuple[int, int, ET.Element]],
    replacements: list[tuple[int, int, str]],
) -> None:
    index = 0
    for node_start, node_end, node in spans:
        while index < len(replacements) and replacements[index][1] <= node_start:
            index += 1
        if index == len(replacements):
            break
        if replacements[index][0] >= node_end:
            continue
        pieces: list[str] = []
        cursor = node_start
        current = index
        while current < len(replacements) and replacements[current][0] < node_end:
            start, end, replacement = replacements[current]
            if start >= cursor:
                pieces.extend((text[cursor:start], replacement))
            cursor = min(end, node_end)
            current += 1
        pieces.append(text[cursor:node_end])
        if _local_name(node.tag) not in TEXT_NODE_NAMES:
            # A selected tab or soft break is consumed just like a character in a run.
            node.tag = f"{{{OOXML_NAMESPACES['w']}}}t"
            node.attrib.clear()
        node.text = "".join(pieces)
        if node.text and (node.text[0].isspace() or node.text[-1].isspace()):
            node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")


def _local_name(name: str) -> str:
    if "}" in name:
        return name.rsplit("}", 1)[1]
    return name


def _read_pdf(
    path: Path,
    *,
    progress_callback: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> PdfTextResult:
    from pypdf import PdfReader

    reader = PdfReader(path)
    pages: list[str] = []
    extracted_characters = 0
    ocr_pages: list[int] = []
    unreadable_pages: list[int] = []
    pdfium_doc = None

    try:
        page_count = len(reader.pages)
        _validate_pdf_page_count(page_count)
        total_pixels = 0
        for page_number, page in enumerate(reader.pages, start=1):
            _check_cancelled(cancel_check)
            _report_progress(
                progress_callback,
                10 + int(((page_number - 1) / max(1, page_count)) * 85),
                f"Lettura PDF: pagina {page_number} di {page_count}",
            )
            text = (page.extract_text() or "").strip()
            page_has_images = _pdf_page_requires_visual_ocr(page)
            if text:
                if not page_has_images:
                    pages.append(text)
                    extracted_characters += len(text)
                    if extracted_characters > MAX_EXTRACTED_TEXT_LENGTH:
                        raise DocumentLimitError("Il PDF supera il limite di testo consentito.")
                    continue
            elif not page_has_images:
                continue

            if not _tesseract_available():
                unreadable_pages.append(page_number)
                continue

            if pdfium_doc is None:
                import pypdfium2 as pdfium

                pdfium_doc = pdfium.PdfDocument(str(path))
                pdfium_doc.init_forms()
            pdfium_page = pdfium_doc[page_number - 1]
            width, height = pdfium_page.get_size()
            total_pixels += _validated_pdf_page_pixels(width, height, OCR_RENDER_SCALE, page_number)
            if total_pixels > MAX_PDF_TOTAL_PIXELS:
                raise DocumentLimitError("Il PDF richiede troppi pixel complessivi per essere elaborato.")
            ocr_text = _ocr_pdfium_page(pdfium_page)
            if ocr_text.text.strip():
                pages.append(ocr_text.text)
                extracted_characters += len(ocr_text.text)
                if extracted_characters > MAX_EXTRACTED_TEXT_LENGTH:
                    raise DocumentLimitError("Il PDF supera il limite di testo consentito.")
                ocr_pages.append(page_number)
            else:
                unreadable_pages.append(page_number)
            _check_cancelled(cancel_check)
    finally:
        close = getattr(pdfium_doc, "close", None)
        if close:
            close()

    if unreadable_pages:
        pages_label = ", ".join(str(page_number) for page_number in unreadable_pages)
        if _tesseract_available():
            raise ValueError(
                "OCR locale completato, ma non ho trovato testo affidabile nelle pagine "
                f"{pages_label}. Controlla la qualità della scansione e riprova."
            )
        raise OcrUnavailableError(_ocr_unavailable_message(pages_label))

    if not pages:
        raise ValueError(
            "Il PDF non contiene testo estraibile. Se è una scansione, abilita OCR locale con Tesseract e riprova."
        )

    return PdfTextResult(text="\n\n".join(pages), ocr_pages=tuple(ocr_pages))


def _ocr_pdfium_page(page) -> OcrPageText:
    width, height = page.get_size()
    _validated_pdf_page_pixels(width, height, OCR_RENDER_SCALE, 1)
    bitmap = page.render(scale=OCR_RENDER_SCALE, draw_annots=True)
    try:
        image = bitmap.to_pil().convert("RGB")
    finally:
        close = getattr(bitmap, "close", None)
        if close:
            close()
    return _ocr_image(image)


def _ocr_image(image) -> OcrPageText:
    command = _tesseract_command()
    if command is None:
        raise OcrUnavailableError(_ocr_unavailable_message(""))

    # mkstemp + reopen by descriptor: NamedTemporaryFile cannot be reopened by name on Windows.
    descriptor, image_path = tempfile.mkstemp(suffix=".png")
    try:
        with os.fdopen(descriptor, "wb") as image_file:
            image.save(image_file, format="PNG")
        return _run_tesseract_tsv(command, image_path)
    finally:
        os.unlink(image_path)


def _run_tesseract_tsv(command: str, image_path: str) -> OcrPageText:
    languages = [os.environ.get("OMISSIS_TESSERACT_LANG", DEFAULT_TESSERACT_LANG)]
    if languages[0] != "eng":
        languages.append("eng")

    last_error = ""
    for language in languages:
        try:
            result = _run_bounded_subprocess(
                [command, image_path, "stdout", "-l", language, "tsv"],
                check=False,
                timeout=DOCUMENT_SUBPROCESS_TIMEOUT_SECONDS,
                output_error="L'OCR locale ha prodotto troppi dati per essere elaborati in sicurezza.",
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("OCR locale interrotto perché ha superato il tempo massimo consentito.") from exc
        stdout = result.stdout.decode("utf-8", errors="replace")
        stderr = result.stderr.decode("utf-8", errors="replace")
        if result.returncode == 0:
            return _parse_tesseract_tsv(stdout)
        last_error = stderr.strip()

    detail = f": {last_error}" if last_error else "."
    raise ValueError(f"OCR locale non riuscito{detail}")


def _parse_tesseract_tsv(tsv_text: str) -> OcrPageText:
    words: list[OcrWord] = []
    pieces: list[str] = []
    cursor = 0

    reader = csv.DictReader(StringIO(tsv_text), delimiter="\t")
    for row in reader:
        text = (row.get("text") or "").strip()
        if not text:
            continue
        try:
            left = int(float(row.get("left") or 0))
            top = int(float(row.get("top") or 0))
            width = int(float(row.get("width") or 0))
            height = int(float(row.get("height") or 0))
        except ValueError:
            continue
        if width <= 0 or height <= 0:
            continue

        if pieces:
            pieces.append(" ")
            cursor += 1
        start = cursor
        pieces.append(text)
        cursor += len(text)
        words.append(
            OcrWord(
                text=text,
                start=start,
                end=cursor,
                left=left,
                top=top,
                right=left + width,
                bottom=top + height,
            )
        )

    return OcrPageText(text="".join(pieces), words=words)


def _draw_ocr_redactions(image, words: list[OcrWord], findings: list[Finding]) -> None:
    from PIL import ImageDraw

    draw = ImageDraw.Draw(image)
    image_width, image_height = image.size

    sorted_words = sorted(words, key=lambda word: word.start)
    word_index = 0
    for finding in sorted(findings, key=lambda finding: finding.start):
        while word_index < len(sorted_words) and sorted_words[word_index].end <= finding.start:
            word_index += 1
        current_index = word_index
        while current_index < len(sorted_words):
            word = sorted_words[current_index]
            if word.start >= finding.end:
                break
            if word.end <= finding.start or word.start >= finding.end:
                current_index += 1
                continue
            left = max(0, word.left - OCR_REDACTION_PADDING)
            top = max(0, word.top - OCR_REDACTION_PADDING)
            right = min(image_width, word.right + OCR_REDACTION_PADDING)
            bottom = min(image_height, word.bottom + OCR_REDACTION_PADDING)
            if right > left and bottom > top:
                draw.rectangle((left, top, right, bottom), fill=(0, 0, 0))
            current_index += 1


def _tesseract_available() -> bool:
    return _tesseract_command() is not None


def _tesseract_command() -> str | None:
    candidates = [
        os.environ.get("OMISSIS_TESSERACT_PATH"),
        shutil.which("tesseract"),
        "/opt/homebrew/bin/tesseract",
        "/usr/local/bin/tesseract",
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return str(candidate)
    return None


def _ocr_unavailable_message(pages_label: str) -> str:
    page_detail = f" (pagine: {pages_label})" if pages_label else ""
    return (
        "Il PDF contiene elementi visivi che potrebbero includere dati personali"
        f"{page_detail}. Per anonimizzarlo in sicurezza installa Tesseract OCR locale e riprova: "
        "serve anche quando la pagina contiene testo selezionabile."
    )


def _pdf_page_has_images(page) -> bool:
    budget = _PdfVisualInspectionBudget()
    if _pdf_page_has_inline_images(page, budget):
        return True
    resources = _pdf_object(page.get("/Resources"))
    return _pdf_resources_have_images(resources, budget)


def _pdf_page_requires_visual_ocr(page) -> bool:
    """Return True when pixels can carry content outside reliable text charboxes."""
    try:
        budget = _PdfVisualInspectionBudget()
        annotations = _pdf_object(page.get("/Annots"))
        if annotations:
            return True
        contents = page.get_contents()
        if contents is not None:
            budget.add_operations(contents.operations)
            if any(
                operator == b"INLINE IMAGE" or operator in PDF_PATH_PAINT_OPERATORS
                for _operands, operator in contents.operations
            ):
                return True
        resources = _pdf_object(page.get("/Resources"))
        pdf = getattr(page, "pdf", None)
        return _pdf_resources_require_visual_ocr(resources, pdf, budget)
    except Exception as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError("Non riesco a verificare in modo completo il contenuto visivo del PDF.") from exc


def _pdf_page_has_inline_images(
    page,
    budget: _PdfVisualInspectionBudget | None = None,
) -> bool:
    """Detect inline-image operators that are not represented as XObjects."""
    try:
        contents = page.get_contents()
        if contents is None:
            return False
        (budget or _PdfVisualInspectionBudget()).add_operations(contents.operations)
        return any(operator == b"INLINE IMAGE" for _operands, operator in contents.operations)
    except Exception as exc:
        raise ValueError("Non riesco a ispezionare in modo sicuro il contenuto visivo del PDF.") from exc


def _pdf_resources_have_images(
    resources,
    budget: _PdfVisualInspectionBudget | None = None,
    depth: int = 0,
) -> bool:
    if not resources:
        return False
    budget = budget or _PdfVisualInspectionBudget()
    if depth > 16:
        raise ValueError("Il PDF contiene moduli visivi troppo profondi per essere ispezionati in sicurezza.")
    if not budget.visit(resources):
        return False

    xobjects = _pdf_object(resources.get("/XObject")) if hasattr(resources, "get") else None
    if not xobjects:
        return False

    for item in xobjects.values():
        if not budget.visit(item):
            continue
        xobject = _pdf_object(item)
        if not hasattr(xobject, "get"):
            continue
        subtype = str(xobject.get("/Subtype"))
        if subtype == "/Image":
            return True
        if subtype == "/Form" and _pdf_resources_have_images(
            _pdf_object(xobject.get("/Resources")),
            budget,
            depth + 1,
        ):
            return True

    return False


def _pdf_resources_require_visual_ocr(
    resources,
    pdf,
    budget: _PdfVisualInspectionBudget | None = None,
    depth: int = 0,
) -> bool:
    if not resources:
        return False
    budget = budget or _PdfVisualInspectionBudget()
    if depth > 16:
        raise ValueError("Il PDF contiene moduli visivi troppo profondi per essere ispezionati in sicurezza.")
    if not budget.visit(resources):
        return False
    if _pdf_object(resources.get("/Pattern")) or _pdf_object(resources.get("/Shading")):
        return True

    xobjects = _pdf_object(resources.get("/XObject")) if hasattr(resources, "get") else None
    if not xobjects:
        return False

    from pypdf.generic import ContentStream

    for item in xobjects.values():
        if not budget.visit(item):
            continue
        xobject = _pdf_object(item)
        if not hasattr(xobject, "get"):
            continue
        subtype = str(xobject.get("/Subtype"))
        if subtype == "/Image":
            return True
        if subtype != "/Form":
            continue
        try:
            content = ContentStream(xobject, pdf)
            budget.add_operations(content.operations)
            if any(
                operator == b"INLINE IMAGE" or operator in PDF_PATH_PAINT_OPERATORS
                for _operands, operator in content.operations
            ):
                return True
        except Exception as exc:
            raise ValueError("Non riesco a ispezionare un modulo visivo incorporato nel PDF.") from exc
        if _pdf_resources_require_visual_ocr(
            _pdf_object(xobject.get("/Resources")),
            pdf,
            budget,
            depth + 1,
        ):
            return True

    return False


def _pdf_object(value):
    if hasattr(value, "get_object"):
        return value.get_object()
    return value


def _pdf_object_key(value) -> tuple[object, ...]:
    indirect_reference = getattr(value, "indirect_reference", None)
    if indirect_reference is not None:
        return (
            "indirect",
            getattr(indirect_reference, "idnum", None),
            getattr(indirect_reference, "generation", None),
            id(getattr(indirect_reference, "pdf", None)),
        )
    if hasattr(value, "idnum") and hasattr(value, "generation"):
        return (
            "indirect",
            getattr(value, "idnum", None),
            getattr(value, "generation", None),
            id(getattr(value, "pdf", None)),
        )
    return ("direct", id(value))
