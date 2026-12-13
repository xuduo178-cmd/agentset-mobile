"""Local device administration and transaction-scoped authorization."""

from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from hashlib import sha256
import hmac
import json
import re
from secrets import token_bytes
import sqlite3

from .store import Store, StoreError, _at, _id, _json, _positive, _request_id, _validate_text


PERMISSIONS = ("create", "read_own", "control_own", "read_shared", "control_shared")
CREATE, READ_OWN, CONTROL_OWN, READ_SHARED, CONTROL_SHARED = (1 << i for i in range(5))
DEFAULT_PERMISSIONS = PERMISSIONS[:3]
_SESSION_TOKEN = re.compile(rb"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]")
_MISSING_INVITE_DIGEST = bytes(32)
_SHARE_JOIN = """
    JOIN device_grants g ON g.project_id = t.project_id AND g.device_id = :device
    LEFT JOIN task_shares s ON s.task_id = t.id AND s.device_id = g.device_id
"""
# The same predicates authorize detail, parent references, mutations and list rows.
_OWN_VISIBILITY = "t.device_id = g.device_id AND g.own_since IS NOT NULL"
_SHARED_VISIBILITY = (
    "t.device_id != g.device_id AND g.shared_since IS NOT NULL AND s.task_id IS NOT NULL"
)
_TASK_CONTROL = f"""CASE WHEN t.device_id = g.device_id
    THEN (g.permissions & {CONTROL_OWN}) != 0
    ELSE (g.permissions & {CONTROL_SHARED}) != 0 AND s.can_control = 1 END"""


def b64(data: bytes) -> bytes:
    return urlsafe_b64encode(data).rstrip(b"=")


def credential_digest(token: bytes | None) -> bytes | None:
    if token is not None and _SESSION_TOKEN.fullmatch(token):
        return sha256(token).digest()
    return None


def permission_names(mask: int) -> list[str]:
    return [name for index, name in enumerate(PERMISSIONS) if mask & (1 << index)]


def _grant_masks(grants: Mapping[str, Collection[str]]) -> dict[str, int]:
    masks = {}
    for project_id, permissions in grants.items():
        names = set(permissions)
        if names - set(PERMISSIONS) or ("control_shared" in names and "read_shared" not in names):
            raise StoreError("INVALID_REQUEST")
        masks[project_id] = sum(1 << PERMISSIONS.index(name) for name in names)
    return masks


def _within_ceiling(grants: dict[str, int], ceiling: dict[str, int]) -> None:
    if any(project not in ceiling or mask & ~ceiling[project] for project, mask in grants.items()):
        raise StoreError("FORBIDDEN")


def _revision(connection: sqlite3.Connection) -> int:
    return connection.execute(
        """UPDATE private_api SET visibility_revision = visibility_revision + 1
        WHERE singleton = 1 RETURNING visibility_revision"""
    ).fetchone()[0]


@dataclass(frozen=True)
class Session:
    device_id: str
    label: str
    expires_ms: int
    confirmed: bool


class DeviceAccess:
    """Trusted host control for invites and grants in the task database."""

    def __init__(self, store: Store, *, invite_seconds: int = 600, session_seconds: int = 604800):
        if (not _positive(invite_seconds) or invite_seconds > 600
                or not _positive(session_seconds) or session_seconds > 604800):
            raise ValueError("Invite and session lifetimes must be positive and within v1 limits.")
        self.store = store
        self._invite_ms = invite_seconds * 1000
        self._session_ms = session_seconds * 1000
        with store._transaction() as connection:
            self._key = connection.execute(
                "SELECT signing_key FROM private_api WHERE singleton = 1"
            ).fetchone()[0]

    def _sign(self, purpose: bytes, data: bytes) -> bytes:
        return hmac.digest(self._key, purpose + b"\0" + self.store.host_id.encode() + b"\0" + data,
                           "sha256")

    def csrf_token(self, token: bytes) -> bytes:
        return b64(self._sign(b"csrf", token))

    def authenticate(
        self, connection: sqlite3.Connection, digest: bytes | None,
    ) -> Session:
        if digest is not None:
            row = connection.execute(
                """SELECT d.id, d.label, s.expires_ms, s.confirmed
                FROM device_sessions s JOIN devices d ON d.id = s.device_id
                WHERE s.token_digest = ? AND s.expires_ms > ? AND d.revoked = 0""",
                (digest, self.store._utc_ms()),
            ).fetchone()
            if row is not None:
                return Session(row["id"], row["label"], row["expires_ms"], bool(row["confirmed"]))
        raise StoreError("AUTH_REQUIRED")

    def confirm(self, digest: bytes) -> None:
        with self.store._transaction(write=True) as connection:
            if not self.authenticate(connection, digest).confirmed:
                connection.execute(
                    "UPDATE device_sessions SET confirmed = 1 WHERE token_digest = ?", (digest,)
                )

    def logout(self, digest: bytes | None, check_csrf: Callable[[], None]) -> None:
        if digest is None:
            return
        with self.store._transaction(write=True) as connection:
            try:
                self.authenticate(connection, digest)
            except StoreError:
                return
            check_csrf()
            connection.execute("DELETE FROM device_sessions WHERE token_digest = ?", (digest,))

    def issue_invite(
        self, grants: Mapping[str, Collection[str]], *, reclaim_device_id: str | None = None,
        lifetime_seconds: int | None = None,
    ) -> str:
        ceiling = _grant_masks(grants)
        lifetime_ms = self._invite_ms
        if lifetime_seconds is not None:
            if not _positive(lifetime_seconds) or lifetime_seconds * 1000 > lifetime_ms:
                raise StoreError("INVALID_REQUEST")
            lifetime_ms = lifetime_seconds * 1000
        selector, secret = _id("inv"), b64(token_bytes(32))
        with self.store._transaction(write=True) as connection:
            if reclaim_device_id is not None:
                self._require_device(connection, reclaim_device_id)
            for project_id in ceiling:
                if not connection.execute(
                    "SELECT 1 FROM projects WHERE id = ?", (project_id,)
                ).fetchone():
                    raise StoreError("NOT_FOUND")
            now = self.store._utc_ms()
            connection.execute("DELETE FROM invites WHERE expires_ms <= ?", (now,))
            connection.execute(
                """INSERT INTO invites (invite_digest, expires_ms, ceiling, reclaim_device_id, selector)
                VALUES (?, ?, ?, ?, ?)""",
                (sha256(secret).digest(), now + lifetime_ms, _json(ceiling), reclaim_device_id, selector),
            )
        return f"{selector}.{secret.decode('ascii')}"

    @staticmethod
    def _require_device(connection: sqlite3.Connection, device_id: str) -> None:
        if not connection.execute(
            "SELECT 1 FROM devices WHERE id = ? AND revoked = 0", (device_id,)
        ).fetchone():
            raise StoreError("NOT_FOUND")

    @staticmethod
    def _proof(value: str) -> bytes:
        _validate_text(value, 43)
        encoded = value.encode("utf-8")
        if not _SESSION_TOKEN.fullmatch(encoded):
            raise StoreError("INVALID_REQUEST")
        return urlsafe_b64decode(encoded + b"=")

    def _require_invite(
        self, connection: sqlite3.Connection, row: sqlite3.Row | None,
    ) -> None:
        if row is None or row["denied"] or row["expires_ms"] <= self.store._utc_ms():
            raise StoreError("PAIR_INVALID")
        if row["session_digest"] is not None:
            try:
                session = self.authenticate(connection, row["session_digest"])
            except StoreError:
                raise StoreError("PAIR_INVALID") from None
            if session.confirmed:
                raise StoreError("PAIR_INVALID")

    def _find_invite(self, connection: sqlite3.Connection, invite: str) -> sqlite3.Row | None:
        selector, separator, secret = invite.partition(".")
        digest = sha256((secret if separator else selector).encode("utf-8")).digest()
        if separator:
            row = connection.execute(
                "SELECT rowid, * FROM invites WHERE selector = ?", (selector,)
            ).fetchone()
            expected = row["invite_digest"] if row is not None else _MISSING_INVITE_DIGEST
            return row if hmac.compare_digest(digest, expected) else None

        # Previously issued invites have no selector. Compare all still-live
        # legacy digests without using the secret in SQL or stopping on a match.
        matching = None
        for row in connection.execute(
            "SELECT rowid, * FROM invites WHERE expires_ms > ? AND selector IS NULL",
            (self.store._utc_ms(),),
        ):
            if hmac.compare_digest(digest, row["invite_digest"]):
                matching = row
        return matching

    def pair(self, invite: str, pairing_id: str, proof: str, label: str) -> dict:
        pairing_id = _request_id(pairing_id)
        proof_digest = sha256(self._proof(proof)).digest()
        _validate_text(invite, 256)
        _validate_text(label, 256)
        with self.store._transaction(write=True) as connection:
            row = self._find_invite(connection, invite)
            self._require_invite(connection, row)
            if row["pairing_id"] is None:
                if connection.execute(
                    "SELECT 1 FROM invites WHERE pairing_id = ?", (pairing_id,)
                ).fetchone():
                    raise StoreError("PAIR_INVALID")
                connection.execute(
                    """UPDATE invites SET pairing_id = ?, proof_digest = ?, label = ?
                    WHERE rowid = ?""",
                    (pairing_id, proof_digest, label, row["rowid"]),
                )
            elif (row["pairing_id"] != pairing_id or row["label"] != label
                  or not hmac.compare_digest(row["proof_digest"], proof_digest)):
                raise StoreError("PAIR_INVALID")
            return {"pairingId": pairing_id, "status": "pending", "expiresAt": _at(row["expires_ms"])}

    def pending(self) -> list[dict]:
        with self.store._transaction() as connection:
            rows = connection.execute(
                """SELECT pairing_id, label, expires_ms, ceiling, reclaim_device_id FROM invites
                WHERE expires_ms > ? AND pairing_id IS NOT NULL AND denied = 0
                    AND approved_grants IS NULL ORDER BY expires_ms, pairing_id""",
                (self.store._utc_ms(),),
            )
            return [{
                "pairingId": row["pairing_id"], "deviceLabel": row["label"],
                "expiresAt": _at(row["expires_ms"]), "reclaimDeviceId": row["reclaim_device_id"],
                "ceiling": {key: permission_names(mask) for key, mask in json.loads(row["ceiling"]).items()},
            } for row in rows]

    def approve(self, pairing_id: str, grants: Mapping[str, Collection[str]] | None = None) -> None:
        pairing_id = _request_id(pairing_id)
        with self.store._transaction(write=True) as connection:
            row = connection.execute(
                "SELECT * FROM invites WHERE pairing_id = ?", (pairing_id,)
            ).fetchone()
            self._require_invite(connection, row)
            if row["session_digest"] is not None:
                raise StoreError("STATE_CONFLICT")
            if row["reclaim_device_id"] is not None:
                self._require_device(connection, row["reclaim_device_id"])
            ceiling = json.loads(row["ceiling"])
            permitted = ceiling if grants is None else _grant_masks(grants)
            _within_ceiling(permitted, ceiling)
            connection.execute(
                "UPDATE invites SET approved_grants = ? WHERE pairing_id = ?",
                (_json(permitted), pairing_id),
            )

    def reject(self, pairing_id: str) -> None:
        pairing_id = _request_id(pairing_id)
        with self.store._transaction(write=True) as connection:
            result = connection.execute(
                """UPDATE invites SET denied = 1 WHERE pairing_id = ?
                AND expires_ms > ? AND session_digest IS NULL""",
                (pairing_id, self.store._utc_ms()),
            )
            if not result.rowcount:
                raise StoreError("PAIR_INVALID")

    def complete(self, pairing_id: str, proof: str) -> tuple[bytes, Session]:
        pairing_id = _request_id(pairing_id)
        proof = self._proof(proof)
        with self.store._transaction(write=True) as connection:
            row = connection.execute(
                "SELECT * FROM invites WHERE pairing_id = ?", (pairing_id,)
            ).fetchone()
            self._require_invite(connection, row)
            if not hmac.compare_digest(row["proof_digest"], sha256(proof).digest()):
                raise StoreError("PAIR_INVALID")
            if row["approved_grants"] is None:
                raise StoreError("PAIR_APPROVAL_PENDING")
            # The caller must supply the proof again to recover the original credential.
            token = b64(self._sign(b"session", row["invite_digest"] + pairing_id.encode() + proof))
            digest = sha256(token).digest()
            if row["session_digest"] is not None:
                return token, self.authenticate(connection, digest)
            device_id = row["reclaim_device_id"]
            if device_id is None:
                device_id = _id("dev")
                connection.execute("INSERT INTO devices (id, label) VALUES (?, ?)",
                                   (device_id, row["label"]))
            else:
                self._require_device(connection, device_id)
                connection.execute("DELETE FROM device_sessions WHERE device_id = ?", (device_id,))
                connection.execute("UPDATE devices SET label = ? WHERE id = ?", (row["label"], device_id))
            ceiling = json.loads(row["ceiling"])
            self._replace_grants(connection, device_id, ceiling, json.loads(row["approved_grants"]))
            expires_ms = self.store._utc_ms() + self._session_ms
            connection.execute(
                "INSERT INTO device_sessions (token_digest, device_id, expires_ms) VALUES (?, ?, ?)",
                (digest, device_id, expires_ms),
            )
            connection.execute("UPDATE invites SET session_digest = ? WHERE pairing_id = ?",
                               (digest, pairing_id))
            return token, Session(device_id, row["label"], expires_ms, False)

    def revoke(self, device_id: str) -> None:
        with self.store._transaction(write=True) as connection:
            self._require_device(connection, device_id)
            connection.execute("UPDATE devices SET revoked = 1 WHERE id = ?", (device_id,))
            connection.execute(
                """DELETE FROM invites WHERE reclaim_device_id = ? OR session_digest IN (
                    SELECT token_digest FROM device_sessions WHERE device_id = ?
                )""",
                (device_id, device_id),
            )
            connection.execute("DELETE FROM device_sessions WHERE device_id = ?", (device_id,))

    def set_grants(self, device_id: str, grants: Mapping[str, Collection[str]]) -> None:
        permitted = _grant_masks(grants)
        with self.store._transaction(write=True) as connection:
            self._require_device(connection, device_id)
            ceiling = dict(connection.execute(
                "SELECT project_id, ceiling FROM device_grants WHERE device_id = ?", (device_id,)
            ))
            _within_ceiling(permitted, ceiling)
            self._replace_grants(connection, device_id, ceiling, permitted)

    @staticmethod
    def _replace_grants(
        connection: sqlite3.Connection, device_id: str, ceiling: dict[str, int],
        permitted: dict[str, int],
    ) -> None:
        revision = _revision(connection)
        connection.execute(
            "UPDATE device_grants SET ceiling = 0 WHERE device_id = ?", (device_id,)
        )
        for project_id, mask in ceiling.items():
            permissions = permitted.get(project_id, 0)
            connection.execute(
                """INSERT INTO device_grants VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (device_id, project_id) DO UPDATE SET
                    ceiling = excluded.ceiling, permissions = excluded.permissions,
                    own_since = CASE WHEN excluded.own_since IS NOT NULL
                        THEN COALESCE(device_grants.own_since, excluded.own_since) END,
                    shared_since = CASE WHEN excluded.shared_since IS NOT NULL
                        THEN COALESCE(device_grants.shared_since, excluded.shared_since) END""",
                (device_id, project_id, mask, permissions, revision if permissions & READ_OWN else None,
                 revision if permissions & READ_SHARED else None),
            )
        connection.execute(
            "DELETE FROM device_grants WHERE device_id = ? AND ceiling = 0", (device_id,)
        )

    def set_share(self, task_id: str, device_id: str, access: str | None) -> None:
        if access not in (None, "read", "control"):
            raise StoreError("INVALID_REQUEST")
        with self.store._transaction(write=True) as connection:
            self._require_device(connection, device_id)
            task = connection.execute("SELECT device_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if task is None:
                raise StoreError("NOT_FOUND")
            if task["device_id"] == device_id:
                raise StoreError("INVALID_REQUEST")
            if access is None:
                connection.execute(
                    "DELETE FROM task_shares WHERE task_id = ? AND device_id = ?", (task_id, device_id)
                )
            else:
                connection.execute(
                    """INSERT INTO task_shares VALUES (?, ?, ?, ?)
                    ON CONFLICT (task_id, device_id) DO UPDATE SET can_control = excluded.can_control""",
                    (task_id, device_id, access == "control", _revision(connection)),
                )

    @staticmethod
    def project_permissions(connection: sqlite3.Connection, device_id: str, project_id: str) -> int:
        row = connection.execute(
            "SELECT permissions FROM device_grants WHERE device_id = ? AND project_id = ?",
            (device_id, project_id),
        ).fetchone()
        if row is None or not row["permissions"]:
            raise StoreError("NOT_FOUND")
        return row["permissions"]

    @staticmethod
    def visible_task(connection: sqlite3.Connection, device_id: str, task_id: str) -> sqlite3.Row:
        row = connection.execute(
            f"""SELECT t.*, {_TASK_CONTROL} AS can_control
            FROM tasks t {_SHARE_JOIN}
            WHERE t.id = :task AND (({_OWN_VISIBILITY}) OR ({_SHARED_VISIBILITY}))""",
            {"task": task_id, "device": device_id},
        ).fetchone()
        if row is None:
            raise StoreError("NOT_FOUND")
        return row
