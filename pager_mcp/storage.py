from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Page:
    id: str
    mailbox: str
    payload: dict[str, Any]
    created_at: float
    acked: bool = False


@dataclass(frozen=True)
class Subscription:
    id: str
    mailbox: str
    channel: str
    endpoint: str
    keys: dict[str, Any] | None
    created: float
    renewed: float
    expires: float
    warned: float = 0.0


class MailboxStore:
    def __init__(self, data_dir: str | None, mailbox_ttl: float, message_ttl: float, max_messages: int, subscription_ttl: float = 0, max_subscriptions: int = 16, p2p_max_entries: int = 1000, p2p_max_per_mailbox: int = 256):
        self.mailbox_ttl = mailbox_ttl
        self.message_ttl = message_ttl
        self.max_messages = max_messages
        self.subscription_ttl = subscription_ttl
        self.max_subscriptions = max_subscriptions
        self.p2p_max_entries = p2p_max_entries
        self.invites: dict[str, dict] = {}
        self.epochs: dict[str, int] = {}
        self.burst: dict[str, float] = {}
        self.moved_to: dict[str, str] = {}
        self.moved_epochs: dict[str, int] = {}
        self.moved_at: dict[str, float] = {}
        self.p2p_max_per_mailbox = p2p_max_per_mailbox
        self.lock = threading.RLock()
        self.db: sqlite3.Connection | None = None
        self.mailboxes: dict[str, tuple[float, list[Page]]] = {}
        self.subscriptions: dict[str, list[Subscription]] = {}
        self.modes: dict[str, float] = {}
        self.p2p: dict[tuple[str, str], dict[str, Any]] = {}
        self.keys: dict[str, dict[str, Any]] = {}
        if data_dir:
            path = Path(data_dir)
            path.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path / "pager.sqlite3", check_same_thread=False)
            self.db.execute("CREATE TABLE IF NOT EXISTS mailboxes (token TEXT PRIMARY KEY, last_seen REAL NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS pages (id TEXT PRIMARY KEY, token TEXT NOT NULL, payload TEXT NOT NULL, created REAL NOT NULL, acked INTEGER NOT NULL DEFAULT 0)")
            self.db.execute("CREATE TABLE IF NOT EXISTS push_subscriptions (id TEXT PRIMARY KEY, token TEXT NOT NULL, channel TEXT NOT NULL, endpoint TEXT NOT NULL, keys TEXT, created REAL NOT NULL, renewed REAL NOT NULL, expires REAL NOT NULL, warned REAL NOT NULL DEFAULT 0)")
            self.db.execute("CREATE TABLE IF NOT EXISTS mailbox_modes (token TEXT PRIMARY KEY, webclient_expires REAL NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS p2p_dedupe (mailbox TEXT NOT NULL, p2p_id TEXT NOT NULL, message_id TEXT NOT NULL, payload_sha256 TEXT NOT NULL, seen_at REAL NOT NULL, expires_at REAL NOT NULL, PRIMARY KEY (mailbox, p2p_id))")
            self.db.execute("CREATE TABLE IF NOT EXISTS invites (slug TEXT PRIMARY KEY, u1 TEXT NOT NULL, u2 TEXT, s TEXT, n TEXT, i TEXT, expires REAL NOT NULL, scheme TEXT NOT NULL DEFAULT 'pagerapp', chat INTEGER NOT NULL DEFAULT 0)")
            self.db.execute("CREATE TABLE IF NOT EXISTS mailbox_epochs (token TEXT PRIMARY KEY, epoch INTEGER NOT NULL DEFAULT 0)")
            self.db.execute("CREATE TABLE IF NOT EXISTS moved_mailboxes (token TEXT PRIMARY KEY, destination TEXT NOT NULL, epoch INTEGER NOT NULL DEFAULT 0, moved_at REAL NOT NULL DEFAULT 0)")
            self.db.execute("CREATE TABLE IF NOT EXISTS burst_mailboxes (token TEXT PRIMARY KEY, created_at REAL NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS mailbox_keys (token TEXT PRIMARY KEY, key TEXT NOT NULL, fingerprint TEXT NOT NULL, created_at REAL NOT NULL, expires REAL NOT NULL)")
            self.db.execute("CREATE INDEX IF NOT EXISTS p2p_dedupe_expires_idx ON p2p_dedupe(expires_at)")
            self.db.execute("CREATE INDEX IF NOT EXISTS p2p_dedupe_seen_idx ON p2p_dedupe(seen_at)")
            # Purge scans these columns on every cleanup tick.
            self.db.execute("CREATE INDEX IF NOT EXISTS pages_created_idx ON pages(created)")
            self.db.execute("CREATE INDEX IF NOT EXISTS push_subscriptions_expires_idx ON push_subscriptions(expires)")
            self.db.execute("CREATE INDEX IF NOT EXISTS mailbox_keys_expires_idx ON mailbox_keys(expires)")
            try:
                self.db.execute("ALTER TABLE push_subscriptions ADD COLUMN warned REAL NOT NULL DEFAULT 0")
            except sqlite3.OperationalError:
                pass
            try:
                self.db.execute("ALTER TABLE pages ADD COLUMN acked INTEGER NOT NULL DEFAULT 0")
            except sqlite3.OperationalError:
                pass
            try:
                self.db.execute("ALTER TABLE moved_mailboxes ADD COLUMN epoch INTEGER NOT NULL DEFAULT 0")
            except sqlite3.OperationalError:
                pass
            try:
                self.db.execute("ALTER TABLE moved_mailboxes ADD COLUMN moved_at REAL NOT NULL DEFAULT 0")
            except sqlite3.OperationalError:
                pass
            # Legacy tombstones get a full TTL from now on (they had no timestamp).
            self.db.execute("UPDATE moved_mailboxes SET moved_at = ? WHERE moved_at = 0", (time.time(),))
            self.db.commit()

    def _expiry(self, now: float) -> float:
        return now + self.subscription_ttl if self.subscription_ttl else now + 100 * 365 * 86400

    def _purge(self, now: float) -> None:
        cutoff_page = now - self.message_ttl if self.message_ttl else float("-inf")
        cutoff_box = now - self.mailbox_ttl if self.mailbox_ttl else float("-inf")
        if self.db:
            self.db.execute("DELETE FROM pages WHERE created < ?", (cutoff_page,))
            # A webclient mode that was not refreshed lapses: drop the retained (acked) copies.
            self.db.execute("DELETE FROM pages WHERE acked=1 AND token IN (SELECT token FROM mailbox_modes WHERE webclient_expires <= ?)", (now,))
            self.db.execute("DELETE FROM mailbox_modes WHERE webclient_expires <= ?", (now,))
            self.db.execute("DELETE FROM mailboxes WHERE last_seen < ? AND token NOT IN (SELECT DISTINCT token FROM pages)", (cutoff_box,))
            self.db.execute("DELETE FROM push_subscriptions WHERE expires <= ?", (now,))
            self.db.execute("DELETE FROM push_subscriptions WHERE token NOT IN (SELECT token FROM mailboxes) AND token NOT IN (SELECT DISTINCT token FROM pages)")
            self.db.execute("DELETE FROM p2p_dedupe WHERE expires_at <= ?", (now,))
            burst_cutoff = now - self.mailbox_ttl if self.mailbox_ttl else 0
            self.db.execute("DELETE FROM burst_mailboxes WHERE created_at < ?", (burst_cutoff,))
            self.db.execute("DELETE FROM moved_mailboxes WHERE moved_at < ?", (burst_cutoff,))
            self.db.execute("DELETE FROM invites WHERE expires <= ?", (now,))
            self.db.execute("DELETE FROM mailbox_keys WHERE expires <= ?", (now,))
            self.db.commit()
        else:
            for token in list(self.modes):
                if self.modes[token] <= now:
                    del self.modes[token]
                    if token in self.mailboxes:
                        last_seen, pages = self.mailboxes[token]
                        self.mailboxes[token] = (last_seen, [page for page in pages if not page.acked])
            for token, (last_seen, pages) in list(self.mailboxes.items()):
                pages[:] = [page for page in pages if page.created_at >= cutoff_page]
                if last_seen < cutoff_box and not pages:
                    del self.mailboxes[token]
            for token in list(self.subscriptions):
                if token not in self.mailboxes:
                    del self.subscriptions[token]
                    continue
                self.subscriptions[token] = [sub for sub in self.subscriptions[token] if sub.expires > now]
                if not self.subscriptions[token]:
                    del self.subscriptions[token]
            for key in [k for k, entry in self.p2p.items() if entry["expires_at"] <= now]:
                del self.p2p[key]
            for token in [t for t, created in self.burst.items() if created < cutoff_box]:
                del self.burst[token]
            for token in [t for t, moved_at in self.moved_at.items() if moved_at < cutoff_box]:
                self.moved_to.pop(token, None)
                self.moved_epochs.pop(token, None)
                del self.moved_at[token]
            for token in [t for t, record in self.keys.items() if record["expires_at"] <= now]:
                del self.keys[token]

    def add_invite(self, slug: str, u1: str, u2, s, n, i, expires: float, scheme: str = "pagerapp", chat: bool = False) -> None:
        record = {"slug": slug, "u1": u1, "u2": u2, "s": s, "n": n, "i": i, "expires": expires, "scheme": scheme, "chat": chat}
        if self.db:
            self.db.execute("INSERT OR REPLACE INTO invites (slug, u1, u2, s, n, i, expires, scheme, chat) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (slug, u1, u2, s, n, i, expires, scheme, chat))
            self.db.commit()
        else:
            self.invites[slug] = record

    def get_invite(self, slug: str):
        now = time.time()
        if self.db:
            row = self.db.execute("SELECT slug, u1, u2, s, n, i, expires, scheme, chat FROM invites WHERE slug = ?", (slug,)).fetchone()
            if not row:
                return None
            record = {"slug": row[0], "u1": row[1], "u2": row[2], "s": row[3], "n": row[4], "i": row[5], "expires": row[6], "scheme": row[7] or "pagerapp", "chat": bool(row[8])}
        else:
            record = self.invites.get(slug)
            if record is None:
                return None
        if record["expires"] <= now:
            return None  # expired invites are simply gone
        return record

    def invites_for_mailbox(self, token: str) -> list[dict]:
        if self.db:
            rows = self.db.execute("SELECT slug FROM invites WHERE u1 = ? OR u2 = ?", (token, token)).fetchall()
            return [{"slug": row[0]} for row in rows]
        return [r for r in self.invites.values() if r.get("u1") == token or r.get("u2") == token]

    def delete_invite(self, slug: str) -> None:
        if self.db:
            self.db.execute("DELETE FROM invites WHERE slug = ?", (slug,))
            self.db.commit()
        else:
            self.invites.pop(slug, None)

    def put_key(self, token: str, key: str, fingerprint: str, created_at: float, expires_at: float) -> dict:
        """Cache a mailbox's public key for a short TTL (one current key per mailbox)."""
        record = {"key": key, "fingerprint": fingerprint, "created_at": created_at, "expires_at": expires_at}
        with self.lock:
            if self.db:
                self.db.execute("INSERT OR REPLACE INTO mailbox_keys (token, key, fingerprint, created_at, expires) VALUES (?, ?, ?, ?, ?)", (token, key, fingerprint, created_at, expires_at))
                self.db.commit()
            else:
                self.keys[token] = record
        return record

    def get_key(self, token: str, consume: bool = False) -> dict | None:
        """The cached public key for a mailbox, or None when absent/expired.

        consume=True is the one-shot handoff: the key is returned once and
        removed from the cache immediately (no lingering copy).
        """
        now = time.time()
        with self.lock:
            if self.db:
                row = self.db.execute("SELECT key, fingerprint, created_at, expires FROM mailbox_keys WHERE token = ?", (token,)).fetchone()
                record = {"key": row[0], "fingerprint": row[1], "created_at": row[2], "expires_at": row[3]} if row else None
            else:
                record = dict(self.keys[token]) if token in self.keys else None
            if record is None:
                return None
            expired = record["expires_at"] <= now
            if expired or consume:
                if self.db:
                    self.db.execute("DELETE FROM mailbox_keys WHERE token = ?", (token,))
                    self.db.commit()
                else:
                    self.keys.pop(token, None)
            return None if expired else record

    def delete_key(self, token: str) -> bool:
        with self.lock:
            if self.db:
                cur = self.db.execute("DELETE FROM mailbox_keys WHERE token = ?", (token,))
                self.db.commit()
                return cur.rowcount > 0
            return self.keys.pop(token, None) is not None

    def epoch(self, token: str) -> int:
        if self.db:
            row = self.db.execute("SELECT epoch FROM mailbox_epochs WHERE token = ?", (token,)).fetchone()
            return int(row[0]) if row else 0
        return self.epochs.get(token, 0)

    def set_epoch(self, token: str, value: int) -> None:
        if self.db:
            self.db.execute("INSERT OR REPLACE INTO mailbox_epochs (token, epoch) VALUES (?, ?)", (token, value))
            self.db.commit()
        else:
            self.epochs[token] = value

    def has_mailbox(self, token: str) -> bool:
        return token in self.mailbox_tokens()

    def export_mailbox(self, token: str) -> dict | None:
        if not self.has_mailbox(token):
            return None
        state = {
            "uuid": token,
            "epoch": self.epoch(token),
            "pages": [{"id": p.id, "payload": p.payload, "created_at": p.created_at, "acked": p.acked} for p in self.pending(token)],
            "subscriptions": [{"id": s.id, "channel": s.channel, "endpoint": s.endpoint, "keys": s.keys, "created": s.created, "renewed": s.renewed, "expires": s.expires, "warned": s.warned} for s in self.subscriptions_for(token)],
            "modes": self.modes.get(token, 0),
        }
        # A burst mailbox carries its creation time so the receiving side knows
        # this is a reconciliation merge, not a normal move (no epoch conflict).
        if self.db:
            row = self.db.execute("SELECT created_at FROM burst_mailboxes WHERE token = ?", (token,)).fetchone()
            if row:
                state["created_at"] = row[0]
        elif token in self.burst:
            state["created_at"] = self.burst[token]
        key_record = self.get_key(token)
        if key_record:
            state["key"] = key_record
        return state

    def import_mailbox(self, state: dict) -> None:
        token = state["uuid"]
        self.touch(token)
        for page in state.get("pages", []):
            with self.lock:
                if self.db:
                    self.db.execute("INSERT OR REPLACE INTO pages VALUES(?,?,?,?,?)", (page["id"], token, json.dumps(page["payload"]), page["created_at"], 1 if page.get("acked") else 0))
                else:
                    last_seen, pages = self.mailboxes[token]
                    pages.append(Page(page["id"], token, page["payload"], page["created_at"], page.get("acked", False)))
                    self.mailboxes[token] = (last_seen, pages)
        for sub in state.get("subscriptions", []):
            self.add_subscription(token, sub["channel"], sub["endpoint"], sub.get("keys"))
        self.set_epoch(token, int(state.get("epoch", 0)))
        self._import_key(token, state.get("key"))

    def delete_mailbox(self, token: str) -> None:
        """After a successful move the local state is gone (no tombstone/redirect)."""
        if self.db:
            self.db.execute("DELETE FROM pages WHERE token = ?", (token,))
            self.db.execute("DELETE FROM push_subscriptions WHERE token = ?", (token,))
            self.db.execute("DELETE FROM mailbox_modes WHERE token = ?", (token,))
            self.db.execute("DELETE FROM mailboxes WHERE token = ?", (token,))
            self.db.execute("DELETE FROM mailbox_epochs WHERE token = ?", (token,))
            self.db.execute("DELETE FROM mailbox_keys WHERE token = ?", (token,))
            self.db.commit()
        else:
            self.mailboxes.pop(token, None)
            self.subscriptions.pop(token, None)
            self.modes.pop(token, None)
            self.epochs.pop(token, None)
            self.keys.pop(token, None)

    def mark_moved(self, token: str, destination: str, epoch: int = 0) -> None:
        now = time.time()
        if self.db:
            self.db.execute("INSERT OR REPLACE INTO moved_mailboxes (token, destination, epoch, moved_at) VALUES (?, ?, ?, ?)", (token, destination, int(epoch), now))
            self.db.commit()
        else:
            self.moved_to[token] = destination
            self.moved_epochs[token] = int(epoch)
            self.moved_at[token] = now

    def moved_destination(self, token: str) -> str | None:
        if self.db:
            row = self.db.execute("SELECT destination FROM moved_mailboxes WHERE token = ?", (token,)).fetchone()
            return row[0] if row else None
        return self.moved_to.get(token)

    def moved_epoch(self, token: str) -> int:
        if self.db:
            row = self.db.execute("SELECT epoch FROM moved_mailboxes WHERE token = ?", (token,)).fetchone()
            return int(row[0]) if row else 0
        return self.moved_epochs.get(token, 0)

    def clear_moved(self, token: str) -> None:
        if self.db:
            self.db.execute("DELETE FROM moved_mailboxes WHERE token = ?", (token,))
            self.db.commit()
        else:
            self.moved_to.pop(token, None)
            self.moved_epochs.pop(token, None)
            self.moved_at.pop(token, None)

    def mark_burst(self, token: str, created_at: float) -> None:
        """An unconfirmed, locally-created mailbox is marked burst until reconciled.

        created_at is the creation time of the oldest *message* when available,
        else the mailbox creation time. It decides who wins on reconnect: the
        oldest created_at wins, and the other side is handed over with a
        tombstone. The burst flag expires with MESSAGE_TTL_DAYS.
        """
        if self.db:
            self.db.execute("INSERT OR REPLACE INTO burst_mailboxes (token, created_at) VALUES (?, ?)", (token, created_at))
            self.db.commit()
        else:
            self.burst[token] = created_at

    def is_burst(self, token: str) -> bool:
        if self.db:
            return self.db.execute("SELECT 1 FROM burst_mailboxes WHERE token = ?", (token,)).fetchone() is not None
        return token in self.burst

    def burst_inventory(self) -> list[dict]:
        """Only hashes + creation times, never the raw UUID or message content."""
        if self.db:
            rows = self.db.execute("SELECT token, created_at FROM burst_mailboxes").fetchall()
            return [{"token": row[0], "created_at": row[1], "epoch": self.epoch(row[0])} for row in rows]
        return [{"token": token, "created_at": created_at, "epoch": self.epoch(token)} for token, created_at in self.burst.items()]

    def clear_burst(self, token: str) -> None:
        if self.db:
            self.db.execute("DELETE FROM burst_mailboxes WHERE token = ?", (token,))
            self.db.commit()
        else:
            self.burst.pop(token, None)

    def merge_import(self, state: dict) -> None:
        """Import a mailbox while merging on page-id (dedupe, keep created_at/acked)."""
        token = state["uuid"]
        self.touch(token)
        existing_ids = {p.id for p in self.pending(token)}
        for page in state.get("pages", []):
            if page["id"] in existing_ids:
                continue  # never overwrite an existing page (dedupe on id)
            with self.lock:
                if self.db:
                    self.db.execute("INSERT INTO pages VALUES(?,?,?,?,?)", (page["id"], token, json.dumps(page["payload"]), page["created_at"], 1 if page.get("acked") else 0))
                else:
                    last_seen, pages = self.mailboxes[token]
                    pages.append(Page(page["id"], token, page["payload"], page["created_at"], page.get("acked", False)))
                    self.mailboxes[token] = (last_seen, pages)
            if self.db:
                self.db.commit()
        for sub in state.get("subscriptions", []):
            self.add_subscription(token, sub["channel"], sub["endpoint"], sub.get("keys"))
        self.set_epoch(token, max(self.epoch(token), int(state.get("epoch", 0))))
        self._import_key(token, state.get("key"))

    def _import_key(self, token: str, record) -> None:
        """Import a key record from a move/merge; never replace a newer local one."""
        if not isinstance(record, dict):
            return
        key = record.get("key")
        fingerprint = record.get("fingerprint")
        if not isinstance(key, str) or not isinstance(fingerprint, str):
            return
        try:
            created_at = float(record.get("created_at", 0))
            expires_at = float(record.get("expires_at", 0))
        except (TypeError, ValueError):
            return
        if expires_at <= time.time():
            return
        existing = self.get_key(token)
        if existing and existing["created_at"] > created_at:
            return
        self.put_key(token, key, fingerprint, created_at, expires_at)

    def mailbox_tokens(self) -> list[str]:
        """All mailbox tokens this instance knows (for mesh ownership checks)."""
        if self.db:
            return [row[0] for row in self.db.execute("SELECT token FROM mailboxes")]
        return list(self.mailboxes)

    def touch(self, token: str) -> None:
        with self.lock:
            now = time.time()
            self._purge(now)
            if self.db:
                self.db.execute("INSERT INTO mailboxes(token,last_seen) VALUES(?,?) ON CONFLICT(token) DO UPDATE SET last_seen=excluded.last_seen", (token, now))
                self.db.commit()
            else:
                self.mailboxes.setdefault(token, (now, []))
                self.mailboxes[token] = (now, self.mailboxes[token][1])

    def purge(self) -> None:
        """Expire mailboxes, messages and push subscriptions now.

        Called by the periodic reaper so an idle server sheds forgotten
        accounts and dead subscriptions even when no request ever arrives.
        """
        with self.lock:
            self._purge(time.time())

    def enqueue(self, token: str, payload: dict[str, Any]) -> Page | None:
        with self.lock:
            self.touch(token)
            now = time.time()
            page = Page(str(uuid.uuid4()), token, payload, now)
            # New messages are queued normally; only when the queue is full do we
            # make room by dropping the oldest *read* (acked) copy. No read copy
            # means the mailbox is genuinely full.
            if len(self.pending(token)) >= self.max_messages and not self.evict_oldest_acked(token):
                return None
            if self.db:
                self.db.execute("INSERT INTO pages VALUES(?,?,?,?,?)", (page.id, token, json.dumps(payload), now, 0))
                self.db.commit()
            else:
                last_seen, pages = self.mailboxes[token]
                pages.append(page)
                self.mailboxes[token] = (last_seen, pages)
            return page

    def evict_oldest_acked(self, token: str) -> bool:
        """Remove the oldest retained (acked/read) message. Returns False if there is none."""
        with self.lock:
            if self.db:
                row = self.db.execute("SELECT id FROM pages WHERE token=? AND acked=1 ORDER BY created,id LIMIT 1", (token,)).fetchone()
                if not row:
                    return False
                self.db.execute("DELETE FROM pages WHERE id=?", (row[0],))
                self.db.commit()
                return True
            last_seen, pages = self.mailboxes.get(token, (0, []))
            for index, page in enumerate(pages):
                if page.acked:
                    del pages[index]
                    return True
            return False

    def pending(self, token: str) -> list[Page]:
        """All queued messages, including retained (acked) copies, oldest first."""
        with self.lock:
            self._purge(time.time())
            if self.db:
                rows = self.db.execute("SELECT id,token,payload,created,acked FROM pages WHERE token=? ORDER BY created,id", (token,)).fetchall()
                return [Page(row[0], row[1], json.loads(row[2]), row[3], bool(row[4])) for row in rows]
            return list(self.mailboxes.get(token, (0, []))[1])

    def unacked(self, token: str) -> list[Page]:
        """Only messages that have not been acknowledged (what /wait may deliver)."""
        with self.lock:
            return [page for page in self.pending(token) if not page.acked]

    def pop(self, token: str) -> Page | None:
        pages = self.unacked(token)
        if not pages:
            return None
        page = pages[0]
        with self.lock:
            if self.db:
                self.db.execute("DELETE FROM pages WHERE id=?", (page.id,))
                self.db.commit()
            else:
                last_seen, stored = self.mailboxes[token]
                self.mailboxes[token] = (last_seen, [item for item in stored if item.id != page.id])
        return page

    def remove(self, page_id: str) -> None:
        with self.lock:
            if self.db:
                self.db.execute("DELETE FROM pages WHERE id=?", (page_id,))
                self.db.commit()
            else:
                for token, (last_seen, pages) in self.mailboxes.items():
                    self.mailboxes[token] = (last_seen, [page for page in pages if page.id != page_id])

    def retain(self, token: str, page_id: str | None = None) -> Page | None:
        """Acknowledge a message but keep it (webclient mode).

        The page is flagged `acked` (read) and stays in the queue, counting
        towards the cap; it is evicted when the queue fills or when the webclient
        mode lapses.
        """
        with self.lock:
            pages = self.pending(token)
            target = next((p for p in pages if p.id == page_id), None) if page_id else next((p for p in pages if not p.acked), None)
            if target is None:
                return None
            if self.db:
                self.db.execute("UPDATE pages SET acked=1 WHERE id=?", (target.id,))
                self.db.commit()
            else:
                last_seen, stored = self.mailboxes[token]
                self.mailboxes[token] = (last_seen, [Page(p.id, p.mailbox, p.payload, p.created_at, True if p.id == target.id else p.acked) for p in stored])
            return Page(target.id, target.mailbox, target.payload, target.created_at, True)

    def drop_acked(self, token: str) -> None:
        with self.lock:
            if self.db:
                self.db.execute("DELETE FROM pages WHERE token=? AND acked=1", (token,))
                self.db.commit()
            elif token in self.mailboxes:
                last_seen, pages = self.mailboxes[token]
                self.mailboxes[token] = (last_seen, [page for page in pages if not page.acked])

    def set_webclient(self, token: str, expires: float | None) -> None:
        """Enable (with an expiry) or disable (None) webclient retention for a mailbox."""
        with self.lock:
            self.touch(token)
            if expires is None:
                self.drop_acked(token)
                if self.db:
                    self.db.execute("DELETE FROM mailbox_modes WHERE token=?", (token,))
                    self.db.commit()
                else:
                    self.modes.pop(token, None)
            elif self.db:
                self.db.execute("INSERT INTO mailbox_modes(token,webclient_expires) VALUES(?,?) ON CONFLICT(token) DO UPDATE SET webclient_expires=excluded.webclient_expires", (token, expires))
                self.db.commit()
            else:
                self.modes[token] = expires

    def webclient_expires(self, token: str) -> float | None:
        with self.lock:
            self._purge(time.time())
            if self.db:
                row = self.db.execute("SELECT webclient_expires FROM mailbox_modes WHERE token=?", (token,)).fetchone()
                return row[0] if row else None
            return self.modes.get(token)

    def webclient_active(self, token: str, now: float | None = None) -> bool:
        with self.lock:
            moment = time.time() if now is None else now
            if self.db:
                row = self.db.execute("SELECT webclient_expires FROM mailbox_modes WHERE token=?", (token,)).fetchone()
                return bool(row and row[0] > moment)
            return self.modes.get(token, 0) > moment

    def _enforce_p2p_caps(self, token: str) -> None:
        if self.db:
            excess = self.db.execute("SELECT COUNT(*) FROM p2p_dedupe WHERE mailbox=?", (token,)).fetchone()[0] - self.p2p_max_per_mailbox
            if excess > 0:
                self.db.execute("DELETE FROM p2p_dedupe WHERE rowid IN (SELECT rowid FROM p2p_dedupe WHERE mailbox=? ORDER BY seen_at ASC LIMIT ?)", (token, excess))
            excess = self.db.execute("SELECT COUNT(*) FROM p2p_dedupe").fetchone()[0] - self.p2p_max_entries
            if excess > 0:
                self.db.execute("DELETE FROM p2p_dedupe WHERE rowid IN (SELECT rowid FROM p2p_dedupe ORDER BY seen_at ASC LIMIT ?)", (excess,))
            self.db.commit()
        else:
            mine = sorted((key for key in self.p2p if key[0] == token), key=lambda key: self.p2p[key]["seen_at"])
            for key in mine[: max(0, len(mine) - self.p2p_max_per_mailbox)]:
                del self.p2p[key]
            everything = sorted(self.p2p, key=lambda key: self.p2p[key]["seen_at"])
            for key in everything[: max(0, len(everything) - self.p2p_max_entries)]:
                del self.p2p[key]

    def p2p_enqueue(self, token: str, p2p_id: str, payload: dict[str, Any], payload_sha256: str, cache_expires_at: float) -> tuple[str, Any]:
        """Idempotent enqueue for a P2P message.

        Returns ("new", Page) | ("duplicate", message_id) | ("conflict", None) |
        ("full", None). The lookup and the queue/cache inserts happen under the
        store lock (one commit), so concurrent identical posts create exactly one
        message.
        """
        with self.lock:
            now = time.time()
            self._purge(now)
            if self.db:
                row = self.db.execute("SELECT message_id, payload_sha256 FROM p2p_dedupe WHERE mailbox=? AND p2p_id=?", (token, p2p_id)).fetchone()
                if row:
                    return ("duplicate", row[0]) if row[1] == payload_sha256 else ("conflict", None)
            else:
                entry = self.p2p.get((token, p2p_id))
                if entry:
                    return ("duplicate", entry["message_id"]) if entry["payload_sha256"] == payload_sha256 else ("conflict", None)
            self.touch(token)
            if len(self.pending(token)) >= self.max_messages:
                return ("full", None)
            page = Page(str(uuid.uuid4()), token, payload, now)
            if self.db:
                self.db.execute("INSERT INTO pages VALUES(?,?,?,?,?)", (page.id, token, json.dumps(payload), now, 0))
                self.db.execute("INSERT INTO p2p_dedupe VALUES(?,?,?,?,?,?)", (token, p2p_id, page.id, payload_sha256, now, cache_expires_at))
                self.db.commit()
                self._enforce_p2p_caps(token)
            else:
                last_seen, pages = self.mailboxes[token]
                pages.append(page)
                self.mailboxes[token] = (last_seen, pages)
                self.p2p[(token, p2p_id)] = {"message_id": page.id, "payload_sha256": payload_sha256, "seen_at": now, "expires_at": cache_expires_at}
                self._enforce_p2p_caps(token)
            return ("new", page)

    def add_subscription(self, token: str, channel: str, endpoint: str, keys: dict[str, Any] | None) -> Subscription | None:
        """Register a push subscription with a fresh lease. Returns None if the mailbox already has the maximum number of active subscriptions."""
        with self.lock:
            self.touch(token)
            now = time.time()
            expires = self._expiry(now)
            if len(self.subscriptions_for(token, now)) >= self.max_subscriptions:
                return None
            sub = Subscription(str(uuid.uuid4()), token, channel, endpoint, keys, now, now, expires, 0.0)
            if self.db:
                self.db.execute("INSERT INTO push_subscriptions VALUES(?,?,?,?,?,?,?,?,?)", (sub.id, token, channel, endpoint, json.dumps(keys) if keys is not None else None, now, now, expires, 0.0))
                self.db.commit()
            else:
                self.subscriptions.setdefault(token, []).append(sub)
            return sub

    def renew_subscription(self, token: str, sub_id: str) -> Subscription | None:
        """Extend the lease of an existing subscription and clear its warning. Returns None if not found."""
        with self.lock:
            now = time.time()
            expires = self._expiry(now)
            if self.db:
                row = self.db.execute("SELECT id,token,channel,endpoint,keys,created FROM push_subscriptions WHERE id=? AND token=?", (sub_id, token)).fetchone()
                if not row:
                    return None
                self.db.execute("UPDATE push_subscriptions SET renewed=?, expires=?, warned=0 WHERE id=?", (now, expires, sub_id))
                self.db.commit()
                return Subscription(row[0], row[1], row[2], row[3], json.loads(row[4]) if row[4] else None, row[5], now, expires, 0.0)
            for index, sub in enumerate(self.subscriptions.get(token, [])):
                if sub.id == sub_id:
                    renewed = Subscription(sub.id, sub.mailbox, sub.channel, sub.endpoint, sub.keys, sub.created, now, expires, 0.0)
                    self.subscriptions[token][index] = renewed
                    return renewed
            return None

    def update_subscription(self, token: str, sub_id: str, endpoint: str, keys: dict[str, Any] | None) -> Subscription | None:
        """Overwrite an existing subscription's endpoint/token (write-only) and extend its lease.

        Used to rotate a device token or change an endpoint without ever reading the
        old value back. Returns None if not found.
        """
        with self.lock:
            now = time.time()
            expires = self._expiry(now)
            keys_json = json.dumps(keys) if keys is not None else None
            if self.db:
                row = self.db.execute("SELECT id,token,channel,created FROM push_subscriptions WHERE id=? AND token=?", (sub_id, token)).fetchone()
                if not row:
                    return None
                self.db.execute("UPDATE push_subscriptions SET endpoint=?, keys=?, renewed=?, expires=?, warned=0 WHERE id=?", (endpoint, keys_json, now, expires, sub_id))
                self.db.commit()
                return Subscription(row[0], row[1], row[2], endpoint, keys, row[3], now, expires, 0.0)
            for index, sub in enumerate(self.subscriptions.get(token, [])):
                if sub.id == sub_id:
                    updated = Subscription(sub.id, sub.mailbox, sub.channel, endpoint, keys, sub.created, now, expires, 0.0)
                    self.subscriptions[token][index] = updated
                    return updated
            return None

    def subscriptions_for(self, token: str, now: float | None = None) -> list[Subscription]:
        """Active (non-expired) subscriptions for a mailbox."""
        moment = time.time() if now is None else now
        with self.lock:
            self._purge(time.time())
            if self.db:
                rows = self.db.execute("SELECT id,token,channel,endpoint,keys,created,renewed,expires,warned FROM push_subscriptions WHERE token=? AND expires > ? ORDER BY created,id", (token, moment)).fetchall()
                return [Subscription(row[0], row[1], row[2], row[3], json.loads(row[4]) if row[4] else None, row[5], row[6], row[7], row[8]) for row in rows]
            return [sub for sub in self.subscriptions.get(token, []) if sub.expires > moment]

    def subscriptions_nearing_expiry(self, now: float, window: float) -> list[Subscription]:
        """Active subscriptions whose lease ends within `window` seconds and that have not been warned yet."""
        with self.lock:
            if self.db:
                rows = self.db.execute("SELECT id,token,channel,endpoint,keys,created,renewed,expires,warned FROM push_subscriptions WHERE warned=0 AND expires > ? AND expires <= ?", (now, now + window)).fetchall()
                return [Subscription(row[0], row[1], row[2], row[3], json.loads(row[4]) if row[4] else None, row[5], row[6], row[7], row[8]) for row in rows]
            result: list[Subscription] = []
            for subs in self.subscriptions.values():
                result.extend(sub for sub in subs if sub.warned == 0 and now < sub.expires <= now + window)
            return result

    def mark_warned(self, sub_id: str) -> None:
        with self.lock:
            now = time.time()
            if self.db:
                self.db.execute("UPDATE push_subscriptions SET warned=? WHERE id=?", (now, sub_id))
                self.db.commit()
                return
            for token, subs in self.subscriptions.items():
                for index, sub in enumerate(subs):
                    if sub.id == sub_id:
                        self.subscriptions[token][index] = Subscription(sub.id, sub.mailbox, sub.channel, sub.endpoint, sub.keys, sub.created, sub.renewed, sub.expires, now)
                        return

    def remove_subscription(self, token: str, sub_id: str) -> bool:
        with self.lock:
            if self.db:
                cursor = self.db.execute("DELETE FROM push_subscriptions WHERE id=? AND token=?", (sub_id, token))
                self.db.commit()
                return cursor.rowcount > 0
            for index, sub in enumerate(self.subscriptions.get(token, [])):
                if sub.id == sub_id:
                    del self.subscriptions[token][index]
                    return True
            return False

    def remove_subscriptions(self, token: str, channel: str | None = None) -> int:
        with self.lock:
            if self.db:
                if channel:
                    cursor = self.db.execute("DELETE FROM push_subscriptions WHERE token=? AND channel=?", (token, channel))
                else:
                    cursor = self.db.execute("DELETE FROM push_subscriptions WHERE token=?", (token,))
                self.db.commit()
                return cursor.rowcount
            current = self.subscriptions.get(token, [])
            if channel:
                kept = [sub for sub in current if sub.channel != channel]
                removed = len(current) - len(kept)
                if kept:
                    self.subscriptions[token] = kept
                else:
                    self.subscriptions.pop(token, None)
                return removed
            removed = len(current)
            self.subscriptions.pop(token, None)
            return removed
