"""Native full-point P-256 operations for RFC 9382 via OpenSSL 3's public ABI.

cryptography's ECDH only returns X. SPAKE2 needs both coordinates, addition and
subtraction, and wide scalar reduction. Never substitute Python big-integer arithmetic.
"""

from __future__ import annotations

import sys
from contextlib import ExitStack
from functools import cache
from pathlib import Path
from typing import Any

from cffi import FFI  # type: ignore[import-untyped]

from .errors import Sec2BadPointError, Sec2Error

# RFC 9382 §6, compressed SEC1. Only these fixed masks use compressed encoding.
M = bytes.fromhex("02886e2f97ace46e55ba9dd7242579f2993b64e16ef3dcab95afd497333d8fa12f")
N = bytes.fromhex("03d8bbd6c639c62937b04d997f38c3770719c629d7014d49a24b4f98baa1292b49")

_ffi = FFI()
_ffi.cdef("""
typedef ... BN_CTX;
typedef ... BIGNUM;
typedef ... EC_GROUP;
typedef ... EC_POINT;
unsigned int OPENSSL_version_major(void);
BN_CTX *BN_CTX_secure_new(void);
void BN_CTX_free(BN_CTX *);
BIGNUM *BN_bin2bn(const unsigned char *, int, BIGNUM *);
void BN_set_flags(BIGNUM *, int);
int BN_bn2binpad(const BIGNUM *, unsigned char *, int);
int BN_div(BIGNUM *, BIGNUM *, const BIGNUM *, const BIGNUM *, BN_CTX *);
void BN_clear_free(BIGNUM *);
EC_GROUP *EC_GROUP_new_by_curve_name(int);
const BIGNUM *EC_GROUP_get0_order(const EC_GROUP *);
void EC_GROUP_free(EC_GROUP *);
EC_POINT *EC_POINT_new(const EC_GROUP *);
void EC_POINT_clear_free(EC_POINT *);
int EC_POINT_oct2point(const EC_GROUP *, EC_POINT *, const unsigned char *, size_t, BN_CTX *);
size_t EC_POINT_point2oct(const EC_GROUP *, const EC_POINT *, int, unsigned char *, size_t, BN_CTX *);
int EC_POINT_mul(const EC_GROUP *, EC_POINT *, const BIGNUM *, const EC_POINT *, const BIGNUM *, BN_CTX *);
int EC_POINT_invert(const EC_GROUP *, EC_POINT *, BN_CTX *);
int EC_POINT_add(const EC_GROUP *, EC_POINT *, const EC_POINT *, const EC_POINT *, BN_CTX *);
int EC_POINT_is_at_infinity(const EC_GROUP *, const EC_POINT *);
""")


@cache
def backend() -> Any:
    """Require an available native backend before selecting the display."""
    name = None
    if sys.platform == "linux":
        name = "libcrypto.so.3"
    elif sys.platform == "win32" and sys.implementation.name == "cpython":
        root = Path(sys.base_prefix)
        dll = root / "DLLs" / "libcrypto-3.dll"
        if root.is_absolute() and dll.is_file() and dll.resolve().is_relative_to(root.resolve()):
            name = str(dll)
    if name:
        try:
            lib = _ffi.dlopen(name)
            if lib.OPENSSL_version_major() == 3:
                return lib
        except (AttributeError, OSError):
            pass
    raise Sec2Error("BLE claiming requires the OpenSSL 3 libcrypto shared library on Linux or Windows CPython")


def _check(result: Any) -> None:
    if not result:
        raise Sec2Error("P-256 operation failed")


class Curve(ExitStack):
    """One operation's native allocations, cleared on every exit."""

    def __init__(self) -> None:
        super().__init__()
        self.lib = backend()
        try:
            self.ctx = self._own(self.lib.BN_CTX_secure_new(), self.lib.BN_CTX_free)
            self.group = self._own(self.lib.EC_GROUP_new_by_curve_name(415), self.lib.EC_GROUP_free)  # prime256v1
        except BaseException:
            self.close()
            raise

    def _own(self, ptr: Any, free: Any) -> Any:
        _check(ptr)
        self.callback(free, ptr)
        return ptr

    def _scalar(self, data: bytes) -> Any:
        number = self._own(self.lib.BN_bin2bn(data, len(data), _ffi.NULL), self.lib.BN_clear_free)
        self.lib.BN_set_flags(number, 0x04)  # BN_FLG_CONSTTIME
        return number

    def reduce(self, data: bytes) -> bytes:
        """Reduce a 40-byte big-endian input modulo the curve order."""
        number = self._scalar(data)
        order = self.lib.EC_GROUP_get0_order(self.group)
        _check(order)
        _check(self.lib.BN_div(_ffi.NULL, number, number, order, self.ctx))
        buf = _ffi.new("unsigned char[32]")
        _check(self.lib.BN_bn2binpad(number, buf, 32) == 32)
        return bytes(_ffi.buffer(buf))

    def _point(self, data: bytes | None = None) -> Any:
        point = self._own(self.lib.EC_POINT_new(self.group), self.lib.EC_POINT_clear_free)
        if data is not None and not self.lib.EC_POINT_oct2point(self.group, point, data, len(data), self.ctx):
            raise Sec2BadPointError()
        return point

    def spake(self, private: bytes, password: bytes, mask: bytes, peer: bytes | None) -> bytes:
        """xG + wM for a share or x(peer - wN) for the joint point.

        Use single-scalar multiplications so OpenSSL uses its constant-time path.
        """
        lib, group, ctx, null = self.lib, self.group, self.ctx, _ffi.NULL
        masked, result = self._point(), self._point()
        scalar = self._scalar(private)
        _check(lib.EC_POINT_mul(group, masked, null, self._point(mask), self._scalar(password), ctx))
        if peer is None:
            _check(lib.EC_POINT_mul(group, result, scalar, null, null, ctx))
            _check(lib.EC_POINT_add(group, result, result, masked, ctx))
        else:
            _check(lib.EC_POINT_invert(group, masked, ctx))
            _check(lib.EC_POINT_add(group, masked, self._point(peer), masked, ctx))
            if lib.EC_POINT_is_at_infinity(group, masked):
                raise Sec2BadPointError()
            _check(lib.EC_POINT_mul(group, result, null, masked, scalar, ctx))
        buf = _ffi.new("unsigned char[65]")
        if lib.EC_POINT_point2oct(group, result, 4, buf, 65, ctx) != 65:
            raise Sec2BadPointError()
        return bytes(_ffi.buffer(buf))
