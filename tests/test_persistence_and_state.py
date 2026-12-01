from __future__ import annotations

import base64
from dataclasses import replace
import json
import os
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest import mock

from cryptography.fernet import Fernet

from privacy_guardian.activity_log import (
    ActivityLogEntry,
    ActivityLogSettings,
    clear_activity_log,
    load_activity_entries,
    record_activity,
    save_activity_settings,
)
from privacy_guardian.models import Finding
from privacy_guardian.persistence import atomic_write_bytes
from privacy_guardian.reversible import (
    KDF_ITERATIONS,
    MAX_MAP_PASSPHRASE_LENGTH,
    MAP_SCHEMA_VERSION,
    ReversibleMapEntry,
    ReversibleMapError,
    _derive_key,
    decrypt_mapping,
    encrypt_mapping,
    read_encrypted_mapping,
    restore_text,
    write_encrypted_mapping,
)
from privacy_guardian.workflow_state import selection_fingerprint, source_fingerprint


class AtomicPersistenceTests(unittest.TestCase):
    def test_failed_replace_keeps_previous_file_and_removes_temporary_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "result.txt"
            target.write_bytes(b"previous")

            with mock.patch("privacy_guardian.persistence.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    atomic_write_bytes(target, b"new")

            self.assertEqual(target.read_bytes(), b"previous")
            self.assertEqual(list(Path(directory).glob(".*.tmp")), [])

    def test_reversible_map_is_atomic_private_and_readable(self) -> None:
        mapping = (ReversibleMapEntry("<PERSONA_1>", "PERSON", "Mario Rossi"),)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "session.omissis-map"
            write_encrypted_mapping(target, mapping, "password locale")

            self.assertEqual(read_encrypted_mapping(target, "password locale"), mapping)
            if os.name != "nt":
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)


class ReversibleMapSecurityTests(unittest.TestCase):
    password = "password locale sicura"

    def setUp(self) -> None:
        self.mapping = (ReversibleMapEntry("<PERSONA_1>", "PERSON", "Mario Rossi"),)

    def _encrypted_payload(self, payload: object, password: str | None = None) -> bytes:
        salt = secrets.token_bytes(16)
        token = Fernet(_derive_key(password or self.password, salt)).encrypt(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        envelope = {
            "schema_version": MAP_SCHEMA_VERSION,
            "format": "omissis-reversible-map",
            "kdf": "PBKDF2HMAC-SHA256",
            "iterations": KDF_ITERATIONS,
            "salt": base64.urlsafe_b64encode(salt).decode("ascii"),
            "token": token.decode("ascii"),
        }
        return json.dumps(envelope).encode("utf-8")

    def _payload(self, entries: object) -> dict[str, object]:
        return {
            "schema_version": MAP_SCHEMA_VERSION,
            "created_at": "2026-08-12T10:00:00+00:00",
            "app": "OMISSIS",
            "app_version": "0.6.22",
            "entries": entries,
        }

    def test_new_encryption_rejects_a_weak_passphrase(self) -> None:
        with self.assertRaisesRegex(ReversibleMapError, "almeno"):
            encrypt_mapping(self.mapping, "debole")

    def test_decryption_keeps_supporting_v1_maps_with_a_legacy_weak_passphrase(self) -> None:
        legacy_map = self._encrypted_payload(
            self._payload(
                [{"placeholder": "<PERSONA_1>", "entity_type": "PERSON", "value": "Mario Rossi"}]
            ),
            password="debole",
        )

        self.assertEqual(decrypt_mapping(legacy_map, "debole"), self.mapping)

    def test_decryption_rejects_an_excessively_long_passphrase_before_kdf(self) -> None:
        with mock.patch("privacy_guardian.reversible._derive_key") as derive_key:
            with self.assertRaisesRegex(ReversibleMapError, "troppo lunga"):
                decrypt_mapping(b"{}", "x" * (MAX_MAP_PASSPHRASE_LENGTH + 1))
        derive_key.assert_not_called()

    def test_restore_is_one_pass_and_does_not_interpret_inserted_placeholders(self) -> None:
        mapping = (
            ReversibleMapEntry("<PERSONA_1>", "PERSON", "<EMAIL_1><EMAIL_1>"),
            ReversibleMapEntry("<EMAIL_1>", "EMAIL_ADDRESS", "mario@example.com"),
        )

        self.assertEqual(restore_text("Ciao <PERSONA_1>", mapping), "Ciao <EMAIL_1><EMAIL_1>")

    def test_decrypt_rejects_invalid_outer_schema_with_domain_errors(self) -> None:
        for malformed in (
            b"[]",
            b'{"schema_version":true}',
            b'{"schema_version":1,"format":"other","kdf":"PBKDF2HMAC-SHA256",'
            b'"iterations":390000,"salt":"bad","token":"bad"}',
        ):
            with self.subTest(malformed=malformed):
                with self.assertRaises(ReversibleMapError):
                    decrypt_mapping(malformed, self.password)

        with self.assertRaises(ReversibleMapError):
            decrypt_mapping(object(), self.password)  # type: ignore[arg-type]
        with self.assertRaises(ReversibleMapError):
            encrypt_mapping(
                (ReversibleMapEntry("<PERSONA_1>", "PERSON", "\ud800"),),
                self.password,
            )

    def test_decrypt_rejects_invalid_entries_and_ambiguous_duplicates(self) -> None:
        invalid_entries = (
            "not-a-list",
            ["not-an-object"],
            [{"placeholder": "<PERSONA_1>", "entity_type": "PERSON", "value": 7}],
            [{"placeholder": "<EMAIL_1>", "entity_type": "PERSON", "value": "Mario Rossi"}],
            [
                {"placeholder": "<PERSONA_1>", "entity_type": "PERSON", "value": "Mario Rossi"},
                {"placeholder": "<PERSONA_1>", "entity_type": "PERSON", "value": "Maria Bianchi"},
            ],
            [
                {"placeholder": "<PERSONA_1>", "entity_type": "PERSON", "value": "Mario Rossi"},
                {"placeholder": "<PERSONA_2>", "entity_type": "PERSON", "value": "Mario Rossi"},
            ],
        )

        for entries in invalid_entries:
            with self.subTest(entries=entries):
                with self.assertRaises(ReversibleMapError):
                    decrypt_mapping(self._encrypted_payload(self._payload(entries)), self.password)

    def test_decrypt_enforces_file_payload_entry_and_string_limits(self) -> None:
        valid_entries = [
            {"placeholder": "<PERSONA_1>", "entity_type": "PERSON", "value": "Mario Rossi"},
            {"placeholder": "<EMAIL_1>", "entity_type": "EMAIL_ADDRESS", "value": "mario@example.com"},
        ]
        encrypted = self._encrypted_payload(self._payload(valid_entries[:1]))

        with mock.patch("privacy_guardian.reversible.MAX_MAP_FILE_BYTES", len(encrypted) - 1):
            with self.assertRaises(ReversibleMapError):
                decrypt_mapping(encrypted, self.password)
        with mock.patch("privacy_guardian.reversible.MAX_MAP_PAYLOAD_BYTES", 16):
            with self.assertRaises(ReversibleMapError):
                decrypt_mapping(encrypted, self.password)
        with mock.patch("privacy_guardian.reversible.MAX_MAP_ENTRIES", 1):
            with self.assertRaises(ReversibleMapError):
                decrypt_mapping(self._encrypted_payload(self._payload(valid_entries)), self.password)
        with mock.patch("privacy_guardian.reversible.MAX_MAP_VALUE_LENGTH", 5):
            with self.assertRaises(ReversibleMapError):
                decrypt_mapping(encrypted, self.password)

    def test_read_and_restore_enforce_bounded_input_and_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "oversized.omissis-map"
            path.write_bytes(b"x" * 9)
            with mock.patch("privacy_guardian.reversible.MAX_MAP_FILE_BYTES", 8):
                with self.assertRaises(ReversibleMapError):
                    read_encrypted_mapping(path, self.password)

        with mock.patch("privacy_guardian.reversible.MAX_RESTORE_INPUT_LENGTH", 5):
            with self.assertRaises(ReversibleMapError):
                restore_text("troppo lungo", self.mapping)
        with mock.patch("privacy_guardian.reversible.MAX_RESTORED_TEXT_LENGTH", 5):
            with self.assertRaises(ReversibleMapError):
                restore_text("<PERSONA_1>", self.mapping)


class ActivityLogControlTests(unittest.TestCase):
    def _entry(self, timestamp: str = "2026-07-28T10:00:00+00:00") -> ActivityLogEntry:
        return ActivityLogEntry(
            schema_version=1,
            timestamp=timestamp,
            action="analysis",
            action_label="Analisi",
            source_kind="pasted_text",
            source_label="Testo incollato",
            mode="maximum",
            mode_label="Massima protezione",
            total_findings=1,
            finding_counts={"PERSON": 1},
        )

    def test_disabled_log_does_not_create_activity_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "activity-log.jsonl"
            settings_path = log_path.with_name("activity-settings.json")
            save_activity_settings(ActivityLogSettings(enabled=False), settings_path)

            record_activity(self._entry(), log_path)

            self.assertFalse(log_path.exists())

    def test_retention_and_clear_are_applied_locally(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "activity-log.jsonl"
            settings_path = log_path.with_name("activity-settings.json")
            save_activity_settings(
                ActivityLogSettings(enabled=True, retention_entries=50),
                settings_path,
            )

            for index in range(55):
                record_activity(
                    replace(self._entry(), timestamp=f"2026-07-28T10:{index:02d}:00+00:00"),
                    log_path,
                )

            entries = load_activity_entries(log_path)
            self.assertEqual(len(entries), 50)
            self.assertEqual(entries[0]["timestamp"], "2026-07-28T10:05:00+00:00")
            clear_activity_log(log_path)
            self.assertEqual(load_activity_entries(log_path), [])


class WorkflowIdentityTests(unittest.TestCase):
    def test_source_and_selection_fingerprints_change_only_with_relevant_state(self) -> None:
        findings = [Finding("PERSON", 0, 11, 0.95)]

        self.assertEqual(source_fingerprint("Mario Rossi"), source_fingerprint("Mario Rossi"))
        self.assertNotEqual(source_fingerprint("Mario Rossi"), source_fingerprint("Mario Bianchi"))
        self.assertNotEqual(
            selection_fingerprint(findings, [True]),
            selection_fingerprint(findings, [False]),
        )


if __name__ == "__main__":
    unittest.main()
