"""Thread-safe reusable SQLite connection pool keyed by OS thread ID."""
import logging
import sqlite3
import threading

_thread_local = threading.local()
_conn_lock = threading.Lock()
_all_thread_conns = set()
_conns_by_thread = {}   # (os thread ident, db_file) -> sqlite3.Connection
_CONN_WARN_THRESHOLD = 64
_shutting_down = False


def is_shutting_down() -> bool:
    """Returns True once close_all_thread_local_conns(shutting_down=True) has been called."""
    return _shutting_down


def get_thread_local_conn(db_file, timeout=30.0):
    """
    Returns one reusable SQLite connection per (OS thread, db_file).

    NOTE: connections are keyed by `threading.get_ident()` instead of `threading.local()`.
    On Qt QThreadPool threads PyQt creates and destroys the Python thread state on every
    QRunnable.run() call, which wipes every `threading.local` value. A thread-local cache
    therefore never hits there, and each task opened a brand new connection that
    `_all_thread_conns` kept alive forever (3 handles + ~0.4 MB commit per connection,
    ~16 connections/s -> tens of GB of commit charge and 300k+ handles after a few hours).
    The OS thread id is stable across those calls, so pool threads now reuse one connection.
    """
    if _shutting_down:
        raise sqlite3.OperationalError("Application is shutting down")
    key = (threading.get_ident(), db_file)

    with _conn_lock:
        conn = _conns_by_thread.get(key)

    if conn is not None:
        try:
            if not conn.in_transaction:
                conn.execute("SELECT 1")
            return conn
        except sqlite3.Error:
            # Connection was closed or interrupted underneath us (e.g. close_all_thread_local_conns)
            with _conn_lock:
                if _conns_by_thread.get(key) is conn:
                    del _conns_by_thread[key]
                _all_thread_conns.discard(conn)
            try:
                conn.close()
            except Exception:
                pass
            conn = None

    conn = sqlite3.connect(db_file, timeout=timeout, check_same_thread=False)
    try:
        conn.execute('PRAGMA journal_mode = WAL;')
        conn.execute('PRAGMA synchronous = NORMAL;')
        conn.execute('PRAGMA cache_size = -4000;')
        conn.execute('PRAGMA temp_store = MEMORY;')
        conn.execute('PRAGMA mmap_size = 134217728;')
    except Exception:
        pass
    with _conn_lock:
        if _shutting_down:
            try:
                conn.close()
            except Exception:
                pass
            raise sqlite3.OperationalError("Application is shutting down")
        _conns_by_thread[key] = conn
        _all_thread_conns.add(conn)
        if len(_conns_by_thread) == _CONN_WARN_THRESHOLD:
            logging.warning(
                f"[get_thread_local_conn] {_CONN_WARN_THRESHOLD} cached SQLite connections - possible connection leak"
            )
    return conn


def close_current_thread_conn(db_file):
    """Closes and removes the current OS thread's cached SQLite connection (safe for ephemeral threads)."""
    key = (threading.get_ident(), db_file)
    with _conn_lock:
        conn = _conns_by_thread.pop(key, None)
        if conn is not None:
            _all_thread_conns.discard(conn)
    if conn is not None:
        try:
            if conn.in_transaction:
                conn.rollback()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass


def close_all_thread_local_conns(shutting_down=False):
    """
    Interrupts and closes all tracked thread-local SQLite connections immediately.
    Calling c.interrupt() aborts any in-flight SQLite query in <1ms so shutdown never hangs.
    """
    global _shutting_down
    if shutting_down:
        _shutting_down = True
    with _conn_lock:
        conns = list(_all_thread_conns)
        _all_thread_conns.clear()
        _conns_by_thread.clear()
    for c in conns:
        try:
            c.interrupt()
        except Exception:
            pass
    for c in conns:
        try:
            c.close()
        except Exception:
            pass
    try:
        if hasattr(_thread_local, "conn"):
            _thread_local.conn = None
    except Exception:
        pass
