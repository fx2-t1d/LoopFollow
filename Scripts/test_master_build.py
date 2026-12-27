import io
import os
import unittest
import urllib.error
from unittest.mock import Mock, patch

from Scripts.master_build import BuildError, Controller, GitHub, QUEUE_TIMEOUT, configuration_failure, safety_result


def build_job(upload_status="completed", upload_conclusion="skipped", runner_id=1):
    return {
        "name": "Build",
        "status": "completed",
        "runner_id": runner_id,
        "steps": [{
            "name": "Fastlane upload to TestFlight",
            "status": upload_status,
            "conclusion": upload_conclusion,
        }],
    }


class SafetyTests(unittest.TestCase):
    def test_completed_upload_is_not_repeated(self):
        self.assertEqual(safety_result("build", [build_job(upload_conclusion="success")]), "uploaded")
        for status, conclusion in [("in_progress", None), ("completed", "failure")]:
            with self.subTest(status=status, conclusion=conclusion):
                with self.assertRaises(BuildError):
                    safety_result("build", [build_job(status, conclusion)])

    def test_failure_before_upload_can_retry(self):
        self.assertEqual(safety_result("build", [build_job()]), "retry")

    def test_unknown_upload_is_not_retried(self):
        with self.assertRaises(BuildError):
            safety_result("build", [{"name": "Build", "status": "completed", "runner_id": 1, "steps": []}])

    def test_queue_cancellation_without_a_runner_can_retry(self):
        for runner_id in (None, 0):
            with self.subTest(runner_id=runner_id):
                job = {"name": "Build", "status": "completed", "runner_id": runner_id, "steps": []}
                self.assertEqual(safety_result("build", [job], cancelled_for_queue=True), "retry")

    def test_certificate_revocation_is_not_repeated(self):
        job = {"name": "certificates / Nuke certificates", "steps": [{
            "name": "Run Fastlane nuke_certs", "status": "completed", "conclusion": "failure"
        }]}
        with self.assertRaises(BuildError):
            safety_result("certificates", [job])
        job["steps"][0]["conclusion"] = "skipped"
        self.assertEqual(safety_result("certificates", [job]), "retry")

    def test_unknown_certificate_status_is_not_retried(self):
        with self.assertRaises(BuildError):
            safety_result("certificates", [])

    def test_unknown_certificate_job_is_not_retried(self):
        job = {"name": "certificates / Nuke certificates", "status": "completed",
               "conclusion": "cancelled", "runner_id": 1, "steps": []}
        with self.assertRaises(BuildError):
            safety_result("certificates", [job], cancelled_for_queue=True)

    def test_explicit_configuration_failures_are_not_runner_failures(self):
        jobs = [{"steps": [{"name": "Set output and annotations based on Fastlane result",
                            "conclusion": "failure"}]}]
        self.assertTrue(configuration_failure("certificates", jobs))
        self.assertFalse(configuration_failure("build", jobs))
        self.assertFalse(configuration_failure("certificates", [{"steps": [
            {"name": "Install Project Dependencies", "conclusion": "failure"}]}]))


class DispatchTests(unittest.TestCase):
    def test_dispatch_uses_returned_run_id(self):
        api = GitHub("token", "owner/repo", "https://api.github.com")
        api.request = Mock(return_value={"workflow_run_id": 123})
        self.assertEqual(api.dispatch("branch", "build", "macos-26", "26.6"), 123)
        body = api.request.call_args.args[2]
        self.assertTrue(body["return_run_details"])
        self.assertEqual(body["inputs"]["phase"], "build")
        self.assertEqual(body["ref"], "branch")

    def test_missing_run_id_does_not_dispatch_again(self):
        api = GitHub("token", "owner/repo", "https://api.github.com")
        api.request = Mock(return_value=None)
        with self.assertRaisesRegex(BuildError, "check Actions"):
            api.dispatch("branch", "build", "macos-26", "26.6")
        api.request.assert_called_once()

    @patch("Scripts.master_build.time.sleep")
    @patch("Scripts.master_build.urllib.request.urlopen")
    def test_transient_read_failure_is_retried(self, urlopen, _sleep):
        response = io.BytesIO(b'{"status":"completed"}')
        urlopen.side_effect = [urllib.error.URLError("temporary"), response]
        api = GitHub("token", "owner/repo", "https://api.github.com")
        self.assertEqual(api.run(123)["status"], "completed")
        self.assertEqual(urlopen.call_count, 2)

    @patch("Scripts.master_build.urllib.request.urlopen")
    def test_dispatch_network_failure_is_not_repeated(self, urlopen):
        urlopen.side_effect = urllib.error.URLError("lost response")
        api = GitHub("token", "owner/repo", "https://api.github.com")
        with self.assertRaisesRegex(BuildError, "check Actions"):
            api.dispatch("branch", "build", "macos-26", "26.6")
        urlopen.assert_called_once()


class FakeClock:
    def __init__(self):
        self.now = 0

    def sleep(self, seconds):
        self.now += seconds

    def __call__(self):
        return self.now


class FakeAPI:
    def __init__(self):
        self.cancelled = False
        self.uploaded_during_cancel = False
        self.dispatched = []

    def dispatch(self, ref, phase, runner, xcode):
        self.dispatched.append((ref, phase, runner, xcode))
        return len(self.dispatched)

    def run(self, _run_id):
        if self.cancelled:
            return {"status": "completed", "conclusion": "cancelled"}
        return {"status": "in_progress", "conclusion": None}

    def jobs(self, _run_id):
        if self.cancelled and self.uploaded_during_cancel:
            return [build_job(upload_conclusion="success")]
        return [{"name": "Build", "status": "completed" if self.cancelled else "queued",
                 "runner_id": None, "steps": []}]

    def cancel(self, _run_id):
        self.cancelled = True


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.clock = FakeClock()
        self.controller = Controller(self.api, "main", [("first", "27.0"), ("second", "26.6")],
                                     self.clock.sleep, self.clock)

    def test_queued_worker_is_cancelled_before_retry(self):
        self.assertEqual(self.controller.monitor(1, "build"), "retry")
        self.assertTrue(self.api.cancelled)
        self.assertGreaterEqual(self.clock.now, QUEUE_TIMEOUT)

    def test_upload_winning_cancellation_race_stops_retries(self):
        self.api.uploaded_during_cancel = True
        self.assertEqual(self.controller.monitor(1, "build"), "success")

    def test_successful_upload_with_later_failure_stops_retries(self):
        self.api.run = lambda _run_id: {"status": "completed", "conclusion": "failure"}
        self.api.jobs = lambda _run_id: [build_job(upload_conclusion="success")]
        self.assertEqual(self.controller.monitor(1, "build"), "success")

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo"})
    def test_two_attempts_then_fallback(self):
        results = iter(["retry", "retry", "success"])
        self.controller.monitor = lambda _run_id, _phase: next(results)
        self.controller.run_phase("validate")
        self.assertEqual([entry[2] for entry in self.api.dispatched], ["first", "first", "second"])

    def test_external_cancellation_stops(self):
        self.api.cancelled = True
        self.api.jobs = lambda _run_id: [build_job()]
        with self.assertRaisesRegex(BuildError, "was cancelled"):
            self.controller.monitor(1, "build")

    def test_configuration_failure_stops(self):
        self.api.run = lambda _run_id: {"status": "completed", "conclusion": "failure"}
        self.api.jobs = lambda _run_id: [{"steps": [
            {"name": "Validate Match-Secrets", "conclusion": "failure"}]}]
        with self.assertRaisesRegex(BuildError, "configuration error"):
            self.controller.monitor(1, "validate")

    def test_cancel_race_with_certificate_revocation_stops(self):
        def jobs(_run_id):
            if not self.api.cancelled:
                return [{"name": "certificates / Nuke certificates", "status": "queued",
                         "runner_id": 0, "steps": []}]
            return [{"name": "certificates / Nuke certificates", "status": "completed", "runner_id": 1,
                     "steps": [{"name": "Run Fastlane nuke_certs", "status": "completed",
                                "conclusion": "cancelled"}]}]
        self.api.jobs = jobs
        with self.assertRaisesRegex(BuildError, "revocation started"):
            self.controller.monitor(1, "certificates")

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo"})
    def test_exhaustion_fails_instead_of_reporting_success(self):
        self.controller.monitor = lambda _run_id, _phase: "retry"
        with self.assertRaisesRegex(BuildError, "every configured runner"):
            self.controller.run_phase("validate")
        self.assertEqual(len(self.api.dispatched), 4)


if __name__ == "__main__":
    unittest.main()
