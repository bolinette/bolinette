from collections.abc import Callable
from typing import Any

import pytest
from peritype import wrap_func, wrap_type

from bolinette.core import meta
from bolinette.web import delete, get, patch, post, put, route
from bolinette.web._endpoints import Endpoint, EndpointBucket, EndpointNode, EndpointTree, Route
from bolinette.web._endpoints._nodes import PatternEndpointNode, StaticEndpointNode
from bolinette.web._endpoints._routes import RouteProperties


class Ctrl:
    def handler(self) -> str:
        return "handled"


def _route(method: str, path: str) -> Route:
    return Route(path, method, wrap_type(Ctrl), wrap_func(Ctrl.handler))


def _bucket(func: Any) -> EndpointBucket[RouteProperties]:
    return meta.get(func, EndpointBucket.KEY)


def _static(
    path: str,
    endpoints: list[Route] | None = None,
    subnodes: list[EndpointNode[Route]] | None = None,
) -> StaticEndpointNode[Route]:
    return StaticEndpointNode(path, endpoints or [], subnodes or [])


def _pattern(
    name: str,
    pattern: str | None = None,
    endpoints: list[Route] | None = None,
    subnodes: list[EndpointNode[Route]] | None = None,
) -> PatternEndpointNode[Route]:
    return PatternEndpointNode(name, pattern, None, endpoints or [], subnodes or [])


def _tree(*routes: Route) -> EndpointTree[Route]:
    tree = EndpointTree[Route]()
    for item in routes:
        tree.add(item)
    return tree


def _methods(node: EndpointNode[Route] | None) -> list[str]:
    assert node is not None
    return [endpoint.method for endpoint in node.endpoints]


def _static_paths(nodes: list[EndpointNode[Route]]) -> list[str]:
    return sorted(node.path for node in nodes if isinstance(node, StaticEndpointNode))


class TestRouteDecorators:
    def test_route_fills_a_bucket(self) -> None:
        @route("GET", "items")
        def handler() -> None:
            pass

        bucket = _bucket(handler)

        assert [(p.method, p.path) for p in bucket] == [("GET", "items")]

    def test_the_decorated_function_is_returned_unchanged(self) -> None:
        def handler() -> None:
            pass

        assert route("GET", "items")(handler) is handler

    @pytest.mark.parametrize(
        ("decorator", "method"),
        [(get, "GET"), (post, "POST"), (put, "PUT"), (patch, "PATCH"), (delete, "DELETE")],
    )
    def test_shorthands_set_the_method(self, decorator: Callable[[str], Callable[[Any], Any]], method: str) -> None:
        def handler() -> None:
            pass

        decorator("items")(handler)

        assert [(p.method, p.path) for p in _bucket(handler)] == [(method, "items")]

    def test_stacked_decorators_share_one_bucket(self) -> None:
        @get("a")
        @post("b")
        @put("c")
        @patch("d")
        @delete("e")
        def handler() -> None:
            pass

        assert [(p.method, p.path) for p in _bucket(handler)] == [
            ("DELETE", "e"),
            ("PATCH", "d"),
            ("PUT", "c"),
            ("POST", "b"),
            ("GET", "a"),
        ]


class TestEndpointBucket:
    def test_add_and_index(self) -> None:
        bucket = EndpointBucket[RouteProperties]()
        props = RouteProperties("a", "GET")

        bucket.add(props)

        assert bucket[0] is props

    def test_iteration_follows_insertion_order(self) -> None:
        bucket = EndpointBucket[RouteProperties]()
        bucket.add(RouteProperties("a", "GET"))
        bucket.add(RouteProperties("b", "POST"))

        assert [p.path for p in bucket] == ["a", "b"]

    def test_buckets_do_not_share_their_endpoints(self) -> None:
        first = EndpointBucket[RouteProperties]()
        second = EndpointBucket[RouteProperties]()

        first.add(RouteProperties("a", "GET"))

        assert [p.path for p in first] == ["a"]
        assert [p.path for p in second] == []

    def test_get_from_meta_creates_and_stores_a_bucket(self) -> None:
        def handler() -> None:
            pass

        bucket = EndpointBucket.get_from_meta(handler)

        assert meta.get(handler, EndpointBucket.KEY) is bucket

    def test_get_from_meta_returns_the_existing_bucket(self) -> None:
        def handler() -> None:
            pass

        bucket = EndpointBucket.get_from_meta(handler)

        assert EndpointBucket.get_from_meta(handler) is bucket


class TestEndpoints:
    def test_endpoint_repr(self) -> None:
        assert repr(Endpoint("/items")) == "<Endpoint /items>"

    def test_route_keeps_its_fields(self) -> None:
        item = _route("GET", "/items")

        assert (item.path, item.method) == ("/items", "GET")
        assert item.controller == wrap_type(Ctrl)

    def test_route_calls_its_function(self) -> None:
        assert _route("GET", "/items")(Ctrl()) == "handled"

    def test_route_repr(self) -> None:
        item = _route("GET", "/items")

        assert repr(item) == f"<Route GET /items -> {item.func}>"


class TestNodeConstruction:
    def test_static_only_path(self) -> None:
        item = _route("GET", "/items")

        node = EndpointNode.from_path("/items", [item])

        assert isinstance(node, StaticEndpointNode)
        assert node.path == "/items"
        assert node.endpoints == [item]
        assert node.subnodes == []

    def test_path_with_a_parameter(self) -> None:
        item = _route("GET", "/items/{id}/tags")

        node = EndpointNode.from_path("/items/{id}/tags", [item])

        assert isinstance(node, StaticEndpointNode)
        assert (node.path, node.endpoints) == ("/items/", [])
        pattern = node.subnodes[0]
        assert isinstance(pattern, PatternEndpointNode)
        assert (pattern.param_name, pattern.norm_pattern, pattern.endpoints) == ("id", "[^/]+", [])
        last = pattern.subnodes[0]
        assert isinstance(last, StaticEndpointNode)
        assert (last.path, last.endpoints) == ("/tags", [item])

    def test_path_ending_on_a_parameter(self) -> None:
        item = _route("GET", r"/items/{id:\d+}")

        node = EndpointNode.from_path(r"/items/{id:\d+}", [item])

        pattern = node.subnodes[0]
        assert isinstance(pattern, PatternEndpointNode)
        assert (pattern.pattern, pattern.norm_pattern) == (r"\d+", r"\d+")
        assert pattern.endpoints == [item]
        assert pattern.subnodes == []

    def test_path_starting_on_a_parameter_keeps_an_empty_static_root(self) -> None:
        node = EndpointNode.from_path("{id}/tags", list[Route]())

        assert isinstance(node, StaticEndpointNode)
        assert node.path == ""
        assert isinstance(node.subnodes[0], PatternEndpointNode)

    def test_two_parameters_chain_static_nodes(self) -> None:
        node = EndpointNode.from_path("/a/{x}/b/{y}/c", list[Route]())

        first = node.subnodes[0]
        assert isinstance(first, PatternEndpointNode)
        middle = first.subnodes[0]
        assert isinstance(middle, StaticEndpointNode)
        assert middle.path == "/b/"
        second = middle.subnodes[0]
        assert isinstance(second, PatternEndpointNode)
        assert second.param_name == "y"
        assert _static_paths(second.subnodes) == ["/c"]

    def test_empty_path_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="Empty path"):
            EndpointNode.from_path("", list[Route]())

    def test_the_base_node_is_abstract(self) -> None:
        with pytest.raises(TypeError, match="abstract"):
            EndpointNode[Route]([], [])  # pyright: ignore[reportAbstractUsage]

    def test_set_endpoints(self) -> None:
        node = _static("/a")
        endpoints = [_route("GET", "/a")]

        node.set_endpoints(endpoints)

        assert node.endpoints is endpoints

    def test_add_subnode(self) -> None:
        node = _static("/a")
        subnode = _static("b")

        node.add_subnode(subnode)

        assert node.subnodes == [subnode]

    def test_reprs(self) -> None:
        static = _static("/a", [_route("GET", "/a")], [_static("b")])
        pattern = _pattern("id")

        assert repr(static) == "<EndpointNode /a 1 routes, 1 subnodes>"
        assert repr(pattern) == "<EndpointNode id:[^/]+ 0 routes, 0 subnodes>"


class TestNodeMatch:
    def test_a_static_node_returns_the_length_of_its_prefix(self) -> None:
        assert _static("/items").match("/items/42", {}) == len("/items")

    def test_a_static_node_that_does_not_match_returns_zero(self) -> None:
        assert _static("/items").match("/other", {}) == 0

    def test_a_pattern_node_captures_its_parameter(self) -> None:
        params: dict[str, str] = {}

        length = _pattern("id").match("42/tags", params)

        assert length == len("42")
        assert params == {"id": "42"}

    def test_a_pattern_that_does_not_match_returns_zero(self) -> None:
        params: dict[str, str] = {}

        assert _pattern("id", r"\d+").match("abc", params) == 0
        assert params == {}

    def test_an_explicit_normalised_pattern_wins(self) -> None:
        node = PatternEndpointNode[Route]("id", r"\d+", r"\w+", [], [])

        assert (node.pattern, node.norm_pattern) == (r"\d+", r"\w+")
        assert node.match("abc", {}) == len("abc")


class TestNodeMerge:
    def test_same_static_path_concatenates_endpoints(self) -> None:
        merged = EndpointNode.merge(
            _static("/a", [_route("GET", "/a")]),
            _static("/a", [_route("POST", "/a")]),
        )

        assert isinstance(merged, StaticEndpointNode)
        assert merged.path == "/a"
        assert _methods(merged) == ["GET", "POST"]

    def test_same_static_path_merges_subnodes(self) -> None:
        merged = EndpointNode.merge(
            _static("/a", subnodes=[_static("b")]),
            _static("/a", subnodes=[_static("c")]),
        )

        assert _static_paths(merged.subnodes) == ["b", "c"]

    def test_first_path_is_a_prefix(self) -> None:
        merged = EndpointNode.merge(
            _static("/a", [_route("GET", "/a")]),
            _static("/ab", [_route("POST", "/ab")]),
        )

        assert isinstance(merged, StaticEndpointNode)
        assert merged.path == "/a"
        assert _methods(merged) == ["GET"]
        assert _static_paths(merged.subnodes) == ["b"]
        assert _methods(merged.subnodes[0]) == ["POST"]

    def test_second_path_is_a_prefix(self) -> None:
        merged = EndpointNode.merge(
            _static("/ab", [_route("POST", "/ab")]),
            _static("/a", [_route("GET", "/a")]),
        )

        assert isinstance(merged, StaticEndpointNode)
        assert merged.path == "/a"
        assert _methods(merged) == ["GET"]
        assert _static_paths(merged.subnodes) == ["b"]
        assert _methods(merged.subnodes[0]) == ["POST"]

    def test_common_prefix_splits_both(self) -> None:
        merged = EndpointNode.merge(
            _static("/ab", [_route("GET", "/ab")]),
            _static("/ac", [_route("POST", "/ac")]),
        )

        assert isinstance(merged, StaticEndpointNode)
        assert merged.path == "/a"
        assert merged.endpoints == []
        assert _static_paths(merged.subnodes) == ["b", "c"]
        assert [_methods(node) for node in merged.subnodes] == [["GET"], ["POST"]]

    def test_paths_without_a_common_prefix_hang_under_an_empty_node(self) -> None:
        merged = EndpointNode.merge(_static("a"), _static("b"))

        assert isinstance(merged, StaticEndpointNode)
        assert merged.path == ""
        assert _static_paths(merged.subnodes) == ["a", "b"]

    def test_equal_patterns_concatenate_endpoints(self) -> None:
        merged = EndpointNode.merge(
            _pattern("id", endpoints=[_route("GET", "/{id}")]),
            _pattern("id", endpoints=[_route("POST", "/{id}")]),
        )

        assert isinstance(merged, PatternEndpointNode)
        assert (merged.param_name, merged.norm_pattern) == ("id", "[^/]+")
        assert _methods(merged) == ["GET", "POST"]

    def test_equal_patterns_merge_subnodes(self) -> None:
        merged = EndpointNode.merge(
            _pattern("id", subnodes=[_static("/b")]),
            _pattern("id", subnodes=[_static("/c")]),
        )

        assert _static_paths(merged.subnodes) == ["/"]
        assert _static_paths(merged.subnodes[0].subnodes) == ["b", "c"]

    def test_different_patterns_are_rejected(self) -> None:
        with pytest.raises(ValueError, match="Cannot merge different pattern"):
            EndpointNode.merge(_pattern("id", r"\d+"), _pattern("name", r"\w+"))

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            (("id", r"\d+"), ("id", r"\w+")),
            (("id", None), ("name", None)),
        ],
        ids=["pattern differs", "name differs"],
    )
    def test_patterns_differing_in_one_attribute_are_rejected(
        self,
        first: tuple[str, str | None],
        second: tuple[str, str | None],
    ) -> None:
        with pytest.raises(ValueError, match="Cannot merge different pattern"):
            EndpointNode.merge(_pattern(*first), _pattern(*second))

    def test_mixing_static_and_pattern_is_rejected(self) -> None:
        with pytest.raises(TypeError, match="Cannot merge pattern path nodes"):
            EndpointNode.merge(_static("/a"), _pattern("id"))
        with pytest.raises(TypeError, match="Cannot merge pattern path nodes"):
            EndpointNode.merge(_pattern("id"), _static("/a"))


class TestMergeSubnodes:
    def test_unrelated_nodes_are_kept(self) -> None:
        merged = EndpointNode.merge_subnodes([_static("a"), _static("b"), _pattern("id"), _pattern("name", r"\w+")])

        assert len(merged) == 4

    def test_static_nodes_sharing_a_prefix_are_folded(self) -> None:
        merged = EndpointNode.merge_subnodes([_static("abc"), _static("xyz"), _static("abd")])

        assert _static_paths(merged) == ["ab", "xyz"]
        assert _static_paths(merged[0].subnodes) == ["c", "d"]

    def test_equal_pattern_nodes_are_folded(self) -> None:
        merged = EndpointNode.merge_subnodes(
            [
                _pattern("id", endpoints=[_route("GET", "/{id}")]),
                _pattern("id", endpoints=[_route("POST", "/{id}")]),
            ]
        )

        assert len(merged) == 1
        assert sorted(_methods(merged[0])) == ["GET", "POST"]

    def test_static_nodes_come_before_pattern_nodes(self) -> None:
        merged = EndpointNode.merge_subnodes([_pattern("id"), _static("a"), _pattern("name", r"\w+"), _static("b")])

        assert [type(node) for node in merged] == [
            StaticEndpointNode,
            StaticEndpointNode,
            PatternEndpointNode,
            PatternEndpointNode,
        ]
        assert _static_paths(merged) == ["a", "b"]

    def test_static_and_pattern_nodes_ignore_each_other(self) -> None:
        assert len(EndpointNode.merge_subnodes([_pattern("id"), _static("a")])) == 2
        assert len(EndpointNode.merge_subnodes([_static("a"), _pattern("id")])) == 2


class TestEndpointTree:
    def test_an_empty_tree_finds_nothing(self) -> None:
        tree = EndpointTree[Route]()

        assert tree.root_node is None
        assert tree.get_node("/items", {}) is None

    def test_the_first_route_becomes_the_root(self) -> None:
        item = _route("GET", "/items")

        tree = _tree(item)

        assert isinstance(tree.root_node, StaticEndpointNode)
        assert tree.root_node.endpoints == [item]

    def test_static_lookup(self) -> None:
        item = _route("GET", "/items/all")

        node = _tree(item).get_node("/items/all", {})

        assert node is not None
        assert node.endpoints == [item]

    def test_lookup_fills_path_params(self) -> None:
        item = _route("GET", r"/items/{id:\d+}/tags/{tag}")
        path_params: dict[str, str] = {}

        node = _tree(item).get_node("/items/42/tags/new", path_params)

        assert node is not None
        assert node.endpoints == [item]
        assert path_params == {"id": "42", "tag": "new"}

    def test_lookup_walks_several_branches(self) -> None:
        target = _route("GET", "/items/any")
        tree = _tree(_route("GET", "/items/all"), target, _route("GET", "/other"))

        node = tree.get_node("/items/any", {})

        assert node is not None
        assert node.endpoints == [target]

    def test_methods_of_one_static_path_share_a_node(self) -> None:
        tree = _tree(_route("GET", "/items"), _route("POST", "/items"))

        assert sorted(_methods(tree.get_node("/items", {}))) == ["GET", "POST"]

    def test_methods_of_one_parameter_path_share_a_node(self) -> None:
        tree = _tree(_route("GET", "/items/{id}"), _route("PUT", "/items/{id}"))

        assert sorted(_methods(tree.get_node("/items/42", {}))) == ["GET", "PUT"]

    def test_equivalent_patterns_share_a_node(self) -> None:
        tree = _tree(_route("GET", "/items/{id}"), _route("POST", "/items/{id:[^/]+}"))

        assert sorted(_methods(tree.get_node("/items/42", {}))) == ["GET", "POST"]

    def test_different_patterns_keep_their_own_node(self) -> None:
        tree = _tree(_route("GET", r"/items/{id:\d+}"), _route("POST", "/items/{name:[a-z]+}"))

        assert _methods(tree.get_node("/items/42", {})) == ["GET"]
        assert _methods(tree.get_node("/items/abc", {})) == ["POST"]

    def test_an_unknown_path_finds_nothing(self) -> None:
        assert _tree(_route("GET", "/items")).get_node("/nope", {}) is None

    def test_a_partial_match_finds_nothing(self) -> None:
        assert _tree(_route("GET", "/items/all")).get_node("/items", {}) is None

    def test_a_path_that_no_subnode_matches_finds_nothing(self) -> None:
        tree = _tree(_route("GET", "/a/b"), _route("GET", "/a/c"))

        assert tree.get_node("/a/d", {}) is None

    def test_a_path_longer_than_every_route_finds_nothing(self) -> None:
        assert _tree(_route("GET", "/items")).get_node("/items/42", {}) is None

    def test_an_empty_request_path_finds_nothing(self) -> None:
        assert _tree(_route("GET", "/items")).get_node("", {}) is None

    def test_a_split_node_without_endpoint_finds_nothing(self) -> None:
        tree = _tree(_route("GET", "/ab"), _route("GET", "/ac"))

        assert tree.get_node("/a", {}) is None

    @pytest.mark.parametrize("order", [("/items/{id}", "/items/all"), ("/items/all", "/items/{id}")])
    def test_a_static_segment_wins_over_a_parameter(self, order: tuple[str, str]) -> None:
        tree = _tree(*(_route("GET", path) for path in order))
        path_params: dict[str, str] = {}

        node = tree.get_node("/items/all", path_params)

        assert node is not None
        assert [e.path for e in node.endpoints] == ["/items/all"]
        assert path_params == {}

    def test_a_parameter_still_matches_next_to_a_static_segment(self) -> None:
        tree = _tree(_route("GET", "/items/all"), _route("GET", "/items/{id}"))
        path_params: dict[str, str] = {}

        node = tree.get_node("/items/42", path_params)

        assert node is not None
        assert [e.path for e in node.endpoints] == ["/items/{id}"]
        assert path_params == {"id": "42"}

    def test_a_static_branch_without_endpoint_falls_back_on_the_parameter(self) -> None:
        tree = _tree(_route("GET", "/items/{id}"), _route("GET", "/items/all/x"))
        path_params: dict[str, str] = {}

        node = tree.get_node("/items/all", path_params)

        assert node is not None
        assert [e.path for e in node.endpoints] == ["/items/{id}"]
        assert path_params == {"id": "all"}

    def test_only_the_matched_branch_fills_path_params(self) -> None:
        tree = _tree(_route("GET", "/items/{id}/a"), _route("GET", "/items/{name}/b"))
        path_params: dict[str, str] = {}

        node = tree.get_node("/items/42/b", path_params)

        assert node is not None
        assert [e.path for e in node.endpoints] == ["/items/{name}/b"]
        assert path_params == {"name": "42"}

    def test_a_failed_lookup_leaves_path_params_untouched(self) -> None:
        tree = _tree(_route("GET", "/items/{id}/a"))
        path_params = {"kept": "yes"}

        assert tree.get_node("/items/42/b", path_params) is None
        assert path_params == {"kept": "yes"}

    def test_found_path_params_are_added_to_the_given_ones(self) -> None:
        tree = _tree(_route("GET", "/items/{id}"))
        path_params = {"kept": "yes"}

        tree.get_node("/items/42", path_params)

        assert path_params == {"kept": "yes", "id": "42"}
