"""Accounts: argon2id password hashes and role checks. Single-firm deployment, no SSO.

Roles (D-024):
    lawyer   reads everything, records review decisions, requests scans
    analyst  reads everything and requests scans; cannot record review decisions
    admin    everything a lawyer can do (and manages accounts from the CLI)
"""

from __future__ import annotations

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from evidence_room import audit
from evidence_room.models import USER_ROLES, User

_hasher = PasswordHasher()  # argon2id with the library's current recommended parameters
# Verified against when the email is unknown, so a miss costs the same time as a hit.
_DUMMY_HASH = _hasher.hash("not-a-real-password")

MIN_PASSWORD_LENGTH = 12
REVIEW_ROLES = frozenset({"lawyer", "admin"})


class AccountError(ValueError):
    pass


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AccountError(f"passwords need at least {MIN_PASSWORD_LENGTH} characters")
    return _hasher.hash(password)


def authenticate(session: Session, email: str, password: str) -> User | None:
    user = session.scalars(
        select(User).where(func.lower(User.email) == email.strip().lower())
    ).first()
    try:
        _hasher.verify(user.password_hash if user else _DUMMY_HASH, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return None
    return user


def can_review(user: User) -> bool:
    return user.role in REVIEW_ROLES


def create_user(
    session: Session, *, email: str, name: str, role: str, password: str, actor: str
) -> User:
    if role not in USER_ROLES:
        raise AccountError(f"role must be one of {', '.join(USER_ROLES)}")
    email = email.strip().lower()
    if session.scalars(select(User).where(func.lower(User.email) == email)).first():
        raise AccountError(f"an account for {email} already exists")
    user = User(email=email, name=name.strip(), role=role, password_hash=hash_password(password))
    session.add(user)
    session.flush()
    audit.append(session, actor, "user.created", "user", user.id, {"email": email, "role": role})
    return user
