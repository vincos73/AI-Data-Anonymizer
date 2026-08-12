from __future__ import annotations

from io import BytesIO
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import zipfile

from docx import Document

from privacy_guardian import document_service
from privacy_guardian.document_service import DocumentLimitError, anonymize_loaded_document, load_document
from privacy_guardian.models import Finding
from privacy_guardian.privacy_engine import PrivacyEngine


class DocumentSecurityHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.engine = PrivacyEngine()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_docx_rejects_suspicious_compression_before_python_docx(self) -> None:
        path = self.base / "bomb.docx"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("word/document.xml", b"A" * document_service.MIN_DOCX_RATIO_CHECK_BYTES)

        with patch("docx.Document") as document:
            with self.assertRaisesRegex(DocumentLimitError, "compressione interna sospetta"):
                load_document(path)
        document.assert_not_called()

    def test_docx_rejects_media_instead_of_copying_it_to_protected_output(self) -> None:
        path = self.base / "image.docx"
        document = Document()
        document.add_paragraph("Il sottoscritto Mario Rossi")
        document.save(path)
        with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("word/media/private-note.png", b"sensitive image bytes")

        loaded = load_document(path)
        with self.assertRaisesRegex(ValueError, "contenuti incorporati non ispezionabili"):
            anonymize_loaded_document(loaded, self.engine, mode="maximum")

    def test_docx_rejects_malformed_supported_xml_instead_of_passthrough(self) -> None:
        path = self.base / "malformed.docx"
        document = Document()
        document.add_paragraph("Il sottoscritto Mario Rossi")
        document.save(path)
        with zipfile.ZipFile(path, "r") as source:
            entries = {item.filename: source.read(item) for item in source.infolist()}
        entries["word/document.xml"] = b"<w:document>Mario Rossi"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
            for name, data in entries.items():
                target.writestr(name, data)

        with self.assertRaises((ValueError, zipfile.BadZipFile)):
            load_document(path)

    def test_docx_rejects_unknown_xml_instead_of_copying_hidden_text(self) -> None:
        path = self.base / "unknown-part.docx"
        document = Document()
        document.add_paragraph("Il sottoscritto Mario Rossi")
        document.save(path)
        with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("evil/leak.xml", b"<leak>Mario Rossi RSSMRA80A01H501U</leak>")

        with self.assertRaisesRegex(ValueError, "parte non riconosciuta"):
            anonymize_loaded_document(load_document(path), self.engine, mode="maximum")

    def test_docx_rejects_prefix_lookalikes_and_drops_directory_names(self) -> None:
        for index, (part_name, data) in enumerate((
            ("word/glossary/Mario-Rossi.xml", b"<leak>Mario Rossi RSSMRA80A01H501U</leak>"),
            ("word/header-Mario-Rossi.xml", b"<empty/>")
        )):
            with self.subTest(part=part_name):
                path = self.base / f"lookalike-{index}.docx"
                document = Document()
                document.add_paragraph("Il sottoscritto Mario Rossi")
                document.save(path)
                with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as archive:
                    archive.writestr(part_name, data)
                with self.assertRaisesRegex(ValueError, "parte non riconosciuta"):
                    anonymize_loaded_document(load_document(path), self.engine, mode="maximum")

        directory_path = self.base / "directory.docx"
        document = Document()
        document.add_paragraph("Il sottoscritto Mario Rossi")
        document.save(directory_path)
        with zipfile.ZipFile(directory_path, "a", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("Mario Rossi RSSMRA80A01H501U/", b"")
        result = anonymize_loaded_document(load_document(directory_path), self.engine, mode="maximum")
        with zipfile.ZipFile(BytesIO(result.data)) as archive:
            self.assertFalse(any("Mario Rossi" in name for name in archive.namelist()))

    def test_docx_strips_content_control_aliases_and_tags(self) -> None:
        path = self.base / "content-control.docx"
        document = Document()
        document.add_paragraph("Il sottoscritto Mario Rossi")
        document.save(path)
        with zipfile.ZipFile(path, "r") as source:
            entries = {item.filename: source.read(item) for item in source.infolist()}
        entries["word/document.xml"] = entries["word/document.xml"].replace(
            b"<w:body>",
            b'<w:body><w:sdt><w:sdtPr><w:alias w:val="Mario Rossi"/>'
            b'<w:tag w:val="RSSMRA80A01H501U"/></w:sdtPr><w:sdtContent><w:p><w:r>'
            b"<w:t>Campo</w:t></w:r></w:p></w:sdtContent></w:sdt>",
        )
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
            for name, data in entries.items():
                target.writestr(name, data)
        result = anonymize_loaded_document(load_document(path), self.engine, mode="maximum")
        with zipfile.ZipFile(BytesIO(result.data)) as archive:
            output_xml = archive.read("word/document.xml")
            self.assertNotIn(b"RSSMRA80A01H501U", output_xml)
            self.assertNotIn(b"Mario Rossi", output_xml)

    def test_docx_rejects_sensitive_values_in_unknown_word_attributes(self) -> None:
        path = self.base / "unknown-attribute.docx"
        document = Document()
        document.add_paragraph("Test")
        document.save(path)
        with zipfile.ZipFile(path, "r") as source:
            entries = {item.filename: source.read(item) for item in source.infolist()}
        entries["word/document.xml"] = entries["word/document.xml"].replace(
            b"<w:body>",
            b'<w:body><w:custom w:opaque="Mario Rossi RSSMRA80A01H501U"/>',
        )
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
            for name, data in entries.items():
                target.writestr(name, data)

        with self.assertRaisesRegex(ValueError, "dati non ispezionati"):
            anonymize_loaded_document(load_document(path), self.engine, mode="maximum")

    def test_docx_preserves_structural_font_and_style_names(self) -> None:
        path = self.base / "font-style.docx"
        document = Document()
        document.styles["Normal"].font.name = "Arial"
        document.add_paragraph("Test", style="Normal")
        document.save(path)

        result = anonymize_loaded_document(load_document(path), self.engine, mode="maximum")

        with zipfile.ZipFile(path) as source, zipfile.ZipFile(BytesIO(result.data)) as output:
            for part_name in ("word/styles.xml", "word/fontTable.xml"):
                source_xml = document_service.ET.fromstring(source.read(part_name))
                output_xml = document_service.ET.fromstring(output.read(part_name))
                source_values = {
                    value
                    for element in source_xml.iter()
                    if document_service._local_name(element.tag) in {"font", "style", "name"}
                    for attribute, value in element.attrib.items()
                    if document_service._local_name(attribute) in {"name", "val"} and value
                }
                output_values = {
                    value
                    for element in output_xml.iter()
                    if document_service._local_name(element.tag) in {"font", "style", "name"}
                    for attribute, value in element.attrib.items()
                    if document_service._local_name(attribute) in {"name", "val"} and value
                }
                self.assertTrue(source_values)
                self.assertTrue(source_values.issubset(output_values))

    def test_docx_rejects_arbitrary_content_type_nodes(self) -> None:
        path = self.base / "content-types-leak.docx"
        document = Document()
        document.add_paragraph("Il sottoscritto Mario Rossi")
        document.save(path)
        with zipfile.ZipFile(path, "r") as source:
            entries = {item.filename: source.read(item) for item in source.infolist()}
        entries["[Content_Types].xml"] = entries["[Content_Types].xml"].replace(
            b"</Types>",
            b'<Leak value="RSSMRA80A01H501U">Mario Rossi</Leak></Types>',
        )
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
            for name, data in entries.items():
                target.writestr(name, data)

        with self.assertRaisesRegex(ValueError, "indice delle parti"):
            anonymize_loaded_document(load_document(path), self.engine, mode="maximum")

    def test_docx_rejects_sensitive_content_type_values(self) -> None:
        path = self.base / "content-types-value.docx"
        document = Document()
        document.add_paragraph("Il sottoscritto Mario Rossi")
        document.save(path)
        with zipfile.ZipFile(path, "r") as source:
            entries = {item.filename: source.read(item) for item in source.infolist()}
        entries["[Content_Types].xml"] = entries["[Content_Types].xml"].replace(
            b"</Types>",
            b'<Default Extension="Mario-Rossi" ContentType="application/x-RSSMRA80A01H501U"/></Types>',
        )
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
            for name, data in entries.items():
                target.writestr(name, data)

        with self.assertRaisesRegex(ValueError, "indice delle parti"):
            anonymize_loaded_document(load_document(path), self.engine, mode="maximum")

    def test_docx_removes_sensitive_compatibility_settings(self) -> None:
        path = self.base / "compat-setting.docx"
        document = Document()
        document.add_paragraph("Il sottoscritto Mario Rossi")
        document.save(path)
        with zipfile.ZipFile(path, "r") as source:
            entries = {item.filename: source.read(item) for item in source.infolist()}
        entries["word/settings.xml"] = entries["word/settings.xml"].replace(
            b"</w:settings>",
            b'<w:compat><w:compatSetting w:name="compat" w:uri="urn:test" '
            b'w:val="Mario Rossi RSSMRA80A01H501U"/></w:compat></w:settings>',
        )
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
            for name, data in entries.items():
                target.writestr(name, data)

        result = anonymize_loaded_document(load_document(path), self.engine, mode="maximum")
        with zipfile.ZipFile(BytesIO(result.data)) as archive:
            output_settings = archive.read("word/settings.xml")
            self.assertNotIn(b"RSSMRA80A01H501U", output_settings)
            self.assertNotIn(b"Mario Rossi", output_settings)
            settings_root = document_service.ET.fromstring(output_settings)
            self.assertEqual(list(settings_root), [])
            self.assertEqual(settings_root.attrib, {})

    def test_docx_rejects_unknown_content_type_values_even_without_detectable_pii(self) -> None:
        path = self.base / "content-types-unknown.docx"
        document = Document()
        document.add_paragraph("Test")
        document.save(path)
        with zipfile.ZipFile(path, "r") as source:
            entries = {item.filename: source.read(item) for item in source.infolist()}
        entries["[Content_Types].xml"] = entries["[Content_Types].xml"].replace(
            b"</Types>",
            b'<Default Extension="abc" ContentType="application/x-opaque"/></Types>',
        )
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
            for name, data in entries.items():
                target.writestr(name, data)

        with self.assertRaisesRegex(ValueError, "indice delle parti"):
            anonymize_loaded_document(load_document(path), self.engine, mode="maximum")

    def test_docx_rejects_noncanonical_relationship_and_metadata_filenames(self) -> None:
        for index, (part_name, payload) in enumerate(
            (
                ("word/_rels/Mario-Rossi.rels", b'<Relationships xmlns="urn:test"/>'),
                ("docProps/Mario-Rossi.xml", b"<Properties/>"),
            )
        ):
            with self.subTest(part=part_name):
                path = self.base / f"noncanonical-{index}.docx"
                document = Document()
                document.add_paragraph("Test")
                document.save(path)
                with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as archive:
                    archive.writestr(part_name, payload)
                with self.assertRaisesRegex(ValueError, "parte non riconosciuta"):
                    anonymize_loaded_document(load_document(path), self.engine, mode="maximum")

    def test_docx_rejects_unknown_namespaces_in_story_and_package_indexes(self) -> None:
        mutations = (
            (
                "word/document.xml",
                b"</w:body>",
                b'<leak:marker xmlns:leak="urn:Mario-Rossi-RSSMRA80A01H501U"/></w:body>',
                "estensione XML non riconosciuta",
            ),
            (
                "[Content_Types].xml",
                b"<Types ",
                b'<Types xmlns:leak="urn:Mario-Rossi-RSSMRA80A01H501U" leak:marker="1" ',
                "indice delle parti",
            ),
            (
                "_rels/.rels",
                b"<Relationships ",
                b'<Relationships xmlns:leak="urn:Mario-Rossi-RSSMRA80A01H501U" leak:marker="1" ',
                "relazioni del documento Word non sono valide",
            ),
        )
        for index, (part_name, marker, replacement, error) in enumerate(mutations):
            with self.subTest(part=part_name):
                path = self.base / f"namespace-{index}.docx"
                document = Document()
                document.add_paragraph("Test")
                document.save(path)
                with zipfile.ZipFile(path, "r") as source:
                    entries = {item.filename: source.read(item) for item in source.infolist()}
                entries[part_name] = entries[part_name].replace(marker, replacement, 1)
                with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
                    for name, data in entries.items():
                        target.writestr(name, data)
                with self.assertRaisesRegex(ValueError, error):
                    anonymize_loaded_document(load_document(path), self.engine, mode="maximum")

    def test_docx_strips_zip_metadata_and_field_instructions(self) -> None:
        path = self.base / "zip-metadata.docx"
        document = Document()
        document.add_paragraph("Il sottoscritto Mario Rossi")
        document.save(path)
        with zipfile.ZipFile(path, "r") as source:
            entries = [(item, source.read(item)) for item in source.infolist()]
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
            for item, data in entries:
                if item.filename == "word/document.xml":
                    data = data.replace(
                        b"</w:body>",
                        b'<w:p><w:fldSimple w:instr="Mario Rossi RSSMRA80A01H501U"><w:r><w:t>Campo</w:t>'
                        b"</w:r></w:fldSimple></w:p></w:body>",
                    )
                item.comment = b"Mario Rossi RSSMRA80A01H501U"
                item.extra = b"\x01\x00\x04\x00PII!"
                target.writestr(item, data)

        result = anonymize_loaded_document(load_document(path), self.engine, mode="maximum")
        with zipfile.ZipFile(BytesIO(result.data)) as archive:
            for item in archive.infolist():
                self.assertEqual(item.comment, b"")
                self.assertEqual(item.extra, b"")
            output_xml = archive.read("word/document.xml")
            self.assertNotIn(b"RSSMRA80A01H501U", output_xml)
            self.assertNotIn(b"Mario Rossi", output_xml)

    def test_docx_residue_fields_are_analyzed_once_per_xml_part(self) -> None:
        root = document_service.ET.fromstring(
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            + "".join(f'<w:p w:styleId="style-{index}"/>' for index in range(1_000))
            + "</w:document>"
        )
        engine = MagicMock()
        engine.analyze_rules_only.return_value = []

        document_service._reject_sensitive_ooxml_residue(root, engine, context="testuale")

        engine.analyze_rules_only.assert_called_once()
        engine.analyze.assert_not_called()

    def test_docx_removes_custom_xml_and_rejects_external_relationships(self) -> None:
        custom_xml_path = self.base / "custom.docx"
        document = Document()
        document.add_paragraph("Il sottoscritto Mario Rossi")
        document.save(custom_xml_path)
        result = anonymize_loaded_document(load_document(custom_xml_path), self.engine, mode="maximum")
        with zipfile.ZipFile(BytesIO(result.data)) as archive:
            self.assertFalse(any(name.casefold().startswith("customxml/") for name in archive.namelist()))
            self.assertNotIn(b"customXml", archive.read("word/_rels/document.xml.rels"))
            self.assertNotIn(b"customXml", archive.read("[Content_Types].xml"))

        external_path = self.base / "external.docx"
        document.save(external_path)
        with zipfile.ZipFile(external_path, "r") as source:
            entries = {item.filename: source.read(item) for item in source.infolist()}
        rels = entries["word/_rels/document.xml.rels"].decode("utf-8")
        rels = rels.replace(
            "</Relationships>",
            '<Relationship Id="rIdExternal" Type="urn:test" Target="https://example.test/Mario-Rossi" '
            'TargetMode="External"/></Relationships>',
        )
        entries["word/_rels/document.xml.rels"] = rels.encode("utf-8")
        with zipfile.ZipFile(external_path, "w", zipfile.ZIP_DEFLATED) as target:
            for name, data in entries.items():
                target.writestr(name, data)

        with self.assertRaisesRegex(ValueError, "risorse esterne"):
            anonymize_loaded_document(load_document(external_path), self.engine, mode="maximum")

    def test_docx_removes_document_variables_from_settings(self) -> None:
        path = self.base / "variables.docx"
        document = Document()
        document.add_paragraph("Il sottoscritto Mario Rossi")
        document.save(path)
        with zipfile.ZipFile(path, "r") as source:
            entries = {item.filename: source.read(item) for item in source.infolist()}
        settings = entries["word/settings.xml"].decode("utf-8")
        settings = settings.replace(
            "</w:settings>",
            '<w:docVars><w:docVar w:name="cliente" w:val="Mario Rossi"/></w:docVars></w:settings>',
        )
        entries["word/settings.xml"] = settings.encode("utf-8")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
            for name, data in entries.items():
                target.writestr(name, data)

        result = anonymize_loaded_document(load_document(path), self.engine, mode="maximum")
        with zipfile.ZipFile(BytesIO(result.data)) as archive:
            self.assertNotIn(b"Mario Rossi", archive.read("word/settings.xml"))

    def test_docx_ratio_budget_allows_small_highly_compressible_parts(self) -> None:
        path = self.base / "compressible.docx"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("word/document.xml", b"A" * 100_000)
        with patch.object(document_service, "MIN_DOCX_RATIO_CHECK_BYTES", 4 * 1024 * 1024):
            document_service._validate_docx_archive(path)

    def test_pdf_page_pixel_budget_is_checked_before_render(self) -> None:
        page = MagicMock()
        page.get_size.return_value = (20_000, 20_000)
        with self.assertRaisesRegex(DocumentLimitError, "troppi pixel"):
            document_service._ocr_pdfium_page(page)
        page.render.assert_not_called()

    def test_pdf_partial_character_coordinates_fail_closed(self) -> None:
        text_page = MagicMock()
        text_page.get_charbox.side_effect = [(0, 0, 2, 2), RuntimeError("unmappable")]
        finding = Finding("PERSON", 0, 2, 1.0)

        self.assertEqual(document_service._pdf_finding_rects(text_page, "AB", finding), [])

    def test_pdf_character_boxes_are_merged_in_linear_order(self) -> None:
        boxes = [
            document_service.PdfRedactionRect(float(index), 20.0, float(index + 1), 30.0)
            for index in range(10_000)
        ]
        boxes.extend(
            document_service.PdfRedactionRect(float(index), 0.0, float(index + 1), 10.0)
            for index in range(10_000)
        )

        merged = document_service._merge_pdf_char_boxes(boxes)

        self.assertEqual(
            merged,
            [
                document_service.PdfRedactionRect(0.0, 20.0, 10_000.0, 30.0),
                document_service.PdfRedactionRect(0.0, 0.0, 10_000.0, 10.0),
            ],
        )

    def test_inline_pdf_images_are_detected(self) -> None:
        content = MagicMock()
        content.operations = [({"data": b"x"}, b"INLINE IMAGE")]
        page = MagicMock()
        page.get_contents.return_value = content
        page.get.return_value = None

        self.assertTrue(document_service._pdf_page_has_images(page))

    def test_pdf_literal_bi_id_text_is_not_mistaken_for_an_inline_image(self) -> None:
        content = MagicMock()
        content.operations = [([" BI harmless ID "], b"Tj")]
        page = MagicMock()
        page.get_contents.return_value = content
        page.get.return_value = None

        self.assertFalse(document_service._pdf_page_has_inline_images(page))

    def test_pdf_annotations_and_vector_paths_require_visual_ocr(self) -> None:
        annotated = MagicMock()
        annotated.get.side_effect = lambda name: [object()] if name == "/Annots" else None
        self.assertTrue(document_service._pdf_page_requires_visual_ocr(annotated))

        content = MagicMock()
        content.operations = [([10, 10, 20, 20], b"re"), ([], b"f")]
        vector_page = MagicMock()
        vector_page.get.side_effect = lambda _name: None
        vector_page.get_contents.return_value = content
        self.assertTrue(document_service._pdf_page_requires_visual_ocr(vector_page))

    def test_pdf_repeated_form_graph_is_memoized(self) -> None:
        leaf_resources: dict[str, object] = {"/XObject": {}}
        form: dict[str, object] = {"/Subtype": "/Form", "/Resources": leaf_resources}
        root_resources = {"/XObject": {f"/F{index}": form for index in range(1_000)}}
        content = MagicMock()
        content.operations = []

        with patch("pypdf.generic.ContentStream", return_value=content) as content_stream:
            self.assertFalse(
                document_service._pdf_resources_require_visual_ocr(root_resources, pdf=object())
            )

        content_stream.assert_called_once()

    def test_pdf_visual_object_budget_fails_closed(self) -> None:
        resources = {
            "/XObject": {
                f"/F{index}": {"/Subtype": "/Form", "/Resources": {"/XObject": {}}}
                for index in range(5)
            }
        }
        content = MagicMock()
        content.operations = []

        with patch.object(document_service, "MAX_PDF_VISUAL_OBJECTS", 3):
            with patch("pypdf.generic.ContentStream", return_value=content):
                with self.assertRaisesRegex(DocumentLimitError, "troppi oggetti visivi"):
                    document_service._pdf_resources_require_visual_ocr(resources, pdf=object())

    def test_pdf_page_content_operation_budget_fails_closed(self) -> None:
        content = MagicMock()
        content.operations = [([], b"Tj")] * 11
        page = MagicMock()
        page.get.return_value = None
        page.get_contents.return_value = content

        with patch.object(document_service, "MAX_PDF_CONTENT_OPERATIONS", 10):
            with self.assertRaisesRegex(DocumentLimitError, "troppe operazioni grafiche"):
                document_service._pdf_page_requires_visual_ocr(page)

    def test_tesseract_timeout_becomes_controlled_error(self) -> None:
        timeout = document_service.subprocess.TimeoutExpired(cmd=["tesseract"], timeout=120)
        with patch("privacy_guardian.document_service._run_bounded_subprocess", side_effect=timeout):
            with self.assertRaisesRegex(ValueError, "tempo massimo"):
                document_service._run_tesseract_tsv("tesseract", "page.png")

    def test_subprocess_output_is_stopped_at_the_budget(self) -> None:
        with patch.object(document_service, "MAX_SUBPROCESS_OUTPUT_BYTES", 1_024):
            with self.assertRaisesRegex(DocumentLimitError, "troppo output"):
                document_service._run_bounded_subprocess(
                    [sys.executable, "-c", "import sys; sys.stdout.write('x' * 100000)"],
                    check=False,
                    timeout=10,
                    output_error="troppo output",
                )

    def test_plain_text_input_is_bounded_before_analysis(self) -> None:
        path = self.base / "large.txt"
        path.write_text("x" * 20, encoding="utf-8")
        with patch.object(document_service, "MAX_EXTRACTED_TEXT_LENGTH", 10):
            with self.assertRaisesRegex(DocumentLimitError, "limite di testo"):
                load_document(path)

    def test_pdf_page_count_budget_rejects_excess(self) -> None:
        with patch.object(document_service, "MAX_PDF_PAGES", 2):
            with self.assertRaisesRegex(DocumentLimitError, "troppe pagine"):
                document_service._validate_pdf_page_count(3)


if __name__ == "__main__":
    unittest.main()
