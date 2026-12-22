"""TRES 网页反馈与 DeskSerialHub 单次入口。"""
import base64
from datetime import timedelta
from io import BytesIO

from fastapi.testclient import TestClient
from PIL import Image

from app.domain import wirelog
from app.main import app
from app.models import FeedbackEvidence, FeedbackTicket
from app.utils import utcnow


def form():
    buf = BytesIO()
    Image.new("RGB", (4, 3)).save(buf, "PNG")
    return {"category": "bug", "content": "端口异常", "logs": "line1\n<script>test</script>",
            "images": ["data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()]}


def test_web_feedback_and_private_evidence(db):
    client = TestClient(app)
    assert client.post("/api/feedback", json=form()).status_code == 401
    assert client.post("/api/auth/login", json={"token": db.token("user02@corp.com")}).is_success
    assert client.post("/api/feedback", json=dict(form(), images=["data:image/png;base64,YQ=="])).status_code == 400
    assert client.post("/api/feedback", json=dict(form(), logs="x"*50001)).status_code == 422
    assert client.post("/api/feedback", json=dict(form(), images=form()["images"]*5)).status_code == 422
    result = client.post("/api/feedback", json=form()).json()
    fid = result["feedback_id"]
    path = f"/api/feedback/{fid}/evidence"
    assert result["agent_label"] == "TRES · user02@corp.com"
    assert client.get(path).status_code == client.get("/api/feedback").status_code == 403
    assert client.post("/api/auth/login", json={"token": db.token("admin@corp.com")}).is_success
    row, = client.get("/api/feedback?status=pending").json()
    assert row["has_evidence"] and "images" not in row and "logs" not in row
    assert client.get(path).json() == {k: form()[k] for k in ("images", "logs")}
    assert client.delete(f"/api/feedback/{fid}").is_success
    with db.session() as session:
        assert not session.get(FeedbackEvidence, fid)


def test_node_feedback_ticket(db):
    with db.session() as session:
        node = wirelog.provision_host(session, display_name="desk-1", operator="test")
    client = TestClient(app)
    endpoint = "/api/feedback/ticket"
    assert client.post(endpoint).status_code == 401
    headers = {"Authorization": "Bearer " + node["node_token"]}
    ticket = client.post(endpoint, headers=headers).json()["ticket"]
    assert client.post("/api/feedback", json=dict(form(), ticket=ticket, content=" ")).status_code == 400
    data = dict(form(), ticket=ticket)
    result = client.post("/api/feedback", json=data).json()
    assert node["node_id"] in result["agent_label"] and "DeskSerialHub" in result["agent_label"]
    assert client.post("/api/feedback", json=data).status_code == 403
    data["ticket"] = client.post(endpoint, headers=headers).json()["ticket"]
    with db.session() as session:
        session.query(FeedbackTicket).one().expires_at = utcnow() - timedelta(minutes=1)
        session.commit()
    assert client.post("/api/feedback", json=data).status_code == 403
    assert client.post("/api/comres/feedback", headers=headers, json={"category": "bug", "content": "旧端"}).is_success
