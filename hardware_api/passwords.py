"""Створення і перевірка хешу пароля локального облікового запису."""

from getpass import getpass
from hashlib import scrypt
from hmac import compare_digest
from secrets import token_bytes


def _derive(password: str, salt: bytes) -> bytes:
    """Обчислює scrypt зі сталою вартістю та повертає 32 байти."""
    return scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, dklen=32, maxmem=64 * 1024**2)


def _parts(value: str) -> tuple[bytes, bytes]:
    """Перевіряє канонічний формат хешу і повертає сіль та результат."""
    salt, digest = map(bytes.fromhex, value.split(":"))
    if len(salt) != 16 or len(digest) != 32 or value != f"{salt.hex()}:{digest.hex()}":
        raise ValueError("Некоректний формат HW4_WEB_PASSWORD_HASH")
    return salt, digest


def validate_hash(value: str) -> None:
    """Відхиляє некоректний конфігураційний хеш до запуску сервера."""
    _parts(value)


def password_hash(password: str) -> str:
    """Повертає конфігураційний хеш із новою випадковою сіллю."""
    salt = token_bytes(16)
    return f"{salt.hex()}:{_derive(password, salt).hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Перевіряє введений пароль без розкриття збереженого хешу."""
    salt, digest = _parts(stored)
    try:
        return compare_digest(_derive(password, salt), digest)
    except UnicodeEncodeError:
        return False


def main() -> None:
    """Зчитує пароль без відображення та друкує тільки значення для .env."""
    password = getpass("Новий пароль (12–256 символів): ")
    if not 12 <= len(password) <= 256 or password != getpass("Повторіть пароль: "):
        raise SystemExit("Перевірте довжину та збіг обох введених паролів.")
    print(f"HW4_WEB_PASSWORD_HASH={password_hash(password)}")


if __name__ == "__main__":
    main()
