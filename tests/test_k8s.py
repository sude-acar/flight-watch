"""Checks on the Kubernetes files that keep pods from dropping requests when
GKE moves or restarts them (issue #5, GKE re-test on 2026-12-03)."""
import re

import yaml


def load(name):
    return yaml.safe_load(open(f"k8s/{name}"))


def container(deploy):
    return deploy["spec"]["template"]["spec"]["containers"][0]


def test_pdb_matches_the_pods_and_keeps_most_running():
    deploy, pdb, hpa = load("deployment.yaml"), load("pdb.yaml"), load("hpa.yaml")
    assert pdb["kind"] == "PodDisruptionBudget"
    assert pdb["spec"]["selector"]["matchLabels"] == deploy["spec"]["template"]["metadata"]["labels"]
    # Even at minReplicas, at least one pod keeps serving while another is moved.
    assert pdb["spec"]["maxUnavailable"] < hpa["spec"]["minReplicas"]


def test_graceful_stop_fits_in_grace_period():
    """preStop wait + gunicorn's graceful timeout must end before Kubernetes kills the pod."""
    deploy = load("deployment.yaml")
    grace = deploy["spec"]["template"]["spec"]["terminationGracePeriodSeconds"]
    pre_stop = container(deploy)["lifecycle"]["preStop"]["sleep"]["seconds"]
    cmd = open("Dockerfile").read()
    m = re.search(r"--graceful-timeout (\d+)", cmd)
    gunicorn_graceful = int(m.group(1)) if m else 30      # gunicorn's default
    assert pre_stop + gunicorn_graceful < grace


def test_liveness_does_not_wait_in_the_request_queue():
    """A busy pod must not be restarted: liveness is a TCP check, readiness uses /healthz."""
    c = container(load("deployment.yaml"))
    assert "tcpSocket" in c["livenessProbe"]
    assert c["readinessProbe"]["httpGet"]["path"] == "/healthz"


def test_keep_alive_outlasts_client_pauses():
    """gunicorn's default keep-alive (2 s) closed connections that clients were
    about to reuse: ~1.7 % "Remote end closed connection" in the GKE test, where
    Locust waits 0.5-2 s between requests (issue #5)."""
    m = re.search(r"--keep-alive (\d+)", open("Dockerfile").read())
    assert m and int(m.group(1)) >= 60
