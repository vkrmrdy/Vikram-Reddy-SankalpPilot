from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from agent.graph import create_graph


app = FastAPI(title="Policy Assistant")
graph = create_graph()
app.mount("/public", StaticFiles(directory="public"), name="public")


class QuestionRequest(BaseModel):
    question: str


@app.get("/")
def index():
    return FileResponse("public/index.html")


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.post("/api/ask")
def ask(request: QuestionRequest):
    result = graph.invoke({"question": request.question})
    return {"answer": result["answer"]}
