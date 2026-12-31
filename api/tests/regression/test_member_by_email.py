"""Regression test for looking a member up by email.

Studio integrations know a visitor's email but not their memberId, and then
write to whichever member this lookup returns. So it must never return the
wrong person: partial addresses must not match, and the memberId must belong
to the program the request addresses.

Runs against an in-memory SQLite database. It never touches Supabase and
never sends mail.

Run: ./venv/bin/python -m tests.regression.test_member_by_email
"""

import os

os.environ.setdefault("DATABASE_URL", "postgresql://u:p@h:6543/postgres")
os.environ.setdefault("API_TOKEN", "test-token")
os.environ.setdefault("RESEND_API_KEY", "test-resend-key")
os.environ.setdefault("EMAIL_FROM", "noreply@example.com")

import sqlalchemy
from fastapi.testclient import TestClient
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

import app.core.database as database

# One shared in-memory connection: SQLite drops the database when the last
# connection closes, and the app's NullPool closes one after every request.
database.engine = sqlalchemy.create_engine(
    "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
)
database.SessionLocal.configure(bind=database.engine)


# Postgres enforces ON DELETE CASCADE; SQLite only does once asked to.
@sqlalchemy.event.listens_for(database.engine, "connect")
def _enforce_foreign_keys(dbapi_connection, _record):
    dbapi_connection.execute("PRAGMA foreign_keys=ON")


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):  # postgres-only type
    return "JSON"


from app.main import app  # noqa: E402 - must be imported after the engine swap
from app.models import Member, MemberAttribute, Program  # noqa: E402

# ...as must these, postgres-only defaults SQLite cannot render.
Member.__table__.c.custom_attributes.server_default = None
MemberAttribute.__table__.c.options.server_default = None
database.Base.metadata.create_all(bind=database.engine)

AUTH = {"Authorization": "Bearer test-token"}
client = TestClient(app, raise_server_exceptions=False)

failures: list[str] = []


def check(condition: bool, message: str) -> None:
    if not condition:
        failures.append(message)


def headers(program: str | None = None) -> dict:
    return AUTH if program is None else {**AUTH, "X-Program-Id": program}


def lookup(email: str, program: str | None = None):
    return client.get(f"/members/by-email/{email}", headers=headers(program))


def create(path: str, body: dict) -> dict:
    response = client.post(path, json=body, headers=AUTH)
    assert response.status_code == 201, response.text
    return response.json()


def main() -> None:
    with database.SessionLocal() as db:
        db.add(Program(name="Default", slug="default", is_default=True))
        db.commit()
    create("/programs", {"name": "Other", "slug": "other"})

    ana = create("/members", {"name": "Ana", "email": "Ana@example.com"})
    # Contains Ana's address, so a substring search would return both.
    diana = create("/members", {"name": "Diana", "email": "diana@example.com"})
    tagged = create("/members", {"name": "Tagged", "email": "ana+test@example.com"})

    for typed, expected in [
        ("Ana@example.com", ana),
        ("ana@example.com", ana),
        ("ANA%40EXAMPLE.COM", ana),
        ("diana@example.com", diana),
        ("ana+test@example.com", tagged),
        ("ana%2Btest@example.com", tagged),
    ]:
        response = lookup(typed)
        check(
            response.status_code == 200 and response.json()["id"] == expected["id"],
            f"{typed} should find {expected['name']}, got {response.status_code} {response.text}",
        )

    for typed in ["nobody@example.com", "ana@example", "%25", "ana_test@example.com"]:
        status = lookup(typed).status_code
        check(status == 404, f"{typed} matches nobody and should be a 404, got {status}")

    # Same person, but a different membership in each program.
    other = lookup("ana@example.com", "other")
    check(other.status_code == 200, f"lookup in another program failed: {other.text}")
    if other.status_code == 200:
        check(other.json()["id"] != ana["id"], "lookup returned another program's memberId")
        by_id = client.get(f"/members/{other.json()['id']}", headers=headers("other"))
        check(by_id.status_code == 200, "the memberId returned does not work in its program")

    # Two people whose addresses differ only by case: the exact one wins.
    lower = create("/members", {"name": "Other Ana", "email": "ana@example.com"})
    check(lookup("ana@example.com").json()["id"] == lower["id"], "exact case should win (lower)")
    check(lookup("Ana@example.com").json()["id"] == ana["id"], "exact case should win (upper)")

    check(client.get("/members/by-email/ana@example.com").status_code in (401, 403),
          "lookup must need the service token")

    if failures:
        print(f"{len(failures)} check(s) failed:")
        for failure in failures:
            print(f"  - {failure}")
        raise SystemExit(1)
    print("Members are found by exact email, in any case, within their program")


if __name__ == "__main__":
    main()
