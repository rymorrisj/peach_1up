"""Background jobs belong to the user who created them: the jobs routes and the
scan cancel route answer another user's job exactly like a missing one, and the
owner account sees and cancels everything. The creator's id is never returned."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.routes import game_item_bundles
from backend.api.routes import jobs as jobs_routes
from backend.core import jobs
from backend.core.dependencies import get_active_user
from backend.models.user import UserItem

OWNER = UserItem(id=1, name="Owner", is_owner=True)
ALICE = UserItem(id=2, name="Alice", can_manage_game=True)
BOB = UserItem(id=3, name="Bob", can_manage_game=True)


@pytest.fixture(autouse=True)
def _reset_jobs():
    for registry in (jobs._jobs, jobs._cancel_events, jobs._owners):
        registry.clear()
    yield
    for registry in (jobs._jobs, jobs._cancel_events, jobs._owners):
        registry.clear()


@pytest.fixture
def act_as():
    return {"user": ALICE}


@pytest.fixture
def client(act_as):
    app = FastAPI()
    app.include_router(jobs_routes.router)
    app.include_router(game_item_bundles.router)
    app.dependency_overrides[get_active_user] = lambda: act_as["user"]
    with TestClient(app) as c:
        yield c


def _ids(resp):
    return [j["id"] for j in resp.json()]


class TestListAndGet:
    def test_a_user_lists_only_the_jobs_they_created(self, client, act_as):
        mine = jobs.create("upload", 'Uploading "Mine"', user_id=ALICE.id)
        jobs.create("upload", 'Uploading "Theirs"', user_id=BOB.id)

        assert _ids(client.get("/api/v1/jobs")) == [mine]
        act_as["user"] = BOB
        assert mine not in _ids(client.get("/api/v1/jobs"))

    def test_the_owner_sees_every_job(self, client, act_as):
        first = jobs.create("upload", user_id=ALICE.id)
        second = jobs.create("scan", user_id=BOB.id)
        act_as["user"] = OWNER

        assert _ids(client.get("/api/v1/jobs")) == [first, second]
        assert client.get(f"/api/v1/jobs/{second}").status_code == 200

    def test_another_users_job_is_the_same_404_as_a_missing_one(self, client, act_as):
        theirs = jobs.create("upload", 'Importing "Hidden Game"', user_id=BOB.id)

        other = client.get(f"/api/v1/jobs/{theirs}")
        missing = client.get("/api/v1/jobs/" + "0" * 32)

        assert other.status_code == missing.status_code == 404
        assert other.json() == missing.json()
        assert "Hidden Game" not in other.text

    def test_the_creator_reads_their_own_job_without_any_owner_field(self, client):
        mine = jobs.create("upload", user_id=ALICE.id, meta={"label": "x"})

        body = client.get(f"/api/v1/jobs/{mine}").json()

        assert body["id"] == mine
        assert not any("user" in key or "owner" in key for key in body)

    def test_an_expired_job_is_gone_for_everyone(self, client, act_as):
        old = jobs.create("upload", user_id=ALICE.id)
        jobs.complete(old)
        jobs._jobs[old]["updated_at"] -= jobs._RETAIN_SECONDS + 1

        assert client.get("/api/v1/jobs").json() == []
        act_as["user"] = OWNER
        assert client.get(f"/api/v1/jobs/{old}").status_code == 404


class TestScanCancel:
    def test_another_user_cannot_cancel_a_scan_and_it_keeps_running(self, client, act_as):
        scan = jobs.create("scan", user_id=BOB.id)

        other = client.post(f"/api/v1/game-items/scan/{scan}/cancel")
        missing = client.post("/api/v1/game-items/scan/" + "0" * 32 + "/cancel")

        assert other.status_code == missing.status_code == 404
        assert other.json() == missing.json()
        assert jobs.get(scan)["status"] == "processing"
        assert not jobs.cancel_requested(scan)

    def test_the_creator_can_cancel_their_scan(self, client):
        scan = jobs.create("scan", user_id=ALICE.id)

        assert client.post(f"/api/v1/game-items/scan/{scan}/cancel").status_code == 200
        assert jobs.cancel_requested(scan)

    def test_the_owner_can_cancel_anyones_scan(self, client, act_as):
        scan = jobs.create("scan", user_id=BOB.id)
        act_as["user"] = OWNER

        assert client.post(f"/api/v1/game-items/scan/{scan}/cancel").status_code == 200
        assert jobs.cancel_requested(scan)
