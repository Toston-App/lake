import logging
import re
import time

from sqlalchemy import create_engine, event
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.utilities.wide_events import record_db_query

engine = create_engine(
    str(settings.SQLALCHEMY_DATABASE_URI),
    pool_size=2,
    max_overflow=3,
    pool_recycle=300,
    pool_pre_ping=True,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

engine_async = create_async_engine(
    settings.SQLALCHEMY_DATABASE_URI_ASYNC.unicode_string(),
    pool_size=12,
    max_overflow=8,
    pool_recycle=300,
    pool_pre_ping=True,
)
async_session = sessionmaker(
    bind=engine_async,
    class_=AsyncSession,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
)

_SQL_VERB_RE = re.compile(r"^\s*(?:--[^\n]*\n|\s)*(SELECT|INSERT|UPDATE|DELETE|WITH)\b", re.IGNORECASE)
_SQL_TABLE_RE = re.compile(
    r"\b(?:FROM|INTO|UPDATE)\s+\"?([a-zA-Z_][a-zA-Z0-9_]*)\"?",
    re.IGNORECASE,
)


def _summarize_sql(statement: str) -> str:
    """Return a safe, low-cardinality label like 'SELECT expenses' without SQL values."""
    if not statement:
        return "UNKNOWN"
    verb_match = _SQL_VERB_RE.match(statement)
    verb = verb_match.group(1).upper() if verb_match else statement.strip().split(None, 1)[0].upper()[:16]
    table_match = _SQL_TABLE_RE.search(statement)
    if table_match:
        return f"{verb} {table_match.group(1)}"[:64]
    return verb[:64]


def _attach_query_telemetry(sync_engine) -> None:
    def _before_execute(conn, cursor, statement, parameters, context, executemany):
        conn.info.setdefault("_we_query_start", []).append(time.perf_counter())

    def _after_execute(conn, cursor, statement, parameters, context, executemany):
        stack = conn.info.get("_we_query_start")
        if not stack:
            return
        duration_ms = (time.perf_counter() - stack.pop()) * 1000.0
        record_db_query(duration_ms, _summarize_sql(statement))

    def _on_error(exception_context):
        conn = exception_context.connection
        if conn is None:
            return
        stack = conn.info.get("_we_query_start")
        if not stack:
            return
        duration_ms = (time.perf_counter() - stack.pop()) * 1000.0
        record_db_query(duration_ms, _summarize_sql(exception_context.statement or ""))

    event.listen(sync_engine, "before_cursor_execute", _before_execute)
    event.listen(sync_engine, "after_cursor_execute", _after_execute)
    event.listen(sync_engine, "handle_error", _on_error)


_attach_query_telemetry(engine_async.sync_engine)
_attach_query_telemetry(engine)

if settings.PROFILE_QUERY_MODE:
    logging.basicConfig()
    logger = logging.getLogger("myapp.sqltime")
    logger.setLevel(logging.DEBUG)

    def before_cursor_execute(
        conn, cursor, statement, parameters, context, executemany
    ):
        conn.info.setdefault("query_start_time", []).append(time.time())
        logger.debug("Start Query: %s" % statement)

    def after_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        total = time.time() - conn.info["query_start_time"].pop(-1)
        logger.debug("Query Complete!")
        logger.debug("Total Time: %f" % total)

    event.listen(
        engine_async.sync_engine, "before_cursor_execute", before_cursor_execute
    )
    event.listen(engine_async.sync_engine, "after_cursor_execute", after_cursor_execute)
