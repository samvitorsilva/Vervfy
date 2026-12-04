"""Read-only manifest integration checks on a disposable local PostgreSQL."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import sqlalchemy as sa

from scripts.generate_local_mp3_manifest import owned_tracks


class ManifestPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not all(shutil.which(x) for x in ("initdb", "pg_ctl")):
            raise unittest.SkipTest("Requires local PostgreSQL binaries")
        cls.directory = tempfile.TemporaryDirectory(prefix="vervfy-manifest-pg-")
        cls.addClassCleanup(cls.directory.cleanup)
        root = Path(cls.directory.name)
        data = root / "data"
        command_prefix = []
        if os.getuid() == 0:
            account = shutil.which("runuser")
            if not account or not shutil.which("chown"):
                raise unittest.SkipTest("Root run requires postgres service account")
            import pwd

            postgres = pwd.getpwnam("postgres")
            os.chown(root, postgres.pw_uid, postgres.pw_gid)
            command_prefix = [account, "-u", "postgres", "--"]
        env = {
            key: value for key, value in os.environ.items() if not key.startswith("PG")
        }
        subprocess.run(
            command_prefix + ["initdb", "-D", str(data), "-A", "trust", "-U", "postgres", "--no-locale"],
            env=env,
            check=True,
            capture_output=True,
        )
        # PostgreSQL uses the port to name its Unix socket, even with TCP disabled.
        port = 55000 + os.getpid() % 10000
        subprocess.run(
            [
                *command_prefix,
                "pg_ctl",
                "-D",
                str(data),
                "-l",
                str(root / "postgres.log"),
                "-o",
                f"-p {port} -k {root} -c listen_addresses='' -c unix_socket_permissions=0777",
                "-w",
                "start",
            ],
            env=env,
            check=True,
            capture_output=True,
        )
        cls.addClassCleanup(
            subprocess.run,
            command_prefix + ["pg_ctl", "-D", str(data), "-m", "fast", "-w", "stop"],
            env=env,
            check=True,
            capture_output=True,
        )
        admin_url = sa.URL.create(
            "postgresql+psycopg",
            username="postgres",
            database="postgres",
            port=port,
            query={"host": str(root)},
        )
        admin = sa.create_engine(admin_url, connect_args={"client_encoding": "utf8"})
        cls.addClassCleanup(admin.dispose)
        cls.url = admin_url.set(username="app_runtime")
        cls.engine = sa.create_engine(cls.url, connect_args={"client_encoding": "utf8"})
        cls.addClassCleanup(cls.engine.dispose)
        with admin.begin() as conn:
            conn.exec_driver_sql(
                "CREATE ROLE app_runtime LOGIN NOSUPERUSER NOBYPASSRLS "
                "NOCREATEDB NOCREATEROLE NOINHERIT"
            )
            conn.exec_driver_sql("CREATE SCHEMA vervfy_b2")
            conn.exec_driver_sql("GRANT USAGE ON SCHEMA vervfy_b2 TO app_runtime")
            conn.exec_driver_sql("""
                CREATE TABLE public.tracks (
                    id text NOT NULL, user_id text NOT NULL,
                    storage_path text, size_bytes bigint,
                    PRIMARY KEY (user_id,id)
                )
            """)
            conn.exec_driver_sql("""
                CREATE TABLE vervfy_b2.track_objects (
                    owner text NOT NULL, track_id text NOT NULL,
                    object_id uuid NOT NULL
                )
            """)
            conn.exec_driver_sql("""
                CREATE TABLE vervfy_b2.objects (
                    id uuid NOT NULL, owner text NOT NULL, state text NOT NULL,
                    digest text NOT NULL, size bigint NOT NULL,
                    content_type text NOT NULL
                )
            """)
            for table in (
                "public.tracks",
                "vervfy_b2.track_objects",
                "vervfy_b2.objects",
            ):
                conn.exec_driver_sql(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            conn.exec_driver_sql("""
                CREATE POLICY track_tenant ON public.tracks
                USING (user_id=current_setting('app.current_user_id',true))
            """)
            for table in ("track_objects", "objects"):
                conn.exec_driver_sql(f"""
                    CREATE POLICY {table}_tenant ON vervfy_b2.{table}
                    USING (owner=current_setting('app.current_user_id',true))
                """)
            conn.exec_driver_sql("GRANT USAGE ON SCHEMA public TO app_runtime")
            conn.exec_driver_sql("GRANT SELECT ON public.tracks TO app_runtime")
            conn.exec_driver_sql("REVOKE ALL ON vervfy_b2.track_objects, vervfy_b2.objects FROM PUBLIC")
            conn.exec_driver_sql("REVOKE ALL ON vervfy_b2.track_objects, vervfy_b2.objects FROM app_runtime")
            conn.exec_driver_sql("""
                CREATE FUNCTION vervfy_b2.get_track_object(p_track text)
                RETURNS TABLE(id uuid,owner text,size bigint,digest text,state text,
                              version text,content_type text)
                LANGUAGE sql STABLE SECURITY DEFINER
                SET search_path=pg_catalog,pg_temp AS $$
                  SELECT o.id,o.owner,o.size,o.digest,o.state,NULL::text,o.content_type
                  FROM vervfy_b2.track_objects t
                  JOIN vervfy_b2.objects o ON o.id=t.object_id AND o.owner=t.owner
                  WHERE t.owner=current_setting('app.current_user_id',true)
                    AND t.track_id=p_track AND o.state='ready'
                $$
            """)
            conn.exec_driver_sql("GRANT EXECUTE ON FUNCTION vervfy_b2.get_track_object(text) TO app_runtime")
            conn.exec_driver_sql("""
                INSERT INTO public.tracks VALUES
                    ('track-a','a','legacy/a.mp3',5),
                    ('track-a','b','legacy/b.mp3',5),
                    ('track-no-map','a','legacy/no-map.mp3',7)
            """)
            conn.exec_driver_sql("""
                INSERT INTO vervfy_b2.objects
                    (id,owner,state,digest,size,content_type) VALUES
                    ('00000000-0000-0000-0000-000000000001','a','ready',
                     'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',5,'audio/mpeg'),
                    ('00000000-0000-0000-0000-000000000002','b','ready',
                     'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',5,'audio/mpeg')
            """)
            conn.exec_driver_sql("""
                INSERT INTO vervfy_b2.track_objects VALUES
                    ('a','track-a','00000000-0000-0000-0000-000000000001'),
                    ('b','track-a','00000000-0000-0000-0000-000000000002')
            """)

    def test_owned_tracks_is_read_only_and_tenant_scoped(self):
        rows = owned_tracks(self.engine, "a")
        self.assertEqual(set(rows), {"track-a", "track-no-map"})
        self.assertEqual(
            str(rows["track-a"]["object_id"]),
            "00000000-0000-0000-0000-000000000001",
        )
        with self.engine.connect() as conn, conn.begin():
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            conn.exec_driver_sql("SELECT set_config('app.current_user_id','a',true)")
            with self.assertRaises(sa.exc.DBAPIError):
                conn.exec_driver_sql(
                    "UPDATE public.tracks SET storage_path='changed' WHERE user_id='a'"
                )
            conn.rollback()


if __name__ == "__main__":
    unittest.main()
