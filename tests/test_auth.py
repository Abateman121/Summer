"""Tests for PIN / password hashing (app/auth.py)."""
from __future__ import annotations

from app import auth


def test_hash_and_verify():
    stored = auth.hash_secret("4321")
    assert auth.is_hashed(stored)
    assert "4321" not in stored
    assert auth.verify_secret("4321", stored)
    assert auth.verify_secret(" 4321 ", stored)  # typed with stray spaces
    assert not auth.verify_secret("1234", stored)


def test_salted_hashes_differ():
    assert auth.hash_secret("4321") != auth.hash_secret("4321")


def test_plain_or_garbage_never_verifies():
    assert not auth.verify_secret("4321", "4321")  # legacy plain value
    assert not auth.verify_secret("4321", None)
    assert not auth.verify_secret("4321", "pbkdf2_sha256$x$y$z")


def test_kid_pin_rules():
    assert auth.valid_kid_pin("1234")
    assert auth.valid_kid_pin("123456789012")
    assert not auth.valid_kid_pin("123")
    assert not auth.valid_kid_pin("1234567890123")
    assert not auth.valid_kid_pin("12a4")
