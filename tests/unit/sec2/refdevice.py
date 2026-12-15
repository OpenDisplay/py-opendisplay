"""A SEC2 reference device for tests: enough of firmware 3.0's security layer to drive the client.

Plays the device side of SECURITY_V2.md § 5.1, § 8, § 9 and § 11 over the Transport interface
(the parts the website's tests/helpers/sec2-refdevice.js covers that these tests need). Not a
model of the firmware: no rate limiter, no timers, one connection.
"""

from __future__ import annotations

import secrets
from collections import deque
from typing import Any

from opendisplay.protocol.config_serializer import serialize_config
from opendisplay.sec2 import kdf, wire
from opendisplay.sec2.primitives import ccm_encrypt, ecdh, generate_key_pair
from opendisplay.sec2.session import Sec2Session, open_h2d, seal_d2h

FW_3_0_2 = b"\x00\x43\x03\x00\x28" + b"0" * 40 + b"\x02"
IDENT_ESP32 = bytes.fromhex("004604010029a00f800003")  # no display records, flags 0x29


class RefDevice:  # pylint: disable=too-many-instance-attributes
    """One SEC2 device on one connection."""

    max_frame = 244
    supports_write_without_response = True

    def __init__(
        self,
        *,
        uid: bytes = bytes.fromhex("0000441bf6c96440"),
        k_dev: bytes | None = None,
        claim_mode: bool = False,
        key_legacy: bool = False,
        config: Any = None,
        name: str = "OD4064C9",
        dflags: int = 0x01,
    ) -> None:
        self.uid, self.k_dev, self.claim_mode, self.key_legacy = uid, k_dev, claim_mode, key_legacy
        self.config, self.device_name, self.dflags = config, name, dflags
        self.written: list[bytes] = []
        self.session: Sec2Session | None = None
        self.tx_ctr = 0
        self._parts: list[bytes] = []
        self._queue: deque[bytes] = deque()
        self._pending: dict[str, Any] = {}
        self._rotation: bytes | None = None
        self.shown_code: str | None = None
        self._connected = False
        #: Refuse this many HELLO / BEGIN with ``refusal`` first (a display pass holds the device).
        self.busy_replies = 0
        self.pending_holds = 0
        self.refusal = wire.SecErr.BUSY
        self.handshake_starts = 0
        #: Answer these opcodes inside a session with the given refusal frame instead of OK.
        self.refusals: dict[int, bytes] = {}
        #: Seal those refusals (Firmware_Unified 6ad0ee0 on); False sends them unsealed as before.
        self.seal_refusals = True

    # ── Transport ────────────────────────────────────────────────────────────

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False
        self.session = None

    @property
    def is_connected(self) -> bool:
        return self._connected

    def drain_notifications(self) -> int:
        return 0

    async def clear_cache(self) -> bool:
        return False

    async def read_response(self, timeout: float = 5.0) -> bytes:
        if not self._queue:
            from opendisplay.exceptions import OpenDisplayTimeoutError

            raise OpenDisplayTimeoutError("RefDevice: nothing to send")
        return self._queue.popleft()

    async def write_command(self, data: bytes, response: bool = True, drain_stale: bool = True) -> None:
        self.written.append(data)
        cmd = int.from_bytes(data[:2], "big")
        if cmd in (wire.CMD_SEC_CLAIM, wire.CMD_SEC_AUTH):
            self._fragment(data)
        elif wire.is_plaintext_opcode(cmd):
            self._plaintext(cmd)
        elif self.session is not None:
            self._sealed(cmd, open_h2d(self.session.k_h2d, data))
        elif self.k_dev is not None:
            self._queue.append(bytes([0x00, data[1], 0xFE]))  # SESSION_REQUIRED
        else:
            self._reply_plain(cmd, data[2:])

    # ── answers ──────────────────────────────────────────────────────────────

    @property
    def claimed(self) -> bool:
        return self.k_dev is not None

    def status_frame(self) -> bytes:
        state = wire.SecState.CLAIMED if self.claimed else wire.SecState.UNCLAIMED
        flags = (0x01 if self.claim_mode else 0) | (0x02 if self.session else 0) | (0x10 if self.key_legacy else 0)
        dflags = self.dflags | (wire.DFLAG_KEY_LEGACY if self.key_legacy else 0)
        return (
            bytes([0x00, 0x54, 0x02, state, flags])
            + (300 if self.claim_mode else 0).to_bytes(2, "little")
            + self.uid
            + (3600).to_bytes(2, "little")
            + bytes([dflags, 3 if self.claim_mode else 0])
        )

    def _plaintext(self, cmd: int) -> None:
        if cmd == 0x0043:
            self._queue.append(FW_3_0_2)
        elif cmd == 0x0054:
            self._queue.append(self.status_frame())
        elif cmd == 0x0046:
            self._queue.append(IDENT_ESP32)
        elif cmd == 0x0050:  # the 2.x handshake: 3.0 refuses it cleanly (§ 3.1)
            self._queue.append(bytes([0x00, 0x50, wire.AUTH_STATUS_V2_REQUIRED if self.claimed else 0x03]))

    def _answer(self, cmd: int, payload: bytes) -> bytes:
        if cmd == 0x0040:
            if self.config is None:
                return bytes.fromhex("ff400000")
            blob = serialize_config(self.config)
            return b"\x00\x40\x00\x00" + len(blob).to_bytes(2, "little") + blob
        return bytes([0x00, cmd & 0xFF]) + b"OK" + payload

    def _reply_plain(self, cmd: int, payload: bytes) -> None:
        self._queue.append(self._answer(cmd, payload))

    def _seal(self, frame: bytes) -> bytes:
        assert self.session is not None
        self.tx_ctr += 1
        return seal_d2h(self.session.k_d2h, self.tx_ctr, frame)

    def _sealed(self, cmd: int, payload: bytes) -> None:
        if cmd in self.refusals:
            frame = self.refusals[cmd]
            self._queue.append(self._seal(frame) if self.seal_refusals else frame)
            return
        if cmd != wire.CMD_SEC_KEY:
            self._queue.append(self._seal(self._answer(cmd, payload)))
            return
        sub = payload[0]
        if sub == wire.KeySub.ROTATE:
            self._rotation = secrets.token_bytes(16)
            self._queue.append(self._seal(b"\x00\x57\x01" + self._rotation))
        elif sub == wire.KeySub.ROTATE_CONFIRM:
            assert self._rotation is not None and self.session is not None
            k_conf_new = kdf.key_hierarchy(self._rotation, self.uid).k_conf
            if payload[1:17] != kdf.kdf(k_conf_new, "OD2/rotate-c", self.uid + self.session.sid):
                self._queue.append(self._seal(bytes([0xFF, 0x57, 0x02, wire.SecErr.AUTH_FAILED])))
                return
            self._queue.append(self._seal(b"\x00\x57\x02"))
            self.k_dev, self.key_legacy, self.session = self._rotation, False, None
        elif sub == wire.KeySub.UNCLAIM and payload[1:3] == wire.UNCLAIM_GUARD:
            self._queue.append(self._seal(b"\x00\x57\x03"))
            self.k_dev, self.session = None, None

    # ── handshakes ───────────────────────────────────────────────────────────

    def _fragment(self, data: bytes) -> None:
        self._parts.append(data[4:])
        if not data[3] & wire.FRAG_LAST:
            return
        body, self._parts = b"".join(self._parts), []
        cmd_lo, sub = data[1], data[2]
        if sub == 1:  # HELLO / BEGIN
            self.handshake_starts += 1
            if self.busy_replies:
                self.busy_replies -= 1
                self._error(cmd_lo, sub, self.refusal)
                return
        if cmd_lo == wire.CMD_SEC_AUTH & 0xFF:
            self._auth(sub, body)
        else:
            self._claim(sub, body)

    def _error(self, cmd_lo: int, sub: int, err: wire.SecErr) -> None:
        self._queue.append(bytes([0xFF, cmd_lo, sub, int(err)]))

    def _auth(self, sub: int, body: bytes) -> None:
        if not self.claimed:
            self._error(0x56, sub, wire.SecErr.NOT_CLAIMED)
            return
        assert self.k_dev is not None
        if sub == wire.AuthSub.HELLO:
            self.session = None
            qc, nc = body[2:66], body[66:82]
            dd, qd = generate_key_pair()
            nd = secrets.token_bytes(16)
            dflags = self.dflags | (wire.DFLAG_KEY_LEGACY if self.key_legacy else 0)
            ta = kdf.auth_transcript(dflags, self.uid, qc, qd, nc, nd)
            prk = kdf.extract(kdf.key_hierarchy(self.k_dev, self.uid).k_ext, ecdh(dd, qc))
            self._pending = {"ta": ta, "prk": prk, "frag_max": body[1]}
            self._queue.extend(wire.fragment(0x56, 1, bytes([dflags]) + qd + nd, body[1]))
            return
        ta, prk = self._pending["ta"], self._pending["prk"]
        if body != kdf.kdf(prk, "OD2/auth-c", ta):
            self._error(0x56, sub, wire.SecErr.AUTH_FAILED)
            return
        keys = kdf.session_keys(prk, ta)
        self.session, self.tx_ctr = Sec2Session(k_h2d=keys.k_h2d, k_d2h=keys.k_d2h, sid=keys.sid), 0
        tag_d = kdf.kdf(prk, "OD2/auth-d", ta)
        self._queue.extend(wire.fragment(0x56, 2, tag_d + (3600).to_bytes(2, "little"), self._pending["frag_max"]))

    def _claim(self, sub: int, body: bytes) -> None:
        if self.claimed and sub != wire.ClaimSub.EXIT:
            self._error(0x55, sub, wire.SecErr.ALREADY_CLAIMED)
            return
        if not self.claim_mode:
            self._error(0x55, sub, wire.SecErr.NOT_IN_CLAIM_MODE)
            return
        p = self._pending
        if sub == wire.ClaimSub.BEGIN:
            dd, qd = generate_key_pair()
            p.clear()
            p.update(
                frag_max=body[1], qc=body[2:66], dd=dd, qd=qd, nd=secrets.token_bytes(16), k_new=secrets.token_bytes(16)
            )
            cd = kdf.commitment(p["nd"], self.uid, qd, p["qc"])
            self._queue.extend(wire.fragment(0x55, 1, bytes([self.dflags]) + qd + cd, p["frag_max"]))
        elif sub == wire.ClaimSub.NONCE:
            nc = body
            p["tc"] = tc = kdf.claim_transcript(self.dflags, self.uid, p["qc"], p["qd"], nc, p["nd"])
            p["prk"] = prk = kdf.extract(bytes(16), ecdh(p["dd"], p["qc"]))
            wrapped = ccm_encrypt(kdf.kdf(prk, "OD2/wrap", tc), kdf.WRAP_NONCE, kdf.wrap_aad(self.uid), p["k_new"])
            self.shown_code = kdf.code_from_raw(kdf.code_raw(nc, self.uid, p["qc"], p["qd"], p["nd"]))
            self._queue.extend(wire.fragment(0x55, 2, p["nd"] + wrapped, p["frag_max"]))
        elif sub == wire.ClaimSub.CONFIRM:
            k_conf = kdf.key_hierarchy(p["k_new"], self.uid).k_conf
            if body != kdf.kdf(k_conf, "OD2/claim-c", p["tc"]):
                self._error(0x55, sub, wire.SecErr.AUTH_FAILED)
                return
            if self.pending_holds:
                self.pending_holds -= 1
                self._queue.append(bytes.fromhex("ff550310"))
                return
            self.k_dev = p["k_new"]
            keys = kdf.session_keys(p["prk"], p["tc"])
            self.session, self.tx_ctr = Sec2Session(k_h2d=keys.k_h2d, k_d2h=keys.k_d2h, sid=keys.sid), 0
            tag_d = kdf.kdf(k_conf, "OD2/claim-d", p["tc"])
            self._queue.extend(wire.fragment(0x55, 3, tag_d + (3600).to_bytes(2, "little"), p["frag_max"]))
        else:  # ABORT, EXIT
            if sub == wire.ClaimSub.EXIT:
                self.claim_mode = False
            p.clear()
            self._queue.extend(wire.fragment(0x55, sub, b"", 20))


class ClaimPeer(RefDevice):
    """Synthetic BLE peer with the H0 panel event, clock and ordinary SEC2 handshake."""

    direct_ble = True
    draw_ms = 60000
    remaining_ms = 120000
    reason = 0
    auth = 0
    wait_s = 0
    refuse = 0
    receipt = "valid"
    readiness = 3
    mismatch_delay = 0.0
    panel_delay = 0.0
    auto_ready = True
    fail_auth = False

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.events: list[str] = []
        self.attempts = 0
        self.now = 0.0
        self.link_identity = object()
        self._message = wire.ClaimAssembly()
        self._serial = 0
        self._submission = 0

    async def connect(self) -> None:
        self.link_identity = object()
        await super().connect()

    async def disconnect(self) -> None:
        self.shown_code = None
        self._queue.clear()
        await super().disconnect()

    def advance(self, seconds: float) -> None:
        assert seconds >= 0
        self.now += seconds

    def panel_complete(self) -> None:
        self.advance(self.panel_delay)
        self.shown_code = "004729"
        self.events.append("ready")
        self.reply(wire.ClaimKind.READY, self.challenge.display_nonce + self.challenge.remaining)

    def reply(self, kind: wire.ClaimKind, body: bytes) -> None:
        submission = self._submission if kind in wire.SUBMISSIONS else 0
        frames = wire.claim_frames(kind, self._serial, submission, body)
        if kind == wire.ClaimKind.RECEIPT:
            if self.receipt == "lost":
                return
            if self.receipt == "partial":
                frames = frames[:1]
            if self.receipt == "corrupt":
                frames[-1] = frames[-1][:-1] + bytes([frames[-1][-1] ^ 1])
            if self.receipt == "gap":
                del frames[1]
            if self.receipt == "duplicate":
                frames.insert(1, frames[0])
        self._queue.extend(frames)

    async def read_response(self, timeout: float = 5.0) -> bytes:
        if not self._queue:
            self.advance(timeout)
        return await super().read_response(timeout)

    async def write_command(self, data: bytes, response: bool = True, drain_stale: bool = True) -> None:
        if data[:2] != b"\x00Y":
            if drain_stale:
                self._queue.clear()
            await super().write_command(data, response, drain_stale)
            return
        self.written.append(data)
        _, raw, frag, self._serial, self._submission = wire.CLAIM_HEADER.unpack_from(data)
        kind = wire.ClaimKind(raw)
        if kind == wire.ClaimKind.CANCEL:
            self._message = wire.ClaimAssembly()
        body = self._message.feed(kind, frag, data[10:], self.now)
        if body is not None:
            self._message = wire.ClaimAssembly()
            self.request(kind, body)

    def request(self, kind: wire.ClaimKind, body: bytes) -> None:
        from opendisplay.sec2 import primitives
        from opendisplay.sec2._p256 import Curve, M, N
        from opendisplay.sec2.wire import ClaimKind as K

        self.events.append(kind.name.lower())
        serial = self._serial.to_bytes(4, "little")
        sub = self._submission.to_bytes(2, "little")
        if kind == K.DISCOVER:
            assert body == wire.CLAIM_PROFILE
            status = bytes([self.reason]) + self.wait_s.to_bytes(2, "little") + bytes([self.auth])
            self.reply(K.STATUS, body + self.uid + status)
        elif kind == K.START:
            assert body[:2] == wire.CLAIM_PROFILE
            if self.refuse:
                self.reply(K.REFUSED, bytes([self.refuse, 0, 0]))
                return
            self.attempts = 0
            self.events.append("draw")
            self.challenge = kdf.Challenge(
                self.uid,
                serial,
                body[2:],
                secrets.token_bytes(16),
                self.draw_ms.to_bytes(2, "little"),
                self.remaining_ms.to_bytes(4, "little"),
            )
            self.reply(K.ACCEPTED, self.challenge.draw)
            if self.auto_ready:
                self.panel_complete()
        elif kind == K.SHARE_A:
            assert self.shown_code is not None
            self.attempts += 1
            password = self.challenge.password(self.shown_code.encode())
            private = primitives.claim_scalar()
            with Curve() as curve:
                share = curve.spake(private, password, N, None)
                joint = curve.spake(private, password, M, body)
            attempt = bytes([self.attempts])
            self.proof = self.challenge.proof(sub, attempt, body, share, joint, password)
            self.reply(K.SHARE_B, attempt + share)
        elif kind == K.CONFIRM_A:
            if body != self.proof.host:
                self.advance(self.mismatch_delay)
                if self.attempts < 3:
                    self.reply(K.MISMATCH, bytes([self.attempts, 3 - self.attempts]))
                else:
                    self.shown_code = None
                    self.reply(K.END, b"\x05\0\0")
                return
            self.shown_code = None
            attempt = bytes([self.attempts])
            self.installation = self.proof.verify(self.proof.display, serial, sub, attempt)
            self.reply(K.CONFIRM_B, attempt + self.proof.display)
        elif kind == K.COMMIT:
            assert body == self.installation.commit
            self.k_dev = self.installation.owner
            self.busy_replies = int(self.fail_auth)
            self.reply(K.RECEIPT, self.installation.receipt)
        elif kind == K.READINESS:
            self.reply(K.AUTH, bytes([self.readiness]))
        elif kind == K.CANCEL:
            self.shown_code = None
