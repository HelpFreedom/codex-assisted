"""Keep credentials out of the delegation journal and unrelated subprocesses."""

import os
import re

from .storage import Unavailable

CREDENTIAL_SUFFIXES = (
    "_API_KEY", "_TOKEN", "_SECRET", "_SECRET_KEY", "_ACCESS_KEY",
    "_ACCESS_KEY_ID", "_PASSWORD", "_PASSPHRASE", "_CREDENTIALS",
)
CREDENTIAL_NAMES = {
    "API_KEY", "TOKEN", "SECRET", "PASSWORD", "SSH_AUTH_SOCK",
    "GIT_ASKPASS", "KRB5CCNAME", "GOOGLE_APPLICATION_CREDENTIALS",
}
CREDENTIAL_TEXT = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    r"|\b(?:github_pat_[A-Za-z0-9_]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{20,})",
    re.DOTALL,
)


def credential_variable(name):
    return name in CREDENTIAL_NAMES or name.endswith(CREDENTIAL_SUFFIXES)


def environment(allowed):
    return {name: value for name, value in os.environ.items()
            if not credential_variable(name) or name in allowed}


def redactor(base, *, key=None, read_key=None):
    if key is None and read_key is not None:
        try:
            key = read_key(base)
        except Unavailable:
            pass
    values = {value for name, value in os.environ.items()
              if credential_variable(name) and len(value) >= 6}
    if key:
        values.add(key)
    if values:
        literals = re.compile("|".join(re.escape(value) for value in sorted(values, key=len, reverse=True)))
    else:
        literals = None

    def redact(value):
        if value is None:
            return None
        if literals is not None:
            value = literals.sub("[redacted]", value)
        return CREDENTIAL_TEXT.sub("[redacted]", value)

    return redact
