"""
Shared fixtures for the DB-backed integration tests (U1 worker durability,
U2 real manuscripts, and the existing A0 pipeline detectors).

These tests need a real Postgres and, for the worker paths, a writable CAS root.
They follow the repo convention (see test_api_drives_pipeline.py): DATABASE_URL
defaults to the compose-published port 55432 and is overridable via env. The
worker subprocess fixtures here use the same DATABASE_URL so the queue the test
writes to is the queue the worker drains.

Rows created by these tests are namespaced with a 'test-' id prefix and cleaned
up at session start, so reruns and parallel sessions do not fight over state.
"""

from __future__ import annotations

import functools
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import uuid
from contextlib import closing
from pathlib import Path

import psycopg2
import pytest
import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
for sub in ("platform/stages/py", "platform/cas/py", "platform/cache/py"):
    if sub not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / sub))

# tests/ is not a package (no __init__.py anywhere under it), so the shared
# process helpers are reached the way this file already reaches the platform
# packages: by path, before the import.
TESTS_ROOT = Path(__file__).resolve().parents[1]
if str(TESTS_ROOT) not in sys.path:
    sys.path.insert(0, str(TESTS_ROOT))

from proc_control import (  # noqa: E402  -- needs the sys.path insert above
    kill_tree,
    kill_tree_and_drain,
    new_session_kwargs,
    postgres_skip_reason,
)

API_DIR = REPO_ROOT / "packages" / "api"

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://publisher:publisher@localhost:55432/publisher"
)
# E4.3: the BYPASSRLS role /v1/admin/metrics needs for its cross-tenant
# aggregates (adminPool in db.ts) -- same server/database as DATABASE_URL,
# just the unprivileged-but-bypassing role instead of the owner/superuser,
# so this exercises the same connection shape docker-compose.yml's `api`
# service uses in production rather than piggy-backing on the superuser
# connection just because it would also (incidentally) bypass RLS.
ADMIN_DATABASE_URL = os.environ.get(
    "PUBLISHER_ADMIN_DATABASE_URL",
    re.sub(r"^postgresql://[^@]+@", "postgresql://publisher_admin:publisher_admin@", DATABASE_URL),
)
TOKEN = "detector-token"
TENANT = "detector-tenant"
ADMIN_TOKEN = "admin-secret"

TSX_BIN = API_DIR / "node_modules" / ".bin" / ("tsx.cmd" if os.name == "nt" else "tsx")


@functools.lru_cache(maxsize=None)
def _argon2_hash(plaintext: str) -> str:
    """E5.3 -- PUBLISHER_API_TOKENS/PUBLISHER_ADMIN_TOKENS store an argon2id
    hash, not the plaintext token. Shells out to hash-token.ts (the same
    `argon2` implementation the Node server verifies with) instead of
    reimplementing argon2 in Python, so the fixture can't drift from what
    the server actually accepts. Cached: this is called once per distinct
    plaintext across the whole test session, not once per api_server fixture
    instantiation (module-scoped, so once per test module)."""
    if not TSX_BIN.exists():
        pytest.fail(
            f"tsx not found at {TSX_BIN} -- run `npm install` in packages/api "
            f"before this detector can even attempt to run."
        )
    result = subprocess.run(
        [str(TSX_BIN), "src/hash-token.ts", plaintext],
        cwd=str(API_DIR), capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f"hash-token.ts failed for {plaintext!r}: {result.stderr}")
    return result.stdout.strip()
# Idempotency-Key is scoped (tenant, key) and rows persist in Postgres across
# test runs -- a literal key reused run-to-run would replay a PREVIOUS run's
# cached response instead of exercising the route again. Unique per process.
RUN_ID = uuid.uuid4().hex[:8]

TEST_CAS_ROOT = REPO_ROOT / ".test-cas-cache"


def _free_port() -> int:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session", autouse=True)
def require_postgres():
    """Skip this whole directory -- fast -- when there is no database to talk to.

    `scripts/test.ps1` runs `pytest platform services packages stages tests`,
    so `tests/integration/` is part of the documented whole-suite command. On a
    clean checkout with no Postgres these tests do not merely fail, they used
    to wedge the run: the `api_server` fixture below spent 20s failing to reach
    a server that could not start, then hung forever reading its output.

    A TCP probe, not a psycopg2 connect: this runs on every session including
    on machines with no database at all, and must answer in milliseconds. It
    answers only "is something listening". Anything subtler -- wrong password,
    missing schema, a genuinely broken API -- must still fail loudly inside the
    tests. Nothing here weakens an assertion; it only decides run vs skip.

    Autouse session fixture rather than `pytest.skip(allow_module_level=True)`
    deliberately: a module-level skip removes these tests from COLLECTION,
    which would quietly shrink the count that tests/test_collection_floor.py
    exists to guard, and hide the integration suite from the report entirely.
    This way they stay collected and are reported as skipped, with the reason.
    """
    reason = postgres_skip_reason(DATABASE_URL)
    if reason:
        pytest.skip(reason)


@pytest.fixture(scope="session")
def db_url() -> str:
    return DATABASE_URL


@pytest.fixture(scope="session")
def cas_root() -> Path:
    TEST_CAS_ROOT.mkdir(parents=True, exist_ok=True)
    return TEST_CAS_ROOT


@pytest.fixture()
def db(db_url):
    """A connection to the real test Postgres, with leftover test rows purged."""
    conn = psycopg2.connect(db_url)
    _purge_test_rows(conn)
    yield conn
    _purge_test_rows(conn)
    conn.close()


def _purge_test_rows(conn) -> None:
    """Remove every row these tests may have created (ids start with 'test-')."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM artifacts WHERE build_id LIKE 'test-%'")
        cur.execute("DELETE FROM build_stages WHERE build_id LIKE 'test-%'")
        cur.execute("DELETE FROM builds WHERE id LIKE 'test-%'")
        cur.execute("DELETE FROM manuscripts WHERE id LIKE 'test-%'")
        cur.execute("DELETE FROM titles WHERE id LIKE 'test-%'")
        cur.execute("DELETE FROM idempotency_keys WHERE tenant_id LIKE 'test-tenant-%'")
    conn.commit()


def _cas_path(cas_root: Path, sha256: str) -> Path:
    return cas_root / sha256[:2] / sha256[2:4] / sha256


def write_to_cas(cas_root: Path, data: bytes) -> str:
    """Write bytes into the CAS layout the worker and API both use; return sha256."""
    import hashlib

    sha = hashlib.sha256(data).hexdigest()
    dest = _cas_path(cas_root, sha)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return sha


@pytest.fixture(scope="session")
def make_docx():
    """Build a minimal-but-valid DOCX in memory (a heading + one paragraph).

    Session-scoped: it returns a stateless builder, and test_override_log.py's
    module-scoped `manuscript` fixture asks for it -- a function-scoped
    make_docx made every test there a ScopeMismatch error at setup.

    `docx_to_ast` needs at least one recognised heading and some prose; a
    Heading 1 style plus a plain paragraph clears both bars regardless of
    casing.
    """

    def _make(heading: str, body: str) -> bytes:
        import io

        from docx import Document

        doc = Document()
        doc.add_heading(heading, level=1)
        doc.add_paragraph(body)
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()

    return _make


def _register_tenant(conn, tenant: str) -> str:
    """Seed a tenant + title + manuscript row directly (no API needed)."""
    with conn.cursor() as cur:
        title_id = f"test-title-{RUN_ID}-{tenant}"
        ms_id = f"test-ms-{RUN_ID}-{tenant}"
        cur.execute(
            "INSERT INTO titles (id, tenant_id, title) VALUES (%s, %s, %s)",
            (title_id, tenant, f"Test title {tenant}"),
        )
        cur.execute(
            "INSERT INTO manuscripts (id, tenant_id, title_id) VALUES (%s, %s, %s)",
            (ms_id, tenant, title_id),
        )
    conn.commit()
    return ms_id


@pytest.fixture()
def register_tenant(db):
    def _register(tenant: str) -> str:
        return _register_tenant(db, tenant)

    return _register


def insert_build(conn, build_id: str, document_id: str, tenant: str, status: str = "queued",
                 *, attempt: int = 0, lease_age_s: int | None = None,
                 worker_id: str | None = None, profile_ids: str = '["Generic 6x9"]') -> None:
    """Insert a build row directly (no API needed)."""
    with conn.cursor() as cur:
        if status == "running":
            cur.execute(
                """
                INSERT INTO builds (id, tenant_id, document_id, design_id, profile_ids, mode, status,
                                    attempt, lease_expires_at, worker_id)
                VALUES (%s, %s, %s, %s, %s, 'proof', 'running', %s,
                        now() - %s * interval '1 second', %s)
                """,
                (build_id, tenant, document_id, None, profile_ids, attempt,
                 lease_age_s if lease_age_s is not None else 60, worker_id),
            )
        else:
            cur.execute(
                """
                INSERT INTO builds (id, tenant_id, document_id, design_id, profile_ids, mode, status)
                VALUES (%s, %s, %s, %s, %s, 'proof', 'queued')
                """,
                (build_id, tenant, document_id, None, profile_ids),
            )
    conn.commit()


def claim(worker_module, conn, build_id: str) -> dict:
    """Claim this build and no other, as the worker's poll loop would."""
    with conn.cursor() as cur:   # the claim takes the oldest first
        cur.execute("UPDATE builds SET created_at = '-infinity' WHERE id = %s", (build_id,))
    conn.commit()
    build = worker_module._claim_build(conn)
    conn.commit()   # its RESET ROLE, as the poll loop does
    assert build is not None and build["id"] == build_id
    return build


def insert_builds_bulk(conn, build_ids: list[str], document_id: str, tenant: str,
                       profile_ids: str = '["Generic 6x9"]') -> None:
    """Insert many 'queued' rows as ONE transaction (one commit at the end),
    for a test whose precondition is "exactly N in-flight rows exist" and
    that precondition is then checked from a SEPARATE process (the API
    server's own Postgres connection).

    `insert_build` commits after every single row -- calling it in a loop
    makes each row visible to any OTHER connection reading `builds` the
    moment ITS OWN commit lands, one at a time, well before the loop
    finishes. Anything else also polling this queue (worker.py's `FOR UPDATE
    SKIP LOCKED` claim, including a long-lived `docker compose up -d worker`
    a developer left running against the same DATABASE_URL -- exactly what
    caused test_admission_cap_rejects_once_tenant_is_at_capacity to flake
    under the full suite, never in isolation) can claim and finish one of the
    earlier rows while later ones are still being inserted, undercounting by
    the time the precondition is actually checked. Batching into one
    transaction means no row is visible to any other connection until ALL of
    them are, shrinking that window to roughly one HTTP round trip instead of
    up to N insert round trips."""
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO builds (id, tenant_id, document_id, design_id, profile_ids, mode, status)
            VALUES (%s, %s, %s, %s, %s, 'proof', 'queued')
            """,
            [(build_id, tenant, document_id, None, profile_ids) for build_id in build_ids],
        )
    conn.commit()


def set_manuscript_source(conn, manuscript_id: str, data: bytes) -> str:
    """Store DOCX bytes in CAS and point the manuscript at them; return sha256."""
    sha = write_to_cas(TEST_CAS_ROOT, data)
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE manuscripts SET source_sha256 = %s, source_size = %s WHERE id = %s",
            (sha, len(data), manuscript_id),
        )
    conn.commit()
    return sha


def spawn_worker(db_url: str, *, env: dict | None = None) -> subprocess.Popen:
    """Launch a real worker.py subprocess against `db_url`.

    Shared by the U1 durability tests (single worker) and the U9 multi-worker
    tests (several of these against the same DATABASE_URL, exactly like
    `docker compose up --scale worker=N`) -- the only difference is how many
    times the caller invokes this.
    """
    full_env = {
        **os.environ,
        "DATABASE_URL": db_url,
        "PUBLISHER_CAS_ROOT": str(TEST_CAS_ROOT),
        **(env or {}),
    }
    return subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "worker.py")],
        cwd=str(REPO_ROOT),
        env=full_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # A worker is a tree: mid-build it has Ghostscript, pandoc or Typst
        # running under it. Its own session makes those reachable by stop_worker.
        **new_session_kwargs(),
    )


def stop_worker(proc: subprocess.Popen, timeout_s: float = 5) -> None:
    """Stop a worker AND whatever it had running.

    `terminate()` alone signals worker.py only; a Ghostscript or Typst child
    mid-render survives it and keeps working against the shared test CAS root
    after the test that owned it has finished.
    """
    kill_tree(proc, timeout_s=timeout_s)


def wait_for_terminal(db_url: str, build_id: str, timeout_s: int = 90) -> dict:
    """Poll on a FRESH connection (never the caller's `db` fixture connection,
    which may itself be inside a transaction) until `build_id` reaches a
    terminal status. Returns the final row."""
    deadline = time.monotonic() + timeout_s
    row = None
    while time.monotonic() < deadline:
        conn = psycopg2.connect(db_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, status, attempt, worker_id FROM builds WHERE id = %s", (build_id,)
                )
                cols = [d.name for d in cur.description]
                fetched = cur.fetchone()
                row = dict(zip(cols, fetched)) if fetched else None
        finally:
            conn.close()
        if row and row["status"] in ("completed", "failed", "dead"):
            return row
        time.sleep(0.5)
    raise AssertionError(f"build {build_id} never reached a terminal state: {row}")


def wait_for_all_terminal(db_url: str, build_ids: list[str], timeout_s: int = 120) -> dict[str, dict]:
    """Poll until every id in `build_ids` has reached a terminal status, or
    raise naming exactly which ones did not (a starvation signal)."""
    deadline = time.monotonic() + timeout_s
    results: dict[str, dict] = {}
    remaining = set(build_ids)
    while remaining and time.monotonic() < deadline:
        conn = psycopg2.connect(db_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, status, attempt, worker_id FROM builds WHERE id = ANY(%s)",
                    (list(remaining),),
                )
                cols = [d.name for d in cur.description]
                for fetched in cur.fetchall():
                    row = dict(zip(cols, fetched))
                    if row["status"] in ("completed", "failed", "dead"):
                        results[row["id"]] = row
                        remaining.discard(row["id"])
        finally:
            conn.close()
        if remaining:
            time.sleep(0.5)
    if remaining:
        raise AssertionError(f"builds never reached a terminal state (starved): {sorted(remaining)}")
    return results


@pytest.fixture(scope="module")
def worker_module():
    """worker.py imported AFTER the CAS root env is pinned (it reads it at import).

    Env is set for the whole test process, so in-process run_build() calls see
    the same CAS root and DATABASE_URL the subprocess worker would.
    """
    os.environ["PUBLISHER_CAS_ROOT"] = str(TEST_CAS_ROOT)
    os.environ["PUBLISHER_WORKER_LEASE_SECONDS"] = "60"
    os.environ["PUBLISHER_WORKER_MAX_ATTEMPTS"] = "3"
    os.environ.setdefault("DATABASE_URL", DATABASE_URL)
    sys.path.insert(0, str(REPO_ROOT))
    import importlib

    import worker

    # worker.py reads CAS_ROOT, the lease and the attempt limit at import. If
    # another test module imported it first (tests/test_worker_override_log.py
    # does, at collection), the cached module still points at ./.publisher/cas
    # and every in-process build here failed "manuscript bytes ... are not in
    # CAS". Reload so it reads the environment pinned above.
    return importlib.reload(worker)


def _headers(idem: str) -> dict:
    """Standard auth + Idempotency-Key headers for the shared test token."""
    return {"Authorization": f"Bearer {TOKEN}", "Idempotency-Key": f"{RUN_ID}-{idem}"}


def create_uploaded_manuscript(base_url: str, make_docx, heading: str, body: str,
                              *, tag: str = "ms") -> tuple[str, bytes]:
    """Create a title + manuscript through the API and upload a real DOCX to it.

    Returns (manuscriptId, docx bytes) so callers can assert on the stored bytes
    as well as the id. `tag` scopes the Idempotency-Keys (which persist in
    Postgres across runs) so a second call in the same test process does not
    replay the first call's cached response.
    """
    title = requests.post(
        f"{base_url}/v1/titles", json={"title": f"{tag} fixture"}, headers=_headers(f"{tag}t")
    ).json()
    manuscript = requests.post(
        f"{base_url}/v1/titles/{title['id']}/manuscripts", json={}, headers=_headers(f"{tag}m")
    ).json()
    docx = make_docx(heading, body)
    upload = requests.put(
        f"{base_url}{manuscript['uploadUrl']}",
        data=docx,
        headers={
            **{k: v for k, v in _headers(f"{tag}u").items()},
            "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        },
    )
    assert upload.status_code == 201, f"upload failed: {upload.status_code} {upload.text}"
    return manuscript["manuscriptId"], docx


@pytest.fixture(scope="module")
def api_server():
    """
    Boots the real Fastify server (not a mock) so tests exercise the actual
    routes in packages/api/src/index.ts, not a stand-in for them.
    """
    if not TSX_BIN.exists():
        pytest.fail(
            f"tsx not found at {TSX_BIN} -- run `npm install` in packages/api "
            f"before this detector can even attempt to run."
        )

    # /v1/health reports 503 until the CAS root exists. Only the session
    # `cas_root` fixture created it, so on a fresh checkout a module whose
    # tests reach api_server first never saw the server become healthy.
    TEST_CAS_ROOT.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    env = {
        **os.environ,
        "PORT": str(port),
        "HOST": "127.0.0.1",
        # E5.3: an argon2id hash, not the plaintext -- the header this test
        # process sends is still "Bearer {TOKEN}" (see _headers()).
        "PUBLISHER_API_TOKENS": f"{_argon2_hash(TOKEN)}:{TENANT}",
        "PUBLISHER_CORS_ORIGINS": "http://localhost",
        "DATABASE_URL": DATABASE_URL,
        # E4.3: without this, adminPool (db.ts) gets an undefined connection
        # string and /v1/admin/metrics fails or hits the wrong database.
        "PUBLISHER_ADMIN_DATABASE_URL": ADMIN_DATABASE_URL,
        "PUBLISHER_CAS_ROOT": str(TEST_CAS_ROOT),
        # Small cap so the 413 (upload too large) path is testable with cheap bytes.
        "PUBLISHER_UPLOAD_MAX_BYTES": "100000",
        # U7 metrics endpoint gate (PUBLISHER_ADMIN_TOKENS unset => route absent).
        "PUBLISHER_ADMIN_TOKENS": _argon2_hash(ADMIN_TOKEN),
    }
    proc = subprocess.Popen(
        [str(TSX_BIN), "src/index.ts"],
        cwd=str(API_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        # On Windows `tsx` is tsx.cmd: cmd.exe spawning node.exe. On POSIX it is
        # a shell shim. Either way the process we hold is not the one serving.
        **new_session_kwargs(),
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        healthy = False
        for _ in range(100):
            try:
                if requests.get(f"{base_url}/v1/health", timeout=1).status_code == 200:
                    healthy = True
                    break
            except requests.RequestException:
                pass
            time.sleep(0.2)
        if not healthy:
            # This line used to be `proc.terminate()` followed by a bare
            # `proc.stdout.read()`, and it hung the entire suite forever:
            # terminate killed tsx, node.exe kept the write end of the pipe,
            # the pipe never reached EOF, and the read never returned. Kill the
            # tree first, then read with a deadline.
            out = kill_tree_and_drain(proc)
            pytest.fail(f"API server never became healthy.\n{out}")
        yield base_url
    finally:
        # Same orphan problem, quieter symptom: the old terminate/wait/kill
        # reaped tsx and left node.exe serving on the port after every run.
        kill_tree(proc)
