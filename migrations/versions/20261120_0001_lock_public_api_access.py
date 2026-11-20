"""Lock the Supabase public API out of the application schema.

Every table in `public` was readable and writable by anyone holding the public
anon key (the Data API grants ALL to `anon` and `authenticated`, and most tables
had row level security off). The application never uses that path: the API
connects directly as the table owner, and the web apps use Supabase only for
sign-in, which lives in the `auth` schema.

This turns row level security on for every table that lacks it (the owner role
bypasses it, so the API is unaffected), removes all privileges on tables and
sequences from `anon` and `authenticated`, and does the same for objects created
later. The role statements run only where those roles exist, so plain Postgres
(CI, local) is unaffected.

Intentionally not reversed: reopening the public API would reintroduce the
exposure.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20261120_0001"
down_revision: str | Sequence[str] | None = "20261021_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ENABLE_RLS = """
DO $$
DECLARE
    item record;
BEGIN
    FOR item IN
        SELECT c.relname
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relkind IN ('r', 'p')
          AND NOT c.relrowsecurity
    LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', item.relname);
    END LOOP;
END
$$;
"""

REVOKE_PUBLIC_API_ROLES = """
DO $$
DECLARE
    api_role text;
BEGIN
    FOREACH api_role IN ARRAY ARRAY['anon', 'authenticated']
    LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = api_role) THEN
            EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I', api_role);
            EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM %I', api_role);
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM %I',
                api_role
            );
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM %I',
                api_role
            );
        END IF;
    END LOOP;
END
$$;
"""


def upgrade() -> None:
    op.execute(ENABLE_RLS)
    op.execute(REVOKE_PUBLIC_API_ROLES)


def downgrade() -> None:
    """Security hardening is not reversed."""
