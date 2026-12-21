# Plotter Studio

Plotter Studio is a local Python SVG-to-G-code converter for pen plotters. It provides a browser-based interface with configurable paper sizes, pen commands, toolpath optimization, conversion progress, and an interactive plotting preview.

## Requirements

- Python 3.9 or newer
- A modern web browser
- [`svgelements`](https://github.com/meerk40t/svgelements), installed using `requirements.txt`

## Getting started

1. Clone or download the repository.
2. From the project folder, install dependencies:

   ```bash
   python -m pip install -r requirements.txt
   ```

3. Launch Plotter Studio:

   ```bash
   python plotter_studio.py
   ```

4. The interface opens automatically in your default browser at **http://127.0.0.1:8765**. If necessary, open that address manually.
5. Load an SVG, set the Plot Layout and pen commands, and click **Generate G-code**.
6. Review the preview and download the `.gcode` file when ready.

Keep the Python process running while using the interface. Press **Ctrl+C** in the terminal to stop the local server.

## Plot Layout

Choose a paper or envelope preset to fill the width and height fields, or enter custom dimensions in millimeters. You can switch between **Portrait** and **Landscape** orientation.

Available presets include:

- **US paper:** Letter (216 × 280 mm), Legal (216 × 356 mm), Tabloid (279 × 432 mm), Half Letter (140 × 216 mm), and Executive (184 × 267 mm).
- **ISO/European paper:** A2, A3, A4, A5, A6, A7, and B5.
- **US envelopes:** #6¾, #9, #10, A2 invitation, A7 invitation, and 9 × 12-inch catalog.
- **European envelopes:** DL, C4, C5, and C6.
- **Custom:** Editable paper width and height.

US dimensions shown in presets are rounded to whole millimeters. For example, US Letter is exactly 215.9 × 279.4 mm, represented in the preset as 216 × 280 mm.

Other settings include margins, point spacing, drawing and travel feed rates, and SVG Y-axis orientation. Plotter Studio remembers your last-used layout settings locally in your browser and restores them when you reopen the same local address in that browser. Clearing site data or using private browsing may reset these settings.

## Toolpath optimization

Plotter Studio optimizes the **order of paths within each SVG layer** to reduce unnecessary pen-up travel.

The converter uses a **nearest-next-path strategy**:

1. Start at the pen's current position, initially work-coordinate **X0 Y0**.
2. Examine the unplotted paths in the current layer and choose the one with the closest available start or end point.
3. Reverse an open path when approaching it from its end would require less travel.
4. For a closed contour, select a nearby point on the contour as the starting point instead of always using the SVG's original start point.
5. Repeat from the endpoint of the completed path until every path in that layer has been plotted.
6. Raise the pen and return to **work X0 Y0** before the next layer.

Optimization stays **within layer boundaries**, preserving the separate passes needed for different pens or colors. It changes path order, and potentially the direction or starting point of individual paths, but does not intentionally change their drawn outlines.

This is a **greedy nearest-neighbor heuristic**, not a guarantee of the mathematically shortest possible route.

The Toolpath Preview statistics show:

- **Original travel:** Estimated pen-up distance between paths in the SVG's original order.
- **Optimized travel:** Estimated pen-up distance between paths after optimization.

Both measurements are in millimeters and exclude mandatory end-of-layer parking travel. A lower optimized value indicates fewer pen-up movements between drawing paths.

## Interactive Toolpath Preview

The preview shows the generated drawing moves and lets you inspect the plotting sequence before sending it to a machine.

### Zoom and pan with the mouse

- **Zoom in:** Position the cursor over the preview and scroll the mouse wheel upward.
- **Zoom out:** Scroll the mouse wheel downward.
- **Pan:** Hold the **left mouse button** over the preview and drag to move around the drawing.
- **Reset the view:** Click **Reset view** to restore the fitted view of the page.

Zooming centers around the cursor position to help inspect fine details. Zoom and pan change the preview only, not the exported G-code.

### Toggle pen-up travel lines

Use the **Show travel lines** checkbox above the preview:

- **Checked:** Display pen-up travel moves as well as drawing strokes.
- **Unchecked:** Hide travel moves and show only the plotted strokes.

Travel lines are displayed separately from drawing strokes. This switch affects **visualization only**; it does not remove `G0` moves from the downloaded G-code.

### Change layer colors

After generating a toolpath, the **Layer colors** section displays an entry and color swatch for each detected layer.

1. Click a layer's color swatch.
2. Use the browser's color picker to select a new color.
3. The preview updates to display that layer's drawing strokes in the selected color.

Layer colors help distinguish pen passes in the preview. They do **not** alter the physical pen, the SVG source, or G-code commands. Color choices are remembered in the browser's local storage.

### Scrub and play

- Drag the **timeline slider** to move forward or backward through G-code commands.
- Click **Play** to animate the plotting sequence; use **Pause** to stop playback.
- Click a displayed G-code line, or use **Go to line**, to inspect a particular point in the job.
- At a layer-change pause, the preview stops until you click **Resume**.

For very large jobs, the G-code list displays a limited set of lines near the current position rather than placing the entire program in the page at once.

## Multiple layers and pen changes

- Inkscape layers marked with `inkscape:groupmode="layer"` are treated as individual plotting passes.
- When no explicit Inkscape layers exist, multiple top-level SVG groups are treated as separate passes.
- At the end of each plotted layer, the pen is raised and moved to **work X0 Y0**.
- Between layers, the generated G-code includes **`M0`** to request a manual pen change.
- The final layer also parks at work X0 Y0, without another `M0`.

**Important:** `M0` behavior depends on the plotter's firmware and G-code sender. Work X0 Y0 is the work-coordinate origin, **not a machine-homing command**. Verify that it is a safe pen-change location on your machine.

## G-code conventions

| Function | Typical command |
| --- | --- |
| Millimeter units | `G21` |
| Absolute coordinates | `G90` |
| Pen-up travel | `G0 X... Y...` |
| Pen-down drawing | `G1 X... Y... F...` |
| Default pen up | `M5` |
| Default pen down | `M3 S1000` |
| Pause between layers | `M0` |
| Return to work origin | `G0 X0.000 Y0.000` |

The default pen commands are examples, **not universal pen-lift commands**. Configure them for your own plotter. Plotter Studio does not automatically emit Z-axis motion or machine-homing commands.

## SVG processing and limits

- There is **no fixed 2 MB SVG file-size limit**. Practical file size depends on available memory and SVG complexity.
- The old **65,000 sampled-point rejection** has been removed in the optimized build. A separate `MAX_GCODE_MOVES` limit defaults to **500,000 generated drawing moves** to help protect against excessively large jobs. Increasing point spacing can reduce generated moves.
- The progress bar reports stages of reading, parsing, sampling, optimizing, and generating G-code.
- SVG outlines, paths, and vector shapes are supported. Filled regions are outlined, not automatically hatched. Raster images and editable text are not converted into drawn strokes; convert text to paths first.
- Clipping paths, masks, and other advanced SVG features may not be reproduced as expected.
- Very complex drawings may increase conversion time and slow preview rendering, especially when zooming or scrubbing.

## Troubleshooting

**The browser does not open:** Open `http://127.0.0.1:8765` manually and confirm the local server is still running.

**`ModuleNotFoundError: svgelements`:** Install dependencies using the same Python installation you use to launch the program:

```bash
python -m pip install -r requirements.txt
```

**No drawable paths found:** Make sure the SVG contains vector geometry. Convert text to paths and vectorize raster-only content.

**Too many generated drawing moves:** Increase point spacing or simplify the artwork. More complex jobs can produce larger G-code files and require more memory.

**Settings or layer colors are not remembered:** Reopen the same local address in the same browser, with site storage enabled. Avoid private/incognito windows if you want settings retained.

**The plotter ignores `M0`:** Check that your firmware and G-code sender support program pauses and that you know how to resume safely.

## Safety

The preview is a **simulation only**. Plotter Studio does not directly stream commands to the plotter. Before running a G-code file, verify the work origin, paper dimensions, mechanical limits, feed rates, pen commands, and tool-change parking position. A pen-up dry run is recommended for unfamiliar artwork.

The built-in server is intended for local use on `127.0.0.1`, not for public hosting.

## Acknowledgment

SVG parsing uses the open-source [`svgelements`](https://github.com/meerk40t/svgelements) project (MIT license).
