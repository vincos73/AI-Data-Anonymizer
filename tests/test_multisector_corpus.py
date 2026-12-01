from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from privacy_guardian.models import Finding
from scripts.evaluate_multisector_corpus import expected_value_status, main


class MultisectorCorpusEvaluatorTest(unittest.TestCase):
    def test_repeated_value_may_be_covered_by_more_than_one_sensitive_type(self) -> None:
        text = "Bologna\nResidenza: Via Bologna 3"
        findings = [
            Finding("LOCATION", 0, 7, 0.9),
            Finding("ADDRESS", 19, len(text), 0.9),
        ]

        self.assertEqual(
            expected_value_status(text, findings, "Bologna", "LOCATION"),
            "detected",
        )

    def test_partial_coverage_is_reported_as_a_leak(self) -> None:
        text = "Fascicolo RG 4567/2026"
        start = text.index("RG 4567/2026")
        findings = [Finding("ADDRESS", start, start + 2, 0.8)]

        self.assertEqual(
            expected_value_status(
                text,
                findings,
                "RG 4567/2026",
                "PROTOCOL_CASE_NUMBER",
            ),
            "leaked",
        )

    def test_terminal_organization_period_may_remain_outside_span(self) -> None:
        text = "Rete Sicura S.p.A."
        findings = [Finding("ORGANIZATION", 0, len(text) - 1, 0.9)]

        self.assertEqual(
            expected_value_status(text, findings, text, "ORGANIZATION"),
            "detected",
        )

    def test_required_small_model_cannot_silently_fall_back(self) -> None:
        spacy = Mock()
        spacy.load.side_effect = OSError("Modello non installato")
        message = StringIO()
        with patch.dict(sys.modules, {"spacy": spacy}), patch.dict(os.environ, {"OMISSIS_NER": "1"}):
            with redirect_stderr(message), self.assertRaises(SystemExit) as raised:
                main(["--ner-model", "it_core_news_sm"])
        self.assertNotEqual(raised.exception.code, 0)
        self.assertIn("it_core_news_sm", message.getvalue())
        spacy.load.assert_called_once_with("it_core_news_sm")

    def test_strict_reports_unextracted_values_and_keeps_reports_separate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            corpus = Path(directory) / "corpus"
            reports = Path(directory) / "report"
            corpus.mkdir()
            (corpus / "caso.txt").write_text("ufficio aperto", encoding="utf-8")
            case = {
                "id": "SINT-01",
                "sector": "test",
                "file": "caso.txt",
                "expected_remove": [{"value": "Aldo Fittizio", "entity_type": "PERSON"}],
                "must_remain": ["ufficio aperto", "orario serale"],
            }
            (corpus / "manifest.json").write_text(json.dumps({"cases": [case]}), encoding="utf-8")
            with patch("scripts.evaluate_multisector_corpus.CORPUS_DIR", corpus):
                with patch.dict(os.environ, {"OMISSIS_NER": "0"}), redirect_stdout(StringIO()):
                    result = main(["--strict", "--output-dir", str(reports)])
            self.assertEqual(result, 1)
            self.assertFalse(list(corpus.glob("baseline_*")))
            report = json.loads(next(reports.glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(report["summary"], {"not_extracted": 2, "preserved": 1})
            self.assertEqual(report["metrics"]["preservation_rate_percent"], 50.0)
            self.assertTrue(next(reports.glob("*.md")).is_file())


if __name__ == "__main__":
    unittest.main()
