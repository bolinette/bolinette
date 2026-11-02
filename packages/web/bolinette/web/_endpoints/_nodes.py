import re
from abc import ABC, abstractmethod
from typing import override

from bolinette.web._endpoints._objects import Endpoint


def _common_prefix(a: str, b: str) -> str:
    length = 0
    for char_a, char_b in zip(a, b, strict=False):
        if char_a != char_b:
            break
        length += 1
    return a[:length]


class EndpointNode[T: Endpoint](ABC):
    _PATH_PARAM_REGEX = re.compile(r"\{([^}:]+)(?:\:([^}]+))?\}")

    def __init__(
        self,
        endpoints: list[T],
        subnodes: "list[EndpointNode[T]]",
    ) -> None:
        self.endpoints = endpoints
        self.subnodes = subnodes

    @abstractmethod
    def match(self, path: str, path_params: dict[str, str]) -> int: ...

    def set_endpoints(self, endpoints: list[T], /) -> None:
        self.endpoints = endpoints

    def add_subnode(self, node: "EndpointNode[T]", /) -> None:
        self.subnodes.append(node)

    @staticmethod
    def from_path[R: Endpoint](origin: str, endpoints: list[R]) -> "EndpointNode[R]":
        first_node: EndpointNode[R] | None = None
        last_node: EndpointNode[R] | None = None
        last_index = 0
        for match in EndpointNode._PATH_PARAM_REGEX.finditer(origin):
            pattern_node = PatternEndpointNode[R](match.group(1), match.group(2), None, [], [])
            static_node = StaticEndpointNode(origin[last_index : match.start()], [], [pattern_node])
            if last_node is not None:
                last_node.add_subnode(static_node)
            if first_node is None:
                first_node = static_node
            last_node = pattern_node
            last_index = match.end()
        if last_index < len(origin):
            static_node = StaticEndpointNode(origin[last_index:], endpoints, [])
            if last_node is not None:
                last_node.add_subnode(static_node)
            if first_node is None:
                first_node = static_node
        elif last_node is not None:
            last_node.endpoints = endpoints
        if first_node is None:
            raise ValueError("Empty path")
        return first_node

    @staticmethod
    def merge[R: Endpoint](n1: "EndpointNode[R]", n2: "EndpointNode[R]") -> "EndpointNode[R]":
        if isinstance(n1, PatternEndpointNode) and isinstance(n2, PatternEndpointNode):
            if n1.param_name != n2.param_name or n1.norm_pattern != n2.norm_pattern:
                raise ValueError("Cannot merge different pattern")
            return PatternEndpointNode(
                n1.param_name,
                n1.pattern,
                n1.norm_pattern,
                [*n1.endpoints, *n2.endpoints],
                EndpointNode.merge_subnodes([*n1.subnodes, *n2.subnodes]),
            )

        if not isinstance(n1, StaticEndpointNode) or not isinstance(n2, StaticEndpointNode):
            raise TypeError("Cannot merge pattern path nodes")
        if n1.path == n2.path:
            return StaticEndpointNode(
                n1.path,
                [*n1.endpoints, *n2.endpoints],
                EndpointNode.merge_subnodes([*n1.subnodes, *n2.subnodes]),
            )
        common_path = _common_prefix(n1.path, n2.path)
        if common_path == n1.path:
            return StaticEndpointNode(
                common_path,
                n1.endpoints,
                EndpointNode.merge_subnodes(
                    [
                        *n1.subnodes,
                        StaticEndpointNode(n2.path[len(common_path) :], n2.endpoints, n2.subnodes),
                    ]
                ),
            )
        if common_path == n2.path:
            return StaticEndpointNode(
                common_path,
                n2.endpoints,
                EndpointNode.merge_subnodes(
                    [
                        StaticEndpointNode(n1.path[len(common_path) :], n1.endpoints, n1.subnodes),
                        *n2.subnodes,
                    ]
                ),
            )
        return StaticEndpointNode(
            common_path,
            [],
            [
                StaticEndpointNode(n1.path[len(common_path) :], n1.endpoints, n1.subnodes),
                StaticEndpointNode(n2.path[len(common_path) :], n2.endpoints, n2.subnodes),
            ],
        )

    @staticmethod
    def merge_subnodes[R: Endpoint](nodes: "list[EndpointNode[R]]") -> "list[EndpointNode[R]]":
        merged_nodes: list[EndpointNode[R]] = []
        for node in nodes:
            closest_match: tuple[str, int, EndpointNode[R]] | None = None
            if isinstance(node, StaticEndpointNode):
                for node_index, merged_node in enumerate(merged_nodes):
                    if not isinstance(merged_node, StaticEndpointNode):
                        continue
                    common_path = _common_prefix(node.path, merged_node.path)
                    if not len(common_path):
                        continue
                    if closest_match is None or len(common_path) > len(closest_match[0]):
                        closest_match = (common_path, node_index, merged_node)
            elif isinstance(node, PatternEndpointNode):
                for node_index, merged_node in enumerate(merged_nodes):
                    if not isinstance(merged_node, PatternEndpointNode):
                        continue
                    if node.param_name == merged_node.param_name and node.norm_pattern == merged_node.norm_pattern:
                        closest_match = ("", node_index, merged_node)
            if closest_match is None:
                merged_nodes.append(node)
            else:
                merged_nodes[closest_match[1]] = EndpointNode.merge(node, closest_match[2])
        return sorted(merged_nodes, key=lambda node: isinstance(node, PatternEndpointNode))


class StaticEndpointNode[T: Endpoint](EndpointNode[T]):
    def __init__(
        self,
        path: str,
        endpoints: list[T],
        subnodes: list[EndpointNode[T]],
    ) -> None:
        super().__init__(endpoints, subnodes)
        self.path = path

    @override
    def match(self, path: str, path_params: dict[str, str]) -> int:
        if path.startswith(self.path):
            return len(self.path)
        return 0

    @override
    def __repr__(self) -> str:
        return f"<EndpointNode {self.path} {len(self.endpoints)} routes, {len(self.subnodes)} subnodes>"


class PatternEndpointNode[T: Endpoint](EndpointNode[T]):
    def __init__(
        self,
        param_name: str,
        pattern: str | None,
        norm_pattern: str | None,
        endpoints: list[T],
        subnodes: list[EndpointNode[T]],
    ) -> None:
        super().__init__(endpoints, subnodes)
        self.param_name = param_name
        self.pattern = pattern
        if norm_pattern is not None:
            self.norm_pattern = norm_pattern
        else:
            self.norm_pattern = pattern or "[^/]+"
        self.regex = re.compile(f"({self.norm_pattern})")

    @override
    def match(self, path: str, path_params: dict[str, str]) -> int:
        if match := self.regex.match(path):
            group = match.group(1)
            path_params[self.param_name] = group
            return len(group)
        return 0

    @override
    def __repr__(self) -> str:
        return (
            f"<EndpointNode {self.param_name}:{self.norm_pattern} "
            f"{len(self.endpoints)} routes, {len(self.subnodes)} subnodes>"
        )
