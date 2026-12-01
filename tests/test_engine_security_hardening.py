from __future__ import annotations

import re
import unittest
from unittest.mock import patch

from privacy_guardian.italian_privacy_engine import ItalianPrivacyRecognizer
from privacy_guardian.models import Finding


class _CountingFinding:
    """Finding-compatible object that counts interval-boundary inspections."""

    def __init__(self, start: int, end: int, reads: list[int]) -> None:
        self._start = start
        self._end = end
        self._reads = reads
        self.entity_type = "PERSON"
        self.score = 0.75
        self.source = "coreference"

    @property
    def start(self) -> int:
        self._reads[0] += 1
        return self._start

    @property
    def end(self) -> int:
        self._reads[0] += 1
        return self._end


class EngineSecurityHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.recognizer = ItalianPrivacyRecognizer()

    @staticmethod
    def _alpha_suffix(value: int) -> str:
        letters: list[str] = []
        while True:
            value, remainder = divmod(value, 26)
            letters.append(chr(ord("a") + remainder))
            if value == 0:
                return "".join(reversed(letters))
            value -= 1

    def test_coreference_propagation_scans_text_once_for_many_candidates(self) -> None:
        names = [f"Mario Cognome{self._alpha_suffix(index)}" for index in range(64)]
        anchors = " | ".join(names)
        text = f"{anchors}\n" + " | ".join(names)
        findings: list[Finding] = []
        cursor = 0
        for name in names:
            start = text.index(name, cursor)
            findings.append(Finding("PERSON", start, start + len(name), 0.84))
            cursor = start + len(name)

        with patch(
            "privacy_guardian.italian_privacy_engine.re.finditer",
            wraps=re.finditer,
        ) as full_text_scans:
            result = self.recognizer.propagate_person_coreferences(text, findings)

        people = [finding for finding in result if finding.entity_type == "PERSON"]
        self.assertEqual(len(people), len(names) * 2)
        self.assertEqual(sum(finding.source == "coreference" for finding in people), len(names))
        self.assertLessEqual(
            full_text_scans.call_count,
            1,
            "Il numero di scansioni integrali non deve crescere con i candidati PERSON.",
        )

    def test_coreference_preserves_non_overlapping_surname_when_full_name_is_blocked(self) -> None:
        text = "Mario Rossi saluta. Il sig. Mario Rossi firma. Rossi replica."
        anchor_start = text.index("Mario Rossi", text.index("Il sig."))
        findings = [
            Finding("ADDRESS", 0, len("Mario"), 0.9),
            Finding(
                "PERSON",
                anchor_start,
                anchor_start + len("Mario Rossi"),
                0.84,
                source="italian_rules",
            ),
        ]

        result = self.recognizer.propagate_person_coreferences(text, findings)
        people = [
            (text[finding.start : finding.end], finding.source)
            for finding in result
            if finding.entity_type == "PERSON"
        ]

        self.assertEqual(
            people,
            [
                ("Rossi", "coreference"),
                ("Mario Rossi", "italian_rules"),
                ("Rossi", "coreference"),
            ],
        )

    def test_dedupe_uses_a_linear_number_of_interval_inspections_after_sorting(self) -> None:
        reads = [0]
        findings = [_CountingFinding(index * 2, index * 2 + 1, reads) for index in range(256)]

        result = self.recognizer.dedupe(findings)  # type: ignore[arg-type]

        self.assertEqual(result, findings)
        self.assertLessEqual(
            reads[0],
            len(findings) * 32,
            "Dopo l'ordinamento, il dedupe non deve confrontare ogni intervallo con tutti i precedenti.",
        )


if __name__ == "__main__":
    unittest.main()
