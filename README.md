# Scene Cleanup Toolkit

Scene cleanup and selection helpers for heavy CAD and machine scenes in Blender, all in one
sidebar tab, with a clickable results list.

**Where:** View3D > Sidebar (N) > Cleanup

- **Statistics dashboard** with a refresh button.
- **Unlinked duplicate meshes:** find objects that carry identical mesh copies, link each group
  to one shared mesh, or turn the groups into collection instances.
- **Join Copies into One Object:** fewer objects for VR and real-time exports.
- **Overlapping duplicates:** select, delete, or join and weld linked duplicates that sit on
  top of each other.
- **Internal (hidden) objects:** select parts that are fully enclosed by other parts.
- **Loose / empty meshes** and **off-screen objects** (outside the camera view).
- **Select by base color** or **by material**, including copying the colour from the active object.
- **Unapplied transforms:** find objects with rotation or scale not applied, and apply them.
- **Naming cleanup:** strip `.001`-style suffixes, rename the selection.
- **Empty viewport resize:** select empties and resize their display size.
- **Purge orphan data**, delete selected, select none.

## Requirements

Blender 3.0 or newer.

## Install

1. Open `scene_cleanup_toolkit.py` above and click **Download raw file**.
2. In Blender: **Edit > Preferences > Add-ons**, open the drop-down at the top right,
   choose **Install from Disk...**, pick `scene_cleanup_toolkit.py` and tick the add-on to enable it.

## License

GPL-3.0-or-later, see [LICENSE](LICENSE).

Made by Sanket Dhone, developed with Claude Code.
