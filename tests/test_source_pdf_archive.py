"""
Test: source-PDF archive is gated by its own flag, not by the backup flag.

Covers _archive_pdf_to_r2 (SOURCE_PDF_ARCHIVE_ENABLED), the archive_existing_pdfs
CLI guard, and the removal of the unencrypted R2 upload from backup_data.py.
boto3 is replaced by a fake module, so no network request is made.
"""

from __future__ import annotations

import importlib
import sys
import types

import pytest

import config
from reliefweb_api import ingest_pipeline
from scripts import archive_existing_pdfs


class _FakeS3:
    def __init__(self):
        self.put_calls: list[dict] = []

    def put_object(self, **kwargs):
        self.put_calls.append(kwargs)


@pytest.fixture
def fake_boto3(monkeypatch):
    """Install a fake boto3 whose client() records every instance it creates."""
    clients: list[_FakeS3] = []

    def client(service, **kwargs):
        fake = _FakeS3()
        clients.append(fake)
        return fake

    module = types.ModuleType("boto3")
    module.client = client
    monkeypatch.setitem(sys.modules, "boto3", module)
    return clients


@pytest.fixture
def r2_credentials(monkeypatch):
    monkeypatch.setattr(config, "R2_ACCESS_KEY_ID", "test-key-id")
    monkeypatch.setattr(config, "R2_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setattr(config, "R2_BUCKET", "test-bucket")
    monkeypatch.setattr(config, "R2_ENDPOINT_URL", "https://r2.example.invalid")
    monkeypatch.setattr(config, "R2_BACKUP_PREFIX", "sightline-backups")


def test_backup_flag_alone_does_not_archive_source_pdfs(monkeypatch, r2_credentials, fake_boto3):
    monkeypatch.setattr(config, "R2_BACKUP_ENABLED", True)
    monkeypatch.setattr(config, "SOURCE_PDF_ARCHIVE_ENABLED", False)

    assert ingest_pipeline._archive_pdf_to_r2(42, b"%PDF-1.4 fake") is None
    assert fake_boto3 == []


def test_archive_flag_uploads_one_object(monkeypatch, r2_credentials, fake_boto3):
    monkeypatch.setattr(config, "R2_BACKUP_ENABLED", False)
    monkeypatch.setattr(config, "SOURCE_PDF_ARCHIVE_ENABLED", True)

    key = ingest_pipeline._archive_pdf_to_r2(42, b"%PDF-1.4 fake")

    assert key is not None and key.startswith("sightline-backups/source-pdfs/42-")
    assert len(fake_boto3) == 1
    assert len(fake_boto3[0].put_calls) == 1
    call = fake_boto3[0].put_calls[0]
    assert call["Bucket"] == "test-bucket"
    assert call["Key"] == key
    assert call["Body"] == b"%PDF-1.4 fake"
    assert call["ContentType"] == "application/pdf"


def test_archive_script_exits_2_without_flag(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SOURCE_PDF_ARCHIVE_ENABLED", False)
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "reliefweb.db"))

    def forbidden(*args, **kwargs):
        raise AssertionError("archive script must not open the DB or the network when the flag is off")

    monkeypatch.setattr(archive_existing_pdfs.sqlite3, "connect", forbidden)
    monkeypatch.setattr(archive_existing_pdfs, "retry_request", forbidden)

    with pytest.raises(SystemExit) as excinfo:
        archive_existing_pdfs.main()

    assert excinfo.value.code == 2


def test_backup_data_has_no_r2_upload():
    backup_data = importlib.import_module("scripts.backup_data")

    assert not hasattr(backup_data, "upload_r2")
