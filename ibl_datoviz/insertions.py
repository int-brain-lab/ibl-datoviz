"""Owned insertion trajectory data and caller-scene batched path visuals."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import partial
from numbers import Integral
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Sequence

from .component import ComponentVisual, owned, rgba_array

_UNSET = object()


def _path_color(value):
    color = rgba_array(np.asarray(value), ())
    if color[3] != 255:
        raise ValueError('insertion paths require opaque alpha; transparency is unsupported')
    return color


def _path_width(value):
    raw_width = np.asarray(value)
    if raw_width.shape != () or raw_width.dtype.kind not in 'iuf':
        raise ValueError('insertion width must be a finite positive number')
    width = float(raw_width)
    stored_width = np.float32(width)
    if not np.isfinite(width) or width <= 0 or not np.isfinite(stored_width) or stored_width <= 0:
        raise ValueError('insertion width must be finite and positive')
    return float(stored_width)


@dataclass(frozen=True)
class InsertionTrajectory:
    """Immutable opaque trajectory coordinates and scalar path style."""

    positions_um: np.ndarray
    color: Sequence[int] = (255, 205, 72, 255)
    width_px: float = 4.0

    def __post_init__(self):
        """Validate, copy, and freeze the trajectory payload."""
        positions = owned(self.positions_um, np.float32)
        if (
            positions.ndim != 2
            or positions.shape[1] != 3
            or len(positions) < 2
            or not np.isfinite(positions).all()
        ):
            raise ValueError('insertion positions must be finite with shape (n>=2, 3)')
        object.__setattr__(self, 'positions_um', positions)
        object.__setattr__(self, 'color', _path_color(self.color))
        object.__setattr__(self, 'width_px', _path_width(self.width_px))

    @classmethod
    def from_arrays(
        cls,
        positions_um,
        *,
        color=(255, 205, 72, 255),
        width_px=4.0,
    ) -> InsertionTrajectory:
        """Copy and validate an opaque path payload."""
        return cls(positions_um, color, width_px)

    def _with_style(self, *, color=_UNSET, width_px=_UNSET):
        """Validate a new style while sharing the immutable coordinates."""
        result = object.__new__(InsertionTrajectory)
        object.__setattr__(result, 'positions_um', self.positions_um)
        object.__setattr__(result, 'color', self.color if color is _UNSET else _path_color(color))
        object.__setattr__(
            result, 'width_px', self.width_px if width_px is _UNSET else _path_width(width_px)
        )
        return result


@dataclass(frozen=True, eq=False)
class _Insertion:
    """Committed state of one identity; batches own the native handles."""

    data: InsertionTrajectory
    display_positions: np.ndarray
    visible: bool = True
    endpoint_gaps_px: tuple[float, float] = (0.0, 0.0)


def _frozen(array):
    array.setflags(write=False)
    return array


@dataclass(frozen=True, eq=False)
class _Layout:
    """Owned packed arrays last uploaded to one batch visual."""

    keys: tuple
    lengths: np.ndarray
    positions: np.ndarray
    colors: np.ndarray
    widths: np.ndarray

    @classmethod
    def pack(cls, items):
        """Concatenate disconnected trajectories with per-vertex uniform style."""
        lengths = _frozen(
            np.array([len(item.display_positions) for _, item in items], dtype=np.uint32)
        )
        positions = np.concatenate([item.display_positions for _, item in items])
        colors = np.repeat(np.stack([item.data.color for _, item in items]), lengths, axis=0)
        widths = np.repeat(
            np.array([item.data.width_px for _, item in items], dtype=np.float32), lengths
        )
        return cls(
            tuple(key for key, _ in items),
            lengths,
            _frozen(np.ascontiguousarray(positions, dtype=np.float32)),
            _frozen(np.ascontiguousarray(colors, dtype=np.uint8)),
            _frozen(np.ascontiguousarray(widths, dtype=np.float32)),
        )

    def attributes(self):
        return {'position': self.positions, 'color': self.colors, 'stroke_width_px': self.widths}

    def same_geometry(self, other):
        return np.array_equal(self.lengths, other.lengths) and np.array_equal(
            self.positions, other.positions
        )


@dataclass(frozen=True, eq=False)
class _Batch:
    """One owned native path visual and the state last applied to it.

    An active batch draws every trajectory sharing its endpoint gaps. A dormant
    batch is hidden, keeps its last valid upload and waits to be reused.
    """

    visual: object
    layout: _Layout
    visible: bool
    gaps: tuple[float, float]


def _endpoint_gaps(start, end):
    """Validate logical-pixel exclusion radii before any native mutation."""
    values = []
    for value in (start, end):
        raw = np.asarray(value)
        if raw.shape != () or raw.dtype.kind not in 'iuf':
            raise ValueError('endpoint gaps must be finite nonnegative float32 numbers')
        number = float(raw)
        if not np.isfinite(number) or number < 0 or number > float(np.finfo(np.float32).max):
            raise ValueError('endpoint gaps must be finite nonnegative float32 numbers')
        values.append(float(np.float32(number)))
    return tuple(values)


def _identity(value):
    if isinstance(value, str):
        if not value:
            raise ValueError('insertion identity must be a non-empty string or positive integer')
        return value
    if isinstance(value, Integral) and not isinstance(value, (bool, np.bool_)) and value > 0:
        return int(value)
    raise ValueError('insertion identity must be a non-empty string or positive integer')


def _pairs(values):
    return values.items() if isinstance(values, Mapping) else values


class InsertionCollectionVisual(ComponentVisual):
    """Manage many independent opaque paths in a borrowed scene and panel.

    Trajectories that share endpoint-gap radii are drawn by one native path
    visual as disconnected subpaths, so an ordinary collection uses one visual.
    Each identity keeps its own geometry, color, width and visibility.

    Datoviz scenes never reuse a destroyed visual's slot, so the collection
    destroys nothing before ``close()``. A visual that no longer draws any path
    is hidden and reused for the next new batch, with its endpoint gaps
    reconfigured when needed. Native allocations over the collection's lifetime
    are therefore bounded by the largest number of distinct gap styles used at
    once. The collection borrows the scene and panel and must be closed before
    the caller destroys the scene.
    """

    def __init__(self, dvz, scene, panel, *, transform=None):
        super().__init__(dvz, scene, panel, transform)
        self._insertions: dict[str | int, _Insertion] = {}
        self._batches: dict[tuple[float, float], _Batch] = {}
        self._spares: tuple[_Batch, ...] = ()

    @property
    def ids(self) -> tuple[str | int, ...]:
        """Insertion identities in creation order."""
        return tuple(self._insertions)

    @property
    def visual_count(self) -> int:
        """Active native path visuals: one per distinct endpoint-gap style in use."""
        return len(self._batches)

    @property
    def owned_visual_count(self) -> int:
        """All owned native path visuals, including hidden ones kept for reuse."""
        return len(self._batches) + len(self._spares)

    def _native_visuals(self, *, dormant=False):
        """Owned native handles, for diagnostics and native-limitation tests."""
        batches = self._spares if dormant else tuple(self._batches.values())
        return tuple(batch.visual for batch in batches)

    def _item(self, insertion_id):
        key = _identity(insertion_id)
        try:
            return key, self._insertions[key]
        except KeyError as exc:
            raise KeyError(f'unknown insertion identity: {key!r}') from exc

    def get_data(self, insertion_id) -> InsertionTrajectory:
        """Return immutable trajectory data for one identity."""
        self._require_open()
        return self._item(insertion_id)[1].data

    def is_visible(self, insertion_id) -> bool:
        """Return authored visibility for one identity."""
        self._require_open()
        return self._item(insertion_id)[1].visible

    def get_endpoint_gaps_px(self, insertion_id) -> tuple[float, float]:
        """Return authored endpoint-gap radii for one identity."""
        self._require_open()
        return self._item(insertion_id)[1].endpoint_gaps_px

    def _require_gap_support(self, gaps):
        if any(gaps) and not hasattr(self.dvz, 'dvz_path_set_endpoint_gaps'):
            raise RuntimeError('endpoint gaps require a compatible native Datoviz build')

    def set_insertion(
        self,
        insertion_id,
        positions_um,
        *,
        color=(255, 205, 72, 255),
        width_px=4.0,
    ):
        """Create or replace one identified opaque path transactionally."""
        self._require_open()
        key = _identity(insertion_id)
        data = InsertionTrajectory.from_arrays(positions_um, color=color, width_px=width_px)
        self.set_insertions(((key, data),))

    def set_insertions(self, trajectories, *, visible=None, endpoint_gaps_px=None):
        """Create or replace many identified paths with one upload per batch.

        ``trajectories`` maps identities to ``InsertionTrajectory`` values, or is
        an iterable of such pairs. With ``None``, an existing identity keeps its
        visibility and gaps; new identities are visible with zero gaps.
        """
        self._require_open()
        if visible is not None and not isinstance(visible, (bool, np.bool_)):
            raise ValueError('visible must be a boolean')
        gaps = None
        if endpoint_gaps_px is not None:
            try:
                start, end = endpoint_gaps_px
            except (TypeError, ValueError) as error:
                raise ValueError('endpoint gaps must be a (start, end) pair') from error
            gaps = _endpoint_gaps(start, end)
            self._require_gap_support(gaps)
        staged = dict(self._insertions)
        seen = set()
        for raw_key, data in _pairs(trajectories):
            key = _identity(raw_key)
            if key in seen:
                raise ValueError(f'duplicate insertion identity: {key!r}')
            seen.add(key)
            if not isinstance(data, InsertionTrajectory):
                raise TypeError('trajectories must map identities to InsertionTrajectory values')
            current = staged.get(key)
            staged[key] = _Insertion(
                data,
                self._positions(data.positions_um),
                (current is None or current.visible) if visible is None else bool(visible),
                (current.endpoint_gaps_px if current else (0.0, 0.0)) if gaps is None else gaps,
            )
        self._commit(staged)

    def set_styles(self, *, colors=None, widths=None):
        """Set uniform colors and/or widths of many identities without geometry uploads.

        Each argument maps identities to values, or is an iterable of pairs.
        """
        self._require_open()
        staged = dict(self._insertions)
        for values, field in ((colors, 'color'), (widths, 'width_px')):
            for raw_key, value in _pairs(values or ()):
                key, _ = self._item(raw_key)
                current = staged[key]
                staged[key] = replace(current, data=current.data._with_style(**{field: value}))
        self._commit(staged)

    def set_color(self, insertion_id, color):
        """Set an insertion's uniform opaque RGB/RGBA color."""
        self.set_styles(colors=((insertion_id, color),))

    def set_width(self, insertion_id, width_px):
        """Set an insertion's uniform positive pixel width."""
        self.set_styles(widths=((insertion_id, width_px),))

    def set_endpoint_gaps_px(self, insertion_id, start, end):
        """Exclude endpoint disks without changing coordinates or ordinary depth tests.

        Radii are authored logical pixels, independent of any point visual. The
        caller owns their relationship to marker size, visibility and lifetime.
        Each trajectory keeps its own endpoint disks. Nonzero gaps require an
        engine exposing ``dvz_path_set_endpoint_gaps``.
        """
        self._require_open()
        gaps = _endpoint_gaps(start, end)
        key, item = self._item(insertion_id)
        self._require_gap_support(gaps)
        self._commit({**self._insertions, key: replace(item, endpoint_gaps_px=gaps)})

    def set_visible(self, insertion_id, visible):
        """Set authored visibility for one insertion."""
        self.set_visibility(((insertion_id, visible),))

    def set_visibility(self, visibility):
        """Set authored visibility of many identities in one transaction."""
        self._require_open()
        staged = dict(self._insertions)
        for raw_key, visible in _pairs(visibility):
            key, item = self._item(raw_key)
            if not isinstance(visible, (bool, np.bool_)):
                raise ValueError('visible must be a boolean')
            staged[key] = replace(item, visible=bool(visible))
        self._commit(staged)

    def remove(self, insertion_id):
        """Remove one path; removing an absent identity is a no-op."""
        self._require_open()
        key = _identity(insertion_id)
        if key not in self._insertions:
            return False
        self._commit({k: v for k, v in self._insertions.items() if k != key})
        return True

    def set_endpoint_gaps(self, gaps_by_id):
        """Set endpoint-gap radii of many identities in one transaction.

        ``gaps_by_id`` maps identities to ``(start, end)`` pairs, or is an
        iterable of such items.
        """
        self._require_open()
        staged = dict(self._insertions)
        for raw_key, pair in _pairs(gaps_by_id):
            key, item = self._item(raw_key)
            try:
                start, end = pair
            except (TypeError, ValueError) as error:
                raise ValueError('endpoint gaps must be a (start, end) pair') from error
            gaps = _endpoint_gaps(start, end)
            self._require_gap_support(gaps)
            staged[key] = replace(item, endpoint_gaps_px=gaps)
        self._commit(staged)

    def clear(self):
        """Remove every path; the collection stays open.

        Native visuals stay owned, hidden, until reused or until ``close()``.
        """
        self._require_open()
        self._commit({})

    # Native batch transactions.

    def _upload(self, visual, layout, context='insertion'):
        self._check(
            self.dvz.dvz_visual_set_data_many(visual, layout.attributes()), f'{context} upload'
        )
        self._check(
            self.dvz.dvz_path_set_subpaths(visual, len(layout.lengths), layout.lengths),
            f'{context} subpaths',
        )

    def _set_attribute(self, visual, name, values, context):
        self._check(self.dvz.dvz_visual_set_data(visual, name, values), context)

    def _set_native_visible(self, visual, visible, context='insertion visibility'):
        self._check(self.dvz.dvz_visual_set_visible(visual, bool(visible)), context)

    def _set_native_gaps(self, visual, gaps, context='insertion endpoint gaps'):
        setter = getattr(self.dvz, 'dvz_path_set_endpoint_gaps', None)
        if setter is None:
            raise RuntimeError('endpoint gaps require a compatible native Datoviz build')
        self._check(setter(visual, *gaps), context)

    def _create_batch(self, gaps, items, undo):
        shown = [entry for entry in items if entry[1].visible]
        # A hidden-only batch still holds valid geometry, so its visual is never empty.
        layout = _Layout.pack(shown or items)
        visual = self._required(self.dvz.dvz_path(self.scene, 0), 'dvz_path')
        undo.append(partial(self.dvz.dvz_visual_destroy, visual))
        self._check(
            self.dvz.dvz_visual_set_alpha_mode(visual, self.dvz.DVZ_ALPHA_OPAQUE),
            'insertion opaque alpha',
        )
        self._check(self.dvz.dvz_visual_set_depth_test(visual, True), 'insertion depth test')
        self._check(
            self.dvz.dvz_path_set_caps(
                visual, self.dvz.DVZ_SEGMENT_CAP_ROUND, self.dvz.DVZ_SEGMENT_CAP_ROUND
            ),
            'insertion caps',
        )
        self._check(
            self.dvz.dvz_path_set_join(visual, self.dvz.DVZ_PATH_JOIN_ROUND, 4.0),
            'insertion join',
        )
        if any(gaps):
            self._set_native_gaps(visual, gaps)
        self._upload(visual, layout)
        self._set_native_visible(visual, bool(shown))
        self._check(self.dvz.dvz_panel_add_visual(self.panel, visual, None), 'insertion attach')
        return _Batch(visual, layout, bool(shown), gaps)

    def _take_spare(self, available, gaps):
        """Remove and return a reusable batch, preferring one with the same gaps."""
        reconfigurable = hasattr(self.dvz, 'dvz_path_set_endpoint_gaps')
        candidates = [batch for batch in available if batch.gaps == gaps]
        if not candidates and reconfigurable:
            candidates = available
        if not candidates:
            return None
        spare = candidates[0]
        available.remove(spare)
        return spare

    def _reuse_batch(self, spare, gaps, items, undo):
        if spare.gaps != gaps:
            undo.append(
                partial(
                    self._set_native_gaps,
                    spare.visual,
                    spare.gaps,
                    'insertion endpoint gaps rollback',
                )
            )
            self._set_native_gaps(spare.visual, gaps)
        return self._update_batch(replace(spare, gaps=gaps), items, undo)

    def _update_batch(self, batch, items, undo):
        visual, old = batch.visual, batch.layout
        shown = [entry for entry in items if entry[1].visible]
        if not shown:
            # A hidden batch keeps its last valid upload and draws nothing.
            if batch.visible:
                undo.append(
                    partial(
                        self._set_native_visible, visual, True, 'insertion visibility rollback'
                    )
                )
                self._set_native_visible(visual, False)
            return replace(batch, visible=False)
        layout = _Layout.pack(shown)
        if not layout.same_geometry(old):
            undo.append(partial(self._upload, visual, old, 'insertion rollback'))
            self._upload(visual, layout)
        else:
            for name, new, previous in (
                ('color', layout.colors, old.colors),
                ('stroke_width_px', layout.widths, old.widths),
            ):
                if not np.array_equal(new, previous):
                    undo.append(
                        partial(
                            self._set_attribute,
                            visual,
                            name,
                            previous,
                            f'insertion {name} rollback',
                        )
                    )
                    self._set_attribute(visual, name, new, f'insertion {name}')
        if not batch.visible:
            undo.append(
                partial(self._set_native_visible, visual, False, 'insertion visibility rollback')
            )
            self._set_native_visible(visual, True)
        return replace(batch, layout=layout, visible=True)

    def _commit(self, staged):
        """Apply staged state to every affected batch, or restore the committed state.

        Batches that lose all their paths become hidden spares. New gap styles
        reuse a spare before allocating, so nothing is destroyed before close.
        """
        groups = {}
        for key, item in staged.items():
            groups.setdefault(item.endpoint_gaps_px, []).append((key, item))
        available = list(self._spares) + [
            batch for gaps, batch in self._batches.items() if gaps not in groups
        ]
        undo, results = [], {}
        try:
            for gaps, items in groups.items():
                if gaps in self._batches:
                    results[gaps] = self._update_batch(self._batches[gaps], items, undo)
            for gaps, items in groups.items():
                if gaps in results:
                    continue
                spare = self._take_spare(available, gaps)
                results[gaps] = (
                    self._create_batch(gaps, items, undo)
                    if spare is None
                    else self._reuse_batch(spare, gaps, items, undo)
                )
            spares = []
            for batch in available:
                if batch.visible:
                    undo.append(
                        partial(
                            self._set_native_visible,
                            batch.visual,
                            True,
                            'insertion visibility rollback',
                        )
                    )
                    self._set_native_visible(batch.visual, False)
                spares.append(replace(batch, visible=False))
        except Exception:
            self._rollback(undo)
            raise
        self._insertions = staged
        self._batches = {gaps: results[gaps] for gaps in groups}
        self._spares = tuple(spares)

    def _rollback(self, undo):
        failures = []
        for step in reversed(undo):
            try:
                step()
            except Exception as failure:  # attempt every compensation
                failures.append(failure)
        if failures:
            # The batch's native state is unknown, so none of its identities can be trusted.
            self._release()
            raise RuntimeError('insertion rollback failed; collection closed') from failures[0]

    def _destroy(self, batches):
        errors = []
        for batch in batches:
            try:
                self.dvz.dvz_visual_destroy(batch.visual)
            except Exception as error:  # attempt cleanup of every owned visual
                errors.append(error)
        return errors

    def _release(self):
        """Close once and destroy every active and dormant handle exactly once."""
        batches = (*self._batches.values(), *self._spares)
        self._insertions, self._batches, self._spares = {}, {}, ()
        self._closed = True
        return self._destroy(batches)

    def close(self):
        """Destroy owned paths idempotently without destroying borrowed resources."""
        if self._closed:
            return
        errors = self._release()
        if errors:
            raise RuntimeError('failed to destroy one or more insertion visuals') from errors[0]
