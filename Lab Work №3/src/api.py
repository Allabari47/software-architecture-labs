import asyncio
from contextlib import asynccontextmanager, suppress
from typing import Annotated

from fastapi import Cookie, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from database import Database, ROOT
from repository import AnalysisRepository, Unavailable
from seed import create_demo
from session import owner_hash
from service import AnalysisQueries, AnalysisService, Confirmation, InvalidPair, JobPublisher, RevisionConflict
from worker import RecheckWorker, clock


class BindingRequest(BaseModel):
    revision: int = Field(ge=1)
    description_id: str = Field(min_length=1, max_length=100)
    frame_id: str = Field(min_length=1, max_length=100)
    replace_existing: bool = False


Session = Annotated[str | None, Cookie(alias="lab_session")]


def session_owner(token):
    if not token:
        raise Unavailable()
    return owner_hash(token)


def create_app(database, run_worker=True):
    worker = RecheckWorker(database)

    @asynccontextmanager
    async def lifespan(app):
        await asyncio.to_thread(database.initialize)
        await asyncio.to_thread(worker.purge)
        task = asyncio.create_task(worker.serve()) if run_worker else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title="Подтверждение рамки", lifespan=lifespan, docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def private_response(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_fields(request: Request, error: RequestValidationError):
        return JSONResponse(status_code=422, content={"detail": "Проверьте редакцию, ID описания и рамки."})

    @app.exception_handler(Unavailable)
    async def unavailable(request: Request, error: Unavailable):
        return JSONResponse(status_code=404, content={"detail": "Задание недоступно в этой сессии."})

    @app.get("/")
    def index():
        return FileResponse(ROOT / "demo.html")

    @app.post("/demo", status_code=201)
    def demo(response: Response):
        analysis_id, token = create_demo(database, clock())
        response.set_cookie("lab_session", token, httponly=True, samesite="strict", max_age=3600)
        return {"analysis_id": analysis_id}

    @app.post("/analyses/{analysis_id}/bindings", status_code=202)
    def confirm(analysis_id: str, body: BindingRequest, response: Response, session: Session = None):
        owner = session_owner(session)
        command = Confirmation(body.revision, body.description_id, body.frame_id, body.replace_existing)
        try:
            with database.transaction() as tx:
                repo = AnalysisRepository(tx)
                result = AnalysisService(repo, JobPublisher(repo)).confirm(analysis_id, command, owner, clock())
        except RevisionConflict as error:
            raise HTTPException(409, str(error)) from error
        except InvalidPair as error:
            raise HTTPException(422, str(error)) from error
        if result["state"] == "done":
            response.status_code = 200
        return result

    @app.get("/analyses/{analysis_id}/jobs/{job_id}")
    def status(analysis_id: str, job_id: str, session: Session = None):
        with database.transaction() as tx:
            repo = AnalysisRepository(tx)
            return AnalysisQueries(repo).status(analysis_id, job_id, session_owner(session), clock())

    @app.get("/analyses/{analysis_id}/report")
    def report(analysis_id: str, session: Session = None):
        with database.transaction() as tx:
            repo = AnalysisRepository(tx)
            return AnalysisQueries(repo).report(analysis_id, session_owner(session), clock())

    return app


app = create_app(Database())

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000, access_log=False)
