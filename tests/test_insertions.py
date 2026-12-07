"""Batched insertion paths checked through the trajectories a stateful native fake would draw."""

from collections import Counter

import numpy as np
import pytest

from ibl_datoviz.insertions import InsertionCollectionVisual, InsertionTrajectory


class FakeDatoviz:
    DVZ_ALPHA_OPAQUE = 0
    DVZ_SEGMENT_CAP_ROUND = 1
    DVZ_PATH_JOIN_ROUND = 2

    def __init__(self, slot_budget=256):
        self.visuals = {}
        self.calls = []
        self.next_handle = 1
        self.failures = Counter()
        # Like Datoviz scenes: a destroyed visual never returns its slot.
        self.slot_budget = slot_budget
        self.destroyed = []

    def fail(self, operation, times=1):
        self.failures[operation] = times

    def _status(self, operation):
        self.calls.append((operation,))
        if self.failures[operation]:
            self.failures[operation] -= 1
            return -1
        return 0

    def count(self, operation):
        return sum(call[0] == operation for call in self.calls)

    def dvz_path(self, scene, flags):
        self.calls.append(('path', scene, flags))
        if self.failures['path']:
            self.failures['path'] -= 1
            return None
        if self.next_handle > self.slot_budget:
            return None
        handle = self.next_handle
        self.next_handle += 1
        self.visuals[handle] = {'visible': True, 'attached': False, 'gaps': (0.0, 0.0)}
        return handle

    def dvz_path_set_caps(self, visual, first, last):
        self.visuals[visual]['caps'] = (first, last)
        return self._status('caps')

    def dvz_visual_set_alpha_mode(self, visual, mode):
        self.visuals[visual]['alpha_mode'] = mode
        return self._status('alpha')

    def dvz_visual_set_depth_test(self, visual, enabled):
        self.visuals[visual]['depth_test'] = enabled
        return self._status('depth')

    def dvz_path_set_join(self, visual, join, miter):
        self.visuals[visual]['join'] = join
        return self._status('join')

    def dvz_visual_set_data_many(self, visual, attributes):
        # Simulate an upload that mutates before it reports failure.
        self.visuals[visual].update(
            {name: np.array(array, copy=True) for name, array in attributes.items()}
        )
        return self._status('upload')

    def dvz_path_set_subpaths(self, visual, count, lengths):
        lengths = np.array(lengths, dtype=np.uint32, copy=True)
        assert len(lengths) == count and np.all(lengths >= 2)
        self.visuals[visual]['subpaths'] = lengths
        return self._status('subpaths')

    def dvz_visual_set_data(self, visual, name, value):
        self.visuals[visual][name] = np.array(value, copy=True)
        return self._status(f'data:{name}')

    def dvz_visual_set_visible(self, visual, visible):
        status = self._status('visible')
        if status == 0:
            self.visuals[visual]['visible'] = bool(visible)
        return status

    def dvz_panel_add_visual(self, panel, visual, desc):
        status = self._status('attach')
        if status == 0:
            self.visuals[visual]['attached'] = True
        return status

    def dvz_visual_destroy(self, visual):
        self.calls.append(('destroy', visual))
        assert visual not in self.destroyed, 'visual destroyed twice'
        self.destroyed.append(visual)
        del self.visuals[visual]

    @property
    def allocated(self):
        return self.next_handle - 1


class GapNative(FakeDatoviz):
    def dvz_path_set_endpoint_gaps(self, visual, start, end):
        self.visuals[visual]['gaps'] = (start, end)
        return self._status('gaps')


def path(count=3, start=0):
    return np.column_stack(
        (np.arange(start, start + count), np.arange(count), np.arange(count) * -1)
    ).astype(np.float32)


def drawn(native):
    """Decode every visible subpath into (positions, rgba, width, gaps), one per trajectory."""
    result = []
    for state in native.visuals.values():
        assert state['attached'] and state['alpha_mode'] == native.DVZ_ALPHA_OPAQUE
        assert state['depth_test'] and state['caps'] == (1, 1) and state['join'] == 2
        offsets = np.concatenate(([0], np.cumsum(state['subpaths'], dtype=np.int64)))
        assert offsets[-1] == len(state['position'])
        assert offsets[-1] == len(state['color']) == len(state['stroke_width_px'])
        if not state['visible']:
            continue
        for start, stop in zip(offsets[:-1], offsets[1:], strict=True):
            colors, widths = state['color'][start:stop], state['stroke_width_px'][start:stop]
            # Uniform per trajectory, so no style bleeds across a subpath boundary.
            assert np.all(colors == colors[0]) and np.all(widths == widths[0])
            result.append(
                (
                    state['position'][start:stop].tobytes(),
                    tuple(int(c) for c in colors[0]),
                    float(widths[0]),
                    state['gaps'],
                )
            )
    return sorted(result)


def expected(collection, transform=None):
    result = []
    for key in collection.ids:
        if not collection.is_visible(key):
            continue
        data = collection.get_data(key)
        positions = data.positions_um if transform is None else transform(data.positions_um)
        result.append(
            (
                np.asarray(positions, np.float32).tobytes(),
                tuple(int(c) for c in data.color),
                data.width_px,
                collection.get_endpoint_gaps_px(key),
            )
        )
    return sorted(result)


def native_snapshot(native):
    return {
        handle: {
            name: np.array(value, copy=True) if isinstance(value, np.ndarray) else value
            for name, value in state.items()
        }
        for handle, state in native.visuals.items()
    }


def assert_native(native, snapshot):
    assert set(native.visuals) == set(snapshot)
    for handle, state in snapshot.items():
        assert native.visuals[handle].keys() == state.keys()
        for name, value in state.items():
            np.testing.assert_array_equal(native.visuals[handle][name], value)


def thousand(native, transform=None):
    collection = InsertionCollectionVisual(native, 'scene', 'panel', transform=transform)
    rng = np.random.default_rng(7)
    trajectories = {}
    for index in range(1000):
        key = f'probe-{index}' if index % 3 == 0 else index + 1
        trajectories[key] = InsertionTrajectory.from_arrays(
            rng.normal(size=(2 + index % 5, 3)) + index,
            color=tuple(int(v) for v in rng.integers(0, 256, 3)),
            width_px=1 + index % 7,
        )
    collection.set_insertions(trajectories)
    return collection, trajectories


def test_trajectory_owns_immutable_arrays_and_rejects_transparent_or_invalid_data():
    positions = path()[::1]
    trajectory = InsertionTrajectory.from_arrays(positions, color=(1, 2, 3), width_px=2)
    positions[:] = -20
    assert trajectory.positions_um.flags.owndata
    assert trajectory.positions_um.flags.c_contiguous
    assert not trajectory.positions_um.flags.writeable
    assert trajectory.color.tolist() == [1, 2, 3, 255]
    assert not trajectory.color.flags.writeable
    assert trajectory.width_px == 2
    for points in ([], [[0, 0, 0]], [[0, 0, np.nan], [1, 1, 1]]):
        with pytest.raises(ValueError, match='positions'):
            InsertionTrajectory.from_arrays(points)
    with pytest.raises(ValueError, match='alpha|opaque|transparency'):
        InsertionTrajectory.from_arrays(path(), color=(1, 2, 3, 128))
    for width in (0, -1, np.inf, np.nan, True):
        with pytest.raises(ValueError, match='width'):
            InsertionTrajectory.from_arrays(path(), width_px=width)


@pytest.mark.parametrize('identity', ['', 0, -1, True, False, 1.0, None])
def test_invalid_insertion_identity_is_rejected(identity):
    visual = InsertionCollectionVisual(FakeDatoviz(), 'scene', 'panel')
    with pytest.raises(ValueError, match='identity'):
        visual.set_insertion(identity, path())
    visual.close()


def test_thousand_trajectories_share_one_visual_as_disconnected_subpaths():
    native = FakeDatoviz()

    def transform(points):
        return points * 2 + 1

    collection, trajectories = thousand(native, transform)
    assert collection.visual_count == 1 and len(native.visuals) == 1
    assert native.count('path') == 1 and native.count('upload') == 1
    assert collection.ids == tuple(trajectories)
    (state,) = native.visuals.values()
    # One subpath per trajectory, in identity order: caps and joins never span trajectories.
    np.testing.assert_array_equal(
        state['subpaths'], [len(t.positions_um) for t in trajectories.values()]
    )
    assert drawn(native) == expected(collection, transform)
    for key, trajectory in trajectories.items():
        assert collection.get_data(key) is trajectory


def test_independent_mutations_and_removal_keep_every_other_trajectory_exact():
    native = FakeDatoviz()
    collection, _ = thousand(native)
    uploads = native.count('upload')
    collection.set_color(11, (7, 8, 9))
    collection.set_width('probe-12', 7.5)
    assert native.count('upload') == uploads  # Pure style edits never upload geometry.
    assert native.count('data:color') == 1 and native.count('data:stroke_width_px') == 1
    assert collection.get_data(11).color.tolist() == [7, 8, 9, 255]
    assert collection.get_data('probe-12').width_px == 7.5

    collection.set_visible(20, False)
    collection.set_insertion(30, path(9, 100), color=(1, 2, 3), width_px=2)
    collection.set_insertion('brand-new', path(2, 500), color=(4, 5, 6))
    assert collection.remove('probe-0') is True
    assert collection.remove('probe-0') is False
    assert not collection.is_visible(20) and collection.get_data(30).width_px == 2
    assert collection.ids[-1] == 'brand-new' and 'probe-0' not in collection.ids
    assert collection.ids.index(30) == 28  # Replacement keeps creation order.
    assert collection.visual_count == 1
    assert drawn(native) == expected(collection)
    collection.set_visible(20, True)
    assert drawn(native) == expected(collection)
    collection.close()


def test_bulk_style_and_visibility_use_one_native_write_per_batch():
    native = FakeDatoviz()
    collection, trajectories = thousand(native)
    before = Counter(call[0] for call in native.calls)
    collection.set_styles(
        colors={key: (index % 256, 0, 0) for index, key in enumerate(trajectories)},
        widths=dict.fromkeys(trajectories, 3),
    )
    hidden = list(trajectories)[::2]
    collection.set_visibility(dict.fromkeys(hidden, False))
    after = Counter(call[0] for call in native.calls) - before
    assert after == Counter(
        {'data:color': 1, 'data:stroke_width_px': 1, 'upload': 1, 'subpaths': 1}
    )
    assert drawn(native) == expected(collection)
    assert len(drawn(native)) == 500

    # Re-showing the last drawn set toggles the native visual without any upload.
    shown = [key for key in trajectories if key not in set(hidden)]
    uploads = native.count('upload')
    collection.set_visibility(dict.fromkeys(trajectories, False))
    assert drawn(native) == []
    collection.set_visibility(dict.fromkeys(shown, True))
    assert native.count('upload') == uploads
    collection.set_visibility(dict.fromkeys(hidden, True))
    assert native.count('upload') == uploads + 1
    assert drawn(native) == expected(collection) and len(drawn(native)) == 1000
    collection.close()


def test_hidden_only_creation_keeps_valid_native_data_and_draws_nothing():
    native = FakeDatoviz()
    collection = InsertionCollectionVisual(native, 'scene', 'panel')
    collection.set_insertions({'a': InsertionTrajectory.from_arrays(path())}, visible=False)
    assert collection.visual_count == 1 and drawn(native) == []
    collection.set_insertion('a', path(5, 3))
    assert drawn(native) == [] and native.count('upload') == 1
    collection.set_visible('a', True)
    assert drawn(native) == expected(collection)
    collection.close()


def test_endpoint_gap_styles_use_compatible_batches_and_reuse_dormant_visuals():
    native = GapNative()
    collection, trajectories = thousand(native)
    keys = list(trajectories)
    collection.set_endpoint_gaps_px(keys[3], 4, 6)
    collection.set_endpoint_gaps_px(keys[4], 4, 6)
    collection.set_insertions({keys[5]: trajectories[keys[5]]}, endpoint_gaps_px=(2, 0))
    assert collection.visual_count == 3 and native.allocated == 3
    assert collection.get_endpoint_gaps_px(keys[3]) == (4, 6)
    assert sorted(state['gaps'] for state in native.visuals.values()) == [
        (0, 0),
        (2, 0),
        (4, 6),
    ]
    assert drawn(native) == expected(collection)
    # Replacement and styling keep each identity in its gap batch.
    collection.set_insertion(keys[3], path(4, 50))
    collection.set_color(keys[4], (1, 2, 3))
    assert collection.get_endpoint_gaps_px(keys[3]) == (4, 6)
    assert drawn(native) == expected(collection)
    collection.set_endpoint_gaps(dict.fromkeys(keys[3:6], (0, 0)))
    # Emptied batches stay owned and hidden; nothing is destroyed before close.
    assert collection.visual_count == 1 and collection.owned_visual_count == 3
    assert not native.destroyed and drawn(native) == expected(collection)
    collection.set_endpoint_gaps(dict.fromkeys(keys[:2], (7, 7)))
    collection.set_endpoint_gaps_px(keys[2], 2, 0)
    assert native.allocated == 3 and collection.visual_count == 3
    assert sorted(state['gaps'] for state in native.visuals.values()) == [
        (0, 0),
        (2, 0),
        (7, 7),
    ]
    assert drawn(native) == expected(collection)
    collection.close()
    assert sorted(native.destroyed) == [1, 2, 3] and native.visuals == {}


def churn_trajectories(count, shift):
    return {
        index + 1: InsertionTrajectory.from_arrays(
            path(2 + index % 3, 10 * index + shift), color=(index % 256, shift % 256, 9)
        )
        for index in range(count)
    }


def test_lifetime_native_allocations_stay_bounded_under_repeated_churn():
    # A two-slot scene: one-visual-per-trajectory or destroy-and-reallocate both fail.
    native = GapNative(slot_budget=2)
    collection = InsertionCollectionVisual(native, 'scene', 'panel')
    for cycle in range(300):
        collection.set_insertions(churn_trajectories(40, cycle % 2))
        assert drawn(native) == expected(collection) and len(drawn(native)) == 40
        collection.clear()
        assert collection.ids == () and collection.visual_count == 0
        assert drawn(native) == []
    assert native.allocated == 1 and collection.owned_visual_count == 1

    for cycle in range(300):
        collection.set_insertion('last', path(2, cycle))
        assert drawn(native) == expected(collection) and len(drawn(native)) == 1
        assert collection.remove('last')
        assert drawn(native) == []
    assert native.allocated == 1

    collection.set_insertions(churn_trajectories(40, 0))
    keys = collection.ids
    for cycle in range(300):
        split = (4, 4) if cycle % 2 else (2, 0)
        collection.set_endpoint_gaps(dict.fromkeys(keys[::2], split))
        assert collection.visual_count == 2
        assert drawn(native) == expected(collection)
        collection.set_endpoint_gaps(dict.fromkeys(keys, (0, 0)))
        assert collection.visual_count == 1
        assert drawn(native) == expected(collection)
    assert native.allocated == 2 and not native.destroyed
    collection.close()
    collection.close()
    assert sorted(native.destroyed) == [1, 2] and native.visuals == {}


def test_clear_keeps_one_hidden_visual_until_close():
    native = FakeDatoviz()
    collection = InsertionCollectionVisual(native, 'scene', 'panel')
    collection.set_insertions(churn_trajectories(5, 0))
    collection.clear()
    collection.clear()
    assert collection.ids == () and collection.visual_count == 0
    assert collection.owned_visual_count == 1 and len(native.visuals) == 1
    assert drawn(native) == [] and not native.destroyed
    collection.close()
    assert native.destroyed == [1]
    assert all(call[0] != 'destroy_scene' for call in native.calls)


def test_reused_visual_gap_failures_restore_its_previous_style():
    native = GapNative()
    collection = InsertionCollectionVisual(native, 'scene', 'panel')
    collection.set_insertions({'a': path_data(0), 'b': path_data(5)})
    collection.set_endpoint_gaps_px('b', 4, 4)
    collection.set_endpoint_gaps_px('b', 0, 0)
    assert collection.owned_visual_count == 2 and native.visuals[2]['gaps'] == (4, 4)
    for failure in ('gaps', 'upload', 'subpaths', 'visible'):
        before = native_snapshot(native)
        native.fail(failure)
        with pytest.raises(RuntimeError, match='insertion'):
            collection.set_endpoint_gaps_px('b', 2, 2)
        assert collection.get_endpoint_gaps_px('b') == (0, 0)
        assert collection.visual_count == 1 and collection.owned_visual_count == 2
        assert_native(native, before)
        assert drawn(native) == expected(collection)
    collection.set_endpoint_gaps_px('b', 2, 2)
    assert native.visuals[2]['gaps'] == (2, 2) and drawn(native) == expected(collection)
    # Moving everything elsewhere reconfigures a dormant visual back to zero gaps.
    collection.set_endpoint_gaps({'a': (3, 3), 'b': (3, 3)})
    collection.set_endpoint_gaps({'a': (0, 0), 'b': (0, 0)})
    assert sorted(state['gaps'] for state in native.visuals.values()) == [(0, 0), (3, 3)]
    assert native.allocated == 2 and drawn(native) == expected(collection)
    collection.close()
    assert sorted(native.destroyed) == [1, 2]


def test_failed_replacement_restores_native_upload_and_committed_state():
    native = FakeDatoviz()
    collection = InsertionCollectionVisual(native, 'scene', 'panel')
    collection.set_insertion('track', path(3), color=(1, 2, 3), width_px=2)
    collection.set_insertion('other', path(2, 10))
    previous = collection.get_data('track')
    for failure in ('upload', 'subpaths'):
        before = native_snapshot(native)
        native.fail(failure)
        with pytest.raises(RuntimeError, match=f'insertion {failure}'):
            collection.set_insertion('track', path(5, 10), color=(4, 5, 6), width_px=8)
        assert collection.get_data('track') is previous
        assert_native(native, before)

    before = native_snapshot(native)
    native.fail('data:color')
    with pytest.raises(RuntimeError, match='insertion color'):
        collection.set_color('track', (90, 80, 70))
    assert collection.get_data('track') is previous
    assert_native(native, before)
    native.fail('visible')
    with pytest.raises(RuntimeError, match='insertion visibility'):
        collection.set_visibility({'track': False, 'other': False})
    assert collection.is_visible('track') and collection.is_visible('other')
    assert_native(native, before)
    assert drawn(native) == expected(collection)
    collection.close()


@pytest.mark.parametrize(
    'failure',
    ['alpha', 'depth', 'caps', 'join', 'gaps', 'upload', 'subpaths', 'visible', 'attach'],
)
def test_new_batch_setup_failure_destroys_only_candidate(failure):
    native = GapNative()
    collection = InsertionCollectionVisual(native, 'scene', 'panel')
    if failure != 'gaps':
        native.fail(failure)
        with pytest.raises(RuntimeError):
            collection.set_insertion('first', path())
        # The failed candidate is destroyed; its native slot is not reclaimed.
        assert collection.ids == () and native.visuals == {} and native.destroyed == [1]

    collection.set_insertions({'existing': path_data(0), 'moved': path_data(2)})
    before = native_snapshot(native)
    native.fail(failure)
    # Moving to a new gap batch updates the old batch first; both steps are compensated.
    with pytest.raises(RuntimeError):
        collection.set_endpoint_gaps_px('moved', 3, 3)
    assert collection.ids == ('existing', 'moved')
    assert collection.get_endpoint_gaps_px('moved') == (0, 0)
    assert collection.visual_count == collection.owned_visual_count == 1
    assert_native(native, before)
    collection.close()


def path_data(start):
    return InsertionTrajectory.from_arrays(path(3, start))


def test_failed_rollback_closes_collection_and_releases_every_visual_once():
    native = GapNative()
    collection = InsertionCollectionVisual(native, 'scene', 'panel')
    collection.set_insertions({'a': path_data(0), 'b': path_data(5), 'c': path_data(9)})
    collection.set_endpoint_gaps_px('b', 2, 2)
    collection.set_endpoint_gaps_px('c', 5, 5)
    collection.remove('c')
    assert collection.visual_count == 2 and collection.owned_visual_count == 3
    native.fail('upload', times=2)
    with pytest.raises(RuntimeError, match='insertion rollback failed; collection closed'):
        collection.set_insertion('a', path(4))
    assert collection._closed and collection.ids == () and collection.owned_visual_count == 0
    assert sorted(native.destroyed) == [1, 2, 3] and native.visuals == {}
    collection.close()
    with pytest.raises(RuntimeError, match='closed'):
        collection.set_insertion('a', path())


def test_null_path_constructor_and_close_are_retryable_and_idempotent():
    native = FakeDatoviz()
    collection = InsertionCollectionVisual(native, 'scene', 'panel')
    native.fail('path')
    with pytest.raises(RuntimeError, match='dvz_path'):
        collection.set_insertion('track', path())
    assert collection.ids == ()
    collection.set_insertion('track', path())
    collection.close()
    collection.close()
    assert collection.ids == () and native.visuals == {} and native.destroyed == [1]
    with pytest.raises(RuntimeError, match='closed'):
        collection.set_insertion('again', path())


@pytest.mark.parametrize('method', ['set_color', 'set_width'])
def test_explicit_none_style_is_rejected_without_mutation(method):
    native = FakeDatoviz()
    collection = InsertionCollectionVisual(native, 'scene', 'panel')
    collection.set_insertion('track', path())
    previous = collection.get_data('track')
    calls = len(native.calls)
    with pytest.raises(ValueError):
        getattr(collection, method)('track', None)
    assert collection.get_data('track') is previous
    assert len(native.calls) == calls
    collection.close()


def test_bulk_inputs_are_validated_before_native_mutation():
    native = FakeDatoviz()
    collection = InsertionCollectionVisual(native, 'scene', 'panel')
    collection.set_insertion('track', path())
    calls = len(native.calls)
    with pytest.raises(ValueError, match='duplicate'):
        collection.set_insertions([(3, path_data(0)), (np.int64(3), path_data(1))])
    with pytest.raises(TypeError, match='InsertionTrajectory'):
        collection.set_insertions({'raw': path()})
    with pytest.raises(ValueError, match='visible'):
        collection.set_insertions({'new': path_data(0)}, visible=1)
    with pytest.raises(ValueError, match='visible'):
        collection.set_visibility({'track': 'no'})
    with pytest.raises(KeyError, match='unknown'):
        collection.set_styles(colors={'track': (1, 2, 3), 'absent': (1, 2, 3)})
    with pytest.raises(ValueError, match='alpha|opaque'):
        collection.set_styles(colors={'track': (1, 2, 3, 4)})
    assert len(native.calls) == calls and collection.ids == ('track',)
    collection.close()


def test_endpoint_gap_support_is_opt_in_and_old_runtime_keeps_paths_unchanged():
    native = FakeDatoviz()
    collection = InsertionCollectionVisual(native, 'scene', 'panel')
    collection.set_insertion('track', path())
    before = collection.get_data('track')
    collection.set_endpoint_gaps_px('track', 0, 0)
    calls = len(native.calls)
    with pytest.raises(RuntimeError, match='compatible native'):
        collection.set_endpoint_gaps_px('track', 4, 4)
    with pytest.raises(RuntimeError, match='compatible native'):
        collection.set_insertions({'new': path_data(0)}, endpoint_gaps_px=(1, 0))
    assert collection.get_data('track') is before
    assert collection.ids == ('track',) and len(native.calls) == calls
    for invalid in (-1, np.nan, np.inf, True, [1], 1e40):
        with pytest.raises(ValueError, match='endpoint gaps'):
            collection.set_endpoint_gaps_px('track', invalid, 0)
    collection.close()
