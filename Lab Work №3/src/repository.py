import json
from dataclasses import dataclass
from uuid import uuid4

from rules import canonical

LEASE_SECONDS = 30


class Unavailable(Exception):
    """Задача отсутствует, принадлежит другой сессии или истёк срок доступа."""


@dataclass(frozen=True)
class Ticket:
    id: str
    analysis_id: str
    base_revision: int
    attempt: int


class AnalysisRepository:
    def __init__(self, tx):
        self.sql = tx.execute

    def require_access(self, analysis_id, owner, now, lock=False):
        suffix = " FOR UPDATE" if lock else ""
        row = self.sql("SELECT id FROM analysis WHERE id=%s AND owner_hash=%s AND expires_at>%s" + suffix,
                       (analysis_id, owner, now)).fetchone()
        if row is None:
            raise Unavailable()

    def current_revision(self, analysis_id):
        row = self.sql("SELECT MAX(number) AS number FROM report_revision WHERE analysis_id=%s",
                       (analysis_id,)).fetchone()
        return row["number"]

    def confirmation_state(self, analysis_id):
        revision = self.current_revision(analysis_id)
        pending = self.sql("""SELECT 1 FROM recheck_job WHERE analysis_id=%s
                              AND state IN ('queued','running') LIMIT 1""", (analysis_id,)).fetchone()
        return {"revision": revision, "pending": pending is not None}

    def has_pair(self, analysis_id, description_id, frame_id):
        return self.sql("""SELECT 1 FROM description d JOIN frame f ON f.analysis_id=d.analysis_id
                           WHERE d.analysis_id=%s AND d.id=%s AND f.id=%s""",
                        (analysis_id, description_id, frame_id)).fetchone() is not None

    def unchanged_job(self, analysis_id, command):
        rows = self.sql("""SELECT j.id, b.frame_id FROM recheck_job j JOIN binding b ON b.job_id=j.id
                           WHERE j.analysis_id=%s AND j.result_revision=%s AND b.description_id=%s""",
                        (analysis_id, command.revision, command.description_id)).fetchall()
        targets = {row["frame_id"] for row in rows}
        if command.frame_id in targets and (not command.replace_existing or len(targets) == 1):
            return rows[0]["id"]
        return None

    def enqueue(self, analysis_id, command, owner, now):
        job_id = uuid4().hex
        self.sql("""INSERT INTO recheck_job(id,analysis_id,base_revision,state,created_at)
                    VALUES (%s,%s,%s,'queued',%s)""", (job_id, analysis_id, command.revision, now))
        # Переносим действующие пары из последней успешной редакции, кроме подтверждаемой пары. При переносе заменяем все связи этого описания.
        self.sql("""INSERT INTO binding(analysis_id,job_id,description_id,frame_id,confirmed_by,confirmed_at)
                    SELECT b.analysis_id,%s,b.description_id,b.frame_id,b.confirmed_by,b.confirmed_at
                    FROM binding b JOIN recheck_job j ON j.id=b.job_id
                    WHERE j.analysis_id=%s AND j.result_revision=%s AND (b.description_id<>%s OR (NOT %s AND b.frame_id<>%s))""",
                 (job_id, analysis_id, command.revision, command.description_id, command.replace_existing, command.frame_id))
        self.sql("""INSERT INTO binding(analysis_id,job_id,description_id,frame_id,confirmed_by,confirmed_at)
                    VALUES (%s,%s,%s,%s,%s,%s)""", (analysis_id, job_id, command.description_id, command.frame_id, owner, now))
        return job_id

    def report(self, analysis_id):
        row = self.sql("""SELECT r.body, a.header FROM report_revision r JOIN analysis a ON a.id=r.analysis_id
                          WHERE r.analysis_id=%s ORDER BY r.number DESC LIMIT 1""", (analysis_id,)).fetchone()
        if row is None:
            raise Unavailable()
        return {**json.loads(row["header"]), **json.loads(row["body"])}

    def save_revision(self, report):
        # Изображения общие для всех редакций одного анализа и уже хранятся в analysis.header.
        snapshot = {key: value for key, value in report.items() if key not in ("image", "attention_map")}
        self.sql("INSERT INTO report_revision(analysis_id,number,body) VALUES (%s,%s,%s)",
                 (report["analysis_id"], report["revision"], canonical(snapshot)))

    def status(self, analysis_id, job_id):
        row = self.sql("""SELECT id,state,attempt,result_revision,error FROM recheck_job
                          WHERE analysis_id=%s AND id=%s""", (analysis_id, job_id)).fetchone()
        if row is None:
            raise Unavailable()
        return dict(row)

    def claim(self, now):
        row = self.sql("""SELECT j.id,j.analysis_id,j.base_revision,j.attempt FROM recheck_job j
                          JOIN analysis a ON a.id=j.analysis_id WHERE a.expires_at>%s AND
                          (j.state='queued' OR (j.state='running' AND j.started_at<=%s))
                          ORDER BY j.created_at,j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED""", (now, now - LEASE_SECONDS)).fetchone()
        if row is None:
            return None
        ticket = Ticket(row["id"], row["analysis_id"], row["base_revision"], row["attempt"] + 1)
        self.sql("UPDATE recheck_job SET state='running',attempt=%s,started_at=%s WHERE id=%s",
                 (ticket.attempt, now, ticket.id))
        return ticket

    def inputs(self, ticket):
        analysis_id = ticket.analysis_id
        row = self.sql("""SELECT a.header,a.rule_version,r.thresholds FROM analysis a
                          JOIN rule_set r ON r.version=a.rule_version WHERE a.id=%s""", (analysis_id,)).fetchone()
        if row is None:
            raise Unavailable()
        frames = self.sql("SELECT id,prediction FROM frame WHERE analysis_id=%s ORDER BY id", (analysis_id,))
        descriptions = self.sql("SELECT id,details FROM description WHERE analysis_id=%s ORDER BY id", (analysis_id,))
        pairs = self.sql("SELECT description_id,frame_id FROM binding WHERE job_id=%s ORDER BY description_id,frame_id",
                         (ticket.id,))
        return dict(header={**json.loads(row["header"]), "rule_version": row["rule_version"]},
                    thresholds=json.loads(row["thresholds"]),
                    frames=[{"id": item["id"], **json.loads(item["prediction"])} for item in frames],
                    descriptions=[{"id": item["id"], **json.loads(item["details"])} for item in descriptions],
                    bindings=[dict(item) for item in pairs])

    def finish(self, ticket, report, now):
        # Получаем право публикации до INSERT. Обе операции войдут в один COMMIT.
        active = self.sql("SELECT id FROM analysis WHERE id=%s AND expires_at>%s FOR UPDATE",
                          (ticket.analysis_id, now)).fetchone()
        if active is None or self.current_revision(ticket.analysis_id) != ticket.base_revision:
            return False
        job = self.sql("SELECT state,attempt FROM recheck_job WHERE id=%s FOR UPDATE", (ticket.id,)).fetchone()
        if job is None or job["state"] != "running" or job["attempt"] != ticket.attempt:
            return False
        self.save_revision(report)
        self.sql("UPDATE recheck_job SET state='done',result_revision=%s WHERE id=%s", (report["revision"], ticket.id))
        return True

    def fail(self, ticket):
        self.sql("""UPDATE recheck_job SET state='failed',error=%s
                    WHERE id=%s AND attempt=%s AND state='running'""",
                 ("Ошибка пересчёта правил. Последняя успешная редакция доступна.", ticket.id, ticket.attempt))

    def purge(self, now):
        self.sql("DELETE FROM analysis WHERE expires_at<=%s", (now,))
