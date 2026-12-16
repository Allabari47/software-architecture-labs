from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Confirmation:
    revision: int
    description_id: str
    frame_id: str
    replace_existing: bool = False


class RevisionConflict(Exception):
    pass


class InvalidPair(Exception):
    pass


class ConfirmationView(Protocol):
    def require_access(self, analysis_id, owner, now, lock=False): ...
    def confirmation_state(self, analysis_id): ...
    def has_pair(self, analysis_id, description_id, frame_id): ...
    def unchanged_job(self, analysis_id, command): ...


class JobWriter(Protocol):
    def enqueue(self, analysis_id, command, owner, now) -> str: ...


class JobPublisher:
    def __init__(self, writer: JobWriter):
        self.writer = writer

    def publish(self, analysis_id, command, owner, now):
        return self.writer.enqueue(analysis_id, command, owner, now)


class AnalysisService:
    def __init__(self, view: ConfirmationView, publisher: JobPublisher):
        self.view = view
        self.publisher = publisher

    def confirm(self, analysis_id, command: Confirmation, owner, now):
        self.view.require_access(analysis_id, owner, now, lock=True)
        state = self.view.confirmation_state(analysis_id)
        if state["revision"] != command.revision or state["pending"]:
            raise RevisionConflict("Обновите отчёт: редакция устарела или для неё уже идёт пересчёт.")
        if not self.view.has_pair(analysis_id, command.description_id, command.frame_id):
            raise InvalidPair("Описание и рамка должны принадлежать этому анализу.")
        previous_job = self.view.unchanged_job(analysis_id, command)
        if previous_job is not None:
            return {"job_id": previous_job, "state": "done"}
        job_id = self.publisher.publish(analysis_id, command, owner, now)
        return {"job_id": job_id, "state": "queued"}


class ResultReader(Protocol):
    def require_access(self, analysis_id, owner, now, lock=False): ...
    def report(self, analysis_id): ...
    def status(self, analysis_id, job_id): ...


class AnalysisQueries:
    def __init__(self, reader: ResultReader):
        self.reader = reader

    def report(self, analysis_id, owner, now):
        self.reader.require_access(analysis_id, owner, now)
        return self.reader.report(analysis_id)

    def status(self, analysis_id, job_id, owner, now):
        self.reader.require_access(analysis_id, owner, now)
        return self.reader.status(analysis_id, job_id)
