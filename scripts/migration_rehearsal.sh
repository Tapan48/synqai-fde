#!/usr/bin/env bash
# Rehearse migrations on a DISPOSABLE database (e.g. a Neon branch), never on main.
#   REHEARSAL_DATABASE_URL_DIRECT=postgresql://...  scripts/migration_rehearsal.sh
# Prints no credentials: only the host is shown, with the password stripped.
set -euo pipefail
URL="${REHEARSAL_DATABASE_URL_DIRECT:?set REHEARSAL_DATABASE_URL_DIRECT to a disposable branch (direct endpoint)}"
ALEMBIC="${ALEMBIC:-.venv/bin/alembic}"
host=$(echo "$URL" | sed -E 's#^[a-z+]+://[^@]*@([^/?]+).*#\1#')
q() { psql "$URL" -X -v ON_ERROR_STOP=1 -At -c "$1"; }

echo "== target: $host  ($(date -u +%Y-%m-%dT%H:%M:%SZ))"
echo "== server: $(q 'select version()' | cut -d' ' -f1-2)"
echo "== 1. current revision before"; $ALEMBIC -x url="$URL" current 2>&1 | grep -v "^INFO" || true
echo "== 2. upgrade head";            $ALEMBIC -x url="$URL" upgrade head 2>&1 | grep "Running" || echo "(already at head)"
echo "== 3. tables:"; q "select tablename from pg_tables where schemaname='public' order by 1"
echo "== 4. write a probe row through the constraints"
q "insert into documents (company, document_id, current_revision, is_withdrawn, supplier, supplier_norm, visibility, excerpt, last_event_id)
   values ('rehearsal','probe',1,false,'Probe','probe','operations','Payment terms: net 1 days.','probe') returning document_id, current_revision"
echo "== 5. constraint check (expect rejection of visibility='public')"
q "insert into documents values ('rehearsal','bad',1,false,'x','x','public','x','x',now())" 2>&1 | sed 's/^/   /' || true
echo "== 6. downgrade base (rollback path)"; $ALEMBIC -x url="$URL" downgrade base 2>&1 | grep "Running"
echo "   tables after downgrade: $(q "select count(*) from pg_tables where schemaname='public' and tablename <> 'alembic_version'")"
echo "== 7. upgrade head again";            $ALEMBIC -x url="$URL" upgrade head 2>&1 | grep "Running"
echo "== 8. final revision: $($ALEMBIC -x url="$URL" current 2>/dev/null)"
echo "== REHEARSAL OK"
