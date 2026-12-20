#!/usr/bin/env python3
"""Plotter Studio: open this file to launch the local SVG-to-G-code web app.
Install prerequisite: python -m pip install svgelements
"""
import io
import json
import math
import re
import webbrowser
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Timer
from pathlib import Path

try:
    from svgelements import SVG, Shape, Path as SVGPath, Move
except ImportError:
    raise SystemExit('Install svgelements: python -m pip install svgelements')

HOST, PORT = '127.0.0.1', 8765
MAX_POINTS = 1000000   # Geometry safety cap, NOT a file-size cap.


def config_number(opts, key, default, low, high):
    try:
        n = float(opts.get(key, default))
        if math.isfinite(n) and low <= n <= high:
            return n
    except (ValueError, TypeError):
        pass
    raise ValueError(f'{key} must be between {low} and {high}.')


def pen_command(opts, key, default):
    cmd = str(opts.get(key) or default).upper().strip()
    if not re.fullmatch(r'[GM]\d+(?:\s+[A-Z][-+]?\d+(?:\.\d+)?){0,3}', cmd):
        raise ValueError(f'Invalid {key} command. Use one G-code command, such as M5 or M3 S1000.')
    if cmd.startswith('G'):
        raise ValueError('Use M-code pen commands; G-code commands can alter motion or position.')
    return cmd


def scan_svg(svg_text, progress):
    if not isinstance(svg_text, str) or not svg_text.lstrip().startswith('<'):
        raise ValueError('Select an SVG vector drawing.')
    raw = svg_text.encode('utf-8')
    upper = raw.upper()
    if b'<!DOCTYPE' in upper or b'<!ENTITY' in upper:
        raise ValueError('External entities / DOCTYPE are not supported.')
    progress(15, 'Inspecting SVG XML and layers')
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError(f'Invalid SVG XML: {exc}') from exc
    if root.tag.rsplit('}', 1)[-1] != 'svg':
        raise ValueError('The document is not an SVG.')
    ink = '{http://www.inkscape.org/namespaces/inkscape}'
    def tag(el):
        return el.tag.rsplit('}', 1)[-1]
    explicit = [el for el in root.iter() if tag(el) == 'g' and el.get(ink + 'groupmode') == 'layer']
    fallback = [el for el in root if tag(el) == 'g'] if not explicit else []
    layer_elements = explicit if explicit else fallback if len(fallback) > 1 else []
    layer_idx = {id(el): x + 1 for x, el in enumerate(layer_elements)}
    layer_names = {x + 1: (el.get(ink + 'label') or el.get('id') or f'Layer {x+1}')
                   for x, el in enumerate(layer_elements)}
    existing = {el.get('id') for el in root.iter() if el.get('id')}
    group_for = {}
    serial = 0
    def walk(el, group=0):
        nonlocal serial
        group = layer_idx.get(id(el), group)
        if tag(el) in ('path', 'line', 'polyline', 'polygon', 'rect', 'circle', 'ellipse'):
            item_id = el.get('id')
            if not item_id:
                while True:
                    serial += 1
                    item_id = '_ps_element_' + str(serial)
                    if item_id not in existing:
                        existing.add(item_id)
                        break
                el.set('id', item_id)
            group_for[item_id] = group
        for child in el:
            walk(child, group)
    walk(root)
    progress(22, 'Parsing vector geometry')
    try:
        svg = SVG.parse(io.BytesIO(ET.tostring(root, encoding='utf-8')), reify=True, ppi=96)
    except Exception as exc:
        raise ValueError('Unable to parse SVG: ' + str(exc)[:140]) from exc
    try:
        box = svg.bbox()
        dimension = max(box[2] - box[0], box[3] - box[1], 0.001)
    except (TypeError, ValueError):
        dimension = 100
    source_spacing = max(0.0001, dimension / 320)
    elements = [el for el in svg.elements() if isinstance(el, Shape)]
    if not elements:
        raise ValueError('No vector shapes found. Convert text and images to paths first.')
    progress(25, f'Sampling {len(elements)} vector shapes')
    grouped = {}
    point_count = 0
    for ind, element in enumerate(elements):
        vals = getattr(element, 'values', {}) or {}
        if vals.get('display') == 'none' or vals.get('visibility') == 'hidden':
            continue
        try:
            shape = SVGPath(element)
        except (ValueError, TypeError, AttributeError):
            continue
        layer = group_for.get(getattr(element, 'id', None), 0)
        current = []
        for segment in shape:
            if isinstance(segment, Move):
                if len(current) > 1:
                    grouped.setdefault(layer, []).append(current)
                current = []
                try:
                    p = segment.end
                    current.append((float(p.real), float(p.imag)))
                except (TypeError, ValueError, AttributeError):
                    pass
                continue
            if not hasattr(segment, 'point'):
                continue
            try:
                length = float(segment.length(error=0.2))
            except (TypeError, ValueError, AttributeError):
                try:
                    length = float(abs(segment.end - segment.start))
                except (TypeError, ValueError, AttributeError):
                    continue
            if not math.isfinite(length):
                continue
            samples = min(1500, max(1, math.ceil(length / source_spacing)))
            for j in range((1 if current else 0), samples + 1):
                try:
                    p = segment.point(j / samples)
                    pt = (float(p.real), float(p.imag))
                except (ValueError, TypeError, AttributeError, ZeroDivisionError):
                    continue
                if all(map(math.isfinite, pt)) and (not current or math.dist(current[-1], pt) > 1e-7):
                    current.append(pt)
                    point_count += 1
                    if point_count > MAX_POINTS:
                        raise ValueError('Artwork has too many sampled points. Simplify SVG paths.')
        if len(current) > 1:
            grouped.setdefault(layer, []).append(current)
        if ind % max(1, len(elements) // 50) == 0 or ind == len(elements)-1:
            progress(25 + 35 * (ind+1)/len(elements), f'Sampling shape {ind+1} of {len(elements)}')
    if not grouped:
        raise ValueError('No drawable vector outlines found.')
    return [(layer_names.get(group, 'Artwork'), grouped[group]) for group in sorted(grouped)]


def convert(request, progress=lambda percent, message: None):
    width = config_number(request, 'width', 180, 1, 1000)
    height = config_number(request, 'height', 180, 1, 1000)
    margin = config_number(request, 'margin', 10, 0, 200)
    spacing = config_number(request, 'spacing', 0.8, 0.05, 10)
    speed = config_number(request, 'feed', 1500, 1, 20000)
    travel = config_number(request, 'travel', 3000, 1, 30000)
    if min(width, height) <= margin * 2:
        raise ValueError('Margins must be less than half the paper size.')
    up, down = pen_command(request, 'up', 'M5'), pen_command(request, 'down', 'M3 S1000')
    if up == down:
        raise ValueError('Pen-up and pen-down commands must differ.')
    flip_y = request.get('flip', True) is not False
    layers = scan_svg(request.get('svg', ''), progress)
    progress(60, 'Scaling artwork to fit the paper')
    all_points = [pt for _, paths in layers for path in paths for pt in path]
    minx = min(p[0] for p in all_points)
    maxx = max(p[0] for p in all_points)
    miny = min(p[1] for p in all_points)
    maxy = max(p[1] for p in all_points)
    spanx, spany = maxx - minx, maxy - miny
    if max(spanx, spany) < 1e-10:
        raise ValueError('Artwork has no plotted extent.')
    scale = min((width-2*margin)/max(spanx, 1e-10), (height-2*margin)/max(spany, 1e-10))
    padx, pady = (width-spanx*scale)/2, (height-spany*scale)/2
    def mapped(p):
        return (padx + (p[0]-minx)*scale,
                pady + ((maxy-p[1]) if flip_y else (p[1]-miny))*scale)
    lines = ['; Plotter Studio', 'G21 ; mm', 'G90 ; absolute work coordinates', f'G0 F{travel:.0f}', up]
    events, pauses, num_paths, num_draws = [], [], 0, 0
    pos = (0.0, 0.0)
    output_points = 0
    for li, (name, paths) in enumerate(layers):
        label = re.sub(r'[^a-zA-Z0-9 _.,-]+', '', name)[:64] or f'Layer {li+1}'
        lines.append(f'; Layer {li + 1}: {label}')
        for pts in paths:
            pts = [mapped(p) for p in pts]
            if len(pts) < 2:
                continue
            num_paths += 1
            start = pts[0]
            lines.append(f'G0 X{start[0]:.3f} Y{start[1]:.3f} F{travel:.0f}')
            events.append({'i': len(lines)-1, 'a': pos, 'b': start, 'draw': False})
            pos = start
            lines.append(down)
            for target in pts[1:]:
                a = pos
                d = math.dist(a, target)
                if d < 0.0005:
                    continue
                n = max(1, math.ceil(d / spacing))
                for j in range(1, n + 1):
                    b = (a[0]+j*(target[0]-a[0])/n, a[1]+j*(target[1]-a[1])/n)
                    lines.append(f'G1 X{b[0]:.3f} Y{b[1]:.3f} F{speed:.0f}')
                    events.append({'i': len(lines)-1, 'a': pos, 'b': b, 'draw': True})
                    pos = b
                    num_draws += 1
                    output_points += 1
                    if output_points > MAX_POINTS:
                        raise ValueError('Too many plot moves. Increase point spacing or simplify paths.')
            lines.append(up)
        lines.append(f'G0 X0.000 Y0.000 F{travel:.0f}')
        events.append({'i': len(lines)-1, 'a': pos, 'b': (0, 0), 'draw': False})
        pos = (0.0, 0.0)
        if li < len(layers)-1:
            lines.append(f'; Change pen for layer {li+2}')
            lines.append('M0')
            pauses.append(len(lines)-1)
        progress(63 + 33*(li+1)/len(layers), f'Generating layer {li+1} of {len(layers)}')
    lines.append('; End of plot')
    progress(99, 'Finalizing G-code and preview')
    return {'lines': lines, 'gcode': '\n'.join(lines) + '\n', 'events': events, 'pauses': pauses,
            'stats': {'layers': len(layers), 'shapes': num_paths, 'moves': num_draws,
                      'width': width, 'height': height,
                      'drawingWidth': round(spanx*scale, 1), 'drawingHeight': round(spany*scale, 1)},
            'layerNames': [name for name, _ in layers]}


HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Plotter Studio</title><style>
:root{color-scheme:dark;--bg:#0d1522;--panel:#182436;--border:#304359;--text:#f2f7ff;--mute:#a2b7cd;--green:#7cdec0;--blue:#82aadd}*{box-sizing:border-box}body{background:var(--bg);color:var(--text);font:14px system-ui,Segoe UI,sans-serif;margin:0}header{padding:22px clamp(15px,3vw,38px);border-bottom:1px solid var(--border);display:flex;justify-content:space-between;gap:10px;align-items:center}.tag{color:var(--green);font-size:11px;letter-spacing:2px;text-transform:uppercase;font-weight:bold}h1{font-size:27px;letter-spacing:-.8px;margin:3px 0}p{color:var(--mute);margin:5px 0}main{max-width:1600px;margin:auto;display:grid;grid-template-columns:minmax(270px,350px) minmax(0,1fr);gap:18px;padding:20px clamp(15px,3vw,38px)}section{min-width:0}.box{background:var(--panel);border:1px solid var(--border);border-radius:15px;padding:17px;margin-bottom:16px;box-shadow:0 8px 25px #0002}.title{font-size:15px;font-weight:750;margin-bottom:16px}.number{display:inline-grid;place-items:center;width:25px;height:25px;border-radius:8px;color:var(--green);background:#27463d;margin-right:7px;font-size:12px}label{display:block;font-size:12px;font-weight:650;margin:0 0 6px;color:#cfdef0}input[type=number],input[type=text]{background:#0e1929;color:white;border:1px solid #425770;border-radius:8px;padding:9px;width:100%;font:inherit}input:focus-visible,button:focus-visible{outline:2px solid var(--green);outline-offset:2px}.row{display:grid;grid-template-columns:1fr 1fr;gap:11px}.field{margin-bottom:13px}.filedrop{display:block;padding:28px 10px;border-radius:10px;border:2px dashed #52718e;background:#14273b;cursor:pointer;text-align:center}.filedrop:hover,.filedrop.drag{background:#1e3950;border-color:var(--green)}.filedrop input{display:none}.filedrop b{display:block;margin-top:7px;overflow-wrap:anywhere}.filedrop small{display:block;color:var(--mute);margin-top:7px}.check{display:flex;align-items:center;gap:8px;margin:5px 0 14px;color:var(--text);font-weight:400}.check input{accent-color:var(--green)}button{background:#29405a;color:var(--text);border:1px solid #4b6482;padding:10px 14px;border-radius:9px;cursor:pointer;font:700 13px system-ui}button.primary{background:var(--green);color:#0b2420;border-color:var(--green);width:100%}button:disabled{opacity:.45;cursor:not-allowed}.status{color:var(--mute);font-size:12px;margin-top:10px;line-height:1.4}.error{color:#ffa0a0}.progress{border:1px solid #3e566c;background:#0d1b2a;border-radius:10px;padding:11px;margin-top:12px}.bartrack{height:10px;border-radius:8px;background:#263a50;overflow:hidden;margin:10px 0 7px}.barfill{height:100%;width:0%;background:linear-gradient(90deg,#46b9c6,#81dfbd);border-radius:8px;transition:width .16s ease}.barlabel{display:flex;justify-content:space-between;color:#cddbea;font-size:12px;gap:8px}.muted{color:var(--mute)}.note{line-height:1.55;font-size:12px}.previewhead,.codehead{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}.legend{display:flex;gap:12px;font-size:11px;color:var(--mute)}.dot{display:inline-block;width:11px;height:3px;margin-right:5px;vertical-align:middle;background:var(--green)}.dot.travel{background:var(--blue)}.canvaswrap{height:min(55vh,510px);min-height:300px;overflow:hidden;border:1px solid #40536a;border-radius:10px;background:#0b1826;margin-top:13px}canvas{display:block;width:100%;height:100%}.scrub{display:flex;gap:14px;align-items:center;margin-top:13px}.scrub input{flex:1;min-width:60px;accent-color:var(--green)}.mono{font:12px ui-monospace,Consolas,monospace;color:#c3d7ee}.stats{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}.stat{padding:7px 9px;background:#21354b;color:#d4e7f6;border-radius:8px;font-size:12px}.stat strong{color:white}.codelist{height:290px;overflow:auto;border-radius:9px;border:1px solid #34495e;background:#091522;font:12px/23px ui-monospace,Consolas,monospace;scrollbar-color:#49637c #0d1b2a}.line{display:flex;padding:0 10px;white-space:pre;min-width:max-content;cursor:pointer}.line .ln{color:#6e869b;min-width:48px;user-select:none}.line.active{background:#235447}.line:hover{background:#29415a}.foot{font-size:12px;color:#8eabc1;text-align:center;padding:0 20px 25px}@media(max-width:880px){main{grid-template-columns:1fr}.canvaswrap{height:375px}}@media(max-width:440px){.box{padding:13px}.canvaswrap{height:270px;min-height:260px}.scrub{gap:8px}}
</style></head><body><header><div><div class="tag">Vector → motion</div><h1>Plotter Studio ↗</h1><p>SVG to pen-plotter G-code, with layer pauses and motion preview.</p></div><span class="tag">Local app</span></header><main><section>
<div class="box"><div class="title"><span class="number">1</span> Load SVG</div><label class="filedrop" id="drop"><input id="file" type="file" accept=".svg,image/svg+xml"><span style="color:var(--green);font-size:30px">⇧</span><b id="filename">Choose or drop an SVG file</b><small>No file-size limit. Complex geometry is still capped.</small></label><div class="status" id="fileinfo">Ready for your artwork.</div></div>
<div class="box"><div class="title"><span class="number">2</span> Plot layout</div><div class="field" style="margin-bottom:14px"><label for="paperPreset">Paper / envelope size</label>
<div style="display:grid;grid-template-columns:minmax(0,1fr) 125px;gap:9px">
<select id="paperPreset" aria-label="Standard paper or envelope size" style="width:100%;padding:9px;background:#0e1929;color:#edf3fd;border:1px solid #4b6482;border-radius:8px">
<option value="custom">Custom size</option>
<optgroup label="US paper">
<option value="letter">Letter · 8½ × 11 in (216 × 280 mm)</option>
<option value="legal">Legal · 8½ × 14 in (216 × 356 mm)</option>
<option value="tabloid">Tabloid · 11 × 17 in (279 × 432 mm)</option>
<option value="halfletter">Half Letter · 5½ × 8½ in (140 × 216 mm)</option>
<option value="executive">Executive · 7¼ × 10½ in (184 × 267 mm)</option>
</optgroup>
<optgroup label="ISO / European paper">
<option value="a2">A2 · 420 × 594 mm</option>
<option value="a3">A3 · 297 × 420 mm</option>
<option value="a4">A4 · 210 × 297 mm</option>
<option value="a5">A5 · 148 × 210 mm</option>
<option value="a6">A6 · 105 × 148 mm</option>
<option value="a7">A7 · 74 × 105 mm</option>
<option value="b5">B5 · 176 × 250 mm</option>
</optgroup>
<optgroup label="US envelopes">
<option value="env6">#6¾ · 92 × 165 mm</option>
<option value="env9">#9 · 98 × 225 mm</option>
<option value="env10">#10 · 105 × 241 mm</option>
<option value="enva2">A2 invitation · 111 × 146 mm</option>
<option value="enva7">A7 invitation · 133 × 184 mm</option>
<option value="env9x12">Catalog 9 × 12 in · 229 × 305 mm</option>
</optgroup>
<optgroup label="ISO / European envelopes">
<option value="dl">DL · 110 × 220 mm</option>
<option value="c4">C4 · 229 × 324 mm</option>
<option value="c5">C5 · 162 × 229 mm</option>
<option value="c6">C6 · 114 × 162 mm</option>
</optgroup></select>
<select id="paperOrientation" aria-label="Paper orientation" style="width:100%;padding:9px;background:#0e1929;color:#edf3fd;border:1px solid #4b6482;border-radius:8px">
<option value="portrait">Portrait</option><option value="landscape">Landscape</option>
</select></div><div style="font-size:11px;color:#a2b7cd;margin-top:6px">Choosing a preset fills width and height. You can still edit them manually.</div></div>
<div class="row"><div class="field"><label for="width">Paper width · mm</label><input id="width" type="number" value="180" min="1" max="1000"></div><div class="field"><label for="height">Paper height · mm</label><input id="height" type="number" value="180" min="1" max="1000"></div><div class="field"><label for="margin">Margin · mm</label><input id="margin" type="number" value="10" min="0" max="200"></div><div class="field"><label for="spacing">Point spacing · mm</label><input id="spacing" type="number" value="0.8" min="0.05" max="10" step="0.1"></div><div class="field"><label for="feed">Draw feed · mm/min</label><input id="feed" type="number" value="1500" min="1"></div><div class="field"><label for="travel">Travel feed · mm/min</label><input id="travel" type="number" value="3000" min="1"></div></div><label class="check"><input id="flip" type="checkbox" checked> Flip SVG Y axis for plotter</label></div>
<div class="box"><div class="title"><span class="number">3</span> Pen controls</div><div class="row"><div class="field"><label for="up">Pen up command</label><input id="up" type="text" value="M5"></div><div class="field"><label for="down">Pen down command</label><input id="down" type="text" value="M3 S1000"></div></div><p class="note">Every SVG layer plots separately. Before a tool-change <b>M0</b> pause, the pen lifts and returns to <b>work X0 Y0</b>. Verify pause support on your controller.</p><button id="generate" class="primary" type="button">Generate G-code →</button><div class="status" id="status" role="status">Waiting for SVG file.</div><div class="progress" id="progressbox" hidden role="group" aria-label="Conversion progress"><div class="barlabel"><span id="stage">Preparing</span><strong id="pct">0%</strong></div><div class="bartrack" role="progressbar" id="meter" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"><div class="barfill" id="fill"></div></div></div></div></section>
<section><div class="box"><div class="previewhead"><div class="title" style="margin:0"><span class="number">4</span> Toolpath preview</div><div class="legend"><span><i class="dot"></i>Pen down</span><span><i class="dot travel"></i>Travel</span></div></div><div class="canvaswrap"><canvas id="canvas" aria-label="Active toolpath drawing"></canvas></div><div class="scrub"><button type="button" id="play" disabled>▶ Play</button><input type="range" id="scrubber" min="0" max="1" value="0" disabled aria-label="Scrub through G-code"><span class="mono" id="position">0 / 0</span></div><div class="stats" id="stats"><span class="stat">Load an SVG to preview its plot.</span></div></div><div class="box"><div class="codehead"><div class="title" style="margin:0"><span class="number">5</span> G-code</div><button id="download" type="button" disabled>↓ Download .gcode</button></div><div class="codelist" id="code" tabindex="0" aria-label="G-code lines, click to jump" style="margin-top:13px"><div class="line muted">No G-code generated yet.</div></div><p class="note">Scrub the timeline, click any code line, or play through the job. Playback stops at tool-change pauses until you select Resume.</p></div></section></main><div class="foot">Verify pen controls, work origin and motion limits before sending G-code to a machine.</div>
<script>
(()=>{'use strict';const $=id=>document.getElementById(id);const cv=$('canvas'),ctx=cv.getContext('2d');let svg='',name='drawing',job=null,at=0,running=false,raf=0,lastTime=0;const slider=$('scrubber');
function progress(value,label){value=Math.max(0,Math.min(100,Number(value)||0));$('progressbox').hidden=false;$('fill').style.width=value+'%';$('pct').textContent=Math.round(value)+'%';$('stage').textContent=label;$('meter').setAttribute('aria-valuenow',String(Math.round(value)))}
function state(msg,error=false){$('status').textContent=msg;$('status').className='status'+(error?' error':'')}
function stop(){running=false;cancelAnimationFrame(raf);$('play').textContent='▶ Play'}
function load(f){if(!f)return;if(!/\.svg$/i.test(f.name)){state('Select an .svg file.',true);return}stop();svg='';job=null;$('play').disabled=true;$('download').disabled=true;slider.disabled=true;name=f.name.replace(/\.svg$/i,'');$('filename').textContent=f.name;$('fileinfo').textContent='Reading '+(f.size/1024/1024).toFixed(2)+' MB';progress(0,'Reading SVG file');const reader=new FileReader();reader.onprogress=e=>{if(e.lengthComputable)progress(Math.floor(e.loaded/e.total*9),'Reading SVG file')};reader.onload=()=>{svg=String(reader.result||'');progress(10,'SVG loaded');state('File loaded. Click Generate G-code.');$('fileinfo').textContent=f.name+' · '+(f.size/1024/1024).toFixed(2)+' MB'};reader.onerror=()=>{state('Unable to read SVG file.',true);$('progressbox').hidden=true};reader.readAsText(f)}
$('file').addEventListener('change',e=>load(e.target.files[0]));const drop=$('drop');['dragover','dragenter'].forEach(k=>drop.addEventListener(k,e=>{e.preventDefault();drop.classList.add('drag')}));['dragleave','drop'].forEach(k=>drop.addEventListener(k,e=>{e.preventDefault();drop.classList.remove('drag')}));drop.addEventListener('drop',e=>load(e.dataTransfer.files[0]));
async function generate(){if(!svg){state('Choose an SVG drawing first.',true);return}stop();$('generate').disabled=true;$('download').disabled=true;$('play').disabled=true;slider.disabled=true;state('Converting SVG…');progress(10,'Sending artwork to converter');const data={svg,flip:$('flip').checked};for(let k of ['width','height','margin','spacing','feed','travel','up','down'])data[k]=$(k).value;try{const response=await fetch('/convert',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});if(!response.ok)throw Error('Conversion request failed ('+response.status+').');if(!response.body)throw Error('Browser does not support streaming progress.');const reader=response.body.getReader(),decoder=new TextDecoder();let buffer='',finished=false;while(true){const {value,done}=await reader.read();if(done)break;buffer+=decoder.decode(value,{stream:true});let pos;while((pos=buffer.indexOf('\n'))>=0){const line=buffer.slice(0,pos);buffer=buffer.slice(pos+1);if(!line)continue;let msg=JSON.parse(line);if(msg.type==='progress')progress(msg.percent,msg.message);else if(msg.type==='done'){job=msg.result;finished=true}else if(msg.type==='error')throw Error(msg.message||'Conversion failed')}}if(!finished)throw Error('Conversion ended unexpectedly.');progress(100,'Complete');at=job.lines.length-1;slider.max=String(at);slider.value=String(at);slider.disabled=false;$('play').disabled=false;$('download').disabled=false;showStats();showCode();draw();update();state('Ready. '+job.stats.layers+' layer(s), '+job.lines.length+' G-code lines.')}catch(err){progress(0,'Conversion stopped');state(err.message,true)}finally{$('generate').disabled=false}}
$('generate').addEventListener('click',generate);
function showStats(){let s=job.stats,e=[['Layers',s.layers],['Paths',s.shapes],['Draw moves',s.moves],['Plot extents',s.drawingWidth+' × '+s.drawingHeight+' mm']];$('stats').replaceChildren();for(let [label,val] of e){let d=document.createElement('span'),b=document.createElement('strong');d.className='stat';b.textContent=val;d.append(label+': ',b);$('stats').append(d)}}
function showCode(){let box=$('code'),frag=document.createDocumentFragment();box.replaceChildren();job.lines.forEach((text,i)=>{let row=document.createElement('div'),n=document.createElement('span'),v=document.createElement('span');row.className='line';row.dataset.i=i;n.className='ln';n.textContent=String(i+1).padStart(4,' ')+'  ';v.textContent=text;row.append(n,v);frag.append(row)});box.append(frag)}
function update(scroll=false){slider.value=String(at);$('position').textContent=(at+1)+' / '+job.lines.length+(job.pauses.includes(at)?' · PAUSED':'');const lines=$('code');let active=lines.querySelector('.active');if(active)active.classList.remove('active');let selected=lines.children[at];if(selected){selected.classList.add('active');if(scroll)selected.scrollIntoView({block:'nearest'})}if(!running&&job.pauses.includes(at))$('play').textContent='▶ Resume'}
$('code').addEventListener('click',e=>{if(!job)return;let row=e.target.closest('[data-i]');if(!row)return;stop();at=Number(row.dataset.i);draw();update()});slider.addEventListener('input',()=>{if(!job)return;stop();at=Number(slider.value);draw();update(true)});
$('play').addEventListener('click',()=>{if(!job)return;if(running){stop();return}if(at>=job.lines.length-1)at=0;else if(job.pauses.includes(at))at++;running=true;lastTime=0;$('play').textContent='Ⅱ Pause';function tick(time){if(!running)return;if(!lastTime)lastTime=time;if(time-lastTime>28){let target=Math.min(job.lines.length-1,at+Math.max(1,Math.floor((time-lastTime)/9)));let pause=job.pauses.find(i=>i>at&&i<=target);at=pause===undefined?target:pause;draw();update(true);lastTime=time;if(pause!==undefined){stop();$('play').textContent='▶ Resume';return}}if(at>=job.lines.length-1)stop();else raf=requestAnimationFrame(tick)}raf=requestAnimationFrame(tick)});
$('download').addEventListener('click',()=>{if(!job)return;let url=URL.createObjectURL(new Blob([job.gcode],{type:'text/plain'})),a=document.createElement('a');a.href=url;a.download=name+'.gcode';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)});
function draw(){const w=cv.clientWidth,h=cv.clientHeight;if(!w||!h)return;const dpr=window.devicePixelRatio||1;cv.width=Math.round(w*dpr);cv.height=Math.round(h*dpr);ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,w,h);ctx.fillStyle='#0b1826';ctx.fillRect(0,0,w,h);if(!job){ctx.font='14px system-ui';ctx.fillStyle='#8da9c1';ctx.textAlign='center';ctx.fillText('Plot preview will appear here',w/2,h/2);return}let pw=job.stats.width,ph=job.stats.height,scale=Math.min((w-42)/pw,(h-42)/ph),ox=(w-pw*scale)/2,oy=(h-ph*scale)/2;ctx.fillStyle='#fcfffc';ctx.fillRect(ox,oy,pw*scale,ph*scale);ctx.strokeStyle='#416078';ctx.strokeRect(ox,oy,pw*scale,ph*scale);let toCanvas=p=>[ox+p[0]*scale,oy+(ph-p[1])*scale],last=null;for(let item of job.events){if(item.i>at)break;let a=toCanvas(item.a),b=toCanvas(item.b);ctx.beginPath();ctx.moveTo(...a);ctx.lineTo(...b);ctx.strokeStyle=item.draw?'#148f79':'#95b1c8';ctx.lineWidth=item.draw?1.7:1;ctx.setLineDash(item.draw?[]:[3,4]);ctx.stroke();last=b}ctx.setLineDash([]);if(last){ctx.beginPath();ctx.arc(last[0],last[1],4.5,0,Math.PI*2);ctx.fillStyle='#ef7777';ctx.fill();ctx.strokeStyle='#fff';ctx.lineWidth=1;ctx.stroke()}if(job.pauses.includes(at)){ctx.fillStyle='rgba(15,44,49,.94)';ctx.fillRect(ox+10,oy+10,218,42);ctx.fillStyle='#7cdec0';ctx.font='bold 13px system-ui';ctx.textAlign='left';ctx.fillText('PARKED · CHANGE PEN',ox+20,oy+36)}ctx.font='11px monospace';ctx.textAlign='left';ctx.fillStyle='#8aabc1';ctx.fillText('X0 Y0',5,h-5)}
window.addEventListener('resize',draw);if(window.ResizeObserver)new ResizeObserver(draw).observe(cv.parentElement);draw();})();
</script><script>
/* PLOTTER_LAYOUT_PRESETS_V1: Save plot layout on this device in this browser. */
(()=>{'use strict';
const KEY='plotterStudio.plotLayout.v1';
const DISCRETE={
 letter:[216,280],legal:[216,356],tabloid:[279,432],halfletter:[140,216],executive:[184,267],
 a2:[420,594],a3:[297,420],a4:[210,297],a5:[148,210],a6:[105,148],a7:[74,105],b5:[176,250],
 env6:[92,165],env9:[98,225],env10:[105,241],enva2:[111,146],enva7:[133,184],env9x12:[229,305],
 dl:[110,220],c4:[229,324],c5:[162,229],c6:[114,162]
};
const get=id=>document.getElementById(id);
const ids=['width','height','margin','step','spacing','feed','travel','flip','paperPreset','paperOrientation'];
const settings=ids.filter(id=>get(id));
const preset=get('paperPreset'),orientation=get('paperOrientation'),width=get('width'),height=get('height');
if(!preset||!orientation||!width||!height)return;
let restoring=false;
function valid(el,value){
 if(el.type==='checkbox')return typeof value==='boolean';
 if(el.type==='number'){
  const n=Number(value),lo=el.min===''?-Infinity:Number(el.min),hi=el.max===''?Infinity:Number(el.max);
  return value!==''&&Number.isFinite(n)&&n>=lo&&n<=hi;
 }
 return typeof value==='string';
}
function save(){if(restoring)return;const data={};for(const id of settings){const el=get(id);data[id]=el.type==='checkbox'?el.checked:el.value;}try{localStorage.setItem(KEY,JSON.stringify(data))}catch(e){/* Browsers with storage disabled still work. */}}
function applyPreset(){const dims=DISCRETE[preset.value];if(!dims)return;const pair=orientation.value==='landscape'?[dims[1],dims[0]]:dims;width.value=String(pair[0]);height.value=String(pair[1]);save()}
function identifySize(){const x=Number(width.value),y=Number(height.value);for(const [id,[w,h]] of Object.entries(DISCRETE)){
 if(x===w&&y===h){preset.value=id;orientation.value='portrait';return}
 if(x===h&&y===w){preset.value=id;orientation.value='landscape';return}
 }preset.value='custom';
}
try{const saved=JSON.parse(localStorage.getItem(KEY)||'null');if(saved&&typeof saved==='object'&&!Array.isArray(saved)){
 restoring=true;
 for(const id of settings){const el=get(id);if(Object.prototype.hasOwnProperty.call(saved,id)&&valid(el,saved[id])){
  if(el.type==='checkbox')el.checked=saved[id];else el.value=saved[id];
 }}
 restoring=false;
 // Derive the preset from the actual restored dimensions so manual sizes stay custom.
 identifySize();
}}catch(e){restoring=false}
// Save immediately on editing, not just when Generate is clicked.
for(const id of settings){if(id==='paperPreset'||id==='paperOrientation')continue;const el=get(id);
 el.addEventListener('input',()=>{if(id==='width'||id==='height')identifySize();save()});
 el.addEventListener('change',()=>{if(id==='width'||id==='height')identifySize();save()});
}
preset.addEventListener('change',applyPreset);
orientation.addEventListener('change',()=>{
 if(DISCRETE[preset.value])applyPreset();else{const x=width.value;width.value=height.value;height.value=x;save()}
});
// Initialize selector to match defaults even if there is no stored state.
identifySize();
})();
</script></body></html>'''


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print('%s - %s' % (self.address_string(), fmt % args))

    def do_GET(self):
        if self.path != '/':
            self.send_error(404)
            return
        body = HTML.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != '/convert':
            self.send_error(404)
            return
        # No SVG byte limit. Local-only service, with a separate geometry limit.
        try:
            n = int(self.headers.get('Content-Length', '0'))
            if n < 1:
                raise ValueError('Request has no SVG data.')
            request = json.loads(self.rfile.read(n))
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_error(400, str(exc))
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/x-ndjson; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Accel-Buffering', 'no')
        self.end_headers()
        def write(message):
            self.wfile.write((json.dumps(message, separators=(',', ':')) + '\n').encode('utf-8'))
            self.wfile.flush()
        def progress(pct, label):
            write({'type': 'progress', 'percent': round(pct, 1), 'message': label})
        try:
            result = convert(request, progress)
            write({'type': 'done', 'result': result})
        except Exception as exc:
            write({'type': 'error', 'message': str(exc)[:400]})


if __name__ == '__main__':
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f'Plotter Studio: http://{HOST}:{PORT}')
    print('Press Ctrl+C to stop.')
    Timer(0.6, lambda: webbrowser.open(f'http://{HOST}:{PORT}')).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nShutting down')
    finally:
        server.server_close()
