"""Super admin dashboard: who used EnnoAmélioration and when, never what was written."""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.EnnoAmeliorationV2.service import Service
from tests.ennoamelioration_v2.doubles import FakeModel, FakeScholar, message, reply
from tests.ennoamelioration_v2.test_api import NoSettings, wait
from core.deps import get_current_user, get_db  # noqa: E402  (backend_api is on sys.path via test_api)
from routers import amelioration_v2 as routes  # noqa: E402


class Users(NoSettings):
    def all(self):
        return [SimpleNamespace(id=1, full_name="Alice Martin", email="alice@example.test")]


def test_super_admin_sees_who_used_the_agent_when_and_the_cost_but_no_content(config, monkeypatch):
    service = Service(config, FakeModel(reply(message("Réponse confidentielle."))), FakeScholar())
    monkeypatch.setattr(routes, "get_service", lambda: service)
    app = FastAPI()
    app.include_router(routes.router)
    role = {"value": "consultant"}
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, role=role["value"])
    app.dependency_overrides[get_db] = lambda: Users()
    http = TestClient(app)
    sid = http.post("/amelioration-v2/sessions", json={"title": "Dossier test", "mode": "expert"}).json()["id"]
    wait(http, http.post(f"/amelioration-v2/sessions/{sid}/messages", json={"message": "Question secrète"}).json()["id"])

    assert http.get("/amelioration-v2/admin/usage").status_code == 403  # a consultant cannot see the others
    role["value"] = "superadmin"
    data = http.get("/amelioration-v2/admin/usage").json()
    assert data["agent"] == "ennoamelioration"
    [conversation] = data["conversations"]
    assert conversation["user"] == {"id": 1, "full_name": "Alice Martin", "email": "alice@example.test"}
    assert conversation["title"] == "Dossier test" and conversation["mode"] == "expert"
    [answer] = conversation["runs"]
    assert answer["status"] == "completed" and answer["cost_usd"] >= 0 and answer["at"] > 0
    assert "secrète" not in str(data) and "confidentielle" not in str(data)
