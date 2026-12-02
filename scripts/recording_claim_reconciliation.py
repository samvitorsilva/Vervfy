"""Read-only claim triage. This module never clears claims or refunds storage."""

from sqlalchemy import text


def inspect_claims(connection):
    """Caller supplies a restricted migration connection in a read-only transaction.

    Track presence is a candidate for verification, not proof of provider bytes.
    The schema has no claim-to-object identity; absence cannot authorize retry.
    """
    if connection.exec_driver_sql("SHOW transaction_read_only").scalar_one() != "on":
        raise RuntimeError("Claim inspection requires a read-only transaction")
    connection.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
    claims = connection.exec_driver_sql(
        "SELECT tenant_id,content_id,created_at FROM vervfy_storage.recording_claims ORDER BY tenant_id,content_id"
    ).all()
    connection.exec_driver_sql("RESET ROLE")
    result = []
    for actor, content_id, created_at in claims:
        connection.execute(
            text("SELECT set_config('app.current_user_id',:actor,true)"),
            {"actor": actor},
        )
        present = connection.execute(
            text(
                "SELECT EXISTS(SELECT 1 FROM public.tracks WHERE user_id=:actor AND id=:content)"
            ),
            {"actor": actor, "content": content_id},
        ).scalar_one()
        result.append(
            {
                "tenant_id": actor,
                "content_id": content_id,
                "created_at": created_at,
                "status": "track-present-needs-verification"
                if present
                else "unresolved-held",
                "safe_to_release": False,
            }
        )
    return result
