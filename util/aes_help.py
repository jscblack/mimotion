from __future__ import annotations

from Crypto.Cipher import AES
from Crypto.Random import get_random_bytes

# Huami transport encryption key & fixed IV required by Zepp login endpoint.
HM_AES_KEY = b"xeNtBVqzDc6tuNTh"  # 16 bytes
HM_AES_IV = b"MAAAYAAAAAAAAABg"  # 16 bytes

AES_BLOCK_SIZE = AES.block_size  # 16


def _pkcs7_pad(data: bytes) -> bytes:
    pad_len = AES_BLOCK_SIZE - (len(data) % AES_BLOCK_SIZE)
    return data + bytes([pad_len]) * pad_len


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data or len(data) % AES_BLOCK_SIZE != 0:
        raise ValueError(f"invalid padded data length {len(data)}")
    pad_len = data[-1]
    if pad_len < 1 or pad_len > AES_BLOCK_SIZE:
        raise ValueError(f"invalid padding length: {pad_len}")
    if data[-pad_len:] != bytes([pad_len]) * pad_len:
        raise ValueError("invalid PKCS#7 padding")
    return data[:-pad_len]


def _validate_key(key: bytes) -> None:
    if not isinstance(key, (bytes, bytearray)):
        raise TypeError("key must be bytes")
    if len(key) != 16:
        raise ValueError("key must be 16 bytes for AES-128")


def encrypt_data(plain: bytes, key: bytes, iv: bytes | None = None) -> bytes:
    """Encrypt bytes with AES-128-CBC; prepend random IV when iv is None."""
    _validate_key(key)
    if not isinstance(plain, (bytes, bytearray)):
        raise TypeError("plain must be bytes")

    if iv is None:
        iv = get_random_bytes(AES_BLOCK_SIZE)
        cipher = AES.new(key, AES.MODE_CBC, iv)
        ciphertext = cipher.encrypt(_pkcs7_pad(plain))
        return iv + ciphertext

    if len(iv) != AES_BLOCK_SIZE:
        raise ValueError(f"IV must be {AES_BLOCK_SIZE} bytes")
    cipher = AES.new(key, AES.MODE_CBC, iv)
    return cipher.encrypt(_pkcs7_pad(plain))


def decrypt_data(data: bytes, key: bytes, iv: bytes | None = None) -> bytes:
    """Decrypt AES-128-CBC bytes; extract prepended IV when iv is None."""
    _validate_key(key)
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("data must be bytes")

    if iv is None:
        if len(data) < AES_BLOCK_SIZE:
            raise ValueError("data too short")
        iv = data[:AES_BLOCK_SIZE]
        ciphertext = data[AES_BLOCK_SIZE:]
        if len(ciphertext) == 0 or len(ciphertext) % AES_BLOCK_SIZE != 0:
            raise ValueError("invalid ciphertext length")
    else:
        if len(iv) != AES_BLOCK_SIZE:
            raise ValueError(f"IV must be {AES_BLOCK_SIZE} bytes")
        ciphertext = data
        if len(ciphertext) == 0 or len(ciphertext) % AES_BLOCK_SIZE != 0:
            raise ValueError("invalid ciphertext length")

    cipher = AES.new(key, AES.MODE_CBC, iv)
    return _pkcs7_unpad(cipher.decrypt(ciphertext))
