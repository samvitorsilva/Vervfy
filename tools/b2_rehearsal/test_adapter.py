"""No sockets, hosted accounts or credentials: actual botocore request validation."""

import concurrent.futures
import dataclasses
import hashlib
import io
import uuid
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from botocore.config import Config
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

from tools.b2_rehearsal.adapter import (
    B2Rehearsal,
    Ledger,
    RehearsalError,
    Settings,
    live_client,
)
from tools.b2_rehearsal.run import tone

DATA = tone()
VERSION = "synthetic-version-1"


@pytest.fixture
def lab(tmp_path):
    settings = Settings("us-west-004", "vervfy-b2-test-synthetic", uuid.uuid4())
    client = boto3.client(
        "s3",
        region_name=settings.region,
        endpoint_url=settings.endpoint,
        aws_access_key_id="synthetic-key",
        aws_secret_access_key="synthetic-secret",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )
    yield B2Rehearsal(settings, Ledger(tmp_path / "ledger.sqlite", settings), client)
    client.close()


def acl(stub, lab, public=False):
    grantee = (
        {"Type": "Group", "URI": "http://acs.amazonaws.com/groups/global/AllUsers"}
        if public
        else {"Type": "CanonicalUser", "ID": "owner"}
    )
    stub.add_response(
        "get_bucket_acl",
        {
            "Owner": {"ID": "owner"},
            "Grants": [{"Grantee": grantee, "Permission": "FULL_CONTROL"}],
        },
        {"Bucket": lab.settings.bucket},
    )
    if not public:
        stub.add_response(
            "list_object_versions",
            {"IsTruncated": False, "Versions": []},
            {"Bucket": lab.settings.bucket, "MaxKeys": 1000},
        )


def get_response(
    data=DATA, version=VERSION, status=200, length=None, content_range=None
):
    result = {
        "VersionId": version,
        "ContentLength": len(data) if length is None else length,
        "ResponseMetadata": {"HTTPStatusCode": status},
        "Body": StreamingBody(io.BytesIO(data), len(data)),
    }
    if content_range:
        result["ContentRange"] = content_range
    return result


def upload_stubs(stub, lab, verification=None):
    acl(stub, lab)
    stub.add_response(
        "put_object",
        {"VersionId": VERSION, "ResponseMetadata": {"HTTPStatusCode": 200}},
        {
            "Bucket": lab.settings.bucket,
            "Key": ANY,
            "Body": DATA,
            "ContentLength": len(DATA),
            "ContentType": "audio/wav",
            "CacheControl": "private, no-store, max-age=0, must-revalidate",
            "Metadata": {"sha256": hashlib.sha256(DATA).hexdigest()},
        },
    )
    stub.add_response(
        "get_object",
        verification or get_response(),
        {"Bucket": lab.settings.bucket, "Key": ANY, "VersionId": VERSION},
    )


def states(lab):
    with lab.ledger.connect() as db:
        return db.execute("SELECT size,state,version FROM objects").fetchall()


def test_upload_verifies_bytes_and_pins_playback_and_ranges(lab):
    with Stubber(lab.client) as stub:
        upload_stubs(stub, lab)
        key = lab.upload("synthetic-a", DATA)
        stub.add_response(
            "get_object",
            get_response(
                DATA[:44], status=206, content_range=f"bytes 0-43/{len(DATA)}"
            ),
            {
                "Bucket": lab.settings.bucket,
                "Key": key,
                "VersionId": VERSION,
                "Range": "bytes=0-43",
            },
        )
        assert lab.download("synthetic-a", key, (0, 43)) == DATA[:44]
        url = urlsplit(lab.playback_url("synthetic-a", key))
        query = parse_qs(url.query)
        assert url.netloc == "s3.us-west-004.backblazeb2.com"
        assert query["versionId"] == [VERSION]
        assert query["X-Amz-Expires"] == ["60"]
        assert query["response-cache-control"] == [
            "private, no-store, max-age=0, must-revalidate"
        ]
        assert "synthetic-secret" not in url.geturl()
        with pytest.raises(RehearsalError):
            lab.playback_url("synthetic-b", key)
        with pytest.raises(RehearsalError):
            lab.download("synthetic-b", key)
        stub.assert_no_pending_responses()
    assert states(lab) == [(len(DATA), "ready", VERSION)]


@pytest.mark.parametrize(
    "verification",
    [
        get_response(b"x" * len(DATA)),
        get_response(version="other-version"),
        get_response(length=len(DATA) + 1),
        get_response(status=206),
        get_response(DATA + b"extra", length=len(DATA)),
    ],
)
def test_mismatched_upload_never_becomes_ready_or_refunds(lab, verification):
    with Stubber(lab.client) as stub:
        upload_stubs(stub, lab, verification)
        with pytest.raises(RehearsalError):
            lab.upload("synthetic-a", DATA)
    assert states(lab) == [(len(DATA), "held", None)]


def test_unknown_completion_retains_charge_and_does_not_retry(lab):
    with Stubber(lab.client) as stub:
        acl(stub, lab)
        stub.add_client_error(
            "put_object",
            "ServiceUnavailable",
            "sensitive provider message",
            503,
            expected_params={
                "Bucket": lab.settings.bucket,
                "Key": ANY,
                "Body": ANY,
                "ContentLength": len(DATA),
                "ContentType": "audio/wav",
                "CacheControl": ANY,
                "Metadata": ANY,
            },
        )
        with pytest.raises(RehearsalError, match="allocation retained") as exc:
            lab.upload("synthetic-a", DATA)
        assert "sensitive" not in str(exc.value)
        assert exc.value.__suppress_context__
        stub.assert_no_pending_responses()
    assert states(lab) == [(len(DATA), "held", None)]


def test_public_bucket_is_rejected_before_put(lab):
    with Stubber(lab.client) as stub:
        acl(stub, lab, public=True)
        with pytest.raises(RehearsalError, match="private"):
            lab.upload("synthetic-a", DATA)
    assert states(lab)[0][1] == "held"


def test_absent_version_never_marks_ready(lab):
    with Stubber(lab.client) as stub:
        acl(stub, lab)
        stub.add_response("put_object", {"ResponseMetadata": {"HTTPStatusCode": 200}})
        with pytest.raises(RehearsalError, match="unconfirmed"):
            lab.upload("synthetic-a", DATA)
    assert states(lab)[0][1] == "held"


def test_concurrent_admission_and_restart_preserve_failed_charges(tmp_path):
    settings = Settings(
        "us-west-004",
        "vervfy-b2-test-concurrency",
        uuid.uuid4(),
        budget_bytes=10,
        tenant_bytes=10,
    )
    path = tmp_path / "ledger.sqlite"
    Ledger(path, settings)

    def reserve(i):
        try:
            Ledger(path, settings).reserve(f"synthetic-{i}", b"123456")
            return True
        except RehearsalError:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        assert sum(pool.map(reserve, range(6))) == 1
    with pytest.raises(RehearsalError, match="ceiling"):
        Ledger(path, settings).reserve("synthetic-a", b"12345")
    with pytest.raises(RehearsalError, match="differ"):
        Ledger(path, dataclasses.replace(settings, budget_bytes=11))


def test_tenant_budget_blocks_before_network(lab):
    small = dataclasses.replace(lab.settings, tenant_bytes=1)
    ledger = Ledger(lab.ledger.path.parent / "small.sqlite", small)
    client = Mock()
    with pytest.raises(RehearsalError, match="ceiling"):
        B2Rehearsal(small, ledger, client).upload("synthetic-a", DATA)
    assert not client.mock_calls


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"VERVFY_ENVIRONMENT": "production"},
        {"VERVFY_ENVIRONMENT": "b2-rehearsal", "DATABASE_URL": "postgres://forbidden"},
        {"VERVFY_ENVIRONMENT": "b2-rehearsal", "ENVIRONMENT": "production"},
        {"VERVFY_ENVIRONMENT": "b2-rehearsal", "SUPABASE_SERVICE_KEY": "forbidden"},
    ],
)
def test_live_guard_precedes_credential_discovery(lab, env):
    settings = dataclasses.replace(lab.settings, key_id="synthetic", secret="secret")
    with (
        patch.dict("os.environ", env, clear=True),
        patch("boto3.session.Session") as session,
    ):
        with pytest.raises(RehearsalError):
            live_client(settings, settings.bucket)
        session.assert_not_called()


def test_live_client_no_implicit_credentials_no_retry_and_redirect_guard(lab):
    settings = dataclasses.replace(lab.settings, key_id="synthetic", secret="secret")
    with patch.dict("os.environ", {"VERVFY_ENVIRONMENT": "b2-rehearsal"}, clear=True):
        client = live_client(settings, settings.bucket)
        try:
            assert client.meta.config.retries["total_max_attempts"] == 1
            assert client.meta.config.signature_version == "s3v4"
            request = Mock(
                method="PUT", url=f"{settings.endpoint}/{settings.bucket}/key"
            )
            client.meta.events.emit("before-send.s3.PutObject", request=request)
            with pytest.raises(RehearsalError, match="retries"):
                client.meta.events.emit("before-send.s3.PutObject", request=request)
            request.url = "https://attacker.invalid/key"
            with pytest.raises(RehearsalError, match="escaped"):
                client.meta.events.emit("before-send.s3.GetObject", request=request)
            with pytest.raises(RehearsalError, match="Unsupported"):
                client.delete_object(Bucket=settings.bucket, Key="synthetic")
        finally:
            client.close()


def test_download_rejects_server_ignoring_range(lab):
    with Stubber(lab.client) as stub:
        upload_stubs(stub, lab)
        key = lab.upload("synthetic-a", DATA)
        stub.add_response("get_object", get_response(DATA[:44], status=200))
        with pytest.raises(RehearsalError):
            lab.download("synthetic-a", key, (0, 43))


@pytest.mark.parametrize("ttl", [0, 301, -1, True, 1.5])
def test_playback_rejects_unbounded_ttl(lab, ttl):
    key = lab.ledger.reserve("synthetic-a", DATA)
    lab.ledger.ready(key, VERSION)
    with pytest.raises(RehearsalError):
        lab.playback_url("synthetic-a", key, ttl)


def test_reopened_ledger_cannot_rebind_existing_objects(lab):
    lab.ledger.reserve("synthetic-a", DATA)
    other = dataclasses.replace(lab.settings, namespace=uuid.uuid4())
    with pytest.raises(RehearsalError, match="differ"):
        Ledger(lab.ledger.path, other)
    assert states(lab) == [(len(DATA), "held", None)]


@pytest.mark.parametrize(
    "response",
    [
        {"IsTruncated": True},
        {"Versions": [{"Key": "untracked", "VersionId": "old", "Size": 1}]},
        {"DeleteMarkers": [{"Key": "deleted", "VersionId": "marker"}]},
    ],
)
def test_unknown_inventory_blocks_before_upload(lab, response):
    with Stubber(lab.client) as stub:
        stub.add_response(
            "get_bucket_acl",
            {
                "Owner": {"ID": "owner"},
                "Grants": [
                    {
                        "Grantee": {"Type": "CanonicalUser", "ID": "owner"},
                        "Permission": "FULL_CONTROL",
                    }
                ],
            },
        )
        stub.add_response("list_object_versions", response)
        with pytest.raises(RehearsalError):
            lab.upload("synthetic-a", DATA)
        stub.assert_no_pending_responses()
    assert states(lab)[0][1] == "held"
