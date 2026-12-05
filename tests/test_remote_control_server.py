import unittest
import time
from unittest.mock import patch

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from server.remote_control_endpoint import (
        StationCredentialRegistry,
        RemoteControlBroker,
        derive_station_credential,
        install_remote_control_api,
    )
except ModuleNotFoundError:
    FastAPI = None
    TestClient = None
    install_remote_control_api = None
    derive_station_credential = None


APP_TOKEN = "app-token-with-at-least-24-characters"
STATION_TOKEN = "station-token-with-at-least-24-characters"
STATION_SECRET = "station-master-secret-with-at-least-32-characters"
BASE = "/api/m231-remote/v1/stations/M231-LAB-01"
STATION_LOCATION = {
    "latitude": -23.5505,
    "longitude": -46.6333,
    "accuracy_m": 1.0,
    "captured_at": time.time(),
    "mocked": False,
}


@unittest.skipIf(FastAPI is None, "FastAPI nao instalado no ambiente do aplicativo desktop")
class RemoteControlServerApiTests(unittest.TestCase):
    def setUp(self) -> None:
        app = FastAPI()
        self.station_registry = StationCredentialRegistry(":memory:")
        broker = RemoteControlBroker(
            station_location=STATION_LOCATION,
            location_radius_m=150.0,
            location_max_age_s=120.0,
            location_max_accuracy_m=100.0,
        )
        install_remote_control_api(
            app,
            app_token=APP_TOKEN,
            station_token=STATION_TOKEN,
            station_secret=STATION_SECRET,
            public_base_url="https://merotec.online/api/m231-remote/v1",
            station_registry=self.station_registry,
            broker=broker,
        )
        self.client = TestClient(app)
        self.app_auth = {"Authorization": f"Bearer {APP_TOKEN}"}
        self.station_auth = {"Authorization": f"Bearer {STATION_TOKEN}"}

    def tearDown(self) -> None:
        self.station_registry.close()

    def _connect_station(self) -> None:
        response = self.client.post(
            f"{BASE}/heartbeat",
            headers=self.station_auth,
            json={
                "status": {
                    "state": "standby",
                    "remote_enabled": True,
                    "location": STATION_LOCATION,
                }
            },
        )
        self.assertEqual(200, response.status_code)

    def test_partial_station_heartbeat_does_not_erase_recipe(self):
        recipe = {
            "name": "Receita vigente",
            "force_limit_kn": 10.0,
            "steps": [
                {"action": "hold", "duration_s": 1.0},
            ],
        }
        connected = self.client.post(
            f"{BASE}/heartbeat",
            headers=self.station_auth,
            json={
                "status": {
                    "state": "standby",
                    "recipe": recipe,
                    "recipe_digest": "digest-01",
                }
            },
        )
        self.assertEqual(200, connected.status_code)

        partial = self.client.post(
            f"{BASE}/heartbeat",
            headers=self.station_auth,
            json={"status": {"state": "running"}},
        )
        self.assertEqual(200, partial.status_code)

        status = self.client.get(BASE, headers=self.app_auth)
        self.assertEqual(200, status.status_code)
        self.assertEqual(recipe, status.json()["status"]["recipe"])
        self.assertEqual("digest-01", status.json()["status"]["recipe_digest"])

    def test_heartbeat_and_station_status_expose_recipe_envelope(self):
        recipe = {
            "name": "Receita no envelope",
            "force_limit_kn": 10.0,
            "steps": [{"action": "hold", "duration_s": 1.0}],
        }
        heartbeat = self.client.post(
            f"{BASE}/heartbeat",
            headers=self.station_auth,
            json={
                "status": {
                    "state": "standby",
                    "recipe": recipe,
                    "recipe_digest": "digest-02",
                }
            },
        )
        self.assertEqual(200, heartbeat.status_code)
        self.assertEqual(recipe, heartbeat.json()["recipe"])
        self.assertEqual("digest-02", heartbeat.json()["recipe_digest"])

        status = self.client.get(BASE, headers=self.app_auth)
        self.assertEqual(200, status.status_code)
        self.assertEqual(recipe, status.json()["recipe"])
        self.assertEqual("digest-02", status.json()["recipe_digest"])

    def _acquire(self) -> str:
        response = self.client.post(
            f"{BASE}/session/acquire",
            headers=self.app_auth,
            json={"controller_id": "app-01", "operator": "Ana"},
        )
        self.assertEqual(200, response.status_code)
        return response.json()["session_token"]

    def test_api_delegates_command_and_returns_station_result(self):
        self._connect_station()
        session = self._acquire()
        app_headers = {**self.app_auth, "X-Session-Token": session}

        submitted = self.client.post(
            f"{BASE}/commands",
            headers=app_headers,
            json={"action": "prepare_run", "payload": {"recipe": {"name": "Teste"}}},
        )
        self.assertEqual(200, submitted.status_code)
        command_id = submitted.json()["command_id"]

        pending = self.client.get(f"{BASE}/commands/{command_id}", headers=app_headers)
        self.assertEqual(202, pending.status_code)

        delegated = self.client.get(f"{BASE}/commands/next", headers=self.station_auth)
        self.assertEqual(200, delegated.status_code)
        self.assertEqual(command_id, delegated.json()["command_id"])
        self.assertEqual("prepare_run", delegated.json()["action"])

        completed = self.client.post(
            f"{BASE}/commands/{command_id}/result",
            headers=self.station_auth,
            json={
                "response": {"ok": True, "run_id": "run-01"},
                "status": {"state": "ready"},
            },
        )
        self.assertEqual(200, completed.status_code)

        result = self.client.get(f"{BASE}/commands/{command_id}", headers=app_headers)
        self.assertEqual(200, result.status_code)
        self.assertEqual("run-01", result.json()["response"]["run_id"])

    def test_start_command_requires_nearby_fresh_location(self):
        self._connect_station()
        session = self._acquire()
        app_headers = {**self.app_auth, "X-Session-Token": session}
        nearby = {
            "latitude": -23.5506,
            "longitude": -46.6334,
            "accuracy_m": 10.0,
            "captured_at": time.time(),
            "mocked": False,
        }
        accepted = self.client.post(
            f"{BASE}/commands",
            headers=app_headers,
            json={"action": "start", "payload": {"location": nearby}},
        )
        self.assertEqual(200, accepted.status_code)
        delegated = self.client.get(f"{BASE}/commands/next", headers=self.station_auth)
        self.assertEqual(200, delegated.status_code)
        self.assertNotIn("location", delegated.json()["payload"])
        self.assertTrue(delegated.json()["payload"]["location_verification"]["verified"])

        far_away = {**nearby, "latitude": -22.9068, "longitude": -43.1729}
        blocked = self.client.post(
            f"{BASE}/commands",
            headers=app_headers,
            json={"action": "start", "payload": {"location": far_away}},
        )
        self.assertEqual(409, blocked.status_code)
        self.assertIn("localizacao", blocked.json()["detail"])

    def test_session_is_exclusive_per_station(self):
        self._connect_station()
        self._acquire()
        response = self.client.post(
            f"{BASE}/session/acquire",
            headers=self.app_auth,
            json={"controller_id": "app-02", "operator": "Bruno"},
        )
        self.assertEqual(409, response.status_code)

    def test_reacquiring_same_controller_is_idempotent(self):
        self._connect_station()
        first = self.client.post(
            f"{BASE}/session/acquire",
            headers=self.app_auth,
            json={"controller_id": "app-01", "operator": "Ana"},
        )
        second = self.client.post(
            f"{BASE}/session/acquire",
            headers=self.app_auth,
            json={"controller_id": "app-01", "operator": "Ana"},
        )
        self.assertEqual(200, first.status_code)
        self.assertEqual(200, second.status_code)
        self.assertEqual(first.json()["session_token"], second.json()["session_token"])

    def test_protected_route_rejects_invalid_token(self):
        response = self.client.get(BASE, headers={"Authorization": "Bearer invalido"})
        self.assertEqual(401, response.status_code)

    def test_app_token_cannot_impersonate_station_agent(self):
        response = self.client.post(
            f"{BASE}/heartbeat",
            headers=self.app_auth,
            json={"status": {"state": "standby"}},
        )
        self.assertEqual(401, response.status_code)

    def test_qr_pairing_issues_station_bound_app_authorization_once(self):
        station_id = "M231-LAB-01"
        derived_auth = {
            "Authorization": f"Bearer {derive_station_credential(STATION_SECRET, station_id)}"
        }
        connected = self.client.post(
            f"{BASE}/heartbeat",
            headers=derived_auth,
            json={"status": {"state": "standby"}},
        )
        self.assertEqual(200, connected.status_code)

        pairing = self.client.post(f"{BASE}/pairing", headers=derived_auth).json()
        self.assertTrue(pairing["pairing_uri"].startswith("m231pro://pair?"))
        self.assertIn("https%3A%2F%2Fmerotec.online", pairing["pairing_uri"])

        claim_body = {
            "station_id": station_id,
            "pairing_id": pairing["pairing_id"],
            "pairing_code": pairing["pairing_code"],
            "controller_id": "app-celular-01",
            "operator": "Ana",
        }
        claimed = self.client.post(
            "/api/m231-remote/v1/pairing/claim",
            json=claim_body,
        )
        self.assertEqual(200, claimed.status_code)
        paired_auth = {"Authorization": f"Bearer {claimed.json()['access_token']}"}

        allowed = self.client.get(BASE, headers=paired_auth)
        self.assertEqual(200, allowed.status_code)
        denied = self.client.get(
            "/api/m231-remote/v1/stations/M231-OUTRA-01",
            headers=paired_auth,
        )
        self.assertEqual(401, denied.status_code)

        reused = self.client.post(
            "/api/m231-remote/v1/pairing/claim",
            json=claim_body,
        )
        self.assertEqual(401, reused.status_code)

    def test_pairing_is_ready_without_external_pairing_secret(self):
        health = self.client.get("/api/m231-remote/v1/health")

        self.assertEqual(200, health.status_code)
        self.assertTrue(health.json()["configured"])
        self.assertEqual(len(health.content), int(health.headers["content-length"]))

    def test_machine_pairing_flow_works_without_any_pairing_secret(self):
        app = FastAPI()
        registry = StationCredentialRegistry(":memory:")
        station = "M231-NO-SECRET-01"
        base = f"/api/m231-remote/v1/stations/{station}"
        credential = "m231d1.device-credential-with-more-than-forty-characters"

        try:
            with patch.dict(
                "os.environ",
                {
                    "M231_REMOTE_APP_TOKEN": "",
                    "M231_REMOTE_STATION_TOKEN": "",
                    "M231_REMOTE_STATION_SECRET": "",
                    "M231_REMOTE_PAIRING_SECRET": "",
                },
            ):
                install_remote_control_api(
                    app,
                    station_registry=registry,
                    broker=RemoteControlBroker(station_location=STATION_LOCATION),
                )
                client = TestClient(app)
                headers = {"Authorization": f"Bearer {credential}"}

                enrolled = client.post(f"{base}/enroll", headers=headers, json={})
                self.assertEqual(200, enrolled.status_code)
                heartbeat = client.post(
                    f"{base}/heartbeat",
                    headers=headers,
                    json={"status": {"state": "standby", "location": STATION_LOCATION}},
                )
                self.assertEqual(200, heartbeat.status_code)
                pairing = client.post(f"{base}/pairing", headers=headers, json={})
                self.assertEqual(200, pairing.status_code)

                claimed = client.post(
                    "/api/m231-remote/v1/pairing/claim",
                    json={
                        "station_id": station,
                        "pairing_id": pairing.json()["pairing_id"],
                        "pairing_code": pairing.json()["pairing_code"],
                        "controller_id": "app-no-secret",
                        "operator": "Teste",
                    },
                )
                self.assertEqual(200, claimed.status_code)
        finally:
            registry.close()

    def test_machine_credential_enrolls_once_and_can_generate_qr(self):
        station_id = "M231-DEVICE-01"
        base = f"/api/m231-remote/v1/stations/{station_id}"
        credential = "m231d1.device-credential-with-more-than-forty-characters"
        headers = {"Authorization": f"Bearer {credential}"}

        enrolled = self.client.post(f"{base}/enroll", headers=headers, json={})
        self.assertEqual(200, enrolled.status_code)
        self.assertTrue(enrolled.json()["created"])

        repeated = self.client.post(f"{base}/enroll", headers=headers, json={})
        self.assertEqual(200, repeated.status_code)
        self.assertFalse(repeated.json()["created"])

        heartbeat = self.client.post(
            f"{base}/heartbeat",
            headers=headers,
            json={"status": {"state": "standby"}},
        )
        self.assertEqual(200, heartbeat.status_code)
        pairing = self.client.post(f"{base}/pairing", headers=headers, json={})
        self.assertEqual(200, pairing.status_code)
        self.assertTrue(pairing.json()["pairing_uri"].startswith("m231pro://pair?"))

        replacement = self.client.post(
            f"{base}/enroll",
            headers={"Authorization": "Bearer m231d1.other-device-credential-with-forty-characters"},
            json={},
        )
        self.assertEqual(409, replacement.status_code)


if __name__ == "__main__":
    unittest.main()
