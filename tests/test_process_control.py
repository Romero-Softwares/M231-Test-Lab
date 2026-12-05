import unittest
from unittest.mock import patch

from m231pro.core.process_control import ProcessWindow, terminate_processes


class ProcessControlTests(unittest.TestCase):
    @patch("m231pro.core.process_control.subprocess.run")
    def test_terminates_only_requested_pids_and_excludes_current(self, run):
        run.return_value.returncode = 0

        terminated = terminate_processes([412, 123, 412, 999], exclude_pid=123)

        self.assertEqual([412, 999], terminated)
        self.assertEqual(2, run.call_count)
        calls = [call.args[0] for call in run.call_args_list]
        self.assertEqual(
            [
                ["taskkill", "/PID", "412", "/T", "/F"],
                ["taskkill", "/PID", "999", "/T", "/F"],
            ],
            calls,
        )

    @patch("m231pro.core.process_control.subprocess.run")
    def test_failed_taskkill_is_not_reported_as_terminated(self, run):
        run.return_value.returncode = 128

        self.assertEqual([], terminate_processes([412]))

    def test_process_window_keeps_pid_and_title(self):
        window = ProcessWindow(pid=412, title="M231 Test Lab - Programador")

        self.assertEqual(412, window.pid)
        self.assertIn("M231 Test Lab", window.title)


if __name__ == "__main__":
    unittest.main()
