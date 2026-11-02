from bolinette.web._endpoints._nodes import EndpointNode
from bolinette.web._endpoints._objects import Endpoint


class EndpointTree[T: Endpoint]:
    def __init__(self) -> None:
        self.root_node: EndpointNode[T] | None = None

    def add(self, route: T, /) -> None:
        new_node = EndpointNode.from_path(route.path, [route])
        if self.root_node is None:
            self.root_node = new_node
        else:
            self.root_node = EndpointNode.merge(self.root_node, new_node)

    def get_node(self, path: str, path_params: dict[str, str]) -> EndpointNode[T] | None:
        def find_node(
            req_path: str,
            node: EndpointNode[T],
            params: dict[str, str],
        ) -> tuple[EndpointNode[T], dict[str, str]] | None:
            if not len(req_path):
                return None
            branch_params = {**params}
            length = node.match(req_path, branch_params)
            if length <= 0:
                return None
            if length == len(req_path):
                return (node, branch_params) if node.endpoints else None
            for subnode in node.subnodes:
                found = find_node(req_path[length:], subnode, branch_params)
                if found is not None:
                    return found
            return None

        if self.root_node is None:
            return None
        found = find_node(path, self.root_node, {})
        if found is None:
            return None
        node, params = found
        path_params.update(params)
        return node
