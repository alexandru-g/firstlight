import pytest

from firstlight.dag import CycleError, ancestors, descendants, find_cycle, topo_order


def test_topo_order_respects_dependencies_and_declaration_order():
    deps = {
        "containers": ["mount"],
        "unlock": [],
        "mount": ["unlock"],
        "net": [],
    }
    order = topo_order(deps)
    assert order.index("unlock") < order.index("mount") < order.index("containers")
    # ready nodes are taken in declaration order: unlock before net, net before mount? no:
    # after 'unlock' is done, 'containers' isn't ready, 'mount' (declared before 'net') is.
    assert order == ["unlock", "mount", "containers", "net"]


def test_topo_order_independent_jobs_keep_config_order():
    assert topo_order({"c": [], "a": [], "b": []}) == ["c", "a", "b"]


def test_topo_order_diamond():
    deps = {"a": [], "b": ["a"], "c": ["a"], "d": ["b", "c"]}
    assert topo_order(deps) == ["a", "b", "c", "d"]


def test_cycle_detected_with_path():
    deps = {"a": ["c"], "b": ["a"], "c": ["b"], "d": []}
    with pytest.raises(CycleError) as exc:
        topo_order(deps)
    cycle = exc.value.cycle
    assert cycle[0] == cycle[-1]
    assert set(cycle) == {"a", "b", "c"}
    assert "->" in str(exc.value)


def test_self_cycle():
    assert find_cycle({"a": ["a"]}) == ["a", "a"]


def test_no_cycle():
    assert find_cycle({"a": [], "b": ["a"]}) is None


def test_unknown_dependency():
    with pytest.raises(KeyError):
        topo_order({"a": ["missing"]})


def test_ancestors_and_descendants():
    deps = {"a": [], "b": ["a"], "c": ["b"], "x": []}
    assert ancestors(deps, "c") == {"a", "b"}
    assert descendants(deps, "a") == {"b", "c"}
    assert descendants(deps, "x") == set()
