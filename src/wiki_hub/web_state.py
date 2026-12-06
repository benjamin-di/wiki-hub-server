"""Encrypted, expiring browser state kept outside cookies and application source."""

import base64
import hashlib
import json
import secrets
import time

from cryptography.fernet import Fernet, InvalidToken

LOGIN_TTL = 600


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class BrowserState:
    def __init__(self, state, key):
        if len(key) < 32:
            raise ValueError("WIKI_WEB_SESSION_KEY must contain at least 32 characters.")
        self.state = state
        self.cipher = Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))
        with state.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS browser_logins (
                    id TEXT PRIMARY KEY, binding TEXT NOT NULL, payload TEXT NOT NULL, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS browser_sessions (
                    id TEXT PRIMARY KEY, issuer TEXT NOT NULL, subject TEXT NOT NULL,
                    payload TEXT NOT NULL, expires REAL NOT NULL, touched REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS identity_profiles (
                    issuer TEXT NOT NULL, subject TEXT NOT NULL, name TEXT NOT NULL,
                    email TEXT NOT NULL, username TEXT NOT NULL, updated REAL NOT NULL,
                    PRIMARY KEY(issuer,subject));
                CREATE TABLE IF NOT EXISTS browser_logout_events (
                    issuer TEXT NOT NULL, jti TEXT NOT NULL, expires REAL NOT NULL, PRIMARY KEY(issuer,jti));
                CREATE TABLE IF NOT EXISTS browser_revocations (
                    issuer TEXT NOT NULL, subject TEXT NOT NULL, sid TEXT NOT NULL, issued REAL NOT NULL,
                    PRIMARY KEY(issuer,subject,sid));
                CREATE TABLE IF NOT EXISTS browser_signed_out_sessions (
                    id TEXT PRIMARY KEY, expires REAL NOT NULL);
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(browser_sessions)")}
            for name, definition in (("sid", "TEXT NOT NULL DEFAULT ''"), ("issued", "REAL NOT NULL DEFAULT 0")):
                if name not in columns:
                    db.execute(f"ALTER TABLE browser_sessions ADD COLUMN {name} {definition}")

    def encrypt(self, value):
        return self.cipher.encrypt(json.dumps(value).encode()).decode()

    def decrypt(self, value):
        try:
            return json.loads(self.cipher.decrypt(value.encode()))
        except (InvalidToken, ValueError):
            return None

    def login(self, return_to, previous_session=None, *, automatic=False):
        transaction = {"state": secrets.token_urlsafe(32), "nonce": secrets.token_urlsafe(32),
                       "verifier": secrets.token_urlsafe(48), "return_to": return_to, "phase": "pending",
                       "previous_session": previous_session}
        binding = secrets.token_urlsafe(32)
        with self.state.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM browser_logins WHERE expires<?", (time.time(),))
            db.execute("DELETE FROM browser_signed_out_sessions WHERE expires<?", (time.time(),))
            db.execute("DELETE FROM browser_sessions WHERE expires<? OR touched<?",
                       (time.time(), time.time() - 3600))
            if not automatic and previous_session and db.execute(
                    "SELECT 1 FROM browser_signed_out_sessions WHERE id=?", (digest(previous_session),)).fetchone():
                transaction["previous_session"] = None
            if db.execute("SELECT count(*) FROM browser_logins").fetchone()[0] >= 2000:
                raise ValueError("Too many unfinished sign-ins. Try again shortly.")
            db.execute("INSERT INTO browser_logins VALUES(?,?,?,?)",
                       (digest(transaction["state"]), digest(binding), self.encrypt(transaction),
                        time.time() + LOGIN_TTL))
        return transaction, binding

    def claim_login(self, state, binding):
        if not state or not binding or max(len(state), len(binding)) > 128:
            return None
        with self.state.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM browser_logins WHERE id=? AND binding=? AND expires>?",
                             (digest(state), digest(binding), time.time())).fetchone()
            if not row:
                return None
            transaction = self.decrypt(row["payload"])
            if not transaction or transaction.get("phase", "pending") != "pending":
                return None
            transaction["phase"] = "exchanging"
            db.execute("UPDATE browser_logins SET payload=? WHERE id=?", (self.encrypt(transaction), row["id"]))
        return transaction

    def create_session(self, issuer, subject, token, old=None, *, login_state=None, logins=()):
        if old and len(old) > 128:
            old = None
        identifier = secrets.token_urlsafe(32)
        payload = {"token": token, "csrf": secrets.token_urlsafe(32)}
        reused = False
        with self.state.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            transaction = {}
            if login_state:
                row = db.execute("SELECT * FROM browser_logins WHERE id=? AND expires>?",
                                 (digest(login_state), time.time())).fetchone()
                transaction = self.decrypt(row["payload"]) if row else None
                if not transaction or transaction.get("phase") != "exchanging":
                    raise ValueError("This browser sign-in has ended.")
            for reference in {old, transaction.get("previous_session"), transaction.get("session")} - {None}:
                if db.execute("SELECT 1 FROM browser_signed_out_sessions WHERE id=? AND expires>?",
                              (digest(reference), time.time())).fetchone():
                    raise ValueError("This browser sign-in has ended.")
            if login_state:
                related = []
                for state, binding in logins:
                    other = db.execute("SELECT * FROM browser_logins WHERE id=? AND binding=? AND expires>?",
                                       (digest(state), digest(binding), time.time())).fetchone()
                    pending = self.decrypt(other["payload"]) if other else None
                    if pending:
                        related.append((other["id"], pending))
                # A sibling may complete before any session cookie reaches this callback.
                candidates = [transaction.get("session"), *(pending.get("session") for _, pending in related), old]
                for candidate in filter(None, candidates):
                    if candidate == transaction.get("previous_session"):
                        continue
                    existing = db.execute(
                        "SELECT * FROM browser_sessions WHERE id=? AND issuer=? AND subject=? AND sid=? AND expires>? "
                        "AND touched>?", (digest(candidate), issuer, subject, token.get("_sid", ""),
                                         time.time(), time.time() - 3600)).fetchone()
                    retained = self.decrypt(existing["payload"]) if existing else None
                    if retained:
                        identifier, payload, reused = candidate, retained, True
                        break
                for key, pending in related:
                    if pending.get("phase") in ("pending", "exchanging"):
                        pending["session"] = identifier
                        db.execute("UPDATE browser_logins SET payload=? WHERE id=?", (self.encrypt(pending), key))
                transaction.update(phase="completed", session=identifier, callback_session=old)
                db.execute("UPDATE browser_logins SET payload=? WHERE id=?",
                           (self.encrypt(transaction), row["id"]))
            issued, sid = token.get("_issued_at", time.time()), token.get("_sid", "")
            revoked = db.execute("SELECT 1 FROM browser_revocations WHERE issuer=? AND issued>=? AND "
                                 "((subject=? AND sid='') OR (sid!='' AND sid=?))",
                                 (issuer, issued, subject, sid)).fetchone()
            if revoked:
                raise ValueError("This provider session has been revoked. Sign in again.")
            if old and old != identifier:
                db.execute("DELETE FROM browser_sessions WHERE id=?", (digest(old),))
            if not reused:
                db.execute("INSERT INTO browser_sessions(id,issuer,subject,payload,expires,touched,sid,issued) "
                           "VALUES(?,?,?,?,?,?,?,?)", (digest(identifier), issuer, subject, self.encrypt(payload),
                                                     time.time() + 43200, time.time(), sid, issued))
        return identifier, payload

    def session(self, identifier, issuer):
        if not identifier or len(identifier) > 128:
            return None
        with self.state.connect() as db:
            row = db.execute("SELECT * FROM browser_sessions WHERE id=? AND issuer=? AND expires>? AND touched>?",
                             (digest(identifier), issuer, time.time(), time.time() - 3600)).fetchone()
            if not row:
                return None
            payload = self.decrypt(row["payload"])
            if not payload:
                return None
            db.execute("UPDATE browser_sessions SET touched=? WHERE id=?", (time.time(), row["id"]))
        return {**dict(row), **payload}

    def update_session(self, identifier, token, csrf):
        with self.state.connect() as db:
            db.execute("UPDATE browser_sessions SET payload=? WHERE id=?",
                       (self.encrypt({"token": token, "csrf": csrf}), digest(identifier)))

    def delete_session(self, identifier):
        if identifier and len(identifier) <= 128:
            with self.state.connect() as db:
                db.execute("DELETE FROM browser_sessions WHERE id=?", (digest(identifier),))

    def logout(self, identifier, logins):
        with self.state.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            db.execute("DELETE FROM browser_signed_out_sessions WHERE expires<?", (now,))
            bindings = {digest(state): digest(binding) for state, binding in logins}
            sessions, cancelled, by_session = set(), set(), {}
            # The existing 2,000-attempt cap bounds this encrypted lineage lookup.
            for row in db.execute("SELECT * FROM browser_logins WHERE expires>?", (now,)):
                transaction = self.decrypt(row["payload"])
                if not transaction:
                    continue
                references = {transaction.get(key) for key in
                              ("previous_session", "callback_session", "session")} - {None}
                for reference in references:
                    by_session.setdefault(reference, []).append((row["id"], references))
                if bindings.get(row["id"]) == row["binding"]:
                    cancelled.add(row["id"])
                    sessions.update(references)
            if identifier and len(identifier) <= 128 and (identifier in by_session or db.execute(
                    "SELECT 1 FROM browser_sessions WHERE id=?", (digest(identifier),)).fetchone()):
                sessions.add(identifier)
            remaining = list(sessions)
            while remaining:
                for key, references in by_session.get(remaining.pop(), ()):
                    if key not in cancelled:
                        cancelled.add(key)
                        remaining.extend(references - sessions)
                        sessions.update(references)
            db.executemany("DELETE FROM browser_sessions WHERE id=?", [(digest(value),) for value in sessions])
            db.executemany("INSERT INTO browser_signed_out_sessions VALUES(?,?) ON CONFLICT(id) "
                           "DO UPDATE SET expires=max(expires,excluded.expires)",
                           [(digest(value), now + LOGIN_TTL) for value in sessions])
            db.executemany("DELETE FROM browser_logins WHERE id=?", [(key,) for key in cancelled])

    def put_profile(self, issuer, value):
        with self.state.connect() as db:
            db.execute("INSERT INTO identity_profiles VALUES(?,?,?,?,?,?) "
                       "ON CONFLICT(issuer,subject) DO UPDATE SET name=excluded.name,email=excluded.email,"
                       "username=excluded.username,updated=excluded.updated",
                       (issuer, value["subject"], value["name"], value["email"], value["username"], time.time()))

    def profile(self, issuer, subject):
        with self.state.connect() as db:
            row = db.execute("SELECT subject,name,email,username FROM identity_profiles WHERE issuer=? AND subject=?",
                             (issuer, subject)).fetchone()
        return dict(row) if row else {"subject": subject, "name": "Unknown person", "email": "", "username": ""}

    def search_profiles(self, issuer, query):
        # Literal substring search, not SQL LIKE wildcards supplied by a caller.
        with self.state.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT subject,name,email,username FROM identity_profiles WHERE issuer=? "
                "AND (instr(lower(name),?) OR instr(lower(email),?) OR instr(lower(username),?)) "
                "ORDER BY name,subject LIMIT 20", (issuer, query.lower(), query.lower(), query.lower()))]

    def provider_logout(self, issuer, claims):
        """Consume once and fence concurrent login completion in the same transaction."""
        subject, sid, issued = claims.get("sub", ""), claims.get("sid", ""), claims["iat"]
        with self.state.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM browser_logout_events WHERE expires<?", (time.time(),))
            if db.execute("SELECT 1 FROM browser_logout_events WHERE issuer=? AND jti=?",
                          (issuer, claims["jti"])).fetchone():
                return
            db.execute("INSERT INTO browser_logout_events VALUES(?,?,?)", (issuer, claims["jti"], issued + 330))
            # sid narrows a logout even when sub is also supplied.
            key_subject = "" if sid else subject
            db.execute("INSERT INTO browser_revocations VALUES(?,?,?,?) ON CONFLICT(issuer,subject,sid) "
                       "DO UPDATE SET issued=max(issued,excluded.issued)", (issuer, key_subject, sid, issued))
            db.execute("DELETE FROM browser_sessions WHERE issuer=? AND issued<=? AND "
                       "(?='' OR subject=?) AND (?='' OR sid=?)", (issuer, issued, subject, subject, sid, sid))

    def people(self, issuer):
        with self.state.connect() as db:
            rows = db.execute(
                "SELECT subject FROM ("
                "SELECT subject FROM identity_profiles WHERE issuer=? "
                "UNION SELECT subject FROM grants WHERE role!='none' OR pending=1 "
                "UNION SELECT subject FROM user_status WHERE suspended=1 OR pending=1 "
                "UNION SELECT key AS subject FROM copy_settings WHERE kind='user' AND (enabled=0 OR pending=1) "
                "UNION SELECT subject FROM drive_devices WHERE revoked=0 "
                "UNION SELECT owner AS subject FROM wikis "
                "UNION SELECT owner AS subject FROM agents WHERE revoked=0"
                ") WHERE subject NOT GLOB 'agent:*' AND subject NOT GLOB 'client-*' ORDER BY 1",
                (issuer,),
            )
            subjects = [row[0] for row in rows]
        return [self.profile(issuer, subject) for subject in subjects]
