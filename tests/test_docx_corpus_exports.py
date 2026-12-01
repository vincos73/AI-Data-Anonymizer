from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from privacy_guardian.document_service import anonymize_loaded_document, load_document
from privacy_guardian.privacy_engine import PrivacyEngine


CORPUS = Path(__file__).resolve().parents[1] / "documenti_di_prova" / "corpus_multisettore"


class DocxCorpusExportTest(unittest.TestCase):
    def test_reopened_word_files_match_the_review_and_protect_expected_values(self) -> None:
        manifest = json.loads((CORPUS / "manifest.json").read_text(encoding="utf-8"))
        cases = [case for case in manifest["cases"] if case["file"].endswith(".docx")]
        self.assertTrue(cases)
        self.assertEqual({case["file"] for case in cases}, {path.name for path in CORPUS.glob("*.docx")})

        engine = PrivacyEngine()
        with tempfile.TemporaryDirectory() as directory:
            for case in cases:
                with self.subTest(document=case["id"]):
                    source = load_document(CORPUS / case["file"])
                    reviewed = engine.analyze(source.text, "maximum")
                    preview = engine.anonymize(source.text, source.output_findings(reviewed), "maximum")
                    result = anonymize_loaded_document(source, engine, "maximum", findings=reviewed)
                    saved_path = Path(directory) / result.filename
                    saved_path.write_bytes(result.data)
                    reopened = load_document(saved_path).text

                    self.assertEqual(reopened, preview)
                    for field in case["expected_remove"]:
                        value = field["value"]
                        # Match short cadastral numbers as whole values, even next to punctuation.
                        pattern = re.compile(r"(?<!\w)" + re.escape(value) + r"(?!\w)", re.IGNORECASE)
                        self.assertRegex(source.text, pattern)
                        self.assertNotRegex(reopened, pattern)
                    for value in case["must_remain"]:
                        self.assertIn(value, reopened)
                    if case["id"] == "LEG-01":
                        self.assertNotIn("4567/2026", reopened)


if __name__ == "__main__":
    unittest.main()
