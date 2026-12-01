from __future__ import annotations

from bisect import bisect_right
from typing import Iterable

from privacy_guardian import __version__
from privacy_guardian.italian_privacy_engine import ItalianPrivacyRecognizer
from privacy_guardian.models import AnonymizationMode, Finding, validate_anonymization_mode
from privacy_guardian.ner_recognizer import NerPersonRecognizer
from privacy_guardian.reversible import ReversibleAnonymizationResult, ReversibleMapEntry, reversible_anonymize


class PrivacyEngine:
    """Italian-first privacy engine for local anonymization."""

    def __init__(self, *, ner_model: str | None = None) -> None:
        self._recognizer = ItalianPrivacyRecognizer()
        self._ner = NerPersonRecognizer.create_if_available(ner_model)
        self.ner_active = self._ner is not None
        self.status = f"v{__version__} · NER locale attivo" if self._ner else f"v{__version__}"

    def analyze(self, text: str, mode: AnonymizationMode | str = "standard") -> list[Finding]:
        findings = self._recognizer.analyze(text, validate_anonymization_mode(mode))
        if self._ner:
            findings = self._merge_ner_findings(text, findings, self._ner.analyze(text))
        return self._recognizer.propagate_person_coreferences(text, findings)

    def _merge_ner_findings(self, text: str, rules: list[Finding], predictions: list[Finding]) -> list[Finding]:
        """Keep complete rule matches while allowing NER to recognize longer names."""
        # The rules return disjoint spans in reading order, so their ends are also sorted.
        rule_ends = [rule.end for rule in rules]
        merged = rules.copy()
        for prediction in predictions:
            index = bisect_right(rule_ends, prediction.start)
            if index == len(rules) or rules[index].start >= prediction.end:
                merged.append(prediction)
                continue

            rule = rules[index]
            if (
                prediction.start > rule.start
                or prediction.end < rule.end
                or (prediction.start == rule.start and prediction.end == rule.end)
                or (index + 1 < len(rules) and rules[index + 1].start < prediction.end)
            ):
                continue
            if prediction.entity_type == rule.entity_type:
                merged.append(prediction)
            elif prediction.entity_type == "PERSON" and rule.source == "location_dictionary":
                # A surname can also be a region (e.g. Kenneth Calabria). A tab or
                # line break instead may separate a name field from a location field.
                name = text[prediction.start:prediction.end]
                if "\t" not in name and len(name.splitlines()) == 1:
                    merged.append(prediction)
        return self._recognizer.dedupe(merged)

    def analyze_rules_only(
        self,
        text: str,
        mode: AnonymizationMode | str = "standard",
    ) -> list[Finding]:
        """Analyze structured machine fields without invoking the statistical NER model."""
        findings = self._recognizer.analyze(text, validate_anonymization_mode(mode))
        return self._recognizer.propagate_person_coreferences(text, findings)

    def anonymize(
        self,
        text: str,
        findings: Iterable[Finding] | None = None,
        mode: AnonymizationMode | str = "standard",
    ) -> str:
        mode = validate_anonymization_mode(mode)
        findings = list(findings if findings is not None else self.analyze(text, mode))
        if mode == "reversible":
            return reversible_anonymize(text, findings).text
        return self._recognizer.anonymize(text, findings, mode)

    def anonymize_reversible(
        self,
        text: str,
        findings: Iterable[Finding] | None = None,
        entries: Iterable[ReversibleMapEntry] | None = None,
    ) -> ReversibleAnonymizationResult:
        findings = list(findings if findings is not None else self.analyze(text, "reversible"))
        return reversible_anonymize(text, findings, entries)
