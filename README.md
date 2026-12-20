# Plotter Studio

Local Python SVG-to-G-code converter with a browser-based preview and timeline scrubber.

## Start

1. Install Python 3.9+.
2. Open a terminal in this folder and install the geometry library:

   ```sh
   python -m pip install -r requirements.txt
   ```

3. Start the app:

   ```sh
   python plotter_studio.py
   ```

4. The app opens **http://127.0.0.1:8765** automatically in your default browser. If it does not, enter that address manually.
5. Upload an SVG, set page width/height, margins, speed, and the machine's two pen commands, then click **Generate G-code**. Scrub or play the preview, and download `.gcode`.

## G-code conventions

- Output is **G21** (millimeters) and **G90** (absolute XY positions).
- **G0** is used for pen-up travel, **G1** for pen-down strokes.
- The default pen-up code is `M5`, and pen-down is `M3 S1000`. **These are examples, not universal servo commands.** Change them before sending anything to a plotter.
- Coordinates are fitted to available page dimensions while preserving proportions; the SVG is centered and its Y direction is flipped by default.
- Curves and arcs are approximated by short straight G1 moves. "Point spacing" adjusts output density.
- Output starts pen up and does not move Z or issue a machine homing command. It returns to **work-coordinate X0 Y0** after each layer, including the last.
- Inkscape SVG layers (`inkscape:groupmode="layer"`) are split into separate pen passes. When there are no annotated layers, two or more top-level SVG groups are treated as separate passes.
- The tool returns pen-up to **work X0 Y0**, then generates `M0` between passes. The preview also stops at each layer change; click **Resume** to continue.
- `M0` support depends on your firmware and G-code sender. Validate its behavior before plotting.
- The preview is a **motion simulation**, not communication with machine hardware.

## Current limitations

- Vector outlines only; SVG fills are outlined, not hatched. Raster/image elements and text are not plotted. **Convert text to paths** first.
- Does not apply clipping masks, recognize physical tool offsets, optimize stroke order, or send commands to the device.
- Designed for local use, with a 2 MB SVG limit and a complexity cap; do not host it publicly without security hardening.
- Before running generated G-code on hardware, confirm pen commands, orientation, units, travel limits and safe feeds with your machine controller.

SVG parsing uses the open-source `svgelements` library: https://github.com/meerk40t/svgelements (MIT license).
