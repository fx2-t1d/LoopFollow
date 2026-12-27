#!/usr/bin/env python3
"""Run the browser-build phases with bounded GitHub-hosted runner fallback."""

import json
import os
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


WORKER = "master_build_worker.yml"
QUEUE_TIMEOUT = 8 * 60
POLL_INTERVAL = 15
CANCEL_TIMEOUT = 120
ATTEMPTS_PER_RUNNER = 2
FALLBACKS = (("xcode-27", "27.0"), ("macos-26", "26.6"), ("macos-26-intel", "26.6"))


class BuildError(Exception):
    pass


class GitHub:
    def __init__(self, token, repository, api_url):
        self.token = token
        self.base = f"{api_url.rstrip('/')}/repos/{repository}"

    def request(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
            },
        )
        for attempt in range(3 if method == "GET" else 1):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    content = response.read()
                    return json.loads(content) if content else None
            except (urllib.error.URLError, TimeoutError, ValueError) as error:
                transient = not isinstance(error, urllib.error.HTTPError) or error.code in (429, 500, 502, 503, 504)
                if method != "GET" or not transient or attempt == 2:
                    raise BuildError(f"GitHub API {method} {path} failed: {error}") from error
                time.sleep(2 * (attempt + 1))

    def dispatch(self, ref, phase, runner, xcode):
        try:
            result = self.request(
                "POST",
                f"/actions/workflows/{WORKER}/dispatches",
                {
                    "ref": ref,
                    "return_run_details": True,
                    "inputs": {"phase": phase, "runner": runner, "xcode-version": xcode},
                },
            )
        except BuildError as error:
            raise BuildError(f"Dispatch failed or its response was lost; check Actions before retrying: {error}") from error
        if not isinstance(result, dict) or not isinstance(result.get("workflow_run_id"), int):
            raise BuildError("Dispatch did not return a run ID; check Actions before retrying.")
        return result["workflow_run_id"]

    def run(self, run_id):
        return self.request("GET", f"/actions/runs/{run_id}")

    def jobs(self, run_id):
        jobs = []
        page = 1
        while True:
            result = self.request("GET", f"/actions/runs/{run_id}/jobs?per_page=100&page={page}")
            batch = result["jobs"]
            jobs.extend(batch)
            if len(batch) < 100:
                return jobs
            page += 1

    def cancel(self, run_id):
        self.request("POST", f"/actions/runs/{run_id}/cancel")


def started(step):
    return step.get("status") == "in_progress" or (
        step.get("status") == "completed" and step.get("conclusion") not in ("skipped", None)
    )


def safety_result(phase, jobs, cancelled_for_queue=False):
    """Return whether a failed attempt is safe to repeat."""
    if phase == "build":
        build_jobs = [job for job in jobs if job.get("name") == "Build"]
        if not build_jobs:
            if cancelled_for_queue and not any(job.get("runner_id") for job in jobs):
                return "retry"
            raise BuildError("Cannot verify upload status; inspect the worker before retrying.")
        job = build_jobs[0]
        uploads = [step for step in job.get("steps", []) if step.get("name") == "Fastlane upload to TestFlight"]
        if uploads and uploads[0].get("conclusion") == "success":
            return "uploaded"
        if uploads and started(uploads[0]):
            raise BuildError("TestFlight upload started but its outcome is uncertain; check App Store Connect before retrying.")
        if not uploads and not (cancelled_for_queue and not job.get("runner_id")):
            raise BuildError("Cannot verify upload status; inspect the worker before retrying.")
    if phase == "certificates":
        nuke_jobs = [job for job in jobs if job.get("name", "").split(" / ")[-1] == "Nuke certificates"]
        if not nuke_jobs and not (cancelled_for_queue and not any(job.get("runner_id") for job in jobs)):
            raise BuildError("Cannot verify certificate revocation status; inspect the worker before retrying.")
        for job in nuke_jobs:
            steps = [step for step in job.get("steps", []) if step.get("name") == "Run Fastlane nuke_certs"]
            if any(started(step) for step in steps):
                raise BuildError("Certificate revocation started; inspect the worker before retrying.")
            if not steps and job.get("conclusion") != "skipped" and not (
                cancelled_for_queue and not job.get("runner_id")
            ):
                raise BuildError("Cannot verify certificate revocation status; inspect the worker before retrying.")
    return "retry"


def configuration_failure(phase, jobs):
    checks = {
        "validate": {"Validate Access Token", "Validate Match-Secrets", "Validate Fastlane Secrets"},
        "certificates": {"Set output and annotations based on Fastlane result"},
    }
    return any(
        step.get("name") in checks.get(phase, set()) and step.get("conclusion") == "failure"
        for job in jobs
        for step in job.get("steps", [])
    )


class Controller:
    def __init__(self, api, ref, runners, sleep=time.sleep, clock=time.monotonic):
        self.api = api
        self.ref = ref
        self.runners = runners
        self.sleep = sleep
        self.clock = clock
        self.active_run = None

    def cancel_and_wait(self, run_id):
        try:
            self.api.cancel(run_id)
        except BuildError:
            if self.api.run(run_id)["status"] != "completed":
                raise
        deadline = self.clock() + CANCEL_TIMEOUT
        while self.clock() < deadline:
            run = self.api.run(run_id)
            if run["status"] == "completed":
                return run, self.api.jobs(run_id)
            self.sleep(POLL_INTERVAL)
        raise BuildError(f"Worker {run_id} did not finish cancelling; no fallback was started.")

    def monitor(self, run_id, phase):
        queued_since = None
        while True:
            run = self.api.run(run_id)
            jobs = self.api.jobs(run_id)
            if run["status"] == "completed":
                self.active_run = None
                if run["conclusion"] == "success":
                    return "success"
                result = safety_result(phase, jobs)
                if result == "uploaded":
                    print("::warning::TestFlight upload succeeded, but a later worker step failed.", flush=True)
                    return "success"
                if run["conclusion"] == "cancelled":
                    raise BuildError(f"Worker {run_id} was cancelled; stopping.")
                if configuration_failure(phase, jobs):
                    raise BuildError(f"{phase} reported a configuration error; inspect worker {run_id}.")
                print(f"Worker {run_id} ended: {run['conclusion']}", flush=True)
                return "retry"

            running = any(job["status"] == "in_progress" for job in jobs)
            queued = (
                any(job["status"] == "queued" for job in jobs)
                or not jobs
                or all(job["status"] == "completed" for job in jobs)
            )
            if queued and not running:
                if queued_since is None:
                    queued_since = self.clock()
                elif self.clock() - queued_since >= QUEUE_TIMEOUT:
                    print(f"Worker {run_id} has waited for a runner for 8 minutes; cancelling.", flush=True)
                    cancelled_run, cancelled_jobs = self.cancel_and_wait(run_id)
                    self.active_run = None
                    if cancelled_run["conclusion"] == "success":
                        return "success"
                    result = safety_result(phase, cancelled_jobs, cancelled_for_queue=True)
                    if result == "uploaded":
                        return "success"
                    return "retry"
            else:
                queued_since = None
            self.sleep(POLL_INTERVAL)

    def run_phase(self, phase):
        for runner, xcode in self.runners:
            for attempt in range(1, ATTEMPTS_PER_RUNNER + 1):
                print(f"{phase}: {runner}, Xcode {xcode}, attempt {attempt}/{ATTEMPTS_PER_RUNNER}", flush=True)
                run_id = self.api.dispatch(self.ref, phase, runner, xcode)
                self.active_run = run_id
                print(f"Worker: {os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                      f"{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run_id}", flush=True)
                result = self.monitor(run_id, phase)
                self.active_run = None
                if result == "success":
                    return
                self.sleep(15 * attempt)
        raise BuildError(f"{phase} failed or remained queued on every configured runner.")


def main():
    initial = (os.environ["INITIAL_RUNNER"], os.environ["INITIAL_XCODE"])
    runners = list(dict.fromkeys((initial, *FALLBACKS)))
    phases = []
    if os.environ["PREPARE_SIGNING"].lower() == "true":
        phases.append("validate")
    if os.environ["ADD_IDENTIFIERS"].lower() == "true":
        phases.append("identifiers")
    if os.environ["PREPARE_SIGNING"].lower() == "true":
        phases.append("certificates")
    phases.append("build")

    api = GitHub(os.environ["GH_TOKEN"], os.environ["GITHUB_REPOSITORY"],
                 os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    controller = Controller(api, os.environ["BUILD_REF"], runners)

    def interrupted(signum, _frame):
        raise InterruptedError(f"Received signal {signum}")

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        for phase in phases:
            controller.run_phase(phase)
    finally:
        if controller.active_run is not None:
            try:
                print(f"Cancelling active worker {controller.active_run}.", flush=True)
                controller.cancel_and_wait(controller.active_run)
            except BuildError as error:
                print(f"::error::{error}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    try:
        main()
    except (BuildError, InterruptedError, KeyError) as error:
        print(f"::error::{error}", file=sys.stderr)
        sys.exit(1)
