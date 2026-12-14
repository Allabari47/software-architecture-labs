"""Подключение к PostgreSQL и создание таблиц учебного стенда."""
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent


class Database:
    def __init__(self, target=None):
        self.target = target or os.environ.get("LAB_DATABASE_URL") or "dbname=architecture_lab3"

    def transaction(self):
        # Контекст соединения фиксирует изменения при успехе и откатывает их при ошибке.
        return psycopg.connect(self.target, row_factory=dict_row)

    def initialize(self):
        with self.transaction() as tx:
            tx.execute((ROOT / "schema.sql").read_text(encoding="utf-8"))
