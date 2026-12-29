"""Which environment this installation is (ZA_ENVIRONMENT) and where it may keep its keys (ZA_KEY_PROVIDER). Both are
settled before anything else, from what is written there and never from a guess.

ZA_ENVIRONMENT is exactly one of these names, and has no default:

    development, test      a local machine: keys in local files (ZA_KEY_PROVIDER unset, or `file`)
    staging, production    deployed: keys with a managed provider, which ZA_KEY_PROVIDER must name

Missing, misspelt or unknown, it is neither: the API does not start (app/main.py), no key is read, used or created
(app/engines/keys.py), `python -m app.migrate upgrade` changes nothing, and every rule that is relaxed on a local machine
applies in full (`deployed`).

A deployed application may not hold root key material, only "request cryptographic operations" (ZA-SEC-001 §14), so local
key files are never used there, nor anywhere in place of a provider that is named. No managed provider is chosen
(ZA-ADR-001 OPEN-01) or built: MANAGED_PROVIDERS is empty, and staging and production cannot start until one is.

The deployment runs the same check from the release before it changes anything (``python -m app.environment``,
.github/workflows/deploy-environment.yml). That imports only the standard library, so it runs without a database.
"""
from __future__ import annotations

import os
import sys
from collections.abc import Mapping

SETTING = "ZA_ENVIRONMENT"
LOCAL, DEPLOYED = ("development", "test"), ("staging", "production")
PROVIDER_SETTING, LOCAL_FILES = "ZA_KEY_PROVIDER", "file"
# The managed providers whose operations app/engines/keys.py has. Naming one here is not enough to use it: until its
# operations are built, every use of a key is refused (`keys.require_provider`).
MANAGED_PROVIDERS: frozenset[str] = frozenset()


def problem(environ: Mapping[str, str] | None = None) -> str | None:
    """Why ZA_ENVIRONMENT names no environment, or None. What is there instead is not repeated: it may be anything."""
    name = (os.environ if environ is None else environ).get(SETTING) or ""
    if name in LOCAL + DEPLOYED:
        return None
    if not name.strip():
        return (f"{SETTING} is not set and has no default: set it to development (or test) on a local machine, or to "
                "staging or production on a deployed one")
    return (f"{SETTING} is not an environment this build knows: write development, test, staging or production, exactly "
            "so, in lower case and without spaces")


def deployed(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the rules of a deployed environment apply: everywhere except in development and test."""
    return (os.environ if environ is None else environ).get(SETTING) not in LOCAL


RECORD = "zoiko_assure.environment"  # what tests/database_guard.py requires of a test database


def recorded_environment(conn) -> str | None:
    """The environment that the server records for the database `conn` is on, or None: a setting of the database itself,
    which only a superuser can write (README.md, Tests on PostgreSQL). Read from the catalog: current_setting() would also
    answer what the connection was told to say. The server ignores the case of a setting's name but keeps it as it was
    written, so one setting can stand there twice: two different answers are both given, which is no environment's name.
    Read-only, and nothing in the application ever writes it."""
    from sqlalchemy import text
    settings = conn.execute(text(
        "SELECT s.setconfig FROM pg_catalog.pg_db_role_setting s JOIN pg_catalog.pg_database d ON d.oid = s.setdatabase "
        "WHERE d.datname = pg_catalog.current_database() AND s.setrole = 0")).scalar()
    found = {value for name, _, value in (s.partition("=") for s in settings or ()) if name.lower() == RECORD}
    return ", ".join(sorted(found)) if found else None


def another_environment(recorded: str | None) -> str | None:
    """Why a database that the server records as `recorded` (`recorded_environment`) is none for ZA_ENVIRONMENT, or None.
    Without a record it is not refused: whether every database must have one is not decided. A name this build does not
    know is no environment, not even where both say the same, and is not repeated: it may be anything."""
    here, known = os.environ.get(SETTING), recorded in LOCAL + DEPLOYED
    if recorded is None or (known and recorded == here):
        return None
    return ("the server records this database as " +
            (f"a {recorded} database" if known else "one of an environment this build does not know") +
            ", and " + (problem() or f"{SETTING} is {here}"))


def key_provider(environ: Mapping[str, str] | None = None) -> str:
    """The provider ZA_KEY_PROVIDER names, or "" if it names none."""
    return ((os.environ if environ is None else environ).get(PROVIDER_SETTING) or "").strip().lower()


def provider_problem(environ: Mapping[str, str] | None = None) -> str | None:
    """Why there is no key storage here, or None. A provider this build does not know is refused everywhere: whoever
    named one must not get files instead."""
    if found := problem(environ):
        return found
    named = key_provider(environ)
    if named in MANAGED_PROVIDERS:
        return None
    if named not in ("", LOCAL_FILES):
        return (f"{PROVIDER_SETTING} names a key provider this build does not have; local key files are never used in its "
                "place")
    if deployed(environ):
        return (f"{PROVIDER_SETTING} {'names local key files' if named else 'is not set'}, and this environment needs "
                "managed key storage: local key files are for development and test only (ZA-SEC-001 section 14). Managed "
                f"providers in this build: {', '.join(sorted(MANAGED_PROVIDERS)) or 'none yet'}")
    return None


def main() -> int:
    """``python -m app.environment``: the check the API makes at start-up. Prints the reason and exits 1, or what was
    accepted and exits 0. It does not tell whether the keys themselves are there (`python -m app.migrate
    provision-evidence-key --check`)."""
    if found := provider_problem():
        print(found)
        return 1
    print(f"{SETTING} accepted: {os.environ[SETTING]}; keys: {key_provider() or LOCAL_FILES}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
