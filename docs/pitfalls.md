<!-- Budget 15 KB. Verified traps of Toolbag's Python API and of running a plugin server; read before writing code against mset. Full? Split by topic (scene, materials, baker, render), do not append. -->
# Pitfalls: Marmoset Toolbag's Python API and plugin servers

Unless noted, observations are from Toolbag 5.0.2.2 (`getToolbagVersion()` = 5022) on Windows,
either in this project (dates 29.10.2026) or in its private predecessor (dates in September
and October 2026). "Docs" means https://marmoset.co/python/reference5.html, which describes
build 5.03.

## Windows Toolbag 5.00.7 (5007)

This build rejects assignment to `onFrameUpdate` with `AttributeError`. Periodic
ticks arrived about every 250 ms. Letting the HTTP workers run for 2 ms before
dispatch and 1 ms after completion allowed the client to leave the window inactive.
The client sends one HTTP request without a separate TCP connection probe.

Measured through the installed stdio server on an empty default scene (4 objects).
Each cell is the median of 10 sequential requests, in milliseconds. Window state
was checked before and after each request. All 80 calls succeeded.

| Query | Unfocused | Minimized |
| --- | ---: | ---: |
| health | 250.1 | 249.7 |
| status | 252.4 | 250.1 |
| scene_info | 257.0 | 250.2 |
| read_batch (10 scene.info reads) | 254.6 | 257.2 |

These samples cover consecutive reads on an idle scene. After a longer pause a
separate background request timed out and the host responded again on activation.
The client now allows an idle-only wakeup after a 1.5 s background window. The
samples do not predict throughput during baking, loading or modal dialogs.

## Running plugin code (5022)

- **Toolbag runs Python at full speed only while its window has focus.** Not just
  `onPeriodicUpdate`: a plugin's background threads slow down too, the HTTP thread
  included. Measured 30.10.2026 with the window visible on another monitor: a read-only
  call took 2.5 to 3.6 s in the background (once 12 s); posting window messages (`WM_NULL`,
  `WM_MOUSEMOVE`, redraws) gained half a second at most. Earlier runs, presumably minimized
  or covered, never answered. An action, once started, runs to its end inside one callback,
  focus or not. The client therefore brings Toolbag forward only while a call waits, only
  after 1.5 s without user input (`GetLastInputInfo`; the Alt press that makes Windows
  accept the switch counts as input and is left out), and hands the focus back once the
  plugin reports the action running (`~/.toolbag-mcp/job.json`): `toolbag_mcp/focus.py`.
  The window is found by process name (`toolbag.exe`), because browser tabs can carry the
  same title.
- **While Toolbag is busy, the plugin's port fills up.** Loading a large scene stops all
  plugin threads; connections then wait in the socket's backlog, which is 5 by default in
  `socketserver`, and every further connection is refused (`WinError 10061`), so the port
  looks dead although Toolbag runs (30.10.2026). The plugin sets the queue to 64; the client
  tells "busy" from "gone" by the process id in `plugin.json`.
- **Only one plugin may set `mset.callbacks.onPeriodicUpdate`.** Two plugins with their own
  callback stop each other; chaining did not help (24.09.2026). Never run Toolbag MCP next
  to another such plugin. `toolbag-mcp doctor` lists installed plugins that use the callback.
- **`newScene()` and `loadScene()` crash Toolbag when more Python runs in the same callback
  tick** (access violation in toolbag.exe, 29.10.2026). Marmoset's own example calls
  `loadScene` at script top level only. The plugin runs these two calls as the very last
  statement of a tick and reports the new scene in the next tick (`plugin/__main__.py`,
  `_drain`). Frame ticks only service allowlisted reads and skip both phases of scene
  transitions and quitting. Periodic ticks remain authoritative for all writes.
- **`newScene()` can still crash on a large scene** (30.10.2026, access violation at
  `toolbag.exe+0xaa8754`): a bake scene with 334 meshes and a 790 MB file, freshly loaded
  with skew masks, baked into two 4096 texture sets, then saved. Five `newScene` calls on
  the same scene that day passed, one of them after the same load and bake, so it is not a
  fixed sequence. The same address crashed a load of a hand-patched scene file on
  24.09.2026, so it lies in Toolbag's own scene teardown, not in Python. Nine minutes
  earlier Windows had reported "out of virtual memory" and Toolbag died in the graphics
  driver: little free commit is the likely trigger. Save before `scene.new`/`scene.load`
  on large scenes and restart Toolbag between heavy rebuilds. Toolbag empties its
  `log.txt` at every start; the trace is in the Windows event log (Application, "Application
  Error", plus a WER report under `C:\ProgramData\Microsoft\Windows\WER\ReportArchive`).
- **`http.server` sets `allow_reuse_address`, and on Windows that lets a second plugin
  instance bind the same port.** Requests then land in whichever instance accepted first,
  and the one that is not in front never answers. The plugin sets it to False, so a second
  instance fails loudly ("Cannot listen on port").
- **A plugin lives as long as it has a window.** `onShutdownPlugin` runs when the user closes
  it; the plugin removes its state file there. A plugin restarted inside the same Toolbag
  session keeps old modules in `sys.modules`, hence the `importlib.reload` at start.
- **Closing the window with its title bar X runs `onShutdownPlugin` while the window is
  being torn down:** writing to one of its UI elements there crashed Toolbag every time
  (30.10.2026); a Stop button that calls `shutdownPlugin()` itself does not. The handler
  therefore unhooks the callbacks first and touches no UI element.
- **Packaged apps see `%LOCALAPPDATA%` redirected** (MSIX, for example Claude Desktop from
  the Microsoft Store): what such a process writes there lands in the package's own
  container and Toolbag never sees it, and vice versa. The plugin therefore writes its
  state to `~/.toolbag-mcp/`, and `toolbag-mcp install` must run from a normal shell when the
  MCP client is such an app (the junction then exists only inside the container otherwise).
- **Plugin folder:** user plugins live in `%LOCALAPPDATA%\Marmoset Toolbag 5\plugins`, not
  under Documents; the docs' `data/plugins` is `data\plugin` in the installation. A folder
  with `__main__.py` appears in the Plugins menu under the folder's name; a junction works.
  `toolbag.exe "<path>\__main__.py"` runs a plugin at start without the menu.

## Scene and objects

- **Never set `SubMeshObject.visible`.** It sets a flag after which Toolbag bakes the whole
  scene grainy and single parts empty; on `MeshObject` the same flag crashed Toolbag on
  load (24.09.2026). Toggle groups and a bake project's High/Low nodes; the meshes follow and
  report the effective state. The actions refuse submeshes and need `allow_mesh` for meshes.
- **Reading `MeshObject.mesh` and saving afterwards** writes low meshes without attribute 7
  (cage direction per vertex). Toolbag recomputes it on load; still, save before reading
  mesh data, not after. Only `baker.replace_low` and `baker.low_mesh_data` read mesh data.
- **`saveScene()` with backslashes breaks Toolbag's autosave**: it then appends the whole
  path to its autosave folder (24.09.2026). `scene.save` passes forward slashes.
- **`importModel()` wraps the file in an `ExternalObject` named after the full path.** For
  high and low from separate files: import both, move the meshes under a group's Low and
  High nodes (`object.set_parent`), delete the empty roots (30.10.2026).
- **Transforms are in scene units** (`getSceneUnitScale()` = 0.01 for a centimetre scene);
  bounds come as `[min_xyz, max_xyz]`, `None` for objects without geometry.
- `groupObjects()` returns nothing in 5.02; the new group is found by comparing uids
  before and after. `duplicate()` of a camera works; a duplicated object inside a bake
  group confuses the baker, so duplicate outside of it.
- **Hidden High nodes:** the Quick Loader creates the High node of a group hidden
  (`visible = False`); bakes still use it because `useHiddenMeshes` defaults to True.
- **`dir()` on an mset object lists its real attributes**, and a build may have fewer than
  the docs: a 5.02 `LightObject` has 17 (no `shape`, `physicalUnits`,
  `physicalConserveEnergy`, `lightScaling`, `normalize`, `profile*`), a `FogObject` only
  `color`, `density`, `opacity`. The actions union `dir()` with the documented names and
  keep what `hasattr` confirms; `object.attributes` shows the result.
- **`SkyBoxObject.rotation` is a plain float** (degrees), not a transform: the sky is no
  `TransformObject`. Loading Marmoset's `data/sky/blank.tbsky` sets `mode` to
  `'ambient sky'`.

## Render and timeline

- **`images.outputPath` defaults to the user's Desktop**; set it before `renderImages()`,
  which writes `tbrender.png` there. `renderCamera(path, w, h, ...)` writes exactly the
  requested size (320x240 raster in 0.15 s); `options.renderer` reads `'Raster'`
  (capitalised), an unsaved scene lists only the render pass `'Full Quality'`.
- A fresh scene's timeline has 300 frames at 30 fps.

## Materials

- **`Material.getSubroutine()` with an unknown slot name raises** (`IndexError` surfaces as
  `SystemError`); an empty slot returns `None`. Slot names for `setSubroutine` are
  `subdivision, displacement, surface, microsurface, albedo, diffusion, reflectivity,
  reflection, clearcoat reflection, clearcoat microsurface, clearcoat reflectivity,
  occlusion, emissive, transparency, texture` (note `emissive`, while the attribute is
  `Material.emission`).
- **Field names carry a qualifier after a semicolon when a label repeats** within a shader:
  `Invert;roughness`, `Channel;specular`, `Color;fresnel`. `getFieldNames()` returns them
  exactly so; use them verbatim in `setField`.
- **Textures have no reload.** To make Toolbag re-read a changed file, clear the field
  (`setField(name, None)`) and set a new `Texture(path)`. `Texture.path` is read-only.
  `setField` accepts lists for colours (`[1, 0.5, 0.25]`), numbers, booleans and strings.
- **Cutout masks:** set the transparency slot to `Cutout`, `Use Albedo Alpha` off, `Channel`
  0 (red), then the Alpha Map, with sRGB off. Otherwise Toolbag ignores the map or reads a
  missing alpha channel as opaque (02.10.2026).
- `importMaterial()` and `Material.exportFile()` round-trip a `.tbmat`; a material cannot be
  renamed through the import, pass `name` instead.

## Baker

- **Map suffixes differ from the display names:** `normal` (not `normals`), `normalobj`,
  `height`, `position`, `curve`, `convex`, `cavity`, `ao`, `ao2`, `thickness`,
  `bentnormal`, `bentnormalobj`, `uvisland`, `matid`, `objid`, `grpid`, `alphamask`,
  `complete`, `diffuse`, `specular`, `indirect`, and more. The actions accept suffix,
  class name and display name, with or without a plural s. `getMap()` with an unknown
  name writes an error into Toolbag's log, so it is tried last.
- **5.02 lacks what the 5.03 docs list:** `BakerObject.geometryMode`, `interactive` and
  `getMapPath()` do not exist; `multipleTextureSets` and `edgePadding = "Custom"` from the
  bundled examples are gone. Output paths are therefore computed as
  `<outputPath stem>_<suffix><ext>`, which matches what the bake writes.
- **Texture set and UDIM getters raise** (`tileMode must be Multiple mode`) unless
  `tileMode` is 1 or 2 respectively; the actions return `null` for them otherwise.
- **Cage offsets read as a large negative sentinel while automatic**; after
  `estimateOffset()` they still do. The actions report `null` for "automatic". Setting the
  sentinel (`-1000000`) back through `object.set_attributes` returns to automatic.
- **Cage offsets are in scene units** (centimetres at unit scale 0.01). On a stack of planes
  cutting through the high poly (track links), the alpha mask is already as full at 0.1 cm
  as with the automatic cage (30.10.2026): the cage cannot keep the far side out there.
- **Skew masks are not in the Python API**, only in the scene file: a `BDSOdm<i>` block (DDS,
  L16) behind each low target's `DBakeSO` block, format in `toolbag_mcp/tbscene.py`. Written
  that way since 24.09.2026 at 512 and 1024 and baked as expected; 2048 is unverified.
- **The Quick Loader pairs objects by name stem** (`<stem>_low` / `<stem>_high`). A mismatch
  yields a group without High and an empty bake (16 KB PNGs). Check the groups after loading.
- **`bake()` from Python is synchronous, never interactive, fast** (2048², 20 parts under a
  second) and deterministic: the same input gives byte-identical files, so trial bakes can
  be compared.
- **Replacing low geometry re-baked on its own once** (29.10.2026): after
  `baker.replace_low` (import, mesh assignment, delete import) the output files were
  rewritten without a bake call. Not yet understood; do not rely on output timestamps.
- `edgePadding` takes `'None'`, `'Moderate'`, `'Extreme'`; `outputBits` 8, 16 or 32;
  `outputPath` may be relative to the scene file, so pass absolute paths.
