from __future__ import annotations

import os
import re

from privacy_guardian.italian_locations import (
    contains_address_marker,
    is_legal_ner_false_positive,
    should_accept_ner_location,
)
from privacy_guardian.italian_privacy_engine import ItalianPrivacyRecognizer
from privacy_guardian.models import Finding


NER_MODELS = ("it_core_news_lg", "it_core_news_md", "it_core_news_sm")
NER_ENV_FLAG = "OMISSIS_NER"
NER_SCORE = 0.7
NER_LOCATION_SCORE = 0.78
_FOLLOWING_FIELD = re.compile(
    r"[\r\n]+[ \t]*(?:e-?mail|pec|telefono|cellulare|codice fiscale)\Z",
    re.IGNORECASE,
)
_FIELD_COLON = re.compile(r"[ \t]*:")


class NerPersonRecognizer:
    """Optional local spaCy NER for people and locations the rules cannot see.

    Enabled only when spaCy and an Italian model are installed; everything runs
    on the local machine, no external services. Set OMISSIS_NER=0 to disable.
    """

    def __init__(self, nlp) -> None:
        self._nlp = nlp

    @classmethod
    def create_if_available(cls, model_name: str | None = None) -> NerPersonRecognizer | None:
        if os.environ.get(NER_ENV_FLAG, "").strip().lower() in {"0", "false", "off", "no"}:
            if model_name is not None:
                raise RuntimeError(f"Il modello {model_name} è richiesto ma OMISSIS_NER disabilita il NER.")
            return None
        try:
            import spacy
        except ImportError as error:
            if model_name is not None:
                raise RuntimeError(f"Il modello {model_name} richiede spaCy installato in locale.") from error
            return None

        candidates = (model_name,) if model_name is not None else NER_MODELS
        for name in candidates:
            try:
                return cls(spacy.load(name))
            except OSError:
                continue
        if model_name is not None:
            raise RuntimeError(f"Il modello NER locale richiesto non è disponibile: {model_name}.")
        return None

    def analyze(self, text: str) -> list[Finding]:
        findings: list[Finding] = []
        for entity in self._nlp(text).ents:
            value = entity.text.strip()
            leading_space = len(entity.text) - len(entity.text.lstrip())
            start = entity.start_char + leading_space
            end = entity.start_char + len(entity.text.rstrip())
            if entity.label_ == "PER":
                # In forms the model can attach the label of the next field ("\nEmail:").
                # Preserve genuinely wrapped names when there is no field delimiter.
                if _FIELD_COLON.match(text, end):
                    field = _FOLLOWING_FIELD.search(value)
                    if field:
                        value = value[:field.start()].rstrip()
                        end = start + len(value)
                words = value.split(maxsplit=1)
                if len(words) == 2 and words[0].capitalize() in ItalianPrivacyRecognizer.PERSON_STOPWORDS:
                    value = words[1]
                    start = end - len(value)
                if self._looks_like_full_name(value):
                    findings.append(Finding("PERSON", start, end, NER_SCORE, source="ner_local"))
                continue
            if entity.label_ in {"LOC", "GPE"} and should_accept_ner_location(
                text, start, end, value
            ):
                findings.append(
                    Finding("LOCATION", start, end, NER_LOCATION_SCORE, source="ner_local")
                )
        return findings

    def _looks_like_full_name(self, name: str) -> bool:
        words = name.split()
        return (
            len(words) >= 2
            and not is_legal_ner_false_positive(name)
            and not contains_address_marker(name)
            and all(self._is_name_word(word) for word in words)
        )

    @staticmethod
    def _is_name_word(word: str) -> bool:
        """Accept normal name punctuation but reject merged CSV/email tokens."""
        normalized = word.replace("-", "").replace("'", "").replace("’", "")
        return bool(normalized) and word[0].isupper() and normalized.isalpha()
