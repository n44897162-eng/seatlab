"""HTTP tests for the control plane and the student app."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from seatlab.api.app import create_app
from seatlab.auth import AuthConfig

ADMIN = {"X-Admin-Key": "adm"}
APP = {"X-App-Key": "stu", "X-Student-ID": "20241001"}


class Clock:
    def __init__(self) -> None:
        self.at = datetime(2026, 11, 21, 9, 0)

    def __call__(self) -> datetime:
        return self.at

    def advance(self, minutes: int) -> None:
        self.at += timedelta(minutes=minutes)


@pytest.fixture()
def clock() -> Clock:
    return Clock()


@pytest.fixture()
def client(clock: Clock) -> TestClient:
    return TestClient(create_app(admin_key="adm", app_key="stu", now=clock))


def test_admin_and_app_auth_are_separate(client: TestClient) -> None:
    assert client.get("/api/v1/admin/dashboard").status_code == 401
    assert client.get("/api/v1/admin/dashboard", headers=APP).status_code == 401
    assert client.get("/api/v1/admin/dashboard", headers=ADMIN).status_code == 200
    assert client.post("/api/v1/app/reservations", json={"student_id": "S1"}).status_code == 401
    assert client.get("/api/v1/app/availability").status_code == 200


def test_venue_patch_validates_and_rebuilds(client: TestClient) -> None:
    assert client.get("/api/v1/admin/venue", headers=ADMIN).json()["cap"] == 500
    bad = client.patch("/api/v1/admin/venue", headers=ADMIN, json={"cap": 5})
    assert bad.status_code == 422
    ok = client.patch("/api/v1/admin/venue", headers=ADMIN, json={"cap": 120, "name": "测试馆"})
    assert ok.status_code == 200 and ok.json()["cap"] == 120
    seats = client.get("/api/v1/admin/seats", headers=ADMIN).json()["seats"]
    assert len(seats) == 120


def test_policy_activation_and_plan(client: TestClient) -> None:
    bad = client.post("/api/v1/admin/policies/activate", headers=ADMIN, json={"key": "nope"})
    assert bad.status_code == 422
    good = client.post(
        "/api/v1/admin/policies/activate",
        headers=ADMIN,
        json={"key": "t15", "overrides": {"release": 15, "trigger": 0}},
    )
    assert good.status_code == 200 and good.json()["policy"]["release"] == 15
    plan = client.post("/api/v1/admin/plan", headers=ADMIN, json={"demands": [1.0, 1.4], "days": 3})
    assert plan.status_code == 200
    assert len(plan.json()["rows"]) == 6


def test_student_lifecycle_over_http(client: TestClient, clock: Clock) -> None:
    r = client.post("/api/v1/app/reservations", headers=APP, json={"zone": "A", "minutes": 120})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["status"] == "reserved"
    assert len(res["code"]) == 4 and res["code"].isdigit()

    wrong = client.post(
        f"/api/v1/app/reservations/{res['id']}/checkin",
        headers=APP,
        json={"student_id": "20241001", "code": "0000" if res["code"] != "0000" else "1111"},
    )
    assert wrong.status_code == 403

    ok = client.post(
        f"/api/v1/app/reservations/{res['id']}/checkin",
        headers=APP,
        json={"student_id": "20241001", "code": res["code"]},
    )
    assert ok.status_code == 200 and ok.json()["status"] == "checked_in"

    away = client.post(
        f"/api/v1/app/reservations/{res['id']}/away",
        headers=APP,
        json={"student_id": "20241001", "minutes": 15},
    )
    assert away.status_code == 200 and away.json()["status"] == "away"

    back = client.post(
        f"/api/v1/app/reservations/{res['id']}/back",
        headers=APP,
        json={"student_id": "20241001"},
    )
    assert back.status_code == 200

    other = client.post(
        f"/api/v1/app/reservations/{res['id']}/back",
        headers={**APP, "X-Student-ID": "someone-else"},
        json={"student_id": "someone-else"},
    )
    assert other.status_code == 403

    me = client.get("/api/v1/app/me?student_id=20241001", headers=APP).json()
    assert me["active"][0]["status"] == "checked_in"

    gone = client.delete(f"/api/v1/app/reservations/{res['id']}?student_id=20241001", headers=APP)
    assert gone.status_code == 200 and gone.json()["status"] == "released"


def test_expired_reservation_is_reported_as_410(client: TestClient, clock: Clock) -> None:
    res = client.post("/api/v1/app/reservations", headers=APP, json={"zone": "A"}).json()
    clock.advance(20)
    late = client.post(
        f"/api/v1/app/reservations/{res['id']}/checkin",
        headers=APP,
        json={"student_id": "20241001", "code": res["code"]},
    )
    assert late.status_code == 409
    assert late.json()["detail"].startswith("reservation is expired")


def test_complaint_and_violation_workflow(client: TestClient, clock: Clock) -> None:
    res = client.post(
        "/api/v1/app/reservations",
        headers={**APP, "X-Student-ID": "holder"},
        json={"student_id": "holder", "zone": "A"},
    ).json()
    report = client.post(
        "/api/v1/app/reports",
        headers={**APP, "X-Student-ID": "reporter"},
        json={"student_id": "reporter", "seat_id": res["seat_id"], "note": "只有书"},
    )
    assert report.status_code == 200
    assert report.json()["holder_flagged"] is None
    active = client.get("/api/v1/admin/reservations?active=true", headers=ADMIN).json()
    assert active["reservations"][0]["id"] == res["id"]
    complaints = client.get("/api/v1/admin/complaints?status=open", headers=ADMIN).json()
    assert complaints["complaints"][0]["seat_id"] == res["seat_id"]
    self_report = client.post(
        "/api/v1/app/reports",
        headers={**APP, "X-Student-ID": "holder"},
        json={"student_id": "holder", "seat_id": res["seat_id"], "note": "自己"},
    )
    assert self_report.status_code == 422
    resolved = client.post(
        f"/api/v1/admin/complaints/{complaints['complaints'][0]['id']}/resolve",
        headers=ADMIN,
        json={"note": "已核实"},
    )
    assert resolved.status_code == 200
    released = client.post(
        f"/api/v1/admin/reservations/{res['id']}/release", headers=ADMIN
    )
    assert released.status_code == 200
    late = client.post(
        "/api/v1/app/reservations",
        headers={**APP, "X-Student-ID": "late"},
        json={"student_id": "late", "zone": "B"},
    ).json()
    clock.advance(16)
    client.get("/api/v1/app/availability")
    violations = client.get("/api/v1/admin/violations", headers=ADMIN).json()["violations"]
    assert violations and violations[0]["student_id"] == "late"
    waived = client.post(
        f"/api/v1/admin/violations/{violations[0]['id']}/waive",
        headers=ADMIN,
        json={"note": "申诉通过"},
    )
    assert waived.status_code == 200 and waived.json()["waived"] is True
    assert late["status"] == "reserved"


def test_export_and_import(client: TestClient) -> None:
    exported = client.get("/api/v1/admin/export", headers=ADMIN).json()
    assert set(exported) >= {"venue", "seats", "reservations", "audit"}
    imported = client.post(
        "/api/v1/admin/import",
        headers=ADMIN,
        json={"venue": {**exported["venue"], "name": "导入馆", "cap": 90}},
    )
    assert imported.status_code == 200 and imported.json()["name"] == "导入馆"
    assert len(client.get("/api/v1/admin/seats", headers=ADMIN).json()["seats"]) == 90


def test_announcements_reach_the_student_app(client: TestClient) -> None:
    client.post(
        "/api/v1/admin/announcements",
        headers=ADMIN,
        json={"title": "延时闭馆", "body": "本周五延至 23:00"},
    )
    feed = client.get("/api/v1/app/announcements").json()["announcements"]
    assert feed[0]["title"] == "延时闭馆"
    listing = client.get("/api/v1/admin/announcements", headers=ADMIN).json()["announcements"]
    assert listing[0]["id"] == feed[0]["id"]
    off = client.post(f"/api/v1/admin/announcements/{feed[0]['id']}/deactivate", headers=ADMIN)
    assert off.status_code == 200 and off.json()["active"] is False
    assert client.get("/api/v1/app/announcements").json()["announcements"] == []
    assert (
        client.post(
            f"/api/v1/admin/announcements/{feed[0]['id']}/deactivate", headers=ADMIN
        ).status_code
        == 404
    )


def test_both_pages_are_served(client: TestClient) -> None:
    admin = client.get("/admin")
    assert admin.status_code == 200 and "控制台" in admin.text
    app_page = client.get("/app")
    assert app_page.status_code == 200 and "STUDENT APP" in app_page.text


def test_waitlist_endpoint(client: TestClient) -> None:
    join = client.post(
        "/api/v1/app/waitlist", headers=APP, json={"student_id": "20241001", "zone": "B"}
    )
    assert join.status_code == 200 and join.json()["position"] == 1
    left = client.delete("/api/v1/app/waitlist?student_id=20241001&zone=B", headers=APP)
    assert left.status_code == 200 and left.json()["left"] is True


def test_admin_can_list_and_force_release_active_reservations(client: TestClient) -> None:
    created = client.post(
        "/api/v1/app/reservations", headers=APP, json={"zone": "A", "minutes": 120}
    ).json()
    listing = client.get(
        "/api/v1/admin/reservations?active=true&limit=50", headers=ADMIN
    ).json()["reservations"]
    assert len(listing) == 1
    assert listing[0]["id"] == created["id"]
    assert listing[0]["seat_label"].startswith("A-")
    released = client.post(
        f"/api/v1/admin/reservations/{created['id']}/release", headers=ADMIN
    )
    assert released.status_code == 200
    assert client.get("/api/v1/admin/reservations?active=true", headers=ADMIN).json()[
        "reservations"
    ] == []


def test_admin_close_requires_confirmation_and_releases_everything(client: TestClient) -> None:
    first = client.post(
        "/api/v1/app/reservations", headers=APP, json={"zone": "A", "minutes": 60}
    ).json()
    second = client.post(
        "/api/v1/app/reservations",
        headers={**APP, "X-Student-ID": "20241002"},
        json={"student_id": "20241002", "zone": "B", "minutes": 60},
    ).json()
    refused = client.post("/api/v1/admin/close", headers=ADMIN)
    assert refused.status_code == 400
    closed = client.post("/api/v1/admin/close?confirm=true", headers=ADMIN)
    assert closed.status_code == 200 and closed.json()["closed"] == 2
    dashboard = client.get("/api/v1/admin/dashboard", headers=ADMIN).json()
    assert dashboard["live"]["by_status"]["reserved"] == 0
    assert first["id"] != second["id"]


def test_venue_zone_change_is_rejected_while_active(client: TestClient) -> None:
    created = client.post(
        "/api/v1/app/reservations", headers=APP, json={"zone": "A", "minutes": 60}
    ).json()
    rejected = client.patch(
        "/api/v1/admin/venue",
        headers=ADMIN,
        json={"zones": [{"key": "A", "name": "Only", "share": 1.0}]},
    )
    assert rejected.status_code == 409
    client.post(f"/api/v1/admin/reservations/{created['id']}/release", headers=ADMIN)
    accepted = client.patch(
        "/api/v1/admin/venue",
        headers=ADMIN,
        json={"zones": [{"key": "A", "name": "Only", "share": 1.0}]},
    )
    assert accepted.status_code == 200


class RemoteClientMiddleware:
    def __init__(self, app, host: str = "10.0.0.5") -> None:
        self.app = app
        self.host = host

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope)
            scope["client"] = (self.host, 12345)
        await self.app(scope, receive, send)


def test_header_admin_requires_key_or_opt_in_on_non_loopback() -> None:
    with patch.dict(os.environ, {}, clear=True):
        app = create_app(admin_key=None)
        remote = TestClient(RemoteClientMiddleware(app))
        assert remote.get("/api/v1/admin/dashboard").status_code == 401
        local = TestClient(RemoteClientMiddleware(app, host="127.0.0.1"))
        assert local.get("/api/v1/admin/dashboard").status_code == 200
        opted = TestClient(
            RemoteClientMiddleware(
                create_app(
                    admin_key=None,
                    auth_config=AuthConfig(mode="header", allow_insecure_header=True),
                )
            )
        )
        assert opted.get("/api/v1/admin/dashboard").status_code == 200


def test_app_writes_are_rate_limited(clock: Clock) -> None:
    from seatlab.api import ops

    ops._RATE.clear()
    try:
        with patch.dict(os.environ, {"SEATLAB_APP_RATE": "1"}, clear=True):
            app = create_app(admin_key="adm", app_key="stu", now=clock)
        tc = TestClient(app)
        headers = {"X-App-Key": "stu", "X-Student-ID": "20241001"}
        res = tc.post("/api/v1/app/reservations", headers=headers, json={"zone": "A"}).json()
        assert (
            tc.post("/api/v1/app/reservations", headers=headers, json={"zone": "A"}).status_code
            == 429
        )
        assert (
            tc.post(
                f"/api/v1/app/reservations/{res['id']}/checkin",
                headers=headers,
                json={"code": res["code"]},
            ).status_code
            == 200
        )
        assert (
            tc.post(
                f"/api/v1/app/reservations/{res['id']}/checkin",
                headers=headers,
                json={"code": res["code"]},
            ).status_code
            == 429
        )
        assert (
            tc.post(
                f"/api/v1/app/reservations/{res['id']}/away",
                headers=headers,
                json={"minutes": 15},
            ).status_code
            == 200
        )
        assert (
            tc.post(
                f"/api/v1/app/reservations/{res['id']}/away",
                headers=headers,
                json={"minutes": 15},
            ).status_code
            == 429
        )
        assert (
            tc.post(
                f"/api/v1/app/reservations/{res['id']}/back", headers=headers, json={}
            ).status_code
            == 200
        )
        assert (
            tc.post(
                f"/api/v1/app/reservations/{res['id']}/back", headers=headers, json={}
            ).status_code
            == 429
        )
        assert (
            tc.delete(
                f"/api/v1/app/reservations/{res['id']}?student_id=20241001", headers=headers
            ).status_code
            == 200
        )
        assert (
            tc.delete(
                f"/api/v1/app/reservations/{res['id']}?student_id=20241001", headers=headers
            ).status_code
            == 429
        )
        assert (
            tc.post("/api/v1/app/waitlist", headers=headers, json={"zone": "B"}).status_code
            == 200
        )
        assert (
            tc.post("/api/v1/app/waitlist", headers=headers, json={"zone": "B"}).status_code
            == 429
        )
        assert (
            tc.delete(
                "/api/v1/app/waitlist?student_id=20241001&zone=B", headers=headers
            ).status_code
            == 200
        )
        assert (
            tc.delete(
                "/api/v1/app/waitlist?student_id=20241001&zone=B", headers=headers
            ).status_code
            == 429
        )
    finally:
        ops._RATE.clear()


@pytest.mark.parametrize(
    "overrides",
    [
        {"bogus": 1},
        {"release": "abc"},
        {"staff_patrol": "yes"},
        {"release": 0},
        {"credit_effect": 2},
    ],
)
def test_policy_activation_rejects_bad_overrides_over_http(
    client: TestClient, overrides: dict
) -> None:
    response = client.post(
        "/api/v1/admin/policies/activate",
        headers=ADMIN,
        json={"key": "fcfs", "overrides": overrides},
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "venue",
    [
        {"reservation_grace_min": -5},
        {"away_limit_min": 0},
        {"credit_threshold": 0},
        {"policy_overrides": None},
        {"policy_overrides": {"bogus": 1}},
        {"zones": "not-a-list"},
    ],
)
def test_import_config_rejects_bad_venue_fields_over_http(
    client: TestClient, venue: dict
) -> None:
    response = client.post("/api/v1/admin/import", headers=ADMIN, json={"venue": venue})
    assert response.status_code == 422


def test_reset_seats_rejects_active_reservations(client: TestClient) -> None:
    res = client.post("/api/v1/app/reservations", headers=APP, json={"zone": "A"}).json()
    assert client.post("/api/v1/admin/reset-seats?confirm=true", headers=ADMIN).status_code == 409
    client.post(f"/api/v1/admin/reservations/{res['id']}/release", headers=ADMIN)
    assert client.post("/api/v1/admin/reset-seats?confirm=true", headers=ADMIN).status_code == 200
