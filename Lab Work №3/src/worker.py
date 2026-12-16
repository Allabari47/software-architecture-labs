import asyncio
import logging
import time

from repository import AnalysisRepository
from rules import RULEBOOKS


def clock():
    return int(time.time())


class RecheckWorker:
    def __init__(self, database, rulebooks=RULEBOOKS):
        self.database = database
        self.rulebooks = rulebooks

    def run_once(self):
        with self.database.transaction() as tx:
            ticket = AnalysisRepository(tx).claim(clock())
        if ticket is None:
            return False
        try:
            with self.database.transaction() as tx:
                inputs = AnalysisRepository(tx).inputs(ticket)
            book = self.rulebooks[inputs["header"]["rule_version"]]
            report = book.report(**inputs, revision=ticket.base_revision + 1)
            with self.database.transaction() as tx:
                AnalysisRepository(tx).finish(ticket, report, clock())
        except Exception as error:
            # В журнал попадают только ID, попытка и тип ошибки, без текста описания.
            logging.error("recheck=%s attempt=%s error=%s", ticket.id, ticket.attempt, type(error).__name__)
            with self.database.transaction() as tx:
                AnalysisRepository(tx).fail(ticket)
        return True

    def purge(self):
        with self.database.transaction() as tx:
            AnalysisRepository(tx).purge(clock())

    async def serve(self):
        next_cleanup = time.monotonic() + 60
        while True:
            try:
                if time.monotonic() >= next_cleanup:
                    await asyncio.to_thread(self.purge)
                    next_cleanup = time.monotonic() + 60
                if await asyncio.to_thread(self.run_once):
                    continue
            except Exception as error:
                logging.error("worker error=%s", type(error).__name__)
            await asyncio.sleep(0.25)
