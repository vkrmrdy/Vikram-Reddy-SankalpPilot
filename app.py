from pathlib import Path

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from agent.graph import handle_ask

PUBLIC = Path(__file__).resolve().parent / "public"

app = FastAPI(title="Sankalp pilot")
# On Vercel, public/ is served by the CDN and may not be inside the Python function, so the
# mount must not fail at import when the folder is absent (check_dir=False).
app.mount("/public", StaticFiles(directory=PUBLIC, check_dir=False), name="public")


@app.get("/")
def index():
    return FileResponse(PUBLIC / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True}


@app.post("/api/ask")
def ask(body: dict = Body(...)):
    try:
        return handle_ask(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
