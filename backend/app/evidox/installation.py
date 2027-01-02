"""Which database an Evidox operator command works on: editorial_cli, outbox_cli and `ops_cli metrics` open it here and
nowhere else. (`ops_cli health` and `disable-generation` open none: they ask the API of the installation they name.)

A command that changes something is refused before it creates or changes anything, unless what is given here names one
installation and the database can be its own. Only what is already written down decides that:

* ZA_ENVIRONMENT names an environment (app/environment.py), one that EVIDOX_MODE belongs to (config.py);
* mock mode works on a local SQLite file, the other modes on PostgreSQL (store.py, backend/.env.example), whose tables come
  from reviewed migrations: no command creates any there;
* EVIDOX_DATABASE_URL names one database, and not the platform's: "own database, never DATABASE_URL". The database itself is
  asked too, on the very connection the command then uses, because one database has many addresses;
* the server does not record it as a database of another environment. Nothing here ever writes that record.

A command that only reads needs no environment. It creates nothing, not even an empty file, and the database itself
refuses it any change.

The API writes in every mode, so before it starts (app.py `create_app`) it is held to all of this as well, by the same code:
`named_database` from the settings alone, then `verify_database` on the server. One thing it does not ask for is that a
server's database has Evidox's tables already.

NOT DECIDED, so not checked and not guessed from a name or a content: which installation an Evidox database belongs to.
Nothing in it says so, and whether every database must have its environment on record is the owner's decision. The Evidox
database of another installation, at an address given here by mistake, cannot be told from this one's own unless the
server records its environment.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from .. import environment
from .config import Settings
from .store import Store, WrongDatabase

# config.py: mock is synthetic and local (docs/Assistant/WEBSITE_EMBED_GUIDE.md adds staging previews), integrated is shared staging
ENVIRONMENTS = {"mock": ("development", "test", "staging"), "integrated": ("staging",), "production": ("production",)}
PLATFORM_URLS = ("DATABASE_URL", "DATABASE_ADMIN_URL")
# Three that every platform database has had since its first schema (tests compare them with app/models.py).
PLATFORM_TABLES = frozenset({"org_tenant", "org_actor", "platform_audit_event"})


def _parsed(url: str | URL) -> URL | None:
    try:
        return make_url(url)
    except (ArgumentError, ValueError):  # the message can repeat a part of the password
        return None


def _one_database(given: str | URL) -> URL:
    """EVIDOX_DATABASE_URL, if it alone says which database is meant: what it leaves out, PGHOST and the like decide."""
    if not given:
        raise WrongDatabase("EVIDOX_DATABASE_URL is not set, and only mock mode has a default")
    url = _parsed(given)
    kind = url.get_backend_name() if url is not None else None
    if kind == "sqlite":
        return url
    if kind != "postgresql":
        raise WrongDatabase("EVIDOX_DATABASE_URL is not the URL of a PostgreSQL or SQLite database")
    hosts = [h for part in (url.host, url.query.get("host")) if part for h in ((part,) if isinstance(part, str) else part)]
    if len(hosts) != 1 or "," in hosts[0] or not url.database or {"dbname", "hostaddr", "service"} & set(url.query):
        raise WrongDatabase("EVIDOX_DATABASE_URL does not name exactly one database: write its host and its name, once")
    return url


def _place(url: URL) -> tuple:
    if url.get_backend_name() == "sqlite":
        return ("sqlite", os.path.normcase(os.path.realpath(url.database or "")))
    return (url.get_backend_name(), (url.host or "").lower(), url.port or 5432, url.database)


def _refuse_the_platforms(url: URL) -> None:
    for name in PLATFORM_URLS:
        other = _parsed(os.environ.get(name) or "")
        if other is not None and _place(other) == _place(url):
            raise WrongDatabase(f"EVIDOX_DATABASE_URL names the same database as {name}, and Evidox has its own")


def _refuse_unfit_settings(settings: Settings, url: URL) -> None:
    """What a command that changes something, and the API, need besides: all from the settings, before any connection."""
    if unknown := environment.problem():
        raise WrongDatabase(unknown)
    here = os.environ[environment.SETTING]
    if here not in ENVIRONMENTS[settings.mode]:
        raise WrongDatabase(f"EVIDOX_MODE {settings.mode} belongs to {' or '.join(ENVIRONMENTS[settings.mode])}, and "
                            f"{environment.SETTING} is {here}")
    if (settings.mode == "mock") != (url.get_backend_name() == "sqlite"):
        raise WrongDatabase("EVIDOX_MODE mock works on synthetic data in a local SQLite file only"
                            if settings.mode == "mock" else f"EVIDOX_MODE {settings.mode} needs a PostgreSQL database")


def named_database(settings: Settings, store: Store | None = None, *, changes: bool) -> URL:
    """The one database that the settings mean, or the one of a `store` that is there already. WrongDatabase if they do not
    fit, or if it is written to be the platform's: all that can be said without connecting."""
    url = _one_database(store.engine.url if store else settings.database_url)
    if changes:
        _refuse_unfit_settings(settings, url)
    _refuse_the_platforms(url)
    return url


def holds_evidox(conn) -> bool:
    """Whether the database `conn` is on has Evidox's tables, where this connection finds them. Refuses the platform's
    database, and an SQLite file with any table of someone else. Read-only."""
    if conn.dialect.name == "sqlite":
        found = [(name, True) for (name,) in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'table'")
                 if not name.startswith("sqlite_")]
        others = {name for name, _ in found if not name.startswith("evx_")}
    else:  # the catalog answers every role, whatever it may read
        found = conn.exec_driver_sql("SELECT relname, pg_catalog.pg_table_is_visible(oid) FROM pg_catalog.pg_class "
                                     "WHERE relkind IN ('r', 'p')").all()
        others = PLATFORM_TABLES.intersection(name for name, _ in found)
    if others:
        raise WrongDatabase("this is the platform's own database, and Evidox has its own" if PLATFORM_TABLES & others else
                            "this database holds tables that are not Evidox's")
    return any(visible and name.startswith("evx_") for name, visible in found)


def _refuse_another_environments(conn) -> None:
    recorded = environment.recorded_environment(conn)
    if not environment.problem() and (another := environment.another_environment(recorded)):
        raise WrongDatabase(another)


def verify_database(store: Store) -> None:
    """What the API asks the server before there is an app that could serve or write anything (app.py create_app). Raises
    WrongDatabase if the server records the database as one of another environment than ZA_ENVIRONMENT, or of one this build
    does not know; if it is the platform's, by its tables, whatever address led there; or if either cannot be read, which
    includes a server that does not answer. A database without a record passes, as before. An SQLite file has no record,
    and is asked for its tables when Evidox's are made (store.py create_schema). Read-only. It leaves no connection open:
    worker processes forked from this one would share it."""
    if store.engine.dialect.name == "sqlite":
        return
    try:
        with store.engine.connect() as conn:
            another = environment.another_environment(environment.recorded_environment(conn))
            if not another:
                holds_evidox(conn)
    except SQLAlchemyError as e:  # its message can name the server, the user and the statement
        raise WrongDatabase("Evidox refuses to start: the environment that the server records for the database, or its "
                            f"tables, could not be read ({type(e).__name__})") from None
    finally:
        store.engine.dispose()
    if another:
        raise WrongDatabase(f"Evidox refuses to start: {another}")


@contextmanager
def database(settings: Settings, store: Store | None = None, *, changes: bool, creates: bool = False):
    """A session on the installation's own Evidox database, or WrongDatabase. `changes`: committed at the end; without it
    the session cannot change anything. `creates`: may make the tables of a mock database that is not there yet."""
    url = named_database(settings, store, changes=changes)
    creates = creates and changes and settings.mode == "mock"
    nothing_there = WrongDatabase("there is no Evidox database here yet" if settings.mode == "mock" else
                                  "this database holds no Evidox tables, which only reviewed migrations create")
    sqlite = url.get_backend_name() == "sqlite"
    if sqlite and not creates and not Path(url.database or "").is_file():
        raise nothing_there  # connecting would leave an empty file
    db = file = None
    try:
        try:
            store = store or Store(settings.database_url)
            if creates:
                store.create_schema()
            db = store.session()
            conn = db.connection()
            if not changes and sqlite:
                file = conn.connection.dbapi_connection
                file.execute("PRAGMA query_only = ON")
            elif not changes:
                conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            if not sqlite:
                _refuse_another_environments(conn)
            if not holds_evidox(conn):
                raise nothing_there
        except SQLAlchemyError as e:  # its message can name the server, the user and the statement
            raise WrongDatabase("the database that EVIDOX_DATABASE_URL names could not be opened or read "
                                f"({type(e).__name__})") from None
        yield db
        if changes:
            db.commit()
    finally:
        if file is not None:
            file.execute("PRAGMA query_only = OFF")  # the pool hands the same connection out again
        if db is not None:
            db.close()  # rolls back whatever was not committed
