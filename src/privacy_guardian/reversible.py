from __future__ import annotations

import base64
import re
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
from typing import Iterable

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from privacy_guardian import __version__
from privacy_guardian.models import Finding
from privacy_guardian.persistence import atomic_write_bytes
from privacy_guardian.reporting import ENTITY_PLACEHOLDERS


MAP_SCHEMA_VERSION = 1
MAP_EXTENSION = ".omissis-map"
KDF_ITERATIONS = 390_000
MIN_MAP_PASSPHRASE_LENGTH = 12
MAX_MAP_PASSPHRASE_LENGTH = 1_024
MAX_MAP_FILE_BYTES = 4 * 1024 * 1024
MAX_MAP_PAYLOAD_BYTES = 2 * 1024 * 1024
MAX_MAP_ENTRIES = 10_000
MAX_MAP_PLACEHOLDER_LENGTH = 128
MAX_MAP_ENTITY_TYPE_LENGTH = 64
MAX_MAP_VALUE_LENGTH = 100_000
MAX_MAP_METADATA_LENGTH = 256
MAX_RESTORE_INPUT_LENGTH = 2_000_000
MAX_RESTORED_TEXT_LENGTH = 5_000_000
MAP_FORMAT = "omissis-reversible-map"
MAP_KDF = "PBKDF2HMAC-SHA256"
MAP_SALT_BYTES = 16
PLACEHOLDER_PATTERN = re.compile(r"<([A-Z_]+)_(\d+)>")
ENTITY_TYPE_PATTERN = re.compile(r"[A-Z_]+")
_BASE_TO_ENTITY = {base: entity for entity, base in ENTITY_PLACEHOLDERS.items()}


@dataclass(frozen=True)
class ReversibleMapEntry:
    placeholder: str
    entity_type: str
    value: str


@dataclass(frozen=True)
class ReversibleAnonymizationResult:
    text: str
    mapping: tuple[ReversibleMapEntry, ...]


class ReversibleMapError(ValueError):
    """Raised when a reversible map cannot be read or decrypted."""


class ReversibleAnonymizer:
    def __init__(self, entries: Iterable[ReversibleMapEntry] | None = None) -> None:
        self._entries: list[ReversibleMapEntry] = []
        self._seen: dict[tuple[str, str], str] = {}
        self._counts: Counter[str] = Counter()

        for entry in _validate_mapping_entries(entries if entries is not None else ()):
            self._entries.append(entry)
            self._seen[(entry.entity_type, entry.value)] = entry.placeholder
            self._counts[entry.entity_type] = max(self._counts[entry.entity_type], _placeholder_index(entry.placeholder))

    @property
    def mapping(self) -> tuple[ReversibleMapEntry, ...]:
        return tuple(self._entries)

    def reserve_placeholders(self, text: str) -> None:
        """Skip placeholder indexes already present verbatim in the text, so restore stays unambiguous."""
        for match in PLACEHOLDER_PATTERN.finditer(text):
            entity_type = _BASE_TO_ENTITY.get(match.group(1), match.group(1))
            index = int(match.group(2))
            if index > self._counts[entity_type]:
                self._counts[entity_type] = index

    def anonymize(self, text: str, findings: Iterable[Finding]) -> str:
        self.reserve_placeholders(text)
        chunks: list[str] = []
        cursor = 0

        for finding in sorted(findings, key=lambda item: item.start):
            if finding.start < cursor:
                continue
            value = text[finding.start : finding.end]
            chunks.append(text[cursor : finding.start])
            chunks.append(self.placeholder_for(finding.entity_type, value))
            cursor = finding.end

        chunks.append(text[cursor:])
        return "".join(chunks)

    def placeholder_for(self, entity_type: str, value: str) -> str:
        key = (entity_type, value)
        existing = self._seen.get(key)
        if existing:
            return existing

        self._counts[entity_type] += 1
        placeholder = numbered_placeholder(entity_type, self._counts[entity_type])
        self._seen[key] = placeholder
        self._entries.append(ReversibleMapEntry(placeholder=placeholder, entity_type=entity_type, value=value))
        return placeholder


def reversible_anonymize(
    text: str,
    findings: Iterable[Finding],
    entries: Iterable[ReversibleMapEntry] | None = None,
) -> ReversibleAnonymizationResult:
    anonymizer = ReversibleAnonymizer(entries)
    anonymized_text = anonymizer.anonymize(text, findings)
    return ReversibleAnonymizationResult(text=anonymized_text, mapping=anonymizer.mapping)


def numbered_placeholder(entity_type: str, index: int) -> str:
    base = ENTITY_PLACEHOLDERS.get(entity_type, entity_type)
    return f"<{base}_{index}>"


def restore_text(text: str, mapping: Iterable[ReversibleMapEntry]) -> str:
    if not isinstance(text, str):
        raise ReversibleMapError("Il testo da ripristinare non è valido.")
    if len(text) > MAX_RESTORE_INPUT_LENGTH:
        raise ReversibleMapError("Il testo da ripristinare è troppo grande.")

    entries = _validate_mapping_entries(mapping)
    replacements = {entry.placeholder: entry.value for entry in entries}
    restored_length = len(text)
    for match in PLACEHOLDER_PATTERN.finditer(text):
        replacement = replacements.get(match.group(0))
        if replacement is None:
            continue
        restored_length += len(replacement) - len(match.group(0))
        if restored_length > MAX_RESTORED_TEXT_LENGTH:
            raise ReversibleMapError("Il testo ripristinato supererebbe il limite di sicurezza.")

    return PLACEHOLDER_PATTERN.sub(
        lambda match: replacements.get(match.group(0), match.group(0)),
        text,
    )


def encrypt_mapping(mapping: Iterable[ReversibleMapEntry], passphrase: str) -> bytes:
    passphrase = _normalize_passphrase(passphrase, enforce_new_policy=True)
    try:
        entries = _validate_mapping_entries(mapping)
        payload = _mapping_payload(entries)
        if len(payload) > MAX_MAP_PAYLOAD_BYTES:
            raise ReversibleMapError("Il File di ripristino contiene troppi dati.")
        salt = secrets.token_bytes(MAP_SALT_BYTES)
        key = _derive_key(passphrase, salt)
        token = Fernet(key).encrypt(payload)
        envelope = {
            "schema_version": MAP_SCHEMA_VERSION,
            "format": MAP_FORMAT,
            "kdf": MAP_KDF,
            "iterations": KDF_ITERATIONS,
            "salt": base64.urlsafe_b64encode(salt).decode("ascii"),
            "token": token.decode("ascii"),
        }
        encoded = json.dumps(envelope, ensure_ascii=False, indent=2).encode("utf-8")
    except ReversibleMapError:
        raise
    except Exception as exc:
        raise ReversibleMapError("Non riesco a cifrare il File di ripristino.") from exc
    if len(encoded) > MAX_MAP_FILE_BYTES:
        raise ReversibleMapError("Il File di ripristino cifrato è troppo grande.")
    return encoded


def decrypt_mapping(data: bytes | str, passphrase: str) -> tuple[ReversibleMapEntry, ...]:
    passphrase = _normalize_passphrase(passphrase, enforce_new_policy=False)
    encoded = _bounded_map_data(data)

    try:
        envelope = json.loads(encoded.decode("utf-8"))
        if not isinstance(envelope, dict):
            raise ReversibleMapError("File di ripristino non valido.")
        _validate_envelope(envelope)
        salt = base64.b64decode(
            envelope["salt"].encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
        if len(salt) != MAP_SALT_BYTES:
            raise ReversibleMapError("File di ripristino non valido.")
        token = envelope["token"].encode("ascii")
    except ReversibleMapError:
        raise
    except Exception as exc:
        raise ReversibleMapError("File di ripristino non valido.") from exc

    try:
        payload = Fernet(_derive_key(passphrase, salt)).decrypt(token)
    except InvalidToken as exc:
        raise ReversibleMapError("Password errata o File di ripristino danneggiato.") from exc
    except Exception as exc:
        raise ReversibleMapError("File di ripristino non valido.") from exc

    if len(payload) > MAX_MAP_PAYLOAD_BYTES:
        raise ReversibleMapError("Il contenuto del File di ripristino è troppo grande.")
    return _decode_mapping_payload(payload)


def write_encrypted_mapping(path: str | Path, mapping: Iterable[ReversibleMapEntry], passphrase: str) -> None:
    try:
        target = Path(path)
        atomic_write_bytes(target, encrypt_mapping(mapping, passphrase))
    except ReversibleMapError:
        raise
    except Exception as exc:
        raise ReversibleMapError("Non riesco a salvare il File di ripristino.") from exc


def read_encrypted_mapping(path: str | Path, passphrase: str) -> tuple[ReversibleMapEntry, ...]:
    try:
        with Path(path).open("rb") as handle:
            data = handle.read(MAX_MAP_FILE_BYTES + 1)
        if len(data) > MAX_MAP_FILE_BYTES:
            raise ReversibleMapError("Il File di ripristino è troppo grande.")
    except ReversibleMapError:
        raise
    except Exception as exc:
        raise ReversibleMapError("Non riesco a leggere il File di ripristino.") from exc
    return decrypt_mapping(data, passphrase)


def _mapping_payload(mapping: Iterable[ReversibleMapEntry]) -> bytes:
    payload = {
        "schema_version": MAP_SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "app": "OMISSIS",
        "app_version": __version__,
        "entries": [asdict(entry) for entry in mapping],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _bounded_map_data(data: bytes | str) -> bytes:
    try:
        if isinstance(data, bytes):
            encoded = data
        elif isinstance(data, str):
            encoded = data.encode("utf-8")
        else:
            raise TypeError("unsupported map data")
    except Exception as exc:
        raise ReversibleMapError("File di ripristino non valido.") from exc
    if len(encoded) > MAX_MAP_FILE_BYTES:
        raise ReversibleMapError("Il File di ripristino è troppo grande.")
    return encoded


def _validate_envelope(envelope: dict[str, object]) -> None:
    schema_version = envelope.get("schema_version")
    iterations = envelope.get("iterations")
    if type(schema_version) is not int or schema_version != MAP_SCHEMA_VERSION:
        raise ReversibleMapError("Versione del File di ripristino non supportata.")
    if envelope.get("format") != MAP_FORMAT or envelope.get("kdf") != MAP_KDF:
        raise ReversibleMapError("File di ripristino non valido.")
    if type(iterations) is not int or iterations != KDF_ITERATIONS:
        raise ReversibleMapError("File di ripristino non valido.")
    for field in ("salt", "token"):
        value = envelope.get(field)
        if not isinstance(value, str) or not value:
            raise ReversibleMapError("File di ripristino non valido.")


def _decode_mapping_payload(payload: bytes) -> tuple[ReversibleMapEntry, ...]:
    try:
        decoded = json.loads(payload.decode("utf-8"))
        if not isinstance(decoded, dict):
            raise ReversibleMapError("Contenuto del File di ripristino non valido.")
        schema_version = decoded.get("schema_version")
        if type(schema_version) is not int or schema_version != MAP_SCHEMA_VERSION:
            raise ReversibleMapError("Versione interna del File di ripristino non supportata.")
        if decoded.get("app") != "OMISSIS":
            raise ReversibleMapError("Contenuto del File di ripristino non valido.")
        for field in ("created_at", "app_version"):
            value = decoded.get(field)
            if not isinstance(value, str) or not value or len(value) > MAX_MAP_METADATA_LENGTH:
                raise ReversibleMapError("Contenuto del File di ripristino non valido.")
        raw_entries = decoded.get("entries")
        if not isinstance(raw_entries, list):
            raise ReversibleMapError("Elenco del File di ripristino non valido.")
        if len(raw_entries) > MAX_MAP_ENTRIES:
            raise ReversibleMapError("Il File di ripristino contiene troppe voci.")

        entries: list[ReversibleMapEntry] = []
        for raw_entry in raw_entries:
            if not isinstance(raw_entry, dict):
                raise ReversibleMapError("Voce del File di ripristino non valida.")
            placeholder = raw_entry.get("placeholder")
            entity_type = raw_entry.get("entity_type")
            value = raw_entry.get("value")
            if not all(isinstance(field, str) for field in (placeholder, entity_type, value)):
                raise ReversibleMapError("Voce del File di ripristino non valida.")
            entries.append(
                ReversibleMapEntry(
                    placeholder=placeholder,
                    entity_type=entity_type,
                    value=value,
                )
            )
        return _validate_mapping_entries(entries)
    except ReversibleMapError:
        raise
    except Exception as exc:
        raise ReversibleMapError("Contenuto del File di ripristino non valido.") from exc


def _validate_mapping_entries(mapping: Iterable[ReversibleMapEntry]) -> tuple[ReversibleMapEntry, ...]:
    validated: list[ReversibleMapEntry] = []
    placeholders: set[str] = set()
    values: set[tuple[str, str]] = set()
    try:
        for entry in mapping:
            if len(validated) >= MAX_MAP_ENTRIES:
                raise ReversibleMapError("Il File di ripristino contiene troppe voci.")
            if not isinstance(entry, ReversibleMapEntry):
                raise ReversibleMapError("Voce del File di ripristino non valida.")
            if not all(
                isinstance(field, str)
                for field in (entry.placeholder, entry.entity_type, entry.value)
            ):
                raise ReversibleMapError("Voce del File di ripristino non valida.")
            if not entry.value or len(entry.value) > MAX_MAP_VALUE_LENGTH:
                raise ReversibleMapError("Valore del File di ripristino non valido o troppo lungo.")
            if not entry.entity_type or len(entry.entity_type) > MAX_MAP_ENTITY_TYPE_LENGTH:
                raise ReversibleMapError("Tipo del File di ripristino non valido.")
            if ENTITY_TYPE_PATTERN.fullmatch(entry.entity_type) is None:
                raise ReversibleMapError("Tipo del File di ripristino non valido.")
            if not entry.placeholder or len(entry.placeholder) > MAX_MAP_PLACEHOLDER_LENGTH:
                raise ReversibleMapError("Segnaposto del File di ripristino non valido.")
            match = PLACEHOLDER_PATTERN.fullmatch(entry.placeholder)
            expected_base = ENTITY_PLACEHOLDERS.get(entry.entity_type, entry.entity_type)
            if match is None or match.group(1) != expected_base or int(match.group(2)) < 1:
                raise ReversibleMapError("Segnaposto incoerente nel File di ripristino.")
            pair = (entry.entity_type, entry.value)
            if entry.placeholder in placeholders or pair in values:
                raise ReversibleMapError("Voci duplicate nel File di ripristino.")
            placeholders.add(entry.placeholder)
            values.add(pair)
            validated.append(entry)
    except ReversibleMapError:
        raise
    except Exception as exc:
        raise ReversibleMapError("Elenco del File di ripristino non valido.") from exc
    return tuple(validated)


def _normalize_passphrase(passphrase: str, *, enforce_new_policy: bool) -> str:
    if not isinstance(passphrase, str):
        raise ReversibleMapError("Password del File di ripristino non valida.")
    normalized = passphrase.strip()
    if not normalized:
        action = "cifrare" if enforce_new_policy else "aprire"
        raise ReversibleMapError(f"Serve una password per {action} il File di ripristino.")
    if enforce_new_policy and len(normalized) < MIN_MAP_PASSPHRASE_LENGTH:
        raise ReversibleMapError(
            f"Scegli una password di almeno {MIN_MAP_PASSPHRASE_LENGTH} caratteri per il File di ripristino."
        )
    if len(normalized) > MAX_MAP_PASSPHRASE_LENGTH:
        raise ReversibleMapError("La password del File di ripristino è troppo lunga.")
    return normalized


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=KDF_ITERATIONS,
    )
    return base64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8")))


def _placeholder_index(placeholder: str) -> int:
    try:
        return int(placeholder.rsplit("_", 1)[1].rstrip(">"))
    except (IndexError, ValueError):
        return 0
