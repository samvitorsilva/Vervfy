from pathlib import Path

from db import UploadJob


ROOT = Path(__file__).resolve().parents[1]


def test_upload_jobs_are_removed_by_user_foreign_key_cascade():
    foreign_keys = UploadJob.__table__.c.user_id.foreign_keys
    user_fk = next(fk for fk in foreign_keys if fk.target_fullname == "users.id")

    assert user_fk.ondelete == "CASCADE"


def test_account_deletion_does_not_delete_upload_jobs_as_runtime():
    source = (ROOT / "account_deletion.py").read_text(encoding="utf-8")

    assert "UploadJob" not in source
    assert "session.query(User).filter_by(id=user_id).delete" in source
