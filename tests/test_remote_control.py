from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from remote_control.api import create_server
from remote_control.audit import AuditLog
from remote_control.models import ConflictError, RemoteState, SafetyError, StationPolicy
from remote_control.service import RemoteControlService
from remote_control.station import SimulatedStationAdapter


def sample_recipe(target: float = 0.2) -> dict[str, object]:
    return {
        "name": "Compressao remota",
        "force_limit_kn": 10.0,
        "steps": [
            {
                "action": "move",
                "target_position_mm": target,
                "speed_mm_min": 300.0,
                "tolerance_mm": 0.02,
                "max_duration_s": 1.0,
            },
            {"action": "hold", "duration_s": 0.02, "max_duration_s": 1.0},
            {
                "action": "return",
                "speed_mm_min": 300.0,
                "tolerance_mm": 0.02,
                "max_duration_s": 1.0,
            },
        ],
    }


def sample_location() -> dict[str, object]:
    return {
        "latitude": -23.5505,
        "longitude": -46.6333,
        "accuracy_m": 10.0,
        "captured_at": time.time(),
        "mocked": False,
    }


class RemoteControlServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.station = SimulatedStationAdapter()
        self.audit = AuditLog(Path(self.temporary.name) / "audit.jsonl")
        self.service = RemoteControlService(
            self.station,
            StationPolicy(telemetry_timeout_s=0.5),
            self.audit,
            countdown_s=0.01,
            poll_interval_s=0.002,
            session_ttl_s=2.0,
            station_location=sample_location(),
        )

    def acquire(self) -> str:
        self.service.set_local_enable(True)
        return self.service.acquire_session("app-1", "operador")['session_token']

    def prepare_and_start(self, token: str, recipe: dict[str, object] | None = None) -> str:
        prepared = self.service.prepare_run(token, recipe or sample_recipe())
        self.service.start_run(
            token,
            prepared["run_id"],
            recipe_digest=prepared["recipe_digest"],
            confirmation_token=prepared["confirmation_token"],
            operator_confirmed=True,
            location=sample_location(),
        )
        return prepared["run_id"]

    def test_remote_mode_must_be_enabled_locally_before_app_connects(self):
        with self.assertRaises(SafetyError):
            self.service.acquire_session("app-1", "operador")

    def test_only_one_controller_owns_the_station(self):
        self.acquire()
        with self.assertRaises(ConflictError):
            self.service.acquire_session("app-2", "outro")

    def test_recipe_runs_locally_without_confirmation_on_machine_pc(self):
        token = self.acquire()
        self.prepare_and_start(token)
        result = self.service.wait_terminal(2.0)

        self.assertEqual(RemoteState.COMPLETED.value, result["state"])
        self.assertAlmostEqual(0.0, result["telemetry"]["position_mm"], places=2)
        self.assertEqual(3, result["step_count"])
        valid, count = self.audit.verify()
        self.assertTrue(valid)
        self.assertGreaterEqual(count, 9)

    def test_force_limit_faults_and_stops_the_run(self):
        token = self.acquire()
        self.prepare_and_start(token, sample_recipe(target=5.0))
        time.sleep(0.03)
        self.station.set_force(11.0)
        result = self.service.wait_terminal(2.0)

        self.assertEqual(RemoteState.FAULTED.value, result["state"])
        self.assertIn("limite_carga_excedido", result["error"])
        self.assertFalse(result["telemetry"]["moving"])

    def test_recipe_wait_after_is_executed(self):
        token = self.acquire()
        recipe = sample_recipe()
        recipe["steps"][0]["wait_after_s"] = 0.05

        self.prepare_and_start(token, recipe)
        result = self.service.wait_terminal(2.0)

        self.assertEqual(RemoteState.COMPLETED.value, result["state"])
        records = [
            json.loads(line)
            for line in self.audit.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        waits = [
            record["data"]
            for record in records
            if record["event"] == "step_wait_completed"
        ]
        self.assertIn(
            {"duration_s": 0.05, "reason": "after_step", "run_id": self.service._run_id, "step_index": 0},
            waits,
        )

    def test_recipe_change_after_prepare_is_rejected_by_digest(self):
        token = self.acquire()
        prepared = self.service.prepare_run(token, sample_recipe())
        with self.assertRaises(ConflictError):
            self.service.start_run(
                token,
                prepared["run_id"],
                recipe_digest="0" * 64,
                confirmation_token=prepared["confirmation_token"],
                operator_confirmed=True,
            )

    def test_start_is_blocked_when_remote_location_is_far_away(self):
        token = self.acquire()
        prepared = self.service.prepare_run(token, sample_recipe())
        far_away = {**sample_location(), "latitude": -22.9068, "longitude": -43.1729}
        with self.assertRaises(SafetyError):
            self.service.start_run(
                token,
                prepared["run_id"],
                recipe_digest=prepared["recipe_digest"],
                confirmation_token=prepared["confirmation_token"],
                operator_confirmed=True,
                location=far_away,
            )


class RemoteControlApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        station = SimulatedStationAdapter()
        self.service = RemoteControlService(
            station,
            StationPolicy(),
            AuditLog(Path(self.temporary.name) / "audit.jsonl"),
            countdown_s=0.01,
            poll_interval_s=0.002,
            station_location=sample_location(),
        )
        self.service.set_local_enable(True)
        self.api_token = "api-token-with-at-least-24-characters"
        self.server = create_server("127.0.0.1", 0, self.service, self.api_token)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method: str, path: str, body=None, session: str = ""):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        headers = {"Authorization": f"Bearer {self.api_token}"}
        if session:
            headers["X-Session-Token"] = session
        encoded = None
        if body is not None:
            encoded = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=encoded, headers=headers)
        response = connection.getresponse()
        payload = json.loads(response.read().decode("utf-8"))
        connection.close()
        return response.status, payload

    def test_http_flow_acquires_validates_prepares_and_starts(self):
        status, acquired = self.request(
            "POST", "/v1/session/acquire", {"controller_id": "mobile", "operator": "ana"}
        )
        self.assertEqual(200, status)
        session = acquired["session_token"]
        status, validated = self.request(
            "POST", "/v1/recipes/validate", {"recipe": sample_recipe()}, session
        )
        self.assertEqual(200, status)
        self.assertTrue(validated["valid"])
        status, prepared = self.request(
            "POST", "/v1/runs/prepare", {"recipe": sample_recipe()}, session
        )
        self.assertEqual(200, status)
        status, _started = self.request(
            "POST",
            f'/v1/runs/{prepared["run_id"]}/start',
            {
                "recipe_digest": prepared["recipe_digest"],
                "confirmation_token": prepared["confirmation_token"],
                "operator_confirmed": True,
                "location": sample_location(),
            },
            session,
        )
        self.assertEqual(200, status)
        result = self.service.wait_terminal(2.0)
        self.assertEqual("completed", result["state"])

    def test_api_rejects_missing_bearer_token(self):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        connection.request("GET", "/v1/station")
        response = connection.getresponse()
        self.assertEqual(401, response.status)
        connection.close()
