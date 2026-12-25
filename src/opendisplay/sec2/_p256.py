"""Prototype P-256 operations for the RFC 9382 claim profile."""

from Crypto.Math.Numbers import Integer
from Crypto.PublicKey import ECC
from Crypto.PublicKey._point import EccPoint

from .errors import Sec2BadPointError, Sec2Error

# RFC 9382 §6, compressed SEC1. Only these fixed masks use compressed encoding.
M = bytes.fromhex("02886e2f97ace46e55ba9dd7242579f2993b64e16ef3dcab95afd497333d8fa12f")
N = bytes.fromhex("03d8bbd6c639c62937b04d997f38c3770719c629d7014d49a24b4f98baa1292b49")


def _scalar(data: bytes) -> Integer:
    # Reject the Python fallback if the native Nat module failed to load.
    if Integer.__module__ != "Crypto.Math._IntegerNat":
        raise Sec2Error("BLE claiming needs PyCryptodome with native Nat arithmetic")
    return Integer.from_bytes(data)


def reduce_password(wide: bytes, order: int) -> bytes:
    """Reduce the 40-byte password mapping without Python big-integer division."""
    return (_scalar(wide) % order).to_bytes(32)


def _multiply(point: EccPoint, data: bytes) -> EccPoint:
    return point * _scalar(data)


def spake(private: bytes, password: bytes, mask: bytes, peer: bytes | None) -> bytes:
    """Compute a masked share or the full joint point for the claim transcript."""
    try:
        masked = _multiply(ECC.import_key(mask, curve_name="P-256").pointQ, password)
        if peer is None:
            generator = ECC.construct(curve="P-256", d=1).pointQ
            result = _multiply(generator, private) + masked
        else:
            unmasked = ECC.import_key(peer, curve_name="P-256").pointQ + (-masked)
            if unmasked.is_point_at_infinity():
                raise Sec2BadPointError()
            result = _multiply(unmasked, private)
        if result.is_point_at_infinity():
            raise Sec2BadPointError()
        return ECC.EccKey(curve="P-256", point=result).export_key(format="SEC1", compress=False)
    except ValueError as exc:
        raise Sec2BadPointError() from exc
