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
        def find_node(req_path: str, res_node: EndpointNode[T] | None) -> EndpointNode[T] | None:
            if not res_node or not len(req_path):
                return None
            length = res_node.match(req_path, path_params)
            if length <= 0:
                return None
            if length == len(req_path):
                return res_node
            req_path = req_path[length:]
            for subnode in res_node.subnodes:
                res = find_node(req_path, subnode)
                if res is not None:
                    return res
            return None

        return find_node(path, self.root_node)
