# Lower-level insertion trajectories

For viewer-owned scientific paths use `app.add_paths(Paths(...))` or
`app.add_recording(Recording(...))` and the returned handles. This page documents
explicit scene composition for custom renderers and diagnostic clients.


`InsertionTrajectory` stores one immutable path in atlas-world micrometres.
`InsertionCollectionVisual` manages many independently identified paths in a
caller-owned Datoviz scene and panel.

```python
from ibl_datoviz.components import InsertionCollectionVisual, InsertionTrajectory

insertions = InsertionCollectionVisual(
    dvz,
    viewer.scene,
    viewer.panel,
    transform=viewer.mesh_data.normalize_points,
)
insertions.set_insertion(
    "probe-a", positions_um, color=(255, 205, 72, 255), width_px=4
)
insertions.set_insertion(42, other_positions_um, color=(80, 180, 240), width_px=3)
insertions.set_color("probe-a", (255, 120, 80, 255))
insertions.set_width(42, 5)
insertions.set_visible("probe-a", False)
insertions.remove(42)

# Bulk updates: one native update per path visual.
insertions.set_insertions(
    {
        "probe-b": InsertionTrajectory.from_arrays(b_um, color=(240, 80, 80)),
        7: InsertionTrajectory.from_arrays(c_um, width_px=2),
    }
)
insertions.set_styles(colors={"probe-a": (20, 190, 40)}, widths={7: 5})
insertions.set_visibility({"probe-b": False, 7: False})

# Close before the caller destroys the scene.
insertions.close()
```

Identities are non-empty strings or positive integers; booleans are not integer
identities. They are independent of atlas region IDs and insertion order is
available through `ids`. `get_data(identity)` returns the immutable
`InsertionTrajectory` payload. Replacing an existing identity keeps its order
and visibility. The path updates all three native attributes together, including
when the vertex count shrinks or grows.

Each path requires finite positions with shape `(n, 3)` and at least two points.
The collection copies positions into read-only contiguous float32 storage. Color
is a uniform integer RGB or RGBA value in `[0, 255]`; RGB expands to opaque
RGBA. Alpha must be 255 because the supported path route is opaque. Requests for
transparent insertion paths raise `ValueError` rather than silently selecting
an unsupported blend mode. Width is one finite positive pixel value per path.

`set_color()` and `set_width()` update only the selected path and preserve its
geometry and visibility. `set_visible()` affects only the named path. Removing
an absent identity is a no-op; `clear()` removes all paths and leaves the
collection open for later insertions. Removal and `clear()` are logical: the
native visuals stay owned and hidden until they are reused or `close()` runs.

Paths with the same endpoint-gap radii share one native path visual. Each
trajectory is a separate subpath, so caps, joins and endpoint gaps apply per
trajectory and no segment joins two trajectories. A collection without gaps
uses one visual however many paths it holds; each distinct pair of gap radii
in use adds one more. `visual_count` reports the visuals in use and
`owned_visual_count` includes hidden spares. `set_endpoint_gaps()` changes the
radii of many paths at once.

A Datoviz scene never reclaims the slot of a destroyed visual, so the
collection destroys nothing before `close()`. A visual left without paths is
hidden and reused for the next new batch, with its gap radii changed if needed.
Repeated clearing, removal and gap changes therefore allocate no more visuals
than the largest number of gap styles in use at one time. A new visual whose
setup fails is destroyed, and its slot is lost.

`set_insertions()`, `set_styles()` and `set_visibility()` apply many changes
with one native update per visual; prefer them when changing many paths. The
single-path methods use the same transaction. Color and width changes upload
only that attribute. Replacement, removal and visibility changes upload the
positions of the visible paths in that visual again, because the native path
has no per-subpath visibility. Hiding every path in a visual only hides the
visual.

The collection borrows the Datoviz object, scene, and panel; it creates and
destroys only its path visuals. It does not create a viewer, scene, camera, GUI,
callbacks, or frame loop. Call its mutations on the scene's permitted mutation
thread, and close it before scene destruction. `close()` is idempotent and later
mutations raise `RuntimeError`. Validation occurs before native mutation. Failed
updates restore the previous upload of every affected visual. If that restore
also fails, the drawn state is unknown: the collection destroys every visual
it owns, including hidden spares, closes and raises `RuntimeError`.

These caller-owned paths are independent of viewer-owned observation tables
and scientific selection. The current path rendering support is opaque;
this API does not claim transparency-order independence or a broader native
scientific rendering profile.
