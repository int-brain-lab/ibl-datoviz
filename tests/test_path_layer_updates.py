"""Retained path mutations keep batched handles and recover partial collection writes."""

from types import SimpleNamespace

import numpy as np
import pytest

from ibl_datoviz import Paths
from tests.test_layer_attributes import registry as attribute_registry
from tests.test_owned_layers import FRAME

registry = attribute_registry
HIGHLIGHT = (255, 70, 180, 255)


def add_paths(layers):
    return layers.add_paths(
        Paths(
            ('first', 'missing', 'last'),
            (np.ones((2, 3)), np.full((2, 3), np.nan), np.full((3, 3), 2.0)),
            FRAME,
            {},
        )
    )


def drawn(route, native):
    """Per-trajectory (positions, color, width) decoded from the route's native subpaths."""
    result = []
    for visual in route._visual._native_visuals():
        state = native.visuals[visual]
        offsets = np.concatenate(([0], np.cumsum(state['subpaths'], dtype=np.int64)))
        for start, stop in zip(offsets[:-1], offsets[1:], strict=True):
            colors, widths = state['color'][start:stop], state['stroke_width_px'][start:stop]
            assert np.all(colors == colors[0]) and np.all(widths == widths[0])
            result.append(
                (
                    state['position'][start:stop],
                    tuple(int(c) for c in colors[0]),
                    float(widths[0]),
                )
            )
    return result


def snapshots(route, native):
    return {
        visual: {
            name: values.copy()
            for name, values in native.visuals[visual].items()
            if isinstance(values, np.ndarray)
        }
        for visual in route._visual._native_visuals()
    }


def assert_native_equal(native, expected):
    for visual, values in expected.items():
        for name, value in values.items():
            np.testing.assert_array_equal(native.visuals[visual][name], value)


def test_color_width_and_selection_preserve_path_handles_gaps_visibility_and_queries(registry):
    layers, native, transforms, _guards = registry
    registered, unregistered = [], []
    layers.viewer.picking = SimpleNamespace(
        register=lambda *args: registered.append(args),
        unregister=lambda *args: unregistered.append(args),
        invalidate=lambda: None,
    )
    native.dvz_path_set_endpoint_gaps = lambda *_args: 0
    route = add_paths(layers)
    route.set_endpoint_gaps_px(4, 6)
    route.set_visible(False)
    component = route._visual
    visuals = component._native_visuals()
    assert component.ids == (1, 3) and len(visuals) == 1
    allocations = native.calls['create_visual']
    destructions = native.calls['destroy_visual']
    batches = native.calls['batch']
    registrations = len(registered), len(unregistered)
    transformed = len(transforms)
    native.arm_attributes()
    route.set_color('#112233')
    route.set_width_px(9)
    layers.update_selection((route.refs[1], route.refs[2]))
    # Hidden trajectories keep authored style without writing to the hidden native batch.
    assert not native.attribute_writes
    route.set_visible(True)
    assert route._visual is component and component._native_visuals() == visuals
    for key in component.ids:
        assert component.get_endpoint_gaps_px(key) == (4, 6) and component.is_visible(key)
        assert component.get_data(key).width_px == 9
    np.testing.assert_array_equal(component.get_data(1).color, (17, 34, 51, 255))
    np.testing.assert_array_equal(component.get_data(3).color, HIGHLIGHT)
    assert [item[1:] for item in drawn(route, native)] == [
        ((17, 34, 51, 255), 9.0),
        (HIGHLIGHT, 9.0),
    ]
    assert native.calls['create_visual'] == allocations
    assert native.calls['destroy_visual'] == destructions
    assert native.calls['batch'] == batches
    assert (len(registered), len(unregistered)) == registrations
    assert len(transforms) == transformed and 'position' not in native.attribute_writes
    layers.update_selection(())
    for key in component.ids:
        np.testing.assert_array_equal(component.get_data(key).color, (17, 34, 51, 255))
    native.arm_attributes()
    layers.update_selection((route.refs[1],))
    layers.update_selection(())
    assert not native.attribute_writes


@pytest.mark.parametrize('missing_row', [0, 1, 2])
def test_compact_colors_follow_original_path_keys_with_missing_rows(registry, missing_row):
    layers, native, _transforms, _guards = registry
    positions = [np.full((2, 3), row + 1.0) for row in range(3)]
    positions[missing_row][:] = np.nan
    route = layers.add_paths(Paths(('a', 'b', 'c'), tuple(positions), FRAME, {}))
    positioned = [row for row in range(3) if row != missing_row]
    assert route._visual.ids == tuple(row + 1 for row in positioned)
    assert len(route.refs) == 3 and route.refs[missing_row].original_id == 'abc'[missing_row]
    route.set_color('#123456')
    layers.update_selection((route.refs[positioned[-1]], route.refs[missing_row]))
    rendered = drawn(route, native)
    assert len(rendered) == 2
    for row, (xyz, color, _width) in zip(positioned, rendered, strict=True):
        np.testing.assert_allclose(xyz, np.full((2, 3), (row + 1.0) * 0.1), rtol=1e-6)
        assert color == (HIGHLIGHT if row == positioned[-1] else (18, 52, 86, 255))


@pytest.mark.parametrize('attribute', ['color', 'stroke_width_px'])
def test_failed_path_attribute_write_restores_the_batch(registry, attribute):
    layers, native, _transforms, _guards = registry
    route = add_paths(layers)
    component, colors, size = route._visual, route._colors, route._size
    before = snapshots(route, native)
    native.arm_attributes(**{attribute: (1,)})
    with pytest.raises(RuntimeError, match='insertion'):
        route.set_color('#123456') if attribute == 'color' else route.set_width_px(12)
    assert route._visual is component and route._colors is colors and route._size == size
    assert not layers.viewer.closed
    assert_native_equal(native, before)


@pytest.mark.parametrize('attribute', ['color', 'stroke_width_px'])
def test_failed_path_restoration_closes_owner(registry, attribute):
    layers, native, _transforms, _guards = registry
    route = add_paths(layers)
    native.arm_attributes(**{attribute: (1, 2)})
    with pytest.raises(RuntimeError, match='path attributes rollback failed; owner closed'):
        route.set_color('#123456') if attribute == 'color' else route.set_width_px(12)
    assert route._closed and route._visual._closed and layers.viewer.closed
    assert not native.visuals
