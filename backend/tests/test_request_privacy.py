import logging

from fastapi.testclient import TestClient

from backend.tests.test_optimize_api import application
from backend.tests.wp2_fixtures import home, point, request_body, route, workplace


def test_private_inputs_are_not_echoed_in_errors_or_access_logs(caplog):
    candidate = home("public-id", 3000, point(1))
    app, _ = application([candidate], {(candidate.point, point()): route(20)})
    secret = "private-workplace-120.123456789-30.123456789"
    access = logging.getLogger("uvicorn.access")
    with TestClient(app) as client, caplog.at_level(logging.INFO, logger="uvicorn.access"):
        body = request_body({**workplace(), "name": secret}, moving={
            "current_home": {"lat": 30.123456789, "lng": 120.123456789, "coord_type": "wgs84"},
        })
        accepted = client.post("/api/v1/optimize", json=body)
        invalid = client.post("/api/v1/optimize", json={**body, secret: secret})
        access.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1", "POST", "/api/v1/optimize?address=" + secret, "1.1", 422)
        access.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1", "GET", "/" + secret, "1.1", 404)
        access.info("unexpected request format with detail %s", secret)
    assert accepted.status_code == 200 and invalid.status_code == 422
    assert accepted.headers["cache-control"] == invalid.headers["cache-control"] == "private, no-store"
    for value in (secret, "120.123456789", "30.123456789"):
        assert value not in invalid.text and value not in accepted.text
        assert value not in caplog.text
    assert "/api/v1/optimize" in caplog.text and "/[redacted]" in caplog.text
