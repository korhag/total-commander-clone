"""Bounded, session-only record of files already committed by a transfer."""
import atexit
import hashlib
import os
import sqlite3
import tempfile
import weakref


_live_ledgers = weakref.WeakSet()


def _cleanup_ledgers():
    for ledger in list(_live_ledgers):
        try:
            ledger.close()
        except Exception:
            pass


atexit.register(_cleanup_ledgers)


def digest(value):
    return hashlib.sha256(repr(value).encode('utf-8', 'surrogatepass')).digest()


class TransferLedger:
    """Keep small transfers in memory and spill larger histories to a temp DB.

    Paths and fingerprints are hashed before storage. A ledger is shared only
    by sequential jobs in one queue and is discarded when its tasks are cleared.
    """
    LIMIT = 4096

    def __init__(self):
        self._memory = {}
        self._db = None
        self._path = None
        self._pending = 0
        self.disabled = False
        _live_ledgers.add(self)

    @staticmethod
    def _key(value):
        return hashlib.sha256(value.encode('utf-8', 'surrogatepass')).digest()

    def _spill(self):
        fd, path = tempfile.mkstemp(prefix='waypane-ledger-', suffix='.sqlite')
        os.close(fd)
        try:
            db = sqlite3.connect(path, check_same_thread=False)
            db.execute('CREATE TABLE entries (key BLOB PRIMARY KEY, destination BLOB, source BLOB, output BLOB) WITHOUT ROWID')
            db.executemany('INSERT INTO entries VALUES (?, ?, ?, ?)',
                           [(key, *value) for key, value in self._memory.items()])
            db.commit()
        except Exception:
            try:
                db.close()
            except (UnboundLocalError, sqlite3.Error):
                pass
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
        self._path = path
        self._db = db
        self._memory.clear()

    def __setitem__(self, key, value):
        if self.disabled:
            return
        key = self._key(key)
        if self._db is None and len(self._memory) < self.LIMIT:
            self._memory[key] = value
            return
        try:
            if self._db is None:
                self._spill()
            self._db.execute('INSERT OR REPLACE INTO entries VALUES (?, ?, ?, ?)', (key, *value))
            self._pending += 1
            if self._pending >= 512:
                self._db.commit()
                self._pending = 0
        except (OSError, sqlite3.Error):
            self.disabled = True
            raise

    def get(self, key, default=None):
        key = self._key(key)
        if self._db is None:
            return self._memory.get(key, default)
        try:
            row = self._db.execute('SELECT destination, source, output FROM entries WHERE key = ?', (key,)).fetchone()
            return tuple(row) if row else default
        except sqlite3.Error:
            return default

    def close(self):
        if self._db is not None:
            self._db.close()
            self._db = None
        if self._path:
            try:
                os.unlink(self._path)
            except OSError:
                pass
            self._path = None
        self._memory.clear()
        _live_ledgers.discard(self)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
