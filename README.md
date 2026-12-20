# Plotter Studio

Plotter Studio is a local Python SVG-to-G-code converter for pen plotters. Its browser-based interface provides an interactive toolpath preview, a G-code timeline scrubber, and progress updates during conversion.

## Requirements

- Python 3.9 or newer
- A modern web browser
- [`svgelements`](https://github.com/meerk40t/svgelements), installed through `requirements.txt`

## Installation and startup

1. Clone or download the repository.
2. From the project directory, install the dependencies:

   ```bash
   python -m pip install -r requirements.txt
   ```

3. Launch Plotter Studio:

   ```bash
   python plotter_studio.py
   ```

4. The interface opens automatically in your default browser at **http://127.0.0.1:8765**. If it does not, open that address manually.

Keep the terminal process running while using Plotter Studio. Press **Ctrl+C** to stop the local server.

## Using Plotter Studio

1. **Load an SVG:** Select or drag an `.svg` file into the interface.
2. **Choose a page size:** Select a paper or envelope preset, or enter custom width and height in millimeters.
3. **Configure the layout:** Choose portrait or landscape, margins, point spacing, and Y-axis orientation.
4. **Configure the plotter:** Set drawing and travel feed rates and the pen-up and pen-down commands required by your machine.
5. **Generate G-code:** Watch the progress bar as the application reads, parses, samples, scales, and converts the SVG artwork.
6. **Preview the run:** Scrub through the timeline, play the simulated plotting sequence, or click G-code lines to jump to individual commands.
7. **Download:** Save the generated `.gcode` file for use with your plotter's G-code sender.

## Plot Layout

### Paper and envelope size presets

The **Paper / envelope size** dropdown automatically fills the width and height fields. You can change the dimensions manually at any time, including for custom media. The **Portrait / Landscape** selector switches the page orientation.

Preset dimensions below are in millimeters, listed as portrait width × height. US sizes are rounded to whole millimeters for convenience (US Letter, for example, is exactly 215.9 × 279.4 mm).

| Category | Presets |
| --- | --- |
| US paper | Letter (216 × 280), Legal (216 × 356), Tabloid (279 × 432), Half Letter (140 × 216), Executive (184 × 267) |
| ISO/European paper | A2 (420 × 594), A3 (297 × 420), A4 (210 × 297), A5 (148 × 210), A6 (105 × 148), A7 (74 × 105), B5 (176 × 250) |
| US envelopes | #6¾ (92 × 165), #9 (98 × 225), #10 (105 × 241), A2 invitation (111 × 146), A7 invitation (133 × 184), 9 × 12 catalog (229 × 305) |
| ISO/European envelopes | DL (110 × 220), C4 (229 × 324), C5 (162 × 229), C6 (114 × 162) |
| Custom | User-defined width and height |

### Remembered settings

Plotter Studio automatically remembers your last-used Plot Layout settings:

- Selected media size and page orientation
- Width and height
- Margins and point spacing
- Drawing and travel feed rates
- SVG Y-axis flip option

Settings are saved locally in your browser and restored when you reopen the interface in the **same browser at the same local address**. Clearing site data or using private/incognito mode may remove them. The SVG artwork itself is not saved by this feature.

## Multiple SVG layers and pen changes

SVG layers are processed as separate plotting passes:

- Inkscape layers marked with `inkscape:groupmode="layer"` are recognized individually.
- If no explicit Inkscape layers exist, multiple top-level SVG groups are treated as separate passes.
- The pen is raised after each layer, and the plotter returns to **work-coordinate X0 Y0**.
- Between layers, the generated G-code includes `M0` to request a pause for a manual pen change.
- The on-screen preview pauses at each tool change and offers a **Resume** control. This resumes only the preview; actual machine resumption is handled through your G-code sender/controller.
- After the final layer, the pen is raised and returned to work X0 Y0 without another tool-change pause.

**Important:** Work X0 Y0 is the currently established work origin, not necessarily the machine home or a physically safe tool-change location. Confirm that your controller and sender support `M0` before running a layered job.

## G-code conventions

| Purpose | G-code |
| --- | --- |
| Millimeter units | `G21` |
| Absolute coordinates | `G90` |
| Pen-up travel | `G0 X... Y...` |
| Pen-down drawing | `G1 X... Y... F...` |
| Default pen-up command | `M5` |
| Default pen-down command | `M3 S1000` |
| Pause between layers | `M0` |
| Park at work origin | `G0 X0.000 Y0.000` |

The default pen commands are **examples, not universal commands**. Configure them for your machine's firmware and pen-lift mechanism. Plotter Studio does not automatically generate Z-axis moves or machine-homing commands.

## SVG processing, progress, and complexity

- **No fixed 2 MB SVG file-size limit.** Practical limits depend on available system memory and vector complexity.
- The progress bar reports stages of loading and conversion. Its percentage indicates processing progress, not an estimate of remaining time.
- The current geometry safeguard is set by `MAX_POINTS` in `plotter_studio.py` (65,000 points in the base build). Increasing this value may allow more complex drawings but can cause greater memory use, longer processing, and larger G-code output.
- Point spacing controls the density of the generated drawing moves. Increasing it may reduce output complexity, but it **does not necessarily prevent an error during the initial SVG sampling stage**.
- Vector shapes and outlines are converted into plotting paths. SVG fills are not hatched, and raster images and editable text are not plotted as strokes. Convert text to paths before importing.
- Advanced features such as clipping and masks may not be faithfully reproduced. Plotter Studio does not currently optimize path order.

## Troubleshooting

**The browser does not open automatically**

Visit http://127.0.0.1:8765 manually. Confirm the Python process is still running.

**`ModuleNotFoundError: svgelements`**

Install dependencies using the same Python installation used to start the application:

```bash
python -m pip install -r requirements.txt
```

**No drawable SVG paths found**

Make sure the SVG contains vector shapes or paths. Convert editable text to paths and vectorize any raster-only content.

**`Artwork has too many sampled points. Simplify SVG paths.`**

The initial geometry sampling limit was reached. Simplify overly detailed vector paths or cautiously increase `MAX_POINTS` in `plotter_studio.py` if your computer can handle the additional memory and output. Changing the Plot Layout point-spacing setting alone may not resolve this error.

**Plot Layout settings are not remembered**

Use the same browser and `http://127.0.0.1:8765` address. Ensure site storage is enabled and avoid private/incognito windows.

**The plotter ignores an `M0` pause**

Check your firmware and G-code sender's documentation for supported pause and resume behavior.

## Safety and limitations

- Previewed motion is a **simulation only**. Plotter Studio does not directly control or stream G-code to the plotter.
- Review your work area, origin, units, feed rates, pen commands, layer-change parking moves, and travel limits before sending G-code to hardware.
- Test new jobs with the pen raised before plotting on paper.
- Plotter Studio is designed for local use on `127.0.0.1`. Do not expose its development server to public networks.

## Dependencies and acknowledgment

SVG parsing uses [`svgelements`](https://github.com/meerk40t/svgelements), an open-source project distributed under the MIT license.
