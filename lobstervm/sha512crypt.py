"""``$6$`` password hashes, as ``openssl passwd -6`` makes them.

Python removed ``crypt`` in 3.13 and never had it on Windows.
Algorithm: https://www.akkadia.org/drepper/SHA-crypt.txt (default 5000 rounds).
"""
import hashlib
import secrets

ALPHABET = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
SALT_CHARS = 16
ROUNDS = 5000
#: The order in which the specification encodes the 64 bytes of the digest.
ORDER = [tuple(i + 21 * ((i + k) % 3) for k in range(3)) for i in range(21)]


def _stretched(digest, length):
    return (digest * (length // len(digest) + 1))[:length]


def _initial(password, salt):
    alternate = hashlib.sha512(password + salt + password).digest()
    context = hashlib.sha512(password + salt + _stretched(alternate, len(password)))
    bits = len(password)
    while bits:
        context.update(alternate if bits & 1 else password)
        bits >>= 1
    return context.digest()


def _rounds(digest, password, salt):
    sequence_p = _stretched(hashlib.sha512(password * len(password)).digest(),
                            len(password))
    sequence_s = _stretched(hashlib.sha512(salt * (16 + digest[0])).digest(), len(salt))
    for number in range(ROUNDS):
        parts = [sequence_p if number & 1 else digest]
        if number % 3:
            parts.append(sequence_s)
        if number % 7:
            parts.append(sequence_p)
        parts.append(digest if number & 1 else sequence_p)
        digest = hashlib.sha512(b"".join(parts)).digest()
    return digest


def _encode(value, count):
    out = ""
    for _ in range(count):
        out, value = out + ALPHABET[value & 63], value >> 6
    return out


def sha512_crypt(password, salt=None):
    """The crypt(3) hash of ``password`` with a random or the given salt."""
    salt = salt or "".join(secrets.choice(ALPHABET) for _ in range(SALT_CHARS))
    raw_password, raw_salt = password.encode("utf-8"), salt[:SALT_CHARS].encode("ascii")
    digest = _rounds(_initial(raw_password, raw_salt), raw_password, raw_salt)
    text = "".join(_encode(digest[a] << 16 | digest[b] << 8 | digest[c], 4)
                   for a, b, c in ORDER)
    return f"$6${salt[:SALT_CHARS]}${text}{_encode(digest[63], 2)}"
