from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import xml.etree.ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document

from privacy_guardian.document_service import anonymize_loaded_document, load_document
from privacy_guardian.models import Finding
from privacy_guardian.privacy_engine import PrivacyEngine
from privacy_guardian.reversible import restore_text


class DocxReviewExportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = PrivacyEngine()

    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "prova.docx"

    def test_reviewed_coreference_in_later_formatted_runs_reaches_export(self) -> None:
        doc = Document()
        doc.add_paragraph("Il sottoscritto Mario Rossi presenta la domanda.")
        table = doc.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "Stato"
        table.cell(0, 1).text = "in attesa"
        paragraph = doc.add_paragraph("In seguito, ")
        paragraph.add_run("Ros").bold = True
        paragraph.add_run("si").italic = True
        paragraph.add_run(" risponde.")
        doc.save(self.path)
        source = load_document(self.path)
        self.assertLess(source.text.index("in attesa"), source.text.index("In seguito, "))
        reviewed = self.engine.analyze(source.text, "maximum")
        self.assertIn(("Rossi", "coreference"), [(source.text[f.start:f.end], f.source) for f in reviewed])
        result = anonymize_loaded_document(source, self.engine, "maximum", findings=reviewed)
        protected = Document(BytesIO(result.data))
        self.assertEqual(protected.paragraphs[-1].text, "In seguito, <PERSONA> risponde.")
        self.assertTrue(protected.paragraphs[-1].runs[1].bold)
        self.assertTrue(protected.paragraphs[-1].runs[2].italic)
        self.assertEqual(protected.tables[0].cell(0, 1).text, "in attesa")
        self.assertNotIn("Rossi", protected.paragraphs[0].text)

    def test_manual_replacement_spanning_soft_break_and_tabs_roundtrips(self) -> None:
        doc = Document()
        para = doc.add_paragraph()
        para.add_run("Etichetta:\t")
        para.add_run("alfa\nbeta").bold = True
        para.add_run("\nfine.")
        doc.save(self.path)
        source = load_document(self.path)
        value = "alfa\nbeta"
        start = source.text.index(value)
        finding = Finding("ORGANIZATION", start, start + len(value), 1.0, "manual")
        result = anonymize_loaded_document(
            source, self.engine, "reversible", findings=[finding],
            extra_values=frozenset({("ORGANIZATION", value)}),
        )
        protected = Document(BytesIO(result.data)).paragraphs[0]
        self.assertEqual(protected.text, "Etichetta:\t<ORGANIZZAZIONE_1>\nfine.")
        self.assertEqual(protected.text, result.text)
        self.assertTrue(protected.runs[1].bold)
        self.assertEqual(restore_text(protected.text, result.reversible_mapping), source.text)

    def test_manual_selection_crossing_physical_paragraph_breaks_roundtrips(self) -> None:
        doc = Document()
        doc.add_paragraph("Prefisso.")
        doc.add_paragraph()
        doc.add_paragraph("alfa")
        doc.add_paragraph("beta — suffisso.")
        doc.save(self.path)
        source = load_document(self.path)
        value = "\n\nalfa\nbeta"
        start = source.text.index(value)
        manual = Finding("ORGANIZATION", start, start + len(value), 1.0, "manual")
        reviewed = source.output_findings([manual])
        self.assertEqual(source.output_findings(reviewed), reviewed)
        self.assertEqual([source.text[f.start:f.end] for f in reviewed], ["alfa", "beta"])
        self.assertEqual(source.output_findings([Finding("ORGANIZATION", start, start + 2, 1.0, "manual")]), [])
        result = anonymize_loaded_document(
            source, self.engine, "reversible", findings=[manual],
            extra_values=frozenset({("ORGANIZATION", value)}),
        )
        protected = Document(BytesIO(result.data))
        actual = "\n".join(p.text for p in protected.paragraphs)
        self.assertEqual(actual, "Prefisso.\n\n<ORGANIZZAZIONE_1>\n<ORGANIZZAZIONE_2> — suffisso.")
        self.assertEqual(self.engine.anonymize(source.text, reviewed, "reversible"), actual)
        self.assertEqual(actual, result.text)
        self.assertEqual(restore_text(actual, result.reversible_mapping), source.text)
        with self.assertRaisesRegex(ValueError, "solo separatori"):
            anonymize_loaded_document(
                source, self.engine, "maximum",
                findings=[Finding("ORGANIZATION", start, start + 2, 1.0, "manual")],
            )

    def test_first_page_header_and_notes_are_reviewable_with_exact_exclusions(self) -> None:
        doc = Document()
        section = doc.sections[0]
        section.different_first_page_header_footer = True
        section.first_page_header.paragraphs[0].text = "Contatto: prova@example.org"
        doc.add_paragraph("Una nota di prova.")
        doc.save(self.path)
        with ZipFile(self.path) as source:
            parts = {name: source.read(name) for name in source.namelist()}
        parts["word/footnotes.xml"] = (
            b'<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            b'<w:footnote w:id="1"><w:p><w:r><w:t>Contatto: nota@example.org</w:t>'
            b'</w:r></w:p></w:footnote></w:footnotes>'
        )
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
            b"</Types>",
            b'<Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-'
            b'officedocument.wordprocessingml.footnotes+xml"/></Types>',
        )
        parts["word/_rels/document.xml.rels"] = parts["word/_rels/document.xml.rels"].replace(
            b"</Relationships>",
            b'<Relationship Id="rIdNote" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            b'relationships/footnotes" Target="footnotes.xml"/></Relationships>',
        )
        with ZipFile(self.path, "w", ZIP_DEFLATED) as target:
            for name, data in parts.items():
                target.writestr(name, data)
        source = load_document(self.path)
        reviewed = self.engine.analyze(source.text, "maximum")
        addresses = [source.text[f.start:f.end] for f in reviewed if f.entity_type == "EMAIL_ADDRESS"]
        self.assertCountEqual(addresses, ["prova@example.org", "nota@example.org"])
        result = anonymize_loaded_document(
            source, self.engine, "maximum", findings=reviewed,
            excluded_values=frozenset({("EMAIL_ADDRESS", "prova@example.org")}),
        )
        with ZipFile(BytesIO(result.data)) as archive:
            notes = "".join(ET.fromstring(archive.read("word/footnotes.xml")).itertext())
        header = Document(BytesIO(result.data)).sections[0].first_page_header.paragraphs[0].text
        self.assertEqual(header, "Contatto: prova@example.org")
        self.assertEqual(notes, "Contatto: <EMAIL>")
        self.assertNotIn("nota@example.org", result.text)
        self.assertEqual(len([f for f in result.findings if f.entity_type == "EMAIL_ADDRESS"]), 1)

    def test_changed_word_text_requires_fresh_review(self) -> None:
        document = Document()
        document.add_paragraph("Versione uno.")
        document.save(self.path)
        loaded = load_document(self.path)
        document.add_paragraph("Versione due.")
        document.save(self.path)
        with self.assertRaisesRegex(ValueError, "Ricaricalo"):
            anonymize_loaded_document(loaded, self.engine, "maximum")
