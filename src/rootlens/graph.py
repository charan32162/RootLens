"""Service dependency graph. An edge (a -> b) means 'a depends on b'."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable

from rootlens.errors import NotFoundError


class DependencyGraph:
    def __init__(self, edges: Iterable[tuple[str, str]] = (), nodes: Iterable[str] = ()) -> None:
        self._deps: dict[str, set[str]] = {}
        self._rdeps: dict[str, set[str]] = {}
        for n in nodes:
            self.add_service(n)
        for a, b in edges:
            self.add_dependency(a, b)

    def add_service(self, name: str) -> None:
        self._deps.setdefault(name, set())
        self._rdeps.setdefault(name, set())

    def add_dependency(self, service: str, depends_on: str) -> None:
        if service == depends_on:
            raise ValueError("a service cannot depend on itself")
        self.add_service(service)
        self.add_service(depends_on)
        self._deps[service].add(depends_on)
        self._rdeps[depends_on].add(service)

    def services(self) -> list[str]:
        return sorted(self._deps)

    def has(self, service: str) -> bool:
        return service in self._deps

    def direct_dependencies(self, service: str) -> set[str]:
        self._require(service)
        return set(self._deps[service])

    def dependencies(self, service: str) -> set[str]:
        """Everything `service` needs (transitively)."""
        return self._walk(service, self._deps)

    def dependents(self, service: str) -> set[str]:
        """Everything that (transitively) breaks or degrades if `service` is unhealthy."""
        return self._walk(service, self._rdeps)

    def _walk(self, start: str, adj: dict[str, set[str]]) -> set[str]:
        self._require(start)
        seen: set[str] = set()
        queue = deque([start])
        while queue:
            for nxt in adj[queue.popleft()]:
                if nxt not in seen and nxt != start:
                    seen.add(nxt)
                    queue.append(nxt)
        return seen

    def distance(self, a: str, b: str) -> int | None:
        """Undirected hop distance, or None if unconnected / unknown."""
        if a not in self._deps or b not in self._deps:
            return None
        if a == b:
            return 0
        seen = {a}
        queue = deque([(a, 0)])
        while queue:
            node, d = queue.popleft()
            for nxt in self._deps[node] | self._rdeps[node]:
                if nxt == b:
                    return d + 1
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append((nxt, d + 1))
        return None

    def affinity(self, a: str, b: str) -> float:
        """0..1 relatedness used by the correlation engine (closer in the graph = higher)."""
        d = self.distance(a, b)
        return {0: 1.0, 1: 0.9, 2: 0.7, 3: 0.5}.get(d if d is not None else -1, 0.0)

    def _require(self, service: str) -> None:
        if service not in self._deps:
            raise NotFoundError("unknown service", service=service)


def default_topology() -> DependencyGraph:
    return DependencyGraph(edges=[
        ("frontend", "api-gateway"),
        ("api-gateway", "payment-api"),
        ("api-gateway", "auth-service"),
        ("payment-api", "postgres"),
        ("payment-api", "redis"),
        ("auth-service", "postgres"),
        ("notification-worker", "redis"),
    ])
