# Plotter Studio

Local SVG-to-G-code converter with a browser interface, real progress updates from the Python converter, and a timeline preview.

## Start

1. Install Python 3.9 or newer.
2. Install the SVG library: `python -m pip install -r requirements.txt`
3. Start with `python plotter_studio.py`. Your default browser opens automatically at http://127.0.0.1:8765.
4. Upload an SVG and click **Generate G-code**. The progress bar reports file reading, SVG parsing, geometry sampling, scaling and G-code generation.
5. View or scrub the preview, pause/resume at each tool change, and download `.gcode`.

## Notes

- The **2 MB SVG limit is removed** from both the HTML and the Python server. Large files depend on your available RAM and processing capacity.
- The separate geometry cap of 65,000 sampled / output points remains, to prevent excessive G-code and browser overload. Simplify artwork or increase point spacing if you hit this cap.
- Outputs millimeters (`G21`) and absolute work coordinates (`G90`); `G0` is pen-up travel and `G1` is pen-down drawing.
- Defaults `M5` (pen up), `M3 S1000` (pen down). Change these to suit your machine. **Pen commands are device-specific.**
- Layers are identified by Inkscape layer metadata. SVGs with no named layers but multiple top-level `<g>` groups are separated into layers. Processing follows SVG group order.
- At the end of every plotted layer, the pen rises and goes to **work X0 Y0**. `M0` pauses between layers; your controller and sender must support it. The final layer also parks at the work origin.
- Preview is a simulation only, not a device controller. Try a safe dry run and confirm feed rates, origin, pen actions and pause behavior.
- SVG strokes/outlines are plotted; fills are not hatched, text is not converted to strokes, and images are ignored. Convert text to paths first. Clipping geometry, masks and stroke optimization are not supported.
- Runs on localhost only. Do not expose this development server to public networks.

SVG parser: [svgelements](https://github.com/meerk40t/svgelements), MIT license.
