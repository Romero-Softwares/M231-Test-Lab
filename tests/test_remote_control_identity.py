import tempfile
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

from remote_control.identity import fixed_machine_id, machine_credential, station_credential, station_id
from remote_control.pairing import (
    _post_json,
    complete_station_command,
    fetch_station_command,
    render_qr_png,
    request_pairing,
)


class RemoteControlIdentityTests(unittest.TestCase):
    def test_pairing_http_client_identifies_the_application(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"ok": true}'

        with patch("remote_control.pairing.urlopen", return_value=response) as open_url:
            result = _post_json(
                "https://merotec.online/api/m231-remote/v1/test",
                "credential",
                {},
            )

        request = open_url.call_args.args[0]
        self.assertEqual({"ok": True}, result)
        self.assertEqual("application/json", request.get_header("Accept"))
        self.assertTrue(request.get_header("User-agent").startswith("M231Pro/"))

    def test_public_station_id_is_stable_and_does_not_expose_raw_machine_id(self):
        raw_machine_id = "machine-guid-private-value"
        first = station_id(raw_machine_id)
        second = station_id(raw_machine_id)
        self.assertEqual(first, second)
        self.assertRegex(first, r"^M231-[A-F0-9]{20}$")
        self.assertNotIn(raw_machine_id, first)

    def test_fallback_identity_is_persisted(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "station-id"
            with (
                patch("remote_control.identity._windows_machine_guid", return_value=""),
                patch("remote_control.identity._linux_machine_id", return_value=""),
                patch.dict("os.environ", {"M231_MACHINE_ID": ""}),
            ):
                first = fixed_machine_id(target)
                second = fixed_machine_id(target)
            self.assertEqual(first, second)
            self.assertTrue(target.is_file())

    def test_station_credential_depends_on_station_and_secret(self):
        secret = "station-master-secret-with-at-least-32-characters"
        first = station_credential(secret, "M231-AAAAAAAAAAAAAAAAAAAA")
        second = station_credential(secret, "M231-BBBBBBBBBBBBBBBBBBBB")
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("m231s1."))

    def test_machine_credential_is_stable_without_exposing_machine_id(self):
        raw_machine_id = "machine-guid-private-value"
        first = machine_credential(raw_machine_id)
        second = machine_credential(raw_machine_id)
        self.assertEqual(first, second)
        self.assertTrue(first.startswith("m231d1."))
        self.assertNotIn(raw_machine_id, first)
        self.assertNotEqual(first, machine_credential("another-machine"))

    def test_pairing_uri_can_be_rendered_as_png(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "pairing.png"
            render_qr_png(
                "m231pro://pair?station_id=M231-TEST&pairing_id=abc&code=secret",
                target,
            )
            self.assertGreater(target.stat().st_size, 100)

    def test_machine_credential_is_enrolled_before_requesting_pairing(self):
        calls = []

        def post(url, authorization, body):
            calls.append((url, authorization, body))
            return {"pairing_uri": "m231pro://pair?code=test"}

        with patch("remote_control.pairing._post_json", side_effect=post):
            result = request_pairing(
                "https://merotec.online/api/m231-remote/v1",
                public_station_id="M231-TEST-01",
                authorization="m231d1.device-credential-with-more-than-forty-characters",
            )

        self.assertEqual("m231pro://pair?code=test", result["pairing_uri"])
        self.assertTrue(calls[0][0].endswith("/stations/M231-TEST-01/enroll"))
        self.assertTrue(calls[1][0].endswith("/stations/M231-TEST-01/heartbeat"))
        self.assertTrue(calls[2][0].endswith("/stations/M231-TEST-01/pairing"))

    def test_station_command_client_fetches_and_completes_command(self):
        fetch_response = MagicMock()
        fetch_response.__enter__.return_value.read.return_value = (
            b'{"command_id":"cmd-01","action":"status","payload":{}}'
        )
        complete_response = MagicMock()
        complete_response.__enter__.return_value.read.return_value = b'{"ok":true}'

        with patch(
            "remote_control.pairing.urlopen",
            side_effect=[fetch_response, complete_response],
        ) as open_url:
            command = fetch_station_command(
                "https://merotec.online/api/m231-remote/v1",
                public_station_id="M231-TEST-01",
                authorization="m231d1.station-credential",
            )
            result = complete_station_command(
                "https://merotec.online/api/m231-remote/v1",
                public_station_id="M231-TEST-01",
                authorization="m231d1.station-credential",
                command_id="cmd-01",
                response={"ok": True},
                status={"state": "standby"},
            )

        self.assertEqual("cmd-01", command["command_id"])
        self.assertEqual({"ok": True}, result)
        self.assertTrue(open_url.call_args_list[0].args[0].full_url.endswith("/commands/next"))
        self.assertTrue(open_url.call_args_list[1].args[0].full_url.endswith("/commands/cmd-01/result"))


if __name__ == "__main__":
    unittest.main()
