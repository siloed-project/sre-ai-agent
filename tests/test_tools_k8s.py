from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from kubernetes import client as k8s


# --- Helpers ---

def _make_pod(name, namespace, phase, restart_count=0, ready=True):
    pod = MagicMock()
    pod.metadata.name = name
    pod.metadata.namespace = namespace
    pod.status.phase = phase
    pod.status.conditions = []
    cs = MagicMock()
    cs.name = "main"
    cs.ready = ready
    cs.restart_count = restart_count
    cs.state = MagicMock()
    cs.last_state = MagicMock()
    pod.status.container_statuses = [cs]
    return pod


def _make_node(name, conditions=None):
    node = MagicMock()
    node.metadata.name = name
    node.status.conditions = conditions or []
    node.status.allocatable = {"cpu": "4", "memory": "8Gi"}
    return node


def _make_condition(type_, status, message=""):
    cond = MagicMock()
    cond.type = type_
    cond.status = status
    cond.message = message
    return cond


# --- list_pods ---

@patch("app.tools_k8s.client.CoreV1Api")
def test_list_pods_all_namespaces(mock_api_cls):
    from app.tools_k8s import list_pods

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    mock_api.list_pod_for_all_namespaces.return_value.items = [
        _make_pod("api-7d9f", "payments", "Running", restart_count=12),
        _make_pod("indexer-54b2", "search", "Pending", ready=False),
    ]

    result = list_pods.invoke({"namespace": None})

    assert result["ok"] is True
    assert len(result["items"]) == 2
    # Pending (unhealthy) pod sorts first; Running pod with restarts sorts second
    by_name = {i["name"]: i for i in result["items"]}
    assert by_name["api-7d9f"]["restart_count"] == 12
    assert by_name["indexer-54b2"]["phase"] == "Pending"
    assert result["items"][0]["phase"] == "Pending"  # unhealthy comes first
    mock_api.list_pod_for_all_namespaces.assert_called_once()


@patch("app.tools_k8s.client.CoreV1Api")
def test_list_pods_specific_namespace(mock_api_cls):
    from app.tools_k8s import list_pods

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    mock_api.list_namespaced_pod.return_value.items = [
        _make_pod("worker-1", "default", "Running"),
    ]

    result = list_pods.invoke({"namespace": "default"})

    assert result["ok"] is True
    assert result["healthy"] == {"default": ["worker-1"]}
    mock_api.list_namespaced_pod.assert_called_once_with("default")


@patch("app.tools_k8s.client.CoreV1Api")
def test_list_pods_api_error_returns_error_result(mock_api_cls):
    from app.tools_k8s import list_pods

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    mock_api.list_pod_for_all_namespaces.side_effect = Exception("connection refused")

    result = list_pods.invoke({"namespace": None})

    assert result["ok"] is False
    assert result["items"] == []
    assert "connection refused" in result["error"]


def _real_pod(name, state=None, ready=True, restarts=0, phase="Running", conditions=()):
    status = k8s.V1ContainerStatus(
        name="main", ready=ready, restart_count=restarts, image="i", image_id="i",
        state=state or k8s.V1ContainerState(running=k8s.V1ContainerStateRunning()),
    )
    return k8s.V1Pod(
        metadata=k8s.V1ObjectMeta(name=name, namespace="demo"),
        status=k8s.V1PodStatus(
            phase=phase, container_statuses=[status], conditions=list(conditions)
        ),
    )


@patch("app.tools_k8s.client.CoreV1Api")
def test_list_pods_gives_healthy_pods_by_name_only(mock_api_cls):
    from app.tools_k8s import list_pods

    mock_api_cls.return_value.list_pod_for_all_namespaces.return_value.items = [
        _real_pod("web"),
        _real_pod("job", phase="Succeeded", ready=False),
        _real_pod("flaky", restarts=2),
    ]

    result = list_pods.invoke({"namespace": None})

    assert result["healthy"] == {"demo": ["web", "job"]}
    assert [i["name"] for i in result["items"]] == ["flaky"]


@patch("app.tools_k8s.client.CoreV1Api")
def test_list_pods_details_only_what_is_wrong(mock_api_cls):
    from app.tools_k8s import list_pods

    waiting = k8s.V1ContainerState(
        waiting=k8s.V1ContainerStateWaiting(reason="CrashLoopBackOff", message="back-off")
    )
    conditions = [
        k8s.V1PodCondition(type="PodScheduled", status="True"),
        k8s.V1PodCondition(type="Ready", status="False", reason="ContainersNotReady"),
    ]
    mock_api_cls.return_value.list_pod_for_all_namespaces.return_value.items = [
        _real_pod("api", state=waiting, ready=False, restarts=9, conditions=conditions)
    ]

    item = list_pods.invoke({"namespace": None})["items"][0]

    assert item["conditions"] == [
        {"type": "Ready", "status": "False", "reason": "ContainersNotReady"}
    ]
    assert item["container_statuses"][0]["state"] == {
        "waiting": {"reason": "CrashLoopBackOff", "message": "back-off"}
    }


@patch("app.tools_k8s.client.CoreV1Api")
def test_list_pods_never_cuts_an_unready_pod_for_restarted_ones(mock_api_cls):
    from app.tools_k8s import list_pods

    mock_api_cls.return_value.list_pod_for_all_namespaces.return_value.items = [
        *[_real_pod(f"restarted-{n}", restarts=5) for n in range(60)],
        _real_pod("unready", ready=False),
    ]

    result = list_pods.invoke({"namespace": None})

    assert result["items"][0]["name"] == "unready"
    assert len(result["items"]) == 50
    assert "50 of 61" in result["error"]


@patch("app.tools_k8s.client.CoreV1Api")
def test_list_pods_caps_healthy_names(mock_api_cls):
    from app.tools_k8s import list_pods

    mock_api_cls.return_value.list_pod_for_all_namespaces.return_value.items = [
        _real_pod(f"web-{n}") for n in range(250)
    ]

    result = list_pods.invoke({"namespace": None})

    assert len(result["healthy"]["demo"]) == 200
    assert "200 of 250 healthy" in result["error"]


# --- list_nodes ---

@patch("app.tools_k8s.client.CoreV1Api")
def test_list_nodes_returns_node_info(mock_api_cls):
    from app.tools_k8s import list_nodes

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    mock_api.list_node.return_value.items = [
        _make_node("node-1", conditions=[
            _make_condition("Ready", "True"),
            _make_condition("MemoryPressure", "False"),
        ]),
        _make_node("node-2", conditions=[
            _make_condition("Ready", "False", "node not ready"),
            _make_condition("DiskPressure", "True", "disk full"),
        ]),
    ]

    result = list_nodes.invoke({})

    assert result["ok"] is True
    assert len(result["items"]) == 2
    assert result["items"][0]["name"] == "node-1"
    conditions_node2 = {c["type"]: c for c in result["items"][1]["conditions"]}
    assert conditions_node2["DiskPressure"]["status"] == "True"
    assert result["error"] is None


@patch("app.tools_k8s.client.CoreV1Api")
def test_list_nodes_api_error_returns_error_result(mock_api_cls):
    from app.tools_k8s import list_nodes

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    mock_api.list_node.side_effect = Exception("timeout")

    result = list_nodes.invoke({})

    assert result["ok"] is False
    assert "timeout" in result["error"]


# --- list_events ---

def _make_event(name, namespace, type_, reason, message, obj_name="my-pod"):
    event = MagicMock()
    event.metadata.name = name
    event.metadata.namespace = namespace
    event.type = type_
    event.reason = reason
    event.message = message
    event.involved_object.kind = "Pod"
    event.involved_object.name = obj_name
    event.involved_object.namespace = namespace
    event.count = 3
    event.last_timestamp = None
    event.event_time = None
    return event


@patch("app.tools_k8s.client.CoreV1Api")
def test_list_events_all_namespaces_warnings_first(mock_api_cls):
    from app.tools_k8s import list_events

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    mock_api.list_event_for_all_namespaces.return_value.items = [
        _make_event("ev-1", "default", "Normal", "Pulled", "image pulled"),
        _make_event("ev-2", "default", "Warning", "BackOff", "back-off restarting"),
    ]

    result = list_events.invoke({"namespace": None})

    assert result["ok"] is True
    assert len(result["items"]) == 2
    # Warnings should appear first
    assert result["items"][0]["type"] == "Warning"
    assert result["error"] is None


@patch("app.tools_k8s.client.CoreV1Api")
def test_list_events_groups_repeats(mock_api_cls):
    from app.tools_k8s import list_events

    events = [
        _make_event(f"ev-{n}", "demo", "Warning", "DNS", "too many nameservers", f"pod-{n}")
        for n in range(12)
    ]
    events[4].last_timestamp = datetime(2026, 1, 2, tzinfo=timezone.utc)
    events[7].last_timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mock_api_cls.return_value.list_event_for_all_namespaces.return_value.items = events

    items = list_events.invoke({"namespace": None})["items"]

    assert len(items) == 1
    assert items[0]["count"] == 36
    assert items[0]["last_timestamp"] == "2026-01-02 00:00:00+00:00"
    assert items[0]["objects"][0] == "demo/Pod/pod-0"
    assert len(items[0]["objects"]) == 10
    assert items[0]["more_objects"] == 2


@patch("app.tools_k8s.client.CoreV1Api")
def test_list_events_shows_newest_first_within_a_type(mock_api_cls):
    from app.tools_k8s import list_events

    old, new, undated = (
        _make_event(n, "demo", "Warning", "BackOff", n) for n in ("old", "new", "undated")
    )
    old.last_timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    new.last_timestamp = datetime(2026, 1, 2, tzinfo=timezone.utc)
    mock_api_cls.return_value.list_event_for_all_namespaces.return_value.items = [
        undated, old, new,
    ]

    items = list_events.invoke({"namespace": None})["items"]

    assert [i["message"] for i in items] == ["new", "old", "undated"]


@patch("app.tools_k8s.client.CoreV1Api")
def test_list_events_uses_event_time_without_last_timestamp(mock_api_cls):
    """The scheduler's events set only event_time."""
    from app.tools_k8s import list_events

    event = _make_event("ev", "demo", "Warning", "FailedScheduling", "no nodes")
    event.event_time = datetime(2026, 1, 3, tzinfo=timezone.utc)
    mock_api_cls.return_value.list_event_for_all_namespaces.return_value.items = [event]

    items = list_events.invoke({"namespace": None})["items"]

    assert items[0]["last_timestamp"] == "2026-01-03 00:00:00+00:00"


@patch("app.tools_k8s.client.CoreV1Api")
def test_list_events_specific_namespace(mock_api_cls):
    from app.tools_k8s import list_events

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    mock_api.list_namespaced_event.return_value.items = [
        _make_event("ev-3", "kube-system", "Warning", "FailedScheduling", "no nodes"),
    ]

    result = list_events.invoke({"namespace": "kube-system"})

    assert result["ok"] is True
    assert result["items"][0]["reason"] == "FailedScheduling"
    mock_api.list_namespaced_event.assert_called_once_with("kube-system")


@patch("app.tools_k8s.client.CoreV1Api")
def test_list_events_api_error(mock_api_cls):
    from app.tools_k8s import list_events

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    mock_api.list_event_for_all_namespaces.side_effect = Exception("forbidden")

    result = list_events.invoke({"namespace": None})

    assert result["ok"] is False
    assert "forbidden" in result["error"]


# --- list_deployments ---

def _make_deployment(name, namespace, desired, ready, available=None):
    dep = MagicMock()
    dep.metadata.name = name
    dep.metadata.namespace = namespace
    dep.spec.replicas = desired
    dep.status.ready_replicas = ready
    dep.status.available_replicas = available if available is not None else ready
    dep.status.conditions = []
    return dep


@patch("app.tools_k8s.client.AppsV1Api")
def test_list_deployments_all_namespaces(mock_api_cls):
    from app.tools_k8s import list_deployments

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    mock_api.list_deployment_for_all_namespaces.return_value.items = [
        _make_deployment("api", "payments", desired=3, ready=3),
        _make_deployment("worker", "search", desired=2, ready=0),
    ]

    result = list_deployments.invoke({"namespace": None})

    assert result["ok"] is True
    assert len(result["items"]) == 2
    # Unavailable deployment (worker) sorts first
    assert result["items"][0]["ready_replicas"] == 0
    assert result["items"][0]["desired_replicas"] == 2
    assert result["error"] is None


@patch("app.tools_k8s.client.AppsV1Api")
def test_list_deployments_specific_namespace(mock_api_cls):
    from app.tools_k8s import list_deployments

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    mock_api.list_namespaced_deployment.return_value.items = [
        _make_deployment("frontend", "default", desired=1, ready=1),
    ]

    result = list_deployments.invoke({"namespace": "default"})

    assert result["ok"] is True
    mock_api.list_namespaced_deployment.assert_called_once_with("default")


@patch("app.tools_k8s.client.AppsV1Api")
def test_list_deployments_api_error(mock_api_cls):
    from app.tools_k8s import list_deployments

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    mock_api.list_deployment_for_all_namespaces.side_effect = Exception("unauthorized")

    result = list_deployments.invoke({"namespace": None})

    assert result["ok"] is False
    assert "unauthorized" in result["error"]


# --- get_pod ---

@patch("app.tools_k8s.client.CoreV1Api")
def test_get_pod_returns_detail(mock_api_cls):
    from app.tools_k8s import get_pod

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api

    pod = _make_pod("api-7d9f", "payments", "Running", restart_count=5)
    pod.spec.node_name = "node-1"
    pod.status.host_ip = "10.0.0.1"
    pod.status.pod_ip = "192.168.1.1"
    pod.status.container_statuses[0].last_state = MagicMock()
    mock_api.read_namespaced_pod.return_value = pod

    result = get_pod.invoke({"namespace": "payments", "name": "api-7d9f"})

    assert result["ok"] is True
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["name"] == "api-7d9f"
    assert item["namespace"] == "payments"
    assert item["node_name"] == "node-1"
    assert item["container_statuses"][0]["restart_count"] == 5
    mock_api.read_namespaced_pod.assert_called_once_with(
        name="api-7d9f", namespace="payments"
    )


@patch("app.tools_k8s.client.CoreV1Api")
def test_get_pod_not_found_returns_error(mock_api_cls):
    from app.tools_k8s import get_pod

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    mock_api.read_namespaced_pod.side_effect = Exception("not found")

    result = get_pod.invoke({"namespace": "payments", "name": "nonexistent"})

    assert result["ok"] is False
    assert "not found" in result["error"]


# --- get_deployment ---

@patch("app.tools_k8s.client.AppsV1Api")
def test_get_deployment_returns_detail(mock_api_cls):
    from app.tools_k8s import get_deployment

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api

    dep = _make_deployment("api", "payments", desired=3, ready=1, available=1)
    dep.status.updated_replicas = 1
    dep.spec.selector.match_labels = {"app": "api"}
    mock_api.read_namespaced_deployment.return_value = dep

    result = get_deployment.invoke({"namespace": "payments", "name": "api"})

    assert result["ok"] is True
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["desired_replicas"] == 3
    assert item["ready_replicas"] == 1
    assert item["selector"] == {"app": "api"}
    mock_api.read_namespaced_deployment.assert_called_once_with(
        name="api", namespace="payments"
    )


@patch("app.tools_k8s.client.AppsV1Api")
def test_get_deployment_not_found_returns_error(mock_api_cls):
    from app.tools_k8s import get_deployment

    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    mock_api.read_namespaced_deployment.side_effect = Exception("not found")

    result = get_deployment.invoke({"namespace": "default", "name": "ghost"})

    assert result["ok"] is False
    assert "not found" in result["error"]


# --- namespace argument ---

@pytest.mark.parametrize(
    "tool_name, api, method",
    [
        ("list_pods", "CoreV1Api", "list_pod_for_all_namespaces"),
        ("list_events", "CoreV1Api", "list_event_for_all_namespaces"),
        ("list_deployments", "AppsV1Api", "list_deployment_for_all_namespaces"),
    ],
)
@pytest.mark.parametrize("namespace", ["None", ""])
def test_text_none_means_all_namespaces(tool_name, api, method, namespace):
    """The model sometimes sends "None" as text, which would match no namespace."""
    from app import tools_k8s

    with patch(f"app.tools_k8s.client.{api}") as api_cls:
        call = getattr(api_cls.return_value, method)
        call.return_value.items = []
        getattr(tools_k8s, tool_name).invoke({"namespace": namespace})

    call.assert_called_once()
