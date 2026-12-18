bl_info = {
    "name": "Scene Cleanup Toolkit",
    "author": "Sanket Dhone",
    "version": (3, 2, 0),
    "blender": (3, 0, 0),
    "location": "View3D > Sidebar (N) > Cleanup",
    "description": "A toolkit of scene cleanup + selection helpers: unlinked duplicate meshes, "
                   "join duplicate copies into one object (fewer objects for VR / real-time), "
                   "overlapping linked duplicates (select / delete / join+weld), internal (hidden) "
                   "objects, loose/empty meshes, off-screen objects, select by base color or "
                   "material, unapplied-transform finder, naming cleanup, empty viewport resize, "
                   "purge orphans, and a clickable results list.",
    "category": "Object",
}

import re
import bpy
import hashlib
from array import array
from mathutils import Vector, Matrix
from mathutils.bvhtree import BVHTree
from bpy_extras.object_utils import world_to_camera_view
from bpy.props import (
    IntProperty, FloatProperty, BoolProperty, StringProperty,
    FloatVectorProperty, EnumProperty, PointerProperty, CollectionProperty,
)
from bpy.types import Operator, Panel, PropertyGroup, UIList


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _deselect_all(context):
    for o in context.view_layer.objects:
        o.select_set(False)


def _set_status(context, text):
    context.scene.sct_result = text


def _populate_found(context, pairs):
    """pairs: iterable of (object_name, info_string). Fills the results list."""
    coll = context.scene.sct_found
    coll.clear()
    for name, info in pairs:
        it = coll.add()
        it.obj_name = name
        it.info = info
    context.scene.sct_found_index = 0


def apply_results(context, results, dry_run, extend=False):
    """results: list of (object, info). Populates the clickable results list and,
    unless dry_run, applies the selection. Returns the number of results."""
    _populate_found(context, [(o.name, info) for o, info in results])
    if not dry_run:
        if not extend:
            _deselect_all(context)
        last = None
        for o, _info in results:
            o.select_set(True)
            last = o
        if last is not None:
            context.view_layer.objects.active = last
    return len(results)


def _ensure_object_mode(context):
    if context.mode != 'OBJECT' and context.active_object is not None:
        bpy.ops.object.mode_set(mode='OBJECT')


def mesh_bytes(me):
    """Rough estimate of a mesh data-block's memory footprint, in bytes.
    Approximate only -- used to gauge relative memory savings, not exact usage."""
    return (len(me.vertices) * 40 + len(me.edges) * 8
            + len(me.loops) * 12 + len(me.polygons) * 16)


def _fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024.0 or unit == "GB":
            return f"{n:.1f} {unit}"
        n /= 1024.0


# ---------------------------------------------------------------------------
# Clickable results list
# ---------------------------------------------------------------------------

class SCT_FoundItem(PropertyGroup):
    obj_name: StringProperty()
    info: StringProperty()


def _on_found_index(self, context):
    """Clicking a row in the results list makes that object active + selected."""
    scene = context.scene
    idx = scene.sct_found_index
    if 0 <= idx < len(scene.sct_found):
        name = scene.sct_found[idx].obj_name
        obj = scene.objects.get(name)
        if obj is not None and obj.name in context.view_layer.objects:
            context.view_layer.objects.active = obj
            obj.select_set(True)


class SCT_UL_found(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        obj = context.scene.objects.get(item.obj_name)
        row = layout.row(align=True)
        row.label(text=item.obj_name, icon='OBJECT_DATA' if obj else 'ERROR')
        if item.info:
            sub = row.row()
            sub.alignment = 'RIGHT'
            sub.label(text=item.info)


# ---------------------------------------------------------------------------
# 1) Find Unlinked Duplicate Meshes
# ---------------------------------------------------------------------------

def mesh_signature(mesh, precision):
    """Build a hashable signature of a mesh's geometry from its LOCAL vertex
    coordinates. Two Shift+D duplicates share identical local coords + vertex
    order, so this matches them regardless of where the objects sit in the
    scene (position/rotation/unapplied scale are object-level, not mesh-level)."""
    n = len(mesh.vertices)
    counts = (n, len(mesh.edges), len(mesh.polygons))
    if n == 0:
        return counts + ("empty",)
    # Pull the local vertex coordinates into a flat double-precision buffer.
    co = array('d', bytes(8 * n * 3))  # zero-initialised n*3 doubles
    mesh.vertices.foreach_get("co", co)
    # Round to the requested precision and normalise -0.0 to +0.0 so that two
    # meshes with identical geometry produce identical byte patterns to hash.
    for i in range(len(co)):
        v = round(co[i], precision)
        co[i] = 0.0 if v == 0.0 else v
    digest = hashlib.md5(co.tobytes()).hexdigest()
    return counts + (digest,)


def find_dupe_groups(objects, precision):
    """Return list of (signature, [objects], distinct_data_count) for every
    set of two or more mesh objects whose geometry is identical."""
    sig_map = {}
    # Objects sharing one mesh data-block have the same signature, so hash
    # each data-block once. CAD imports are mostly such instances (thousands
    # of copies of a few hundred meshes), and hashing is the slow part.
    sig_cache = {}
    for obj in objects:
        if obj.type != 'MESH' or obj.data is None:
            continue
        key = obj.data.as_pointer()
        sig = sig_cache.get(key)
        if sig is None:
            sig = sig_cache[key] = mesh_signature(obj.data, precision)
        sig_map.setdefault(sig, []).append(obj)

    groups = []
    for sig, objs in sig_map.items():
        if len(objs) < 2:
            continue
        distinct_data = len({o.data.name for o in objs})
        groups.append((sig, objs, distinct_data))
    return groups


class SCT_OT_find_duplicates(Operator):
    """Select mesh objects that have identical geometry but do NOT share mesh
    data (unlinked duplicates). Use 'Count' for an undo-safe dry run."""
    bl_idname = "object.sct_find_duplicates"
    bl_label = "Find Duplicate Meshes"
    bl_options = {'REGISTER', 'UNDO'}

    dry_run: BoolProperty(default=False, options={'SKIP_SAVE'})

    def execute(self, context):
        props = context.scene.sct_props
        groups = find_dupe_groups(list(context.view_layer.objects), props.dup_precision)
        if not props.dup_include_linked:
            groups = [g for g in groups if g[2] > 1]

        results = []
        print("\n=== Find Unlinked Duplicate Meshes ===")
        for i, (sig, objs, dcount) in enumerate(groups, 1):
            names = ", ".join(o.name for o in objs)
            print(f"Group {i}: {len(objs)} objects, {dcount} distinct mesh(es) "
                  f"[verts={sig[0]} edges={sig[1]} faces={sig[2]}] -> {names}")
            for o in objs:
                results.append((o, f"grp {i} · {len(objs)}x"))

        count = apply_results(context, results, self.dry_run)
        verb = "would select" if self.dry_run else "selected"
        _set_status(context, f"{len(groups)} duplicate group(s), {verb} {count} object(s)")
        self.report({'INFO'},
                    f"{len(groups)} duplicate group(s); {verb} {count} object(s). "
                    f"See System Console for the breakdown.")
        return {'FINISHED'}


class SCT_OT_link_duplicates(Operator):
    """Re-scan and relink each duplicate group to a single shared mesh.
    WARNING: linked objects share mesh-level data, including materials assigned
    at the mesh (data) level. Object-level modifiers and transforms are kept."""
    bl_idname = "object.sct_link_duplicates"
    bl_label = "Link Each Group to One Mesh"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        props = context.scene.sct_props
        groups = find_dupe_groups(list(context.view_layer.objects), props.dup_precision)
        groups = [g for g in groups if g[2] > 1]  # only unlinked ones need linking

        relinked = 0
        for sig, objs, dcount in groups:
            rep_data = objs[0].data
            for obj in objs[1:]:
                if obj.data is not rep_data:
                    obj.data = rep_data
                    relinked += 1

        _set_status(context, f"Linked {relinked} object(s) across {len(groups)} group(s)")
        self.report({'INFO'},
                    f"Linked {relinked} object(s) into {len(groups)} shared mesh(es). "
                    f"Purge orphan data to reclaim memory.")
        return {'FINISHED'}


class SCT_OT_instance_duplicates(Operator):
    """Convert each duplicate group into TRUE instances: a single hidden source
    object holding the shared mesh is placed in a new collection, and every
    duplicate is replaced by a lightweight empty that instances that collection.
    Big memory win on arch/CAD scenes. DESTRUCTIVE -- but undoable (Ctrl+Z).
    Note: object-level material overrides on the duplicates are not preserved;
    the shared mesh's own materials are used. Purge orphans afterwards."""
    bl_idname = "object.sct_instance_duplicates"
    bl_label = "Convert Groups to Collection Instances"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def execute(self, context):
        props = context.scene.sct_props
        _ensure_object_mode(context)
        groups = find_dupe_groups(list(context.view_layer.objects), props.dup_precision)
        if not props.inst_all_groups:
            groups = [g for g in groups if g[2] > 1]

        if not groups:
            self.report({'WARNING'}, "No duplicate groups found to instance")
            return {'CANCELLED'}

        made_collections = 0
        made_instances = 0
        for sig, objs, dcount in groups:
            rep = objs[0]
            mesh_data = rep.data

            # A dedicated collection holding one source object at the origin.
            # It is NOT linked into the scene, so the source never renders
            # directly -- only through the instancing empties.
            col = bpy.data.collections.new(f"SCT_inst_{mesh_data.name}")
            src = bpy.data.objects.new(mesh_data.name + "_src", mesh_data)
            src.matrix_world = Matrix.Identity(4)
            col.objects.link(src)

            for obj in list(objs):
                target_cols = list(obj.users_collection)
                world = obj.matrix_world.copy()
                name = obj.name
                # Remove the original first so the empty can reuse its name.
                bpy.data.objects.remove(obj, do_unlink=True)

                empty = bpy.data.objects.new(name, None)
                empty.instance_type = 'COLLECTION'
                empty.instance_collection = col
                empty.empty_display_type = 'PLAIN_AXES'
                empty.empty_display_size = 0.25
                if target_cols:
                    for tc in target_cols:
                        tc.objects.link(empty)
                else:
                    context.scene.collection.objects.link(empty)
                empty.matrix_world = world
                made_instances += 1

            made_collections += 1

        _populate_found(context, [])
        _set_status(context,
                    f"Instanced {made_instances} object(s) into {made_collections} collection(s)")
        self.report({'INFO'},
                    f"Converted {made_instances} object(s) into instances of "
                    f"{made_collections} collection(s). Purge orphans to reclaim memory.")
        return {'FINISHED'}


def mesh_tris(mesh):
    """Triangle count of a mesh without triangulating it: a face with n corners
    makes n - 2 triangles, so the total is loops - 2 * faces."""
    return len(mesh.loops) - 2 * len(mesh.polygons)


def _object_collections():
    """Map each object (by pointer) to the collections linking it, across every
    scene. One pass over the collections -- Object.users_collection and
    Object.children each scan the whole file per call, which added up to
    seconds on a 7,000-object CAD import."""
    owners = {}
    for coll in list(bpy.data.collections) + [s.collection for s in bpy.data.scenes]:
        for obj in coll.objects:
            owners.setdefault(obj.as_pointer(), []).append(coll)
    return owners


def _join_skip_reason(obj, parents):
    """Why this copy must not be merged into another object, or None if it is
    safe to join. Anything with its own behaviour has to stay a separate object.
    parents: pointers of every object that has children."""
    if obj.library is not None or obj.override_library is not None:
        return "linked library"
    bvr = getattr(obj, "bvr", None)  # set by the Blender VR add-on
    if bvr is not None and getattr(bvr, "is_configured", False):
        return "VR set up"
    ad = obj.animation_data
    if ad is not None and (ad.action is not None or len(ad.drivers) or len(ad.nla_tracks)):
        return "animated"
    if obj.modifiers:
        return "modifiers"
    if obj.constraints:
        return "constraints"
    if obj.rigid_body is not None:
        return "rigid body"
    if obj.as_pointer() in parents:
        return "has children"
    if obj.data.shape_keys is not None:
        return "shape keys"
    if not obj.visible_get():
        return "hidden"
    return None


def _join_shape_key(obj):
    """Copies join exactly only when the transform between them is a rotation
    plus uniform scale. Join does not flip the faces of a mirrored copy (it
    comes out inside-out), and bends the custom normals of a copy stretched
    differently (measured 22-30 degrees off). So keep mirrored copies apart
    from the rest and, for meshes with custom normals, group by the shape of
    the world-space stretch (M * M^T with the uniform scale divided out):
    copies with the same shape differ only by a rotation and uniform scale."""
    m = obj.matrix_world.to_3x3()
    mirrored = m.determinant() < 0.0
    if not obj.data.has_custom_normals:
        return (mirrored,)
    w = m @ m.transposed()
    s = (w[0][0] + w[1][1] + w[2][2]) / 3.0
    if s <= 0.0:
        return (mirrored,)
    return (mirrored,) + tuple(round(w[r][c] / s, 3) for r in range(3) for c in range(r, 3))


def plan_duplicate_joins(objects, precision, group_by='PARENT', max_tris=0, owners=None):
    """Split every identical-geometry group (as 'Find Duplicate Meshes' groups
    them) into the buckets that would be joined, keeper first.

    Copies are only joined with copies in the same collection(s) -- and, for
    group_by 'PARENT', under the same parent -- so the result stays where the
    copies were, and only when the join is exact (see _join_shape_key).
    owners: a map from _object_collections(), built here when not given.
    Returns (buckets, skipped): skipped maps a reason to a count."""
    if owners is None:
        owners = _object_collections()
    parents = {o.parent.as_pointer() for o in bpy.data.objects if o.parent is not None}
    buckets = []
    skipped = {}
    for _sig, objs, _dcount in find_dupe_groups(objects, precision):
        if max_tris and mesh_tris(objs[0].data) > max_tris:
            skipped["over triangle limit"] = skipped.get("over triangle limit", 0) + len(objs)
            continue
        split = {}
        for obj in objs:
            reason = _join_skip_reason(obj, parents)
            if reason:
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
            parent = obj.parent.as_pointer() if (group_by == 'PARENT' and obj.parent) else 0
            colls = frozenset(c.as_pointer() for c in owners.get(obj.as_pointer(), ()))
            split.setdefault((parent, colls, _join_shape_key(obj)), []).append(obj)
        buckets.extend(b for b in split.values() if len(b) > 1)
    return buckets, skipped


def join_tris_added(buckets):
    """Triangles added to memory by joining the buckets. Each joined object
    stores its own copy of every triangle; an original shared mesh is only
    freed (by a purge) once all of its users have been joined."""
    added = 0
    merged = {}
    for bucket in buckets:
        added += mesh_tris(bucket[0].data) * len(bucket)
        for obj in bucket:
            me = obj.data
            entry = merged.setdefault(me.as_pointer(), [me, 0])
            entry[1] += 1
    for me, joined in merged.values():
        if joined >= me.users - (1 if me.use_fake_user else 0):
            added -= mesh_tris(me)
    return added


def _fmt_skipped(skipped):
    return ", ".join(f"{n} {reason}" for reason, n in sorted(skipped.items()))


class SCT_OT_join_duplicates(Operator):
    """Join each group of identical copies into a single object. Far fewer
    objects makes real-time viewports and VR much faster -- the triangles drawn
    stay the same, but each joined copy stores its own geometry, so memory grows.
    Grouped like 'Find Duplicate Meshes'. Use 'Count' for an undo-safe dry run.
    DESTRUCTIVE -- but undoable (Ctrl+Z). Purge orphans afterwards."""
    bl_idname = "object.sct_join_duplicates"
    bl_label = "Join Copies into One Object"
    bl_options = {'REGISTER', 'UNDO'}

    dry_run: BoolProperty(default=False, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def execute(self, context):
        props = context.scene.sct_props
        src = context.selected_objects if props.join_limit_selected else context.view_layer.objects
        owners = _object_collections()
        buckets, skipped = plan_duplicate_joins(
            [o for o in src if o is not None], props.dup_precision,
            props.join_group_by, props.join_max_tris, owners)
        copies = sum(len(b) for b in buckets)
        removed = copies - len(buckets)
        tris_added = join_tris_added(buckets)
        skip_note = f"; skipped {_fmt_skipped(skipped)}" if skipped else ""

        if self.dry_run:
            _populate_found(context, [(b[0].name, f"{len(b)} → 1") for b in buckets])
            _set_status(context, f"Would join {copies} copies into {len(buckets)} object(s), "
                                 f"-{removed:,} objects, +{tris_added:,} tris in memory")
            self.report({'INFO'},
                        f"Would join {copies} copies into {len(buckets)} object(s): "
                        f"{removed:,} fewer objects, +{tris_added:,} triangles in memory"
                        f"{skip_note}.")
            return {'FINISHED'}

        if not buckets:
            self.report({'WARNING'}, f"No copies to join{skip_note}")
            return {'CANCELLED'}

        wm = context.window_manager
        wm.progress_begin(0, len(buckets))
        results = []
        print("\n=== Join Duplicate Copies ===")
        # Each join runs in a scratch scene holding just that bucket. bpy.ops
        # re-evaluates the context's view layer around every call: ~0.6 s per
        # join in a 7,000-object scene, next to nothing in the scratch scene.
        # The copies move there first; the keeper is linked there too, and
        # stays in its own collections throughout.
        # The copies are also held by a collection outside every scene, so the
        # join does not delete them one by one (each delete scans the whole
        # file); they are deleted together once all buckets are joined.
        scratch = bpy.data.scenes.new("SCT_join_scratch")
        scratch_layer = scratch.view_layers[0]
        hold = bpy.data.collections.new("SCT_join_hold")
        try:
            for i, bucket in enumerate(buckets, 1):
                keeper = bucket[0]
                count = len(bucket)
                # Join edits the keeper's mesh in place; give it its own copy
                # first so copies elsewhere that share the mesh are untouched.
                if keeper.data.users > 1:
                    shared = keeper.data
                    keeper.data = shared.copy()
                    keeper.data.name = f"{shared.name}_x{count}"
                for obj in bucket[1:]:
                    for coll in owners.get(obj.as_pointer(), ()):
                        coll.objects.unlink(obj)
                    scratch.collection.objects.link(obj)
                    hold.objects.link(obj)
                scratch.collection.objects.link(keeper)
                try:
                    with context.temp_override(scene=scratch, view_layer=scratch_layer,
                                               active_object=keeper, object=keeper,
                                               selected_objects=bucket,
                                               selected_editable_objects=bucket):
                        bpy.ops.object.join()
                except Exception:
                    # Put the copies back where they were; the join either
                    # took all of them or none.
                    for obj in bucket[1:]:
                        if obj.name in scratch.collection.objects:
                            scratch.collection.objects.unlink(obj)
                            hold.objects.unlink(obj)
                            for coll in owners.get(obj.as_pointer(), ()):
                                coll.objects.link(obj)
                    raise
                finally:
                    if keeper.name in scratch.collection.objects:
                        scratch.collection.objects.unlink(keeper)
                print(f"'{keeper.name}': joined {count} copies")
                results.append((keeper, f"{count} → 1"))
                wm.progress_update(i)
        finally:
            # Whatever reached the hold collection has been merged away.
            bpy.data.batch_remove(list(hold.objects))
            bpy.data.collections.remove(hold)
            bpy.data.scenes.remove(scratch)
            wm.progress_end()
            context.view_layer.update()

        apply_results(context, results, dry_run=False)
        _set_status(context, f"Joined {copies} copies into {len(results)} object(s), "
                             f"-{removed:,} objects, +{tris_added:,} tris in memory")
        self.report({'INFO'},
                    f"Joined {copies} copies into {len(results)} object(s): {removed:,} "
                    f"fewer objects{skip_note}. Purge orphans to reclaim memory.")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# 2) Overlapping Linked Duplicates
# ---------------------------------------------------------------------------

def matrix_key(obj, decimals):
    """A rounded, hashable form of the object's full world matrix.
    The 4x4 world matrix encodes location, rotation, AND scale together, so two
    objects with the same key occupy the exact same place at the same orientation
    and size."""
    m = obj.matrix_world
    return tuple(round(m[r][c], decimals) for r in range(4) for c in range(4))


def find_overlap_groups(objects, decimals):
    """Group mesh objects by (shared mesh data-block) + (world matrix).
    Returns lists of 2+ objects that are linked AND overlapping."""
    groups_map = {}
    for obj in objects:
        if obj.type != 'MESH' or obj.data is None:
            continue
        # obj.data.name is unique per data-block, so equal names == shared (linked) data
        key = (obj.data.name, matrix_key(obj, decimals))
        groups_map.setdefault(key, []).append(obj)
    return [objs for objs in groups_map.values() if len(objs) >= 2]


class SCT_OT_find_overlaps(Operator):
    """Select objects that share linked mesh data AND sit at the same world
    transform. By default selects the redundant extras, keeping one per group.
    Use 'Count' for an undo-safe dry run."""
    bl_idname = "object.sct_find_overlaps"
    bl_label = "Select Overlapping Duplicates"
    bl_options = {'REGISTER', 'UNDO'}

    dry_run: BoolProperty(default=False, options={'SKIP_SAVE'})

    def execute(self, context):
        props = context.scene.sct_props
        groups = find_overlap_groups(list(context.view_layer.objects), props.ovl_precision)

        results = []
        print("\n=== Overlapping Linked Duplicates ===")
        for i, group in enumerate(groups, 1):
            names = ", ".join(o.name for o in group)
            print(f"Group {i}: {len(group)} stacked copies of '{group[0].data.name}' -> {names}")
            members = group if props.ovl_select_all else group[1:]
            for obj in members:
                results.append((obj, f"grp {i} · {len(group)}x"))

        count = apply_results(context, results, self.dry_run)
        extras = sum(len(g) - 1 for g in groups)
        verb = "would select" if self.dry_run else "selected"
        _set_status(context,
                    f"{len(groups)} overlap group(s), {extras} redundant, {verb} {count}")
        self.report({'INFO'},
                    f"{len(groups)} overlapping group(s); {verb} {count} object(s). "
                    f"See System Console for the breakdown.")
        return {'FINISHED'}


class SCT_OT_join_overlaps(Operator):
    """Join each overlapping group into a single object and weld the coincident
    geometry (merge by distance). DESTRUCTIVE -- but undoable (Ctrl+Z).
    Note: this makes the joined result single-user mesh data."""
    bl_idname = "object.sct_join_overlaps"
    bl_label = "Join + Weld Each Group"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def execute(self, context):
        props = context.scene.sct_props
        _ensure_object_mode(context)
        groups = find_overlap_groups(list(context.view_layer.objects), props.ovl_precision)

        joined_groups = 0
        removed = 0
        for group in groups:
            keeper = group[0]
            _deselect_all(context)
            valid = [o for o in group if o.name in context.view_layer.objects]
            if len(valid) < 2:
                continue
            for o in valid:
                o.select_set(True)
            context.view_layer.objects.active = keeper
            before = len(group)
            bpy.ops.object.join()
            removed += before - 1
            # Weld the now-coincident geometry on the keeper.
            _deselect_all(context)
            keeper.select_set(True)
            context.view_layer.objects.active = keeper
            bpy.ops.object.mode_set(mode='EDIT')
            bpy.ops.mesh.select_all(action='SELECT')
            bpy.ops.mesh.remove_doubles(threshold=1e-4)
            bpy.ops.object.mode_set(mode='OBJECT')
            joined_groups += 1

        _populate_found(context, [])
        _set_status(context,
                    f"Joined {joined_groups} group(s), removed {removed} redundant object(s)")
        self.report({'INFO'},
                    f"Joined + welded {joined_groups} group(s); removed {removed} object(s).")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# 3) Internal (Hidden) Objects
# ---------------------------------------------------------------------------

def world_aabb(obj):
    """World-space axis-aligned bounding box (min tuple, max tuple)."""
    corners = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
    xs = [c.x for c in corners]
    ys = [c.y for c in corners]
    zs = [c.z for c in corners]
    return (min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs))


def aabb_contains(b_min, b_max, a_min, a_max, eps):
    return all(b_min[i] - eps <= a_min[i] and a_max[i] <= b_max[i] + eps for i in range(3))


def world_bvh(obj, depsgraph):
    """Build a BVH tree from the object's evaluated geometry in WORLD space."""
    eval_obj = obj.evaluated_get(depsgraph)
    mesh = eval_obj.to_mesh()
    mw = obj.matrix_world
    verts = [mw @ v.co for v in mesh.vertices]
    polys = [tuple(p.vertices) for p in mesh.polygons]
    eval_obj.to_mesh_clear()
    if not polys:
        return None
    return BVHTree.FromPolygons(verts, polys, all_triangles=False, epsilon=0.0)


def sample_world_verts(obj, depsgraph, max_samples):
    eval_obj = obj.evaluated_get(depsgraph)
    mesh = eval_obj.to_mesh()
    mw = obj.matrix_world
    n = len(mesh.vertices)
    if n == 0:
        eval_obj.to_mesh_clear()
        return []
    step = max(1, n // max_samples)
    pts = [mw @ mesh.vertices[i].co for i in range(0, n, step)]
    eval_obj.to_mesh_clear()
    return pts


def make_directions(robust):
    d1 = Vector((0.5701, 0.6850, 0.4543)).normalized()
    if not robust:
        return [d1]
    d2 = Vector((0.8129, -0.3210, 0.4870)).normalized()
    d3 = Vector((-0.2671, 0.4500, 0.8520)).normalized()
    return [d1, d2, d3]


def count_hits(bvh, origin, direction, max_hits=200):
    """Count ray/mesh intersections along a ray (for the even-odd inside test)."""
    count = 0
    o = origin.copy()
    eps = 1e-4
    for _ in range(max_hits):
        loc, nor, idx, dist = bvh.ray_cast(o, direction)
        if loc is None:
            break
        count += 1
        o = loc + direction * eps  # step just past this hit
    return count


def is_inside(bvh, point, directions):
    """Majority vote across rays: odd hit count from a point means inside."""
    votes = sum(1 for d in directions if count_hits(bvh, point, d) % 2 == 1)
    return votes * 2 > len(directions)


class SCT_OT_find_internal(Operator):
    """Select mesh objects whose geometry is fully contained inside another
    object's volume (never visible in render). Use 'Count' for a dry run."""
    bl_idname = "object.sct_find_internal"
    bl_label = "Select Internal Objects"
    bl_options = {'REGISTER', 'UNDO'}

    dry_run: BoolProperty(default=False, options={'SKIP_SAVE'})

    def execute(self, context):
        props = context.scene.sct_props
        depsgraph = context.evaluated_depsgraph_get()

        src = context.selected_objects if props.int_limit_selected else context.view_layer.objects
        objs = [o for o in src if o.type == 'MESH' and o.data is not None]
        if len(objs) < 2:
            self.report({'WARNING'}, "Need at least two mesh objects")
            return {'CANCELLED'}

        aabb = {o.name: world_aabb(o) for o in objs}
        dirs = make_directions(props.int_robust)
        bvh_cache = {}
        results = []
        print("\n=== Internal (Hidden) Objects ===")

        for A in objs:
            a_min, a_max = aabb[A.name]
            pts = None  # sample lazily, only if A has a containing candidate
            for B in objs:
                if B is A:
                    continue
                b_min, b_max = aabb[B.name]
                if not aabb_contains(b_min, b_max, a_min, a_max, 1e-5):
                    continue
                if B.name not in bvh_cache:
                    bvh_cache[B.name] = world_bvh(B, depsgraph)
                bvh = bvh_cache[B.name]
                if bvh is None:
                    continue
                if pts is None:
                    pts = sample_world_verts(A, depsgraph, props.int_max_samples)
                    if not pts:
                        break
                inside = sum(1 for p in pts if is_inside(bvh, p, dirs))
                frac = inside / len(pts) * 100.0
                if frac >= props.int_threshold:
                    results.append((A, f"in {B.name}"))
                    print(f"'{A.name}' is inside '{B.name}' ({frac:.0f}% of points)")
                    break

        count = apply_results(context, results, self.dry_run)
        verb = "would select" if self.dry_run else "selected"
        _set_status(context, f"{count} internal object(s) {verb}")
        self.report({'INFO'},
                    f"{verb} {count} internal object(s). REVIEW before deleting. "
                    f"See System Console for details.")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# 4) Loose / Empty mesh finder
# ---------------------------------------------------------------------------

class SCT_OT_find_loose(Operator):
    """Select mesh objects with no vertices (truly empty) and, optionally, those
    with vertices/edges but no faces (loose junk from imports)."""
    bl_idname = "object.sct_find_loose"
    bl_label = "Select Loose / Empty Meshes"
    bl_options = {'REGISTER', 'UNDO'}

    dry_run: BoolProperty(default=False, options={'SKIP_SAVE'})

    def execute(self, context):
        props = context.scene.sct_props
        results = []
        for obj in context.view_layer.objects:
            if obj.type != 'MESH' or obj.data is None:
                continue
            me = obj.data
            if len(me.vertices) == 0:
                results.append((obj, "0 verts"))
            elif props.loose_include_faceless and len(me.polygons) == 0:
                results.append((obj, "no faces"))

        count = apply_results(context, results, self.dry_run)
        verb = "would select" if self.dry_run else "selected"
        _set_status(context, f"{count} loose/empty mesh(es) {verb}")
        self.report({'INFO'}, f"{verb} {count} loose/empty mesh object(s).")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# 5) Off-screen (outside all camera frustums)
# ---------------------------------------------------------------------------

class SCT_OT_find_offscreen(Operator):
    """Select mesh objects whose bounding box lies entirely outside every scene
    camera's view frustum (never rendered). Heuristic: tests the 8 bbox corners,
    so objects much larger than the frame may be missed. Use 'Count' for a dry run."""
    bl_idname = "object.sct_find_offscreen"
    bl_label = "Select Off-screen Objects"
    bl_options = {'REGISTER', 'UNDO'}

    dry_run: BoolProperty(default=False, options={'SKIP_SAVE'})

    def execute(self, context):
        scene = context.scene
        cams = [o for o in scene.objects if o.type == 'CAMERA']
        if not cams:
            self.report({'WARNING'}, "No cameras in the scene")
            return {'CANCELLED'}

        results = []
        for obj in context.view_layer.objects:
            if obj.type != 'MESH' or obj.data is None:
                continue
            corners = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
            visible = False
            for cam in cams:
                for corner in corners:
                    ndc = world_to_camera_view(scene, cam, corner)
                    if 0.0 <= ndc.x <= 1.0 and 0.0 <= ndc.y <= 1.0 and ndc.z > 0.0:
                        visible = True
                        break
                if visible:
                    break
            if not visible:
                results.append((obj, "off-screen"))

        count = apply_results(context, results, self.dry_run)
        verb = "would select" if self.dry_run else "selected"
        _set_status(context, f"{count} off-screen object(s) {verb}")
        self.report({'INFO'},
                    f"{verb} {count} off-screen object(s) (heuristic; review before deleting).")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# 6) Select by Base Color
# ---------------------------------------------------------------------------

def get_base_colors(obj):
    """Return a list of Base Color RGBA tuples from every Principled BSDF
    node found in this object's materials."""
    colors = []
    for slot in getattr(obj, "material_slots", []):
        mat = slot.material
        if mat is None or not mat.use_nodes or mat.node_tree is None:
            continue
        for node in mat.node_tree.nodes:
            if node.type == 'BSDF_PRINCIPLED':
                bc = node.inputs.get("Base Color")
                if bc is not None and hasattr(bc, "default_value"):
                    colors.append(tuple(bc.default_value))
    return colors


def colors_match(a, b, tol):
    """Compare RGB only (ignore alpha) within a tolerance."""
    return all(abs(a[i] - b[i]) <= tol for i in range(3))


class SCT_OT_pick_color(Operator):
    """Read the Base Color from the active object into the target color.
    This guarantees an apples-to-apples comparison (same color space)."""
    bl_idname = "object.sct_pick_color"
    bl_label = "Copy Color from Active Object"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        obj = context.active_object
        if obj is None:
            self.report({'WARNING'}, "No active object")
            return {'CANCELLED'}
        cols = get_base_colors(obj)
        if not cols:
            self.report({'WARNING'}, "Active object has no Principled BSDF Base Color")
            return {'CANCELLED'}
        context.scene.sct_props.col_target_color = cols[0]
        self.report({'INFO'}, "Copied Base Color from active object")
        return {'FINISHED'}


class SCT_OT_select_by_color(Operator):
    """Select all objects whose Principled BSDF Base Color matches the target."""
    bl_idname = "object.sct_select_by_color"
    bl_label = "Select by Base Color"
    bl_options = {'REGISTER', 'UNDO'}

    dry_run: BoolProperty(default=False, options={'SKIP_SAVE'})

    def execute(self, context):
        props = context.scene.sct_props
        target = tuple(props.col_target_color)
        tol = props.col_tolerance

        results = []
        for obj in context.view_layer.objects:
            for col in get_base_colors(obj):
                if colors_match(col, target, tol):
                    results.append((obj, "color match"))
                    break

        count = apply_results(context, results, self.dry_run, extend=props.col_extend)
        verb = "would select" if self.dry_run else "selected"
        _set_status(context, f"{count} object(s) {verb} by base color")
        self.report({'INFO'}, f"{verb} {count} object(s) matching the base color")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# 7) Select by Material
# ---------------------------------------------------------------------------

class SCT_OT_select_by_material(Operator):
    """Select objects by material state: name match, no material at all, or an
    empty (missing) material slot. Use 'Count' for a dry run."""
    bl_idname = "object.sct_select_by_material"
    bl_label = "Select by Material"
    bl_options = {'REGISTER', 'UNDO'}

    dry_run: BoolProperty(default=False, options={'SKIP_SAVE'})

    def execute(self, context):
        props = context.scene.sct_props
        mode = props.mat_mode
        needle = props.mat_name.strip().lower()

        results = []
        for obj in context.view_layer.objects:
            slots = getattr(obj, "material_slots", [])
            if mode == 'NAME':
                if not needle:
                    continue
                for slot in slots:
                    if slot.material is not None and needle in slot.material.name.lower():
                        results.append((obj, slot.material.name))
                        break
            elif mode == 'NONE':
                mats = [s.material for s in slots if s.material is not None]
                if not mats:
                    results.append((obj, "no material"))
            elif mode == 'EMPTY_SLOT':
                if any(s.material is None for s in slots) and len(slots) > 0:
                    results.append((obj, "empty slot"))

        count = apply_results(context, results, self.dry_run)
        verb = "would select" if self.dry_run else "selected"
        _set_status(context, f"{count} object(s) {verb} by material")
        self.report({'INFO'}, f"{verb} {count} object(s) by material ({mode}).")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# 8) Unapplied transforms
# ---------------------------------------------------------------------------

def _has_unzeroed_rotation(obj, tol):
    mode = obj.rotation_mode
    if mode == 'QUATERNION':
        q = obj.rotation_quaternion
        return (abs(q.w - 1.0) > tol or abs(q.x) > tol or abs(q.y) > tol or abs(q.z) > tol)
    if mode == 'AXIS_ANGLE':
        return abs(obj.rotation_axis_angle[0]) > tol
    return any(abs(a) > tol for a in obj.rotation_euler)


class SCT_OT_find_untransformed(Operator):
    """Select objects with unapplied scale (not 1,1,1) and/or unapplied rotation
    (not zero). Use 'Count' for a dry run."""
    bl_idname = "object.sct_find_untransformed"
    bl_label = "Select Unapplied Transforms"
    bl_options = {'REGISTER', 'UNDO'}

    dry_run: BoolProperty(default=False, options={'SKIP_SAVE'})

    def execute(self, context):
        props = context.scene.sct_props
        tol = props.xf_tolerance
        results = []
        for obj in context.view_layer.objects:
            if obj.type not in {'MESH', 'CURVE', 'SURFACE', 'FONT', 'META'}:
                continue
            reasons = []
            if props.xf_check_scale and any(abs(s - 1.0) > tol for s in obj.scale):
                reasons.append("scale")
            if props.xf_check_rotation and _has_unzeroed_rotation(obj, tol):
                reasons.append("rot")
            if reasons:
                results.append((obj, "+".join(reasons)))

        count = apply_results(context, results, self.dry_run)
        verb = "would select" if self.dry_run else "selected"
        _set_status(context, f"{count} object(s) with unapplied transforms {verb}")
        self.report({'INFO'}, f"{verb} {count} object(s) with unapplied transforms.")
        return {'FINISHED'}


class SCT_OT_apply_transforms(Operator):
    """Apply rotation & scale to the selected objects (location kept)."""
    bl_idname = "object.sct_apply_transforms"
    bl_label = "Apply Rotation & Scale"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and len(context.selected_objects) > 0

    def execute(self, context):
        count = len(context.selected_objects)
        bpy.ops.object.transform_apply(location=False, rotation=True, scale=True)
        _set_status(context, f"Applied rotation & scale to {count} object(s)")
        self.report({'INFO'}, f"Applied rotation & scale to {count} object(s).")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# 9) Naming cleanup
# ---------------------------------------------------------------------------

_SUFFIX_RE = re.compile(r"(\.\d{3})+$")


def _target_objects(context):
    """Selected objects if any, otherwise all objects in the view layer."""
    sel = [o for o in context.selected_objects]
    return sel if sel else list(context.view_layer.objects)


class SCT_OT_strip_suffixes(Operator):
    """Strip trailing .001/.002 numeric suffixes from object names. Operates on
    selected objects, or all objects if nothing is selected. Blender re-adds a
    suffix if the stripped name would collide with an existing one."""
    bl_idname = "object.sct_strip_suffixes"
    bl_label = "Strip .### Suffixes"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        changed = 0
        for obj in _target_objects(context):
            base = _SUFFIX_RE.sub("", obj.name)
            if base and base != obj.name:
                obj.name = base
                changed += 1
        _set_status(context, f"Stripped suffix on {changed} object(s)")
        self.report({'INFO'}, f"Stripped numeric suffix on {changed} object(s).")
        return {'FINISHED'}


class SCT_OT_rename_selected(Operator):
    """Rename selected objects to the given base name. Blender auto-numbers
    collisions (base, base.001, base.002...)."""
    bl_idname = "object.sct_rename_selected"
    bl_label = "Rename Selected"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return len(context.selected_objects) > 0

    def execute(self, context):
        base = context.scene.sct_props.rename_base.strip()
        if not base:
            self.report({'WARNING'}, "Enter a base name first")
            return {'CANCELLED'}
        count = 0
        for obj in context.selected_objects:
            obj.name = base
            count += 1
        _set_status(context, f"Renamed {count} object(s) to '{base}'")
        self.report({'INFO'}, f"Renamed {count} object(s).")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# 10) Empty viewport resize
# ---------------------------------------------------------------------------

# RNA limits on Object.empty_display_size -- values outside this are rejected.
_EMPTY_SIZE_MIN = 0.0001
_EMPTY_SIZE_MAX = 1000.0


def _fmt_len(context, value):
    """Format a length (in Blender units) using the scene's unit settings."""
    system = context.scene.unit_settings.system
    if system == 'NONE':
        return f"{value:g}"
    try:
        return bpy.utils.units.to_string(system, 'LENGTH', value, precision=4)
    except ValueError:
        return f"{value:g}"


class SCT_OT_resize_empties(Operator):
    """Set the viewport display size of every empty in the scene. Imported CAD
    hierarchies often have huge parent empties whose axes cover the whole model
    and swallow every click -- shrink them so the real objects stay selectable.
    Display size only: object transforms and children are untouched."""
    bl_idname = "object.sct_resize_empties"
    bl_label = "Resize Empties"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        props = context.scene.sct_props
        target = props.emp_display_size

        src = context.selected_objects if props.emp_limit_selected else context.view_layer.objects
        empties = [o for o in src if o.type == 'EMPTY']
        if props.emp_skip_instancers:
            empties = [o for o in empties if o.instance_collection is None]
        if not empties:
            self.report({'WARNING'}, "No empties found")
            return {'CANCELLED'}

        results = []
        changed = 0
        clamped = 0
        print("\n=== Empty Viewport Resize ===")
        for obj in empties:
            size = target
            if props.emp_compensate_scale:
                # On-screen size is display_size x the object's world scale, so
                # divide it out to make every empty look the requested size.
                s = max(abs(v) for v in obj.matrix_world.to_scale())
                if s > 1e-9:
                    size = target / s
            fit = min(max(size, _EMPTY_SIZE_MIN), _EMPTY_SIZE_MAX)
            if fit != size:
                clamped += 1
            if abs(obj.empty_display_size - fit) > 1e-9:
                print(f"'{obj.name}': {obj.empty_display_size:g} -> {fit:g}")
                obj.empty_display_size = fit
                changed += 1
            results.append((obj, _fmt_len(context, fit)))

        _populate_found(context, [(o.name, info) for o, info in results])
        note = f", {clamped} clamped to range" if clamped else ""
        _set_status(context,
                    f"Resized {changed} of {len(empties)} empty/empties to "
                    f"{_fmt_len(context, target)}{note}")
        self.report({'INFO'},
                    f"Set display size on {changed} of {len(empties)} empty/empties{note}.")
        return {'FINISHED'}


class SCT_OT_select_empties(Operator):
    """Select every empty (or list them with 'Count' for an undo-safe dry run)."""
    bl_idname = "object.sct_select_empties"
    bl_label = "Select Empties"
    bl_options = {'REGISTER', 'UNDO'}

    dry_run: BoolProperty(default=False, options={'SKIP_SAVE'})

    def execute(self, context):
        props = context.scene.sct_props
        results = []
        for obj in context.view_layer.objects:
            if obj.type != 'EMPTY':
                continue
            if props.emp_skip_instancers and obj.instance_collection is not None:
                continue
            results.append((obj, _fmt_len(context, obj.empty_display_size)))

        count = apply_results(context, results, self.dry_run)
        verb = "would select" if self.dry_run else "selected"
        _set_status(context, f"{count} empty/empties {verb}")
        self.report({'INFO'}, f"{verb} {count} empty/empties.")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Statistics dashboard
# ---------------------------------------------------------------------------

def _count_orphans():
    """Count 0-user data-blocks across the common data types (what a purge frees)."""
    total = 0
    for coll in (bpy.data.meshes, bpy.data.materials, bpy.data.images,
                 bpy.data.textures, bpy.data.node_groups, bpy.data.armatures,
                 bpy.data.curves):
        total += sum(1 for d in coll if d.users == 0 and not d.use_fake_user)
    return total


class SCT_OT_refresh_stats(Operator):
    """Compute scene statistics and estimated memory savings. Triangle counting
    evaluates every mesh (modifiers included), so this may take a moment on
    heavy scenes -- it only runs when you click."""
    bl_idname = "object.sct_refresh_stats"
    bl_label = "Refresh Statistics"
    bl_options = {'REGISTER'}

    def execute(self, context):
        st = context.scene.sct_stats
        props = context.scene.sct_props
        view_objs = list(context.view_layer.objects)

        st.objects = len(view_objs)
        st.mesh_objects = sum(1 for o in view_objs if o.type == 'MESH')

        # Evaluated triangle count (respects modifiers).
        dg = context.evaluated_depsgraph_get()
        tris = 0
        for obj in view_objs:
            if obj.type != 'MESH':
                continue
            eo = obj.evaluated_get(dg)
            me = eo.to_mesh()
            me.calc_loop_triangles()
            tris += len(me.loop_triangles)
            eo.to_mesh_clear()
        st.triangles = tris

        st.materials = len(bpy.data.materials)
        st.meshes = len(bpy.data.meshes)
        st.orphans = _count_orphans()

        # Potential savings: collapsing unlinked duplicate mesh data-blocks.
        groups = find_dupe_groups(view_objs, props.dup_precision)
        saved = 0
        dupe_groups = 0
        for sig, objs, dcount in groups:
            if dcount > 1:
                dupe_groups += 1
                seen = {}
                for o in objs:
                    seen[o.data.name] = o.data
                distinct = list(seen.values())
                for d in distinct[1:]:  # keep one, free the rest
                    saved += mesh_bytes(d)
        st.dupe_groups = dupe_groups
        st.link_saved_bytes = saved
        st.valid = True

        _set_status(context, "Statistics refreshed")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Shared utilities
# ---------------------------------------------------------------------------

class SCT_OT_delete_selected(Operator):
    """Delete the currently selected objects. Run after a Find/Select step, once
    you've reviewed the selection. DESTRUCTIVE -- but undoable (Ctrl+Z)."""
    bl_idname = "object.sct_delete_selected"
    bl_label = "Delete Selected"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and len(context.selected_objects) > 0

    def execute(self, context):
        count = len(context.selected_objects)
        bpy.ops.object.delete(use_global=False)
        _populate_found(context, [])
        _set_status(context, f"Deleted {count} object(s)")
        self.report({'INFO'}, f"Deleted {count} object(s)")
        return {'FINISHED'}


class SCT_OT_select_none(Operator):
    """Deselect every object in the view layer."""
    bl_idname = "object.sct_select_none"
    bl_label = "Select None"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        _deselect_all(context)
        _set_status(context, "Selection cleared")
        return {'FINISHED'}


class SCT_OT_purge_orphans(Operator):
    """Purge orphaned (0-user) data-blocks to reclaim memory. Natural follow-up
    after linking duplicates. Recursive."""
    bl_idname = "object.sct_purge_orphans"
    bl_label = "Purge Orphan Data"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        try:
            bpy.ops.outliner.orphans_purge(
                do_local_ids=True, do_linked_ids=True, do_recursive=True)
        except RuntimeError as exc:
            self.report({'WARNING'}, f"Purge failed: {exc}")
            return {'CANCELLED'}
        _set_status(context, "Purged orphan data-blocks")
        self.report({'INFO'}, "Purged orphaned data-blocks.")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Properties
# ---------------------------------------------------------------------------

class SCT_Stats(PropertyGroup):
    valid: BoolProperty(default=False)
    objects: IntProperty(default=0)
    mesh_objects: IntProperty(default=0)
    triangles: IntProperty(default=0)
    materials: IntProperty(default=0)
    meshes: IntProperty(default=0)
    orphans: IntProperty(default=0)
    dupe_groups: IntProperty(default=0)
    link_saved_bytes: IntProperty(default=0)


class SCT_Props(PropertyGroup):
    # -- Duplicate meshes --
    dup_precision: IntProperty(
        name="Decimal Precision",
        default=5, min=0, max=8,
        description="Decimal places coordinates are rounded to before comparing. "
                    "Lower this to catch near-duplicates with tiny float drift.",
    )
    dup_include_linked: BoolProperty(
        name="Include already-linked groups",
        default=False,
        description="If off (default), only report groups whose objects use "
                    "separate mesh data-blocks (the unlinked duplicates).",
    )
    inst_all_groups: BoolProperty(
        name="Instance all identical groups",
        default=True,
        description="On: convert every identical-geometry group to instances. "
                    "Off: only convert unlinked-duplicate groups.",
    )
    join_group_by: EnumProperty(
        name="Group by",
        default='PARENT',
        items=[
            ('PARENT', "Same parent",
             "Only join copies that share a parent (the sub-assembly empty). Keeps the "
             "hierarchy, so each sub-assembly can still be hidden or culled on its own"),
            ('SCENE', "Whole scene",
             "Join every copy of a mesh into one object wherever it sits. Fewest objects, "
             "but copies from unrelated sub-assemblies end up in one object"),
        ],
        description="Which copies are joined together. Copies in different collections "
                    "are never joined",
    )
    join_max_tris: IntProperty(
        name="Max Triangles per Copy",
        default=2000, min=0, soft_max=50000,
        description="Skip meshes heavier than this. Each joined copy stores its own "
                    "triangles, so joining heavy parts costs a lot of memory for few "
                    "objects saved. 0 = no limit",
    )
    join_limit_selected: BoolProperty(
        name="Limit to selected objects",
        default=False,
        description="Only join copies that are currently selected, e.g. one sub-assembly",
    )

    # -- Overlapping duplicates --
    ovl_precision: IntProperty(
        name="Transform Precision",
        default=4, min=0, max=6,
        description="Decimal places the world matrix is rounded to before comparing. "
                    "Lower this if copies placed almost-but-not-exactly together aren't grouping.",
    )
    ovl_select_all: BoolProperty(
        name="Select all in group (incl. the keeper)",
        default=False,
        description="Off (default): select only the extras so a delete leaves one copy. "
                    "On: select every object in each overlapping group.",
    )

    # -- Internal objects --
    int_threshold: FloatProperty(
        name="Inside Threshold (%)",
        default=100.0, min=0.0, max=100.0,
        description="Percent of an object's sampled vertices that must test as inside "
                    "another object for it to count as internal",
    )
    int_max_samples: IntProperty(
        name="Max Sample Points",
        default=200, min=8, max=5000,
        description="Cap on how many vertices of each object are tested (for speed)",
    )
    int_robust: BoolProperty(
        name="Multi-ray (more accurate, slower)",
        default=True,
        description="Cast 3 rays per point and majority-vote. Reduces errors on tricky geometry.",
    )
    int_limit_selected: BoolProperty(
        name="Limit to selected objects",
        default=False,
        description="Only consider currently selected objects (faster on big scenes)",
    )

    # -- Loose / empty --
    loose_include_faceless: BoolProperty(
        name="Also flag meshes with no faces",
        default=True,
        description="Include meshes that have verts/edges but zero polygons",
    )

    # -- Base color --
    col_target_color: FloatVectorProperty(
        name="Color",
        subtype='COLOR', size=4,
        default=(1.0, 1.0, 1.0, 1.0),
        min=0.0, max=1.0,
        description="Click the swatch to open the picker. "
                    "You can paste a hex code into the 'Hex' field there.",
    )
    col_tolerance: FloatProperty(
        name="Tolerance",
        default=0.02, min=0.0, max=1.0,
        description="How close a Base Color must be to count as a match. "
                    "Raise this if exact-looking colors aren't matching.",
    )
    col_extend: BoolProperty(
        name="Extend selection",
        default=False,
        description="Add to the current selection instead of replacing it",
    )

    # -- Material --
    mat_mode: EnumProperty(
        name="Mode",
        default='NAME',
        items=[
            ('NAME', "Name contains", "Objects with a material whose name contains the text"),
            ('NONE', "No material", "Objects with no material assigned at all"),
            ('EMPTY_SLOT', "Empty slot", "Objects that have an empty (missing) material slot"),
        ],
        description="How to match objects by their materials",
    )
    mat_name: StringProperty(
        name="Material name",
        default="",
        description="Substring to look for in material names (case-insensitive)",
    )

    # -- Transforms --
    xf_tolerance: FloatProperty(
        name="Tolerance",
        default=0.0001, min=0.0, max=1.0, precision=5,
        description="How far from identity a transform can be before it's flagged",
    )
    xf_check_scale: BoolProperty(
        name="Flag unapplied scale", default=True,
        description="Flag objects whose scale is not (1, 1, 1)",
    )
    xf_check_rotation: BoolProperty(
        name="Flag unapplied rotation", default=True,
        description="Flag objects whose rotation is not zero",
    )

    # -- Empties --
    emp_display_size: FloatProperty(
        name="Display Size",
        default=0.008,  # 8 mm in Blender units
        min=_EMPTY_SIZE_MIN, max=_EMPTY_SIZE_MAX,
        precision=4, step=1,
        subtype='DISTANCE', unit='LENGTH',
        description="Viewport display size to set on every empty. Shown in the "
                    "scene's units -- type '8mm' to enter it directly",
    )
    emp_limit_selected: BoolProperty(
        name="Limit to selected objects",
        default=False,
        description="Only resize the empties that are currently selected",
    )
    emp_compensate_scale: BoolProperty(
        name="Compensate for object scale",
        default=False,
        description="An empty's on-screen size is its display size times its world "
                    "scale. Turn this on so scaled empties (common in CAD imports) "
                    "still end up the requested size on screen",
    )
    emp_skip_instancers: BoolProperty(
        name="Skip collection instances",
        default=True,
        description="Leave empties that instance a collection alone -- resizing "
                    "those only changes their axes gizmo, not the instanced geometry",
    )

    # -- Naming --
    rename_base: StringProperty(
        name="Base name",
        default="",
        description="New base name for the selected objects (Blender auto-numbers collisions)",
    )


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------

CATEGORY = "Cleanup"


def _dry_and_run(layout, idname, count_text="Count", run_text="Select", run_icon='RESTRICT_SELECT_OFF'):
    """Draw a paired 'Count (dry run)' + 'Select' button row for a find operator."""
    row = layout.row(align=True)
    op = row.operator(idname, text=count_text, icon='ZOOM_SELECTED')
    op.dry_run = True
    op = row.operator(idname, text=run_text, icon=run_icon)
    op.dry_run = False


class SCT_PT_main(Panel):
    bl_label = "Scene Cleanup Toolkit"
    bl_idname = "SCT_PT_main"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = CATEGORY

    def draw(self, context):
        layout = self.layout
        scene = context.scene

        box = layout.box()
        box.label(text=scene.sct_result or "Ready.", icon='INFO')

        sel = len(context.selected_objects)
        col = layout.column(align=True)
        col.label(text=f"{sel} object(s) selected", icon='RESTRICT_SELECT_OFF')
        row = col.row(align=True)
        row.operator("object.sct_select_none", icon='X', text="None")
        row.operator("object.sct_delete_selected", icon='TRASH', text="Delete")
        col.operator("object.sct_purge_orphans", icon='ORPHAN_DATA')

        # Clickable results list
        if len(scene.sct_found):
            layout.separator()
            layout.label(text="Results (click to jump):", icon='PRESET')
            layout.template_list("SCT_UL_found", "", scene, "sct_found",
                                 scene, "sct_found_index", rows=6)

        layout.separator()
        layout.label(text="Expand a tool below:", icon='TOOL_SETTINGS')


class _SCT_ChildPanel(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = CATEGORY
    bl_parent_id = "SCT_PT_main"
    bl_options = {'DEFAULT_CLOSED'}


class SCT_PT_stats(_SCT_ChildPanel):
    bl_label = "Statistics Dashboard"
    bl_idname = "SCT_PT_stats"
    bl_order = 0
    bl_options = set()  # open by default

    def draw_header(self, context):
        self.layout.label(icon='GRAPH')

    def draw(self, context):
        layout = self.layout
        st = context.scene.sct_stats
        layout.operator("object.sct_refresh_stats", icon='FILE_REFRESH')
        if not st.valid:
            layout.label(text="Click refresh to compute.", icon='INFO')
            return

        def stat(label, value, icon='NONE'):
            row = layout.row()
            split = row.split(factor=0.62)
            split.label(text=label, icon=icon)
            sub = split.row()
            sub.alignment = 'RIGHT'
            sub.label(text=value)

        stat("Objects", f"{st.objects:,}", 'OBJECT_DATA')
        stat("Mesh objects", f"{st.mesh_objects:,}", 'MESH_DATA')
        stat("Triangles", f"{st.triangles:,}", 'MESH_ICOSPHERE')
        stat("Mesh data-blocks", f"{st.meshes:,}", 'MESH_CUBE')
        stat("Materials", f"{st.materials:,}", 'MATERIAL')
        stat("Orphan data-blocks", f"{st.orphans:,}", 'ORPHAN_DATA')
        layout.separator()
        stat("Duplicate groups", f"{st.dupe_groups:,}", 'DUPLICATE')
        box = layout.box()
        row = box.row()
        row.label(text="Est. saved by linking:", icon='LINKED')
        sub = row.row()
        sub.alignment = 'RIGHT'
        sub.label(text=_fmt_bytes(st.link_saved_bytes))


class SCT_PT_duplicates(_SCT_ChildPanel):
    bl_label = "Unlinked Duplicate Meshes"
    bl_idname = "SCT_PT_duplicates"
    bl_order = 1

    def draw_header(self, context):
        self.layout.label(icon='MESH_DATA')

    def draw(self, context):
        layout = self.layout
        props = context.scene.sct_props
        layout.label(text="Same geometry, separate mesh data.")
        layout.prop(props, "dup_precision")
        layout.prop(props, "dup_include_linked")
        _dry_and_run(layout, "object.sct_find_duplicates")
        layout.separator()
        layout.label(text="Optional cleanup:", icon='LINKED')
        layout.operator("object.sct_link_duplicates", icon='LINKED')
        layout.separator()
        layout.label(text="Convert to true instances:", icon='OUTLINER_OB_GROUP_INSTANCE')
        layout.prop(props, "inst_all_groups")
        layout.operator("object.sct_instance_duplicates", icon='OUTLINER_OB_GROUP_INSTANCE')
        layout.separator()
        layout.label(text="Merge copies into one object:", icon='AUTOMERGE_ON')
        layout.prop(props, "join_group_by")
        layout.prop(props, "join_max_tris")
        layout.prop(props, "join_limit_selected")
        _dry_and_run(layout, "object.sct_join_duplicates", run_text="Join", run_icon='AUTOMERGE_ON')
        layout.separator()
        layout.operator("object.sct_purge_orphans", icon='ORPHAN_DATA')


class SCT_PT_overlaps(_SCT_ChildPanel):
    bl_label = "Overlapping Duplicates"
    bl_idname = "SCT_PT_overlaps"
    bl_order = 2

    def draw_header(self, context):
        self.layout.label(icon='DUPLICATE')

    def draw(self, context):
        layout = self.layout
        props = context.scene.sct_props
        layout.label(text="Linked data stacked at same transform.")
        layout.prop(props, "ovl_precision")
        layout.prop(props, "ovl_select_all")
        _dry_and_run(layout, "object.sct_find_overlaps")
        layout.separator()
        layout.label(text="Merge instead of delete:", icon='AUTOMERGE_ON')
        layout.operator("object.sct_join_overlaps", icon='AUTOMERGE_ON')


class SCT_PT_internal(_SCT_ChildPanel):
    bl_label = "Internal (Hidden) Objects"
    bl_idname = "SCT_PT_internal"
    bl_order = 3

    def draw_header(self, context):
        self.layout.label(icon='MOD_SOLIDIFY')

    def draw(self, context):
        layout = self.layout
        props = context.scene.sct_props
        layout.label(text="Objects fully inside another's volume.")
        layout.prop(props, "int_threshold")
        layout.prop(props, "int_max_samples")
        layout.prop(props, "int_robust")
        layout.prop(props, "int_limit_selected")
        _dry_and_run(layout, "object.sct_find_internal")


class SCT_PT_loose(_SCT_ChildPanel):
    bl_label = "Loose / Empty Meshes"
    bl_idname = "SCT_PT_loose"
    bl_order = 4

    def draw_header(self, context):
        self.layout.label(icon='MESH_PLANE')

    def draw(self, context):
        layout = self.layout
        props = context.scene.sct_props
        layout.label(text="Zero-vertex or faceless import junk.")
        layout.prop(props, "loose_include_faceless")
        _dry_and_run(layout, "object.sct_find_loose")


class SCT_PT_offscreen(_SCT_ChildPanel):
    bl_label = "Off-screen Objects"
    bl_idname = "SCT_PT_offscreen"
    bl_order = 5

    def draw_header(self, context):
        self.layout.label(icon='CAMERA_DATA')

    def draw(self, context):
        layout = self.layout
        layout.label(text="Outside every camera frustum.")
        layout.label(text="Heuristic: tests bbox corners.", icon='ERROR')
        _dry_and_run(layout, "object.sct_find_offscreen")


class SCT_PT_color(_SCT_ChildPanel):
    bl_label = "Select by Base Color"
    bl_idname = "SCT_PT_color"
    bl_order = 6

    def draw_header(self, context):
        self.layout.label(icon='COLOR')

    def draw(self, context):
        layout = self.layout
        props = context.scene.sct_props
        layout.prop(props, "col_target_color")
        layout.operator("object.sct_pick_color", icon='EYEDROPPER')
        layout.prop(props, "col_tolerance")
        layout.prop(props, "col_extend")
        _dry_and_run(layout, "object.sct_select_by_color")


class SCT_PT_material(_SCT_ChildPanel):
    bl_label = "Select by Material"
    bl_idname = "SCT_PT_material"
    bl_order = 7

    def draw_header(self, context):
        self.layout.label(icon='MATERIAL')

    def draw(self, context):
        layout = self.layout
        props = context.scene.sct_props
        layout.prop(props, "mat_mode")
        if props.mat_mode == 'NAME':
            layout.prop(props, "mat_name")
        _dry_and_run(layout, "object.sct_select_by_material")


class SCT_PT_transforms(_SCT_ChildPanel):
    bl_label = "Unapplied Transforms"
    bl_idname = "SCT_PT_transforms"
    bl_order = 8

    def draw_header(self, context):
        self.layout.label(icon='ORIENTATION_LOCAL')

    def draw(self, context):
        layout = self.layout
        props = context.scene.sct_props
        layout.prop(props, "xf_check_scale")
        layout.prop(props, "xf_check_rotation")
        layout.prop(props, "xf_tolerance")
        _dry_and_run(layout, "object.sct_find_untransformed")
        layout.separator()
        layout.operator("object.sct_apply_transforms", icon='CHECKMARK')


class SCT_PT_naming(_SCT_ChildPanel):
    bl_label = "Naming Cleanup"
    bl_idname = "SCT_PT_naming"
    bl_order = 9

    def draw_header(self, context):
        self.layout.label(icon='SORTALPHA')

    def draw(self, context):
        layout = self.layout
        props = context.scene.sct_props
        layout.label(text="Selected objects, or all if none.")
        layout.operator("object.sct_strip_suffixes", icon='TRASH')
        layout.separator()
        layout.prop(props, "rename_base")
        layout.operator("object.sct_rename_selected", icon='SORTALPHA')


class SCT_PT_empties(_SCT_ChildPanel):
    bl_label = "Empty Viewport Resize"
    bl_idname = "SCT_PT_empties"
    bl_order = 10

    def draw_header(self, context):
        self.layout.label(icon='EMPTY_DATA')

    def draw(self, context):
        layout = self.layout
        props = context.scene.sct_props
        layout.label(text="Shrink oversized parent empties.")
        layout.prop(props, "emp_display_size")
        layout.prop(props, "emp_limit_selected")
        layout.prop(props, "emp_compensate_scale")
        layout.prop(props, "emp_skip_instancers")
        layout.operator("object.sct_resize_empties", icon='EMPTY_DATA')
        layout.separator()
        _dry_and_run(layout, "object.sct_select_empties")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

classes = (
    SCT_FoundItem,
    SCT_Stats,
    SCT_Props,
    SCT_UL_found,
    # operators
    SCT_OT_find_duplicates,
    SCT_OT_link_duplicates,
    SCT_OT_instance_duplicates,
    SCT_OT_join_duplicates,
    SCT_OT_refresh_stats,
    SCT_OT_find_overlaps,
    SCT_OT_join_overlaps,
    SCT_OT_find_internal,
    SCT_OT_find_loose,
    SCT_OT_find_offscreen,
    SCT_OT_pick_color,
    SCT_OT_select_by_color,
    SCT_OT_select_by_material,
    SCT_OT_find_untransformed,
    SCT_OT_apply_transforms,
    SCT_OT_strip_suffixes,
    SCT_OT_rename_selected,
    SCT_OT_resize_empties,
    SCT_OT_select_empties,
    SCT_OT_delete_selected,
    SCT_OT_select_none,
    SCT_OT_purge_orphans,
    # panels
    SCT_PT_main,
    SCT_PT_stats,
    SCT_PT_duplicates,
    SCT_PT_overlaps,
    SCT_PT_internal,
    SCT_PT_loose,
    SCT_PT_offscreen,
    SCT_PT_color,
    SCT_PT_material,
    SCT_PT_transforms,
    SCT_PT_naming,
    SCT_PT_empties,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.sct_props = PointerProperty(type=SCT_Props)
    bpy.types.Scene.sct_stats = PointerProperty(type=SCT_Stats)
    bpy.types.Scene.sct_result = StringProperty(default="")
    bpy.types.Scene.sct_found = CollectionProperty(type=SCT_FoundItem)
    bpy.types.Scene.sct_found_index = IntProperty(default=0, update=_on_found_index)


def unregister():
    del bpy.types.Scene.sct_found_index
    del bpy.types.Scene.sct_found
    del bpy.types.Scene.sct_result
    del bpy.types.Scene.sct_stats
    del bpy.types.Scene.sct_props
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
