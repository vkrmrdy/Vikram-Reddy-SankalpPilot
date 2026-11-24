from fastapi.testclient import TestClient

from app import app


client = TestClient(app)


def test_health():
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ask():
    response = client.post("/api/ask", json={"question": "What can I do?"})
    assert response.status_code == 200
    assert "answer" in response.json()
