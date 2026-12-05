import logging
from io import StringIO
from unittest.mock import patch

import pytest
import db
from credential_redaction import redact_database_credentials


def test_database_exception_logs_hide_encoded_and_decoded_password():
    output = StringIO()
    handler = logging.StreamHandler(output)
    logger = logging.getLogger("credential-regression")
    logger.addHandler(handler)
    try:
        with patch.dict("os.environ", {"DATABASE_URL": "postgresql://app:sentinel%40secret@localhost/db"}):
            try:
                raise RuntimeError("driver rejected sentinel@secret")
            except RuntimeError:
                logger.exception("connection %s", "postgresql://app:sentinel%40secret@localhost/db")
        assert "sentinel" not in output.getvalue()
        assert "RuntimeError" in output.getvalue()
    finally:
        logger.removeHandler(handler)


@pytest.mark.parametrize("value", ["postgresql://u:sentinel@host:sentinel/db", "sentinel-invalid-url"])
def test_invalid_configuration_errors_do_not_include_credentials(value):
    with patch.dict("os.environ", {"DATABASE_URL": value}):
        with pytest.raises(RuntimeError, match="Invalid DATABASE_URL") as error:
            db.database_url()
        assert "sentinel" not in str(error.value)
        assert error.value.__suppress_context__


def test_unconfigured_url_and_libpq_password_are_redacted():
    assert "sentinel" not in redact_database_credentials("postgresql+psycopg://u:sentinel@host/db password='sentinel secret'")
    assert db.engine.hide_parameters


def test_database_failure_response_is_generic():
    import asyncio
    import server
    from sqlalchemy.exc import OperationalError
    error = OperationalError("query", {}, RuntimeError("sentinel-password"))
    response = asyncio.run(server.database_error_response(None, error))
    assert response.status_code == 503
    assert b"sentinel" not in response.body
