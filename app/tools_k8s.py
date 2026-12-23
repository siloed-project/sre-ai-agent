import os

from kubernetes import client, config
from langchain_core.tools import tool

from app.schemas import ToolResult

try:
    # load_kube_config() with no args ignores $KUBECONFIG and only checks
    # ~/.kube/config, which the sre-agent system user doesn't have. Pass it
    # explicitly so /etc/sre-agent/env's KUBECONFIG setting actually applies.
    config.load_kube_config(config_file=os.environ.get("KUBECONFIG"))
except Exception:
    pass  # Will fail at runtime if kubeconfig is unavailable

_MAX_ITEMS = 50  # cap per tool call to stay within LLM context limits
_MAX_HEALTHY_NAMES = 200
_MAX_EVENT_OBJECTS = 10


def _all_namespaces(namespace: str | None) -> bool:
    # The model sometimes sends "None" as text. No namespace can have that name, so
    # querying it would report an empty cluster.
    return namespace in (None, "", "None")


def _is_healthy(pod) -> bool:
    if pod.status.phase == "Succeeded":
        return True
    statuses = pod.status.container_statuses or []
    return pod.status.phase == "Running" and all(cs.ready for cs in statuses)


def _restarts(pod) -> int:
    return sum(cs.restart_count for cs in (pod.status.container_statuses or []))


def _container_state(state) -> dict:
    """Reduce a container state to its active kind and the fields that are set."""
    for kind in ("waiting", "terminated", "running"):
        if detail := getattr(state, kind, None):
            fields = ("reason", "message", "exit_code", "started_at", "finished_at")
            values = {f: getattr(detail, f, None) for f in fields}
            return {kind: {f: str(v) for f, v in values.items() if v is not None}}
    return {}


@tool
def list_pods(namespace: str | None = None) -> dict:
    """List pods. `items` details pods that are unhealthy or have restarted, worst first.

    `healthy` lists every other pod by name, grouped by namespace: these are running
    and ready, or completed, with no restarts. Use get_pod for details of any pod.

    Args:
        namespace: Kubernetes namespace to query. If None, lists pods across all namespaces.
    """
    try:
        v1 = client.CoreV1Api()
        if not _all_namespaces(namespace):
            response = v1.list_namespaced_pod(namespace)
        else:
            response = v1.list_pod_for_all_namespaces()

        notable, quiet = [], []
        for pod in response.items:
            (quiet if _is_healthy(pod) and not _restarts(pod) else notable).append(pod)
        notable.sort(key=lambda pod: (_is_healthy(pod), -_restarts(pod)))

        items = []
        for pod in notable[:_MAX_ITEMS]:
            items.append(
                {
                    "name": pod.metadata.name,
                    "namespace": pod.metadata.namespace,
                    "phase": pod.status.phase,
                    "restart_count": _restarts(pod),
                    "conditions": [
                        {"type": c.type, "status": c.status, "reason": c.reason}
                        for c in (pod.status.conditions or [])
                        if c.status != "True" or c.reason
                    ],
                    "container_statuses": [
                        {
                            "name": cs.name,
                            "ready": cs.ready,
                            "restart_count": cs.restart_count,
                            "state": _container_state(cs.state),
                        }
                        for cs in (pod.status.container_statuses or [])
                    ],
                }
            )

        healthy: dict[str, list[str]] = {}
        for pod in quiet[:_MAX_HEALTHY_NAMES]:
            healthy.setdefault(pod.metadata.namespace, []).append(pod.metadata.name)

        notes = []
        if len(notable) > _MAX_ITEMS:
            notes.append(
                f"showing {_MAX_ITEMS} of {len(notable)} unhealthy or restarted pods"
            )
        if len(quiet) > _MAX_HEALTHY_NAMES:
            notes.append(f"naming {_MAX_HEALTHY_NAMES} of {len(quiet)} healthy pods")
        return ToolResult(
            ok=True, items=items, healthy=healthy, error="; ".join(notes) or None
        )
    except Exception as e:
        return ToolResult(ok=False, items=[], error=str(e))


@tool
def list_nodes() -> dict:
    """List all cluster nodes with their conditions and resource pressure states."""
    try:
        v1 = client.CoreV1Api()
        response = v1.list_node()

        items = []
        for node in response.items:
            items.append(
                {
                    "name": node.metadata.name,
                    "conditions": [
                        {"type": c.type, "status": c.status, "message": c.message}
                        for c in (node.status.conditions or [])
                    ],
                    "allocatable": {
                        k: str(v) for k, v in (node.status.allocatable or {}).items()
                    },
                }
            )
        return ToolResult(ok=True, items=items, error=None)
    except Exception as e:
        return ToolResult(ok=False, items=[], error=str(e))


@tool
def list_events(namespace: str | None = None) -> dict:
    """List recent Kubernetes events, warnings first, then newest first.

    Events with the same type, reason and message are merged into one item: `count` is
    their total and `objects` names the affected resources as namespace/kind/name.

    Args:
        namespace: Kubernetes namespace to query. If None, lists events across all namespaces.
    """
    try:
        v1 = client.CoreV1Api()
        if not _all_namespaces(namespace):
            response = v1.list_namespaced_event(namespace)
        else:
            response = v1.list_event_for_all_namespaces()

        groups: dict[tuple, dict] = {}
        for event in response.items:
            group = groups.setdefault(
                (event.type, event.reason, event.message),
                {
                    "type": event.type,
                    "reason": event.reason,
                    "message": event.message,
                    "count": 0,
                    "last_timestamp": "",
                    "objects": [],
                },
            )
            group["count"] += event.count or 1
            group["last_timestamp"] = max(
                group["last_timestamp"],
                str(event.last_timestamp or event.event_time or ""),
            )
            obj = event.involved_object
            name = f"{obj.namespace or event.metadata.namespace}/{obj.kind}/{obj.name}"
            if name not in group["objects"]:
                group["objects"].append(name)

        # Two stable sorts: newest first, then "Warning" before "Normal".
        ordered = sorted(groups.values(), key=lambda g: g["last_timestamp"], reverse=True)
        ordered.sort(key=lambda g: g["type"] or "", reverse=True)

        items = ordered[:_MAX_ITEMS]
        for item in items:
            extra = len(item["objects"]) - _MAX_EVENT_OBJECTS
            if extra > 0:
                item["more_objects"] = extra
                item["objects"] = item["objects"][:_MAX_EVENT_OBJECTS]
        result = ToolResult(ok=True, items=items, error=None)
        if len(ordered) > _MAX_ITEMS:
            result["error"] = (
                f"showing {_MAX_ITEMS} of {len(ordered)} distinct events (warnings first)"
            )
        return result
    except Exception as e:
        return ToolResult(ok=False, items=[], error=str(e))


@tool
def list_deployments(namespace: str | None = None) -> dict:
    """List deployments with their desired vs ready replica counts.

    Args:
        namespace: Kubernetes namespace to query. If None, lists deployments across all namespaces.
    """
    try:
        apps_v1 = client.AppsV1Api()
        if not _all_namespaces(namespace):
            response = apps_v1.list_namespaced_deployment(namespace)
        else:
            response = apps_v1.list_deployment_for_all_namespaces()

        def _dep_priority(dep):
            # unavailable deployments first
            desired = dep.spec.replicas or 0
            ready = dep.status.ready_replicas or 0
            return ready >= desired

        sorted_deps = sorted(response.items, key=_dep_priority)

        items = []
        for dep in sorted_deps[:_MAX_ITEMS]:
            items.append(
                {
                    "name": dep.metadata.name,
                    "namespace": dep.metadata.namespace,
                    "desired_replicas": dep.spec.replicas,
                    "ready_replicas": dep.status.ready_replicas or 0,
                    "available_replicas": dep.status.available_replicas or 0,
                    "conditions": [
                        {"type": c.type, "status": c.status, "message": c.message}
                        for c in (dep.status.conditions or [])
                    ],
                }
            )
        total = len(response.items)
        result = ToolResult(ok=True, items=items, error=None)
        if total > _MAX_ITEMS:
            result["error"] = f"showing {_MAX_ITEMS} of {total} deployments (unavailable first)"
        return result
    except Exception as e:
        return ToolResult(ok=False, items=[], error=str(e))


@tool
def get_pod(namespace: str, name: str) -> dict:
    """Get detailed information about a specific pod including container states and conditions.

    Args:
        namespace: Kubernetes namespace where the pod lives.
        name: Name of the pod.
    """
    try:
        v1 = client.CoreV1Api()
        pod = v1.read_namespaced_pod(name=name, namespace=namespace)

        item = {
            "name": pod.metadata.name,
            "namespace": pod.metadata.namespace,
            "phase": pod.status.phase,
            "node_name": pod.spec.node_name,
            "host_ip": pod.status.host_ip,
            "pod_ip": pod.status.pod_ip,
            "conditions": [
                {
                    "type": c.type,
                    "status": c.status,
                    "reason": c.reason,
                    "message": c.message,
                }
                for c in (pod.status.conditions or [])
            ],
            "container_statuses": [
                {
                    "name": cs.name,
                    "ready": cs.ready,
                    "restart_count": cs.restart_count,
                    "state": str(cs.state),
                    "last_state": str(cs.last_state),
                }
                for cs in (pod.status.container_statuses or [])
            ],
        }
        return ToolResult(ok=True, items=[item], error=None)
    except Exception as e:
        return ToolResult(ok=False, items=[], error=str(e))


@tool
def get_deployment(namespace: str, name: str) -> dict:
    """Get detailed information about a specific deployment including replica status and conditions.

    Args:
        namespace: Kubernetes namespace where the deployment lives.
        name: Name of the deployment.
    """
    try:
        apps_v1 = client.AppsV1Api()
        dep = apps_v1.read_namespaced_deployment(name=name, namespace=namespace)

        item = {
            "name": dep.metadata.name,
            "namespace": dep.metadata.namespace,
            "desired_replicas": dep.spec.replicas,
            "ready_replicas": dep.status.ready_replicas or 0,
            "available_replicas": dep.status.available_replicas or 0,
            "updated_replicas": dep.status.updated_replicas or 0,
            "selector": dep.spec.selector.match_labels,
            "conditions": [
                {
                    "type": c.type,
                    "status": c.status,
                    "message": c.message,
                    "reason": c.reason,
                }
                for c in (dep.status.conditions or [])
            ],
        }
        return ToolResult(ok=True, items=[item], error=None)
    except Exception as e:
        return ToolResult(ok=False, items=[], error=str(e))


@tool
def get_pod_logs(
    namespace: str,
    name: str,
    container: str | None = None,
    tail_lines: int = 100,
    previous: bool = False,
    all_containers: bool = False,
) -> dict:
    """Fetch logs from a pod's container(s).

    Args:
        namespace: Kubernetes namespace where the pod lives.
        name: Name of the pod.
        container: Container name. Required when the pod has multiple containers,
            unless all_containers=True. Ignored when all_containers=True.
        tail_lines: Number of log lines to fetch (default 100, capped at 200).
        previous: If True, fetch logs from the previous (crashed/terminated) container instance.
        all_containers: If True, fetch logs from every container in the pod.
    """
    try:
        v1 = client.CoreV1Api()
        pod = v1.read_namespaced_pod(name=name, namespace=namespace)
        container_names = [c.name for c in pod.spec.containers]
        if not container_names:
            return ToolResult(ok=False, items=[], error="Pod has no containers in spec.")
        capped = min(tail_lines, 200)

        def _fetch(cname: str) -> dict:
            try:
                logs = v1.read_namespaced_pod_log(
                    name=name,
                    namespace=namespace,
                    container=cname,
                    tail_lines=capped,
                    previous=previous,
                )
                return {
                    "container": cname,
                    "previous": previous,
                    "lines_returned": len(logs.splitlines()),
                    "logs": logs,
                }
            except Exception as e:
                return {
                    "container": cname,
                    "previous": previous,
                    "lines_returned": 0,
                    "logs": "",
                    "error": str(e),
                }

        if all_containers:
            items = [_fetch(cname) for cname in container_names]
            ok = any("error" not in item for item in items)
            return ToolResult(ok=ok, items=items, error=None)

        if len(container_names) > 1:
            if container is None:
                names_str = ", ".join(container_names)
                return ToolResult(
                    ok=False,
                    items=[],
                    error=f"Pod has multiple containers: [{names_str}]. Specify container=<name> or all_containers=True.",
                )
            if container not in container_names:
                names_str = ", ".join(container_names)
                return ToolResult(
                    ok=False,
                    items=[],
                    error=f"Container '{container}' not found. Valid containers: [{names_str}].",
                )
            target = container
        else:
            if container is not None and container != container_names[0]:
                return ToolResult(
                    ok=False,
                    items=[],
                    error=f"Container '{container}' not found. Valid containers: [{container_names[0]}].",
                )
            target = container_names[0]

        item = _fetch(target)
        if "error" in item:
            return ToolResult(ok=False, items=[], error=item["error"])
        return ToolResult(ok=True, items=[item], error=None)

    except Exception as e:
        return ToolResult(ok=False, items=[], error=str(e))
