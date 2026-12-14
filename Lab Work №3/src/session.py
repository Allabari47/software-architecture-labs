"""Идентификатор владельца анализа для хранения в PostgreSQL."""
import hashlib


def owner_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()
