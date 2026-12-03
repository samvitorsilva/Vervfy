"""Split verification and fair playback admission under a shared B2 ceiling.

The retained-byte pool is bounded by B2's 3x ratio and a hard monthly cap.
Because current bytes can exceed the billing-cycle byte-hour average, the hard
cap also bounds the maximum possible direct-egress overage.
"""

from alembic import op

revision = "0042_b2_transfer_budgets"
down_revision = "0041_user_storage_quota"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.execute(
        "ALTER TABLE vervfy_b2.egress ADD COLUMN purpose text NOT NULL DEFAULT 'legacy'"
    )
    op.execute(
        "ALTER TABLE vervfy_b2.egress ADD CONSTRAINT egress_purpose_check CHECK(purpose IN ('legacy','verification','playback'))"
    )
    op.execute("ALTER TABLE vervfy_b2.policy DROP CONSTRAINT policy_daily_limit_check")
    op.execute(
        "ALTER TABLE vervfy_b2.policy ADD CONSTRAINT policy_daily_limit_check CHECK(daily_limit BETWEEN 1 AND 3000000000)"
    )
    op.execute(
        "ALTER TABLE vervfy_b2.policy DROP CONSTRAINT policy_monthly_limit_check"
    )
    op.execute(
        "ALTER TABLE vervfy_b2.policy ADD CONSTRAINT policy_monthly_limit_check CHECK(monthly_limit BETWEEN 1 AND 27000000000)"
    )
    op.execute(
        "ALTER TABLE vervfy_b2.policy DROP CONSTRAINT policy_tenant_daily_limit_check"
    )
    op.execute(
        "ALTER TABLE vervfy_b2.policy ADD CONSTRAINT policy_tenant_daily_limit_check CHECK(tenant_daily_limit BETWEEN 1 AND 1073741824)"
    )
    op.execute(
        "ALTER TABLE vervfy_b2.policy DROP CONSTRAINT policy_tenant_monthly_limit_check"
    )
    op.execute(
        "ALTER TABLE vervfy_b2.policy ADD CONSTRAINT policy_tenant_monthly_limit_check CHECK(tenant_monthly_limit BETWEEN 1 AND 1073741824)"
    )
    op.execute(
        "UPDATE vervfy_b2.policy SET daily_limit=3000000000,monthly_limit=27000000000,tenant_daily_limit=1073741824,tenant_monthly_limit=1073741824 WHERE id=1"
    )
    op.execute("GRANT CREATE ON SCHEMA vervfy_b2 TO vervfy_storage_lifecycle_owner")
    op.execute("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
    op.execute("""CREATE OR REPLACE FUNCTION vervfy_b2.charge_egress(p_bytes bigint,p_purpose text) RETURNS void
      LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
      DECLARE actor text; policy_row vervfy_b2.policy%ROWTYPE;
              day_start timestamptz; month_start timestamptz;
              day_total numeric; month_total numeric; user_verify_day numeric;
              user_verify_month numeric; user_play_month numeric;
              retained_global numeric; retained_user numeric;
              active_tenants bigint; effective_month numeric;
              user_play_limit numeric;
      BEGIN
        actor:=vervfy_b2.require_enabled_actor();
        IF current_setting('transaction_isolation')<>'read committed'
           OR p_bytes NOT BETWEEN 1 AND 67108864
           OR p_purpose NOT IN ('verification','playback') THEN
          RAISE EXCEPTION 'Invalid B2 bandwidth reservation' USING ERRCODE='22023';
        END IF;
        SELECT * INTO STRICT policy_row FROM vervfy_b2.policy WHERE id=1 FOR UPDATE;
        day_start:=date_trunc('day',clock_timestamp() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC';
        month_start:=date_trunc('month',clock_timestamp() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC';
        SELECT coalesce(sum(bytes) FILTER(WHERE charged_at>=day_start),0),
               coalesce(sum(bytes),0),
               -- Pre-0042 rows have no known purpose. Count them against both
               -- tenant classes for the remainder of their day/month so the
               -- additive migration cannot grant a fresh allowance mid-cycle.
               coalesce(sum(bytes) FILTER(WHERE owner=actor AND purpose IN ('legacy','verification') AND charged_at>=day_start),0),
               coalesce(sum(bytes) FILTER(WHERE owner=actor AND purpose IN ('legacy','verification')),0),
               coalesce(sum(bytes) FILTER(WHERE owner=actor AND purpose IN ('legacy','playback')),0)
          INTO day_total,month_total,user_verify_day,user_verify_month,user_play_month
          FROM vervfy_b2.egress WHERE charged_at>=month_start;
        SELECT coalesce(sum(size),0),
               coalesce(sum(size) FILTER(WHERE owner=actor),0),
               count(DISTINCT owner)
          INTO retained_global,retained_user,active_tenants
          FROM vervfy_b2.objects;
        -- Three times actual retained bytes, capped by the hard provider
        -- ceiling. The per-account playback budget blends an equal share
        -- (50%) with storage-weighted share (50%); all account entitlements
        -- sum to the shared pool, and the global check handles verification use.
        effective_month:=least(policy_row.monthly_limit,3*retained_global);
        IF active_tenants=0 OR retained_global=0 THEN
          user_play_limit:=0;
        ELSE
          user_play_limit:=least(effective_month,
            effective_month*(0.5/active_tenants +
              0.5*retained_user/retained_global));
        END IF;
        IF day_total+p_bytes>policy_row.daily_limit OR month_total+p_bytes>effective_month THEN
          RAISE EXCEPTION 'B2 shared free-egress ceiling reached' USING ERRCODE='54000';
        END IF;
        IF p_purpose='verification' AND
           (user_verify_day+p_bytes>policy_row.tenant_daily_limit OR
            user_verify_month+p_bytes>policy_row.tenant_monthly_limit) THEN
          RAISE EXCEPTION 'B2 verification budget reached' USING ERRCODE='54000';
        END IF;
        IF p_purpose='playback' AND user_play_month+p_bytes>user_play_limit THEN
          RAISE EXCEPTION 'B2 playback budget reached' USING ERRCODE='54000';
        END IF;
        INSERT INTO vervfy_b2.egress(id,owner,bytes,purpose)
          VALUES(gen_random_uuid(),actor,p_bytes,p_purpose);
      END $$""")
    op.execute(
        "REVOKE ALL ON FUNCTION vervfy_b2.charge_egress(bigint,text) FROM PUBLIC,app_runtime"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION vervfy_b2.charge_egress(bigint,text) TO app_runtime"
    )
    # Keep the old entry point unavailable: every caller must identify intent.
    op.execute(
        "REVOKE ALL ON FUNCTION vervfy_b2.charge_egress(bigint) FROM PUBLIC,app_runtime"
    )
    op.execute("RESET ROLE")
    op.execute("REVOKE CREATE ON SCHEMA vervfy_b2 FROM vervfy_storage_lifecycle_owner")


def downgrade():
    raise RuntimeError(
        "0042 is forward-only: bandwidth classifications and retained charges must survive"
    )
