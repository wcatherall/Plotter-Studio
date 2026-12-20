#!/usr/bin/env python3
"""Plotter Studio: local SVG-to-G-code converter and interactive preview.
Dependency: pip install svgelements
Run: python plotter_studio.py
"""
import io
import json
import math
import re
import webbrowser
from threading import Timer
from xml.etree import ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

try:
    from svgelements import SVG, Shape, Path, Move
except ImportError:
    raise SystemExit("Missing dependency. Run: python -m pip install svgelements")

HOST, PORT = '127.0.0.1', 8765
MAX_BYTES = 2 * 1024 * 1024
MAX_POINTS = 65000


def number(value, default, low, high):
    try:
        n = float(value)
        return n if math.isfinite(n) and low <= n <= high else default
    except (ValueError, TypeError):
        return default


def command(s, default):
    s = str(s or default).strip().upper()
    # Single non-motion G-code command. Do not permit comments, arbitrary newlines, or injected sequences.
    if not re.fullmatch(r'[GM]\d+(?:\s+[A-Z][-+]?\d+(?:\.\d+)?){0,3}', s):
        raise ValueError('Pen commands must be single G-code lines, e.g. M5 or M3 S1000.')
    if s.startswith(('G0', 'G1', 'G2', 'G3', 'G20', 'G21', 'G90', 'G91', 'G92')):
        raise ValueError('Pen commands cannot change XY motion, units, or position mode.')
    return s


def get_subpaths(svg_bytes, spacing_px_hint):
    if b'<!DOCTYPE' in svg_bytes.upper() or b'<!ENTITY' in svg_bytes.upper():
        raise ValueError('SVG files with DOCTYPE or ENTITY declarations are not supported.')
    try:
        root = ET.fromstring(svg_bytes)
    except ET.ParseError as exc:
        raise ValueError('Invalid SVG XML: ' + str(exc)) from exc
    ns = '{http://www.inkscape.org/namespaces/inkscape}'
    def local(el):
        return el.tag.rsplit('}', 1)[-1]
    explicit = [el for el in root.iter() if local(el) == 'g' and
                el.get(ns + 'groupmode') == 'layer']
    # If no editor-specific layers exist, multiple top-level groups count as pages.
    fallback = [el for el in root if local(el) == 'g'] if not explicit else []
    layers = explicit if explicit else fallback if len(fallback) > 1 else []
    layer_ids = {id(el): i + 1 for i, el in enumerate(layers)}
    names = {i + 1: (el.get(ns + 'label') or el.get('id') or 'Layer ' + str(i + 1))
             for i, el in enumerate(layers)}
    used_ids = {el.get('id') for el in root.iter() if el.get('id')}
    group_of = {}
    counter = 0
    def walk(el, active=0):
        nonlocal counter
        active = layer_ids.get(id(el), active)
        if local(el) in ('path', 'line', 'polyline', 'polygon', 'rect', 'circle', 'ellipse'):
            obj_id = el.get('id')
            if not obj_id:
                while True:
                    counter += 1
                    obj_id = '_plotter_auto_' + str(counter)
                    if obj_id not in used_ids:
                        used_ids.add(obj_id)
                        break
                el.set('id', obj_id)
            group_of[obj_id] = active
        for child in el:
            walk(child, active)
    walk(root)
    try:
        svg = SVG.parse(io.BytesIO(ET.tostring(root, encoding='utf-8')),
                        reify=True, ppi=96)
    except Exception as exc:
        raise ValueError(f'Invalid SVG: {str(exc)[:160]}') from exc
    paths = []
    count = 0
    try:
        bounds = svg.bbox()
        maxdim = max(bounds[2] - bounds[0], bounds[3] - bounds[1])
        spacing_px_hint = max(maxdim / 320, 0.0001)
    except (ValueError, TypeError, AttributeError):
        pass
    for element in svg.elements():
        if not isinstance(element, Shape):
            continue
        vals = getattr(element, 'values', {}) or {}
        if vals.get('display') == 'none' or vals.get('visibility') == 'hidden':
            continue
        try:
            path = Path(element)
        except (ValueError, TypeError, AttributeError):
            continue
        group = group_of.get(getattr(element, 'id', None), 0)
        current = []
        for seg in path:
            if isinstance(seg, Move):
                if len(current) > 1:
                    paths.append((group, current))
                current = []
                try:
                    p = seg.end
                    current.append((float(p.real), float(p.imag)))
                except (ValueError, TypeError, AttributeError):
                    pass
                continue
            if not hasattr(seg, 'point'):
                continue
            try:
                length = float(seg.length(error=0.2))
            except (ValueError, AttributeError, TypeError):
                try:
                    length = abs(seg.end - seg.start)
                except (ValueError, AttributeError, TypeError):
                    continue
            if not math.isfinite(length):
                continue
            steps = max(1, min(1500, math.ceil(length / spacing_px_hint)))
            for j in range(steps + (0 if current else 1)):
                t = (j + 1) / steps if current else j / steps
                try:
                    p = seg.point(min(1, t))
                    xy = (float(p.real), float(p.imag))
                except (ValueError, AttributeError, TypeError, ZeroDivisionError):
                    continue
                if all(math.isfinite(v) for v in xy) and (not current or math.dist(current[-1], xy) > 1e-7):
                    current.append(xy)
                    count += 1
                    if count > MAX_POINTS:
                        raise ValueError('SVG is too complex. Try simplifying the artwork.')
        if len(current) > 1:
            paths.append((group, current))
    if not paths:
        raise ValueError('No drawable SVG outlines found. Convert text to paths and use vector shapes.')
    # Unlayered elements are first, then named layers in document order.
    grouped = {}
    for group, points in paths:
        grouped.setdefault(group, []).append(points)
    return [(names.get(g, 'Artwork') if layers else 'Artwork', grouped[g])
            for g in sorted(grouped)]


def generate(data):
    content = data.get('svg', '')
    if not isinstance(content, str) or not content.lstrip().startswith('<'):
        raise ValueError('Please load a valid SVG file.')
    src = content.encode('utf-8')
    if len(src) > MAX_BYTES:
        raise ValueError('SVG exceeds the 2 MB file limit.')
    width = number(data.get('width'), 180, 1, 1000)
    height = number(data.get('height'), 180, 1, 1000)
    margin = number(data.get('margin'), 10, 0, 200)
    step = number(data.get('step'), 0.8, 0.05, 10)
    feed = number(data.get('feed'), 1500, 1, 20000)
    travel = number(data.get('travel'), 3000, 1, 30000)
    if width <= 2 * margin or height <= 2 * margin:
        raise ValueError('Margins must be smaller than half the paper size.')
    up = command(data.get('up'), 'M5')
    down = command(data.get('down'), 'M3 S1000')
    if up == down:
        raise ValueError('Pen-up and pen-down commands must differ.')
    flip_y = bool(data.get('flip', True))
    # First extract sufficiently fine curves in SVG coordinate units, then resample in mm.
    layers = get_subpaths(src, 1.0)
    coords = [xy for _, subpaths in layers for path in subpaths for xy in path]
    minx = min(x for x, y in coords)
    maxx = max(x for x, y in coords)
    miny = min(y for x, y in coords)
    maxy = max(y for x, y in coords)
    extentx, extenty = maxx - minx, maxy - miny
    if max(extentx, extenty) == 0:
        raise ValueError('SVG geometry has no area.')
    scale = min((width - 2 * margin) / max(extentx, 1e-9), (height - 2 * margin) / max(extenty, 1e-9))
    offset_x = (width - extentx * scale) / 2
    offset_y = (height - extenty * scale) / 2
    def mapped(p):
        x = offset_x + (p[0] - minx) * scale
        y = offset_y + ((maxy - p[1]) if flip_y else (p[1] - miny)) * scale
        return (x, y)
    # Use target-space distance tolerance by resampling the source geometry.
    resolved_layers = []
    output_count = 0
    for layer_name, subpaths in layers:
        layer_paths = []
        for subpath in subpaths:
            src_points = [mapped(p) for p in subpath]
            out = [src_points[0]]
            for i in range(1, len(src_points)):
                a, b = out[-1], src_points[i]
                dist = math.dist(a, b)
                if dist < 1e-7:
                    continue
                n = max(1, math.ceil(dist / step))
                for k in range(1, n + 1):
                    out.append((a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n))
                    if output_count + len(out) > MAX_POINTS:
                        raise ValueError('Too many output points. Increase point spacing.')
            if len(out) > 1:
                layer_paths.append(out)
                output_count += len(out)
        if layer_paths:
            resolved_layers.append((layer_name, layer_paths))
    if not resolved_layers:
        raise ValueError('No drawable paths remain after conversion.')

    lines = ['; Plotter Studio - SVG to G-code', 'G21 ; millimeters',
             'G90 ; absolute positioning', f'G0 F{travel:.0f}', up]
    events, pauses = [], []
    pos = (0.0, 0.0)
    for layer_num, (layer_name, paths) in enumerate(resolved_layers):
        safe_name = re.sub(r'[^A-Za-z0-9 _.,-]', '', layer_name)[:70] or 'Untitled'
        lines.append(f'; Layer {layer_num + 1}: {safe_name}')
        for subpath in paths:
            p = subpath[0]
            lines.append(f'G0 X{p[0]:.3f} Y{p[1]:.3f} F{travel:.0f}')
            events.append({'i': len(lines)-1, 'a': pos, 'b': p, 'draw': False})
            pos = p
            lines.append(down)
            for p in subpath[1:]:
                if math.dist(pos, p) < 0.0005:
                    continue
                lines.append(f'G1 X{p[0]:.3f} Y{p[1]:.3f} F{feed:.0f}')
                events.append({'i': len(lines)-1, 'a': pos, 'b': p, 'draw': True})
                pos = p
            lines.append(up)
        # Return to the current WORK origin (G90 X0 Y0) before swapping a pen.
        lines.append(f'G0 X0.000 Y0.000 F{travel:.0f}')
        events.append({'i': len(lines)-1, 'a': pos, 'b': [0, 0], 'draw': False})
        pos = (0.0, 0.0)
        if layer_num < len(resolved_layers) - 1:
            lines.append(f'; Tool change: next layer {layer_num + 2}')
            lines.append('M0')
            pauses.append(len(lines)-1)
    lines += ['; End of plot']
    if len(lines) > 75000:
        raise ValueError('G-code is too long. Increase point spacing.')
    return {'gcode': '\n'.join(lines) + '\n', 'events': events, 'lines': lines,
            'pauses': pauses,
            'layerNames': [name for name, _ in resolved_layers],
            'stats': {'layers': len(resolved_layers),
                      'paths': sum(len(paths) for _, paths in resolved_layers),
                      'segments': sum(len(path)-1 for _, paths in resolved_layers for path in paths),
                      'width': round(extentx * scale, 1), 'height': round(extenty * scale, 1),
                      'paperWidth': width, 'paperHeight': height}}


HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Plotter Studio · SVG → G-code</title>
<style>
:root{color-scheme:dark;--bg:#0d1421;--panel:#161f30;--card:#1c293b;--border:#304057;--muted:#9cacc1;--ink:#edf3fd;--accent:#78ddc0;--blue:#8ebdff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px system-ui,-apple-system,Segoe UI,sans-serif}header{padding:22px clamp(16px,3vw,40px);border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}.kicker{font-size:11px;color:var(--accent);letter-spacing:2px;text-transform:uppercase;font-weight:700}h1{font-size:25px;margin:3px 0;letter-spacing:-.8px}header p{margin:5px 0 0;color:var(--muted)}.pill{border:1px solid #346553;background:#12362e;padding:7px 10px;border-radius:20px;color:var(--accent);font-size:12px}main{padding:22px clamp(16px,3vw,40px);display:grid;grid-template-columns:minmax(270px,350px) minmax(0,1fr);gap:20px;align-items:start;max-width:1600px;margin:auto}.side,.workspace{min-width:0}.box{background:var(--panel);border:1px solid var(--border);border-radius:15px;padding:19px;margin-bottom:16px;box-shadow:0 8px 25px #0002}.title{font-size:15px;font-weight:750;display:flex;align-items:center;gap:8px;margin-bottom:13px}.num{display:grid;place-items:center;width:23px;height:23px;border-radius:7px;background:#284637;color:var(--accent);font-size:12px}label{display:block;color:#c3d0e2;font-weight:600;margin:0 0 6px;font-size:12px}.field{margin-bottom:12px}input[type=number],input[type=text],select{width:100%;border:1px solid #41536a;background:#0d1827;color:var(--ink);border-radius:8px;padding:9px 10px;outline:none;font:inherit}input:focus-visible,button:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:2px}.row{display:grid;grid-template-columns:1fr 1fr;gap:10px}.drop{display:block;cursor:pointer;border:1.5px dashed #4d6883;text-align:center;border-radius:12px;padding:22px 10px;background:#14253a;transition:.2s}.drop:hover,.drop.drag{background:#1c3850;border-color:var(--accent)}.drop strong{display:block;margin:7px 0 3px}.drop small,.hint{font-size:12px;color:var(--muted)}.drop input{display:none}.check{display:flex;align-items:center;gap:9px;color:var(--ink);font-size:13px;margin:2px 0 12px}.check input{accent-color:#6ed2b7}.actions{display:flex;gap:10px}.btn{border:1px solid #435771;background:#263a52;color:var(--ink);cursor:pointer;font:700 13px system-ui;border-radius:9px;padding:10px 15px}.btn.primary{background:var(--accent);border-color:var(--accent);color:#0b2420}.btn:disabled{opacity:.4;cursor:not-allowed}.btn.full{width:100%}.muted{color:var(--muted)}.status{font-size:12px;line-height:1.6;margin-top:10px;color:var(--muted);min-height:18px}.status.error{color:#ffaaaa}.maphead{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}.legend{font-size:11px;color:var(--muted);display:flex;gap:13px}.dot{display:inline-block;width:10px;height:3px;border-radius:4px;vertical-align:middle;margin-right:5px;background:var(--accent)}.dot.travel{background:#7792b8}.canvaswrap{height:min(56vh,510px);min-height:320px;border:1px solid #3e4e65;background:#0c1726;border-radius:10px;overflow:hidden}canvas{width:100%;height:100%;display:block}.scrub{display:flex;gap:12px;align-items:center;margin-top:14px}.scrub input{flex:1;accent-color:var(--accent);min-width:40px}.mono{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12px;color:#bad2ec}.small{font-size:11px;color:var(--muted)}.stats{display:flex;gap:10px;margin-top:13px;flex-wrap:wrap}.stat{padding:8px 11px;background:#223147;border:1px solid #334962;border-radius:8px;color:#bfd1e5;font-size:12px}.stat b{color:#fff}.codeHeader{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:12px;flex-wrap:wrap}.codeRows{background:#0b1420;border:1px solid #35475c;border-radius:9px;height:258px;overflow:auto;font:12px/22px ui-monospace,Consolas,monospace;scrollbar-color:#536d84 #142336}.codeline{display:flex;min-width:max-content;white-space:pre;padding:0 10px;cursor:pointer}.codeline .ln{display:inline-block;min-width:48px;user-select:none;color:#6e869e}.codeline.active{background:#235246;color:#eafff8}.codeline:hover{background:#2b435b}.note{color:#a5b5c9;font-size:12px;line-height:1.55;margin:0}footer{padding:0 24px 20px;text-align:center;color:#8797ad;font-size:12px}@media(max-width:880px){main{grid-template-columns:1fr}.canvaswrap{height:390px}}@media(max-width:450px){.row{grid-template-columns:1fr 1fr}.box{padding:14px}.canvaswrap{min-height:250px;height:270px}.scrub{flex-wrap:wrap}}
</style></head><body><header><div><div class="kicker">Vector → motion</div><h1>Plotter Studio <span style="color:var(--accent)">↗</span></h1><p>Turn SVG artwork into pen-plotter G-code and inspect every movement.</p></div><span class="pill">● Local Python server</span></header>
<main><section class="side">
<div class="box"><div class="title"><span class="num">1</span> Artwork</div><label class="drop" id="drop"><input id="file" type="file" accept=".svg,image/svg+xml"><span style="font-size:30px;color:var(--accent)">⇧</span><strong id="fileLabel">Choose an SVG file</strong><small>or drop it here · max 2 MB</small></label><div class="status" id="fileInfo">Load a vector drawing to begin.</div></div>
<div class="box"><div class="title"><span class="num">2</span> Plot layout</div><div class="row"><div class="field"><label for="width">Paper width · mm</label><input id="width" type="number" min="1" max="1000" value="180"></div><div class="field"><label for="height">Paper height · mm</label><input id="height" type="number" min="1" max="1000" value="180"></div></div><div class="row"><div class="field"><label for="margin">Margin · mm</label><input id="margin" type="number" min="0" max="200" step="0.5" value="10"></div><div class="field"><label for="step">Point spacing · mm</label><input id="step" type="number" min="0.05" max="10" step="0.1" value="0.8"></div></div><label class="check"><input type="checkbox" id="flip" checked> Flip SVG Y axis for plotter coordinates</label><div class="row"><div class="field"><label for="feed">Drawing feed · mm/min</label><input id="feed" type="number" min="1" value="1500"></div><div class="field"><label for="travel">Travel feed · mm/min</label><input id="travel" type="number" min="1" value="3000"></div></div></div>
<div class="box"><div class="title"><span class="num">3</span> Pen controls</div><div class="row"><div class="field"><label for="up">Pen up · G-code</label><input id="up" type="text" value="M5" spellcheck="false"></div><div class="field"><label for="down">Pen down · G-code</label><input id="down" type="text" value="M3 S1000" spellcheck="false"></div></div><p class="note" style="margin-bottom:14px">Pen-up runs before travel, pen-down before drawing. At each layer change, the plotter returns to work X0 Y0 and emits M0. Verify your controller supports it.</p><button class="btn primary full" id="convert" type="button">Generate G-code →</button><div class="status" id="status" role="status">Ready when you are.</div></div>
</section><section class="workspace"><div class="box"><div class="maphead"><div class="title" style="margin:0"><span class="num">4</span> Toolpath preview</div><div class="legend"><span><i class="dot"></i>Pen down</span><span><i class="dot travel"></i>Pen up</span></div></div><div class="canvaswrap" style="margin-top:14px"><canvas id="canvas" aria-label="Plotter movement preview"></canvas></div><div class="scrub"><button class="btn" type="button" id="play" disabled>▶ Play</button><input type="range" id="scrubber" min="0" max="1" value="0" disabled aria-label="Scrub through G-code"><span class="mono" id="progress">0 / 0</span></div><div class="stats" id="stats"><span class="stat">Upload a file to see a toolpath</span></div></div>
<div class="box"><div class="codeHeader"><div class="title" style="margin:0"><span class="num">5</span> G-code</div><button class="btn" id="download" disabled type="button">↓ Download .gcode</button></div><div class="codeRows" id="codeRows" tabindex="0" aria-label="G-code lines, click a line to seek"><div class="codeline small">Generated commands will appear here.</div></div><p class="hint" style="margin:10px 0 0">Drag the scrubber, play the route, or click a G-code line. Playback stops at each M0 layer change until you press Resume. Blue = travel, mint = drawing.</p></div></section></main><footer>Check commands and travel bounds in your controller before running on hardware.</footer>
<script>
(()=>{'use strict';const $=id=>document.getElementById(id);let svg='',result=null,idx=0,playing=false,frame=0,lastTick=0,filename='drawing';const canvas=$('canvas'),ctx=canvas.getContext('2d');const input=$('file'),slider=$('scrubber'),code=$('codeRows');
function setStatus(text,error=false){$('status').textContent=text;$('status').className='status'+(error?' error':'')}
async function load(f){if(!f)return;if(!/\.svg$/i.test(f.name)){setStatus('Please choose an .svg file.',true);return}if(f.size>2*1024*1024){setStatus('SVG must be 2 MB or smaller.',true);return}svg=await f.text();filename=f.name.replace(/\.svg$/i,'');$('fileLabel').textContent=f.name;$('fileInfo').textContent=(f.size/1024).toFixed(1)+' KB · Ready to convert';setStatus('SVG loaded. Generate to view the toolpath.');stop()}
input.addEventListener('change',e=>load(e.target.files[0]));const drop=$('drop');for(const name of ['dragover','dragenter'])drop.addEventListener(name,e=>{e.preventDefault();drop.classList.add('drag')});for(const name of ['dragleave','drop'])drop.addEventListener(name,e=>{e.preventDefault();drop.classList.remove('drag')});drop.addEventListener('drop',e=>load(e.dataTransfer.files[0]));
async function convert(){if(!svg){setStatus('Choose an SVG file first.',true);return}stop();setStatus('Converting SVG…');$('convert').disabled=true;const keys=['width','height','margin','step','feed','travel','up','down'];let data={svg,flip:$('flip').checked};for(let key of keys)data[key]=$(key).value;try{let res=await fetch('/convert',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});let obj=await res.json();if(!res.ok)throw Error(obj.error||'Conversion failed');result=obj;idx=obj.lines.length-1;slider.max=Math.max(1,idx);slider.value=idx;slider.disabled=false;$('play').disabled=false;$('download').disabled=false;renderLines();renderStats();draw();updateProgress();setStatus('G-code ready. Review the path before plotting.')}catch(err){setStatus(err.message,true)}finally{$('convert').disabled=false}}
$('convert').addEventListener('click',convert);
function renderStats(){let s=result.stats;$('stats').replaceChildren();for(let [key,value] of [['Layers',s.layers],['Shapes',s.paths],['G1 segments',s.segments],['Extents',s.width+' × '+s.height+' mm'],['Commands',result.lines.length]]){let d=document.createElement('span');d.className='stat';let b=document.createElement('b');b.textContent=value;d.append(key+': ',b);$('stats').append(d)}}
function renderLines(){code.replaceChildren();const frag=document.createDocumentFragment();result.lines.forEach((line,i)=>{let row=document.createElement('div');row.className='codeline';row.dataset.i=i;let n=document.createElement('span');n.className='ln';n.textContent=String(i+1).padStart(4,' ')+'  ';let t=document.createElement('span');t.textContent=line;row.append(n,t);frag.append(row)});code.append(frag)}
function highlight(scroll=false){const old=code.querySelector('.active');if(old)old.classList.remove('active');const active=code.children[idx];if(active){active.classList.add('active');if(scroll)active.scrollIntoView({block:'nearest'})}}
function updateProgress(scroll=false){slider.value=idx;$('progress').textContent=(idx+1)+' / '+result.lines.length+(result.pauses.includes(idx)?' · TOOL CHANGE':'');highlight(scroll);if(!playing&&result.pauses.includes(idx)){$('play').textContent='▶ Resume';$('status').textContent='Tool change: pen parked at work origin (0,0). Resume playback when ready.'}}
code.addEventListener('click',e=>{if(!result)return;const line=e.target.closest('[data-i]');if(line){stop();idx=+line.dataset.i;slider.value=idx;draw();updateProgress()}});
slider.addEventListener('input',()=>{if(!result)return;stop();idx=+slider.value;draw();updateProgress(true)});
function stop(){playing=false;cancelAnimationFrame(frame);$('play').textContent='▶ Play'}
$('play').addEventListener('click',()=>{if(!result)return;if(playing){stop();return}if(idx>=result.lines.length-1)idx=0;else if(result.pauses.includes(idx))idx++;playing=true;$('play').textContent='Ⅱ Pause';lastTick=0;function tick(t){if(!playing)return;if(!lastTick)lastTick=t;let elapsed=t-lastTick;if(elapsed>25){let target=Math.min(result.lines.length-1,idx+Math.max(1,Math.floor(elapsed/10)));let nextPause=result.pauses.find(p=>p>idx&&p<=target);idx=nextPause===undefined?target:nextPause;lastTick=t;draw();updateProgress(true);if(nextPause!==undefined){stop();$('play').textContent='▶ Resume';return}}if(idx<result.lines.length-1)frame=requestAnimationFrame(tick);else stop()}frame=requestAnimationFrame(tick)});
$('download').addEventListener('click',()=>{if(!result)return;let a=document.createElement('a');let url=URL.createObjectURL(new Blob([result.gcode],{type:'text/plain'}));a.href=url;a.download=filename+'.gcode';a.click();setTimeout(()=>URL.revokeObjectURL(url),300)});
function draw(){const dpr=window.devicePixelRatio||1,w=canvas.clientWidth,h=canvas.clientHeight;if(!w||!h)return;canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,w,h);ctx.fillStyle='#0c1726';ctx.fillRect(0,0,w,h);if(!result){ctx.fillStyle='#8297ab';ctx.textAlign='center';ctx.font='14px system-ui';ctx.fillText('Your plot preview will appear here',w/2,h/2);return}const paperW=result.stats.paperWidth,paperH=result.stats.paperHeight,pad=23;let scale=Math.min((w-2*pad)/paperW,(h-2*pad)/paperH);let ox=(w-paperW*scale)/2,oy=(h-paperH*scale)/2;ctx.fillStyle='#f9fcfa';ctx.fillRect(ox,oy,paperW*scale,paperH*scale);ctx.strokeStyle='#40516c';ctx.lineWidth=1;ctx.strokeRect(ox,oy,paperW*scale,paperH*scale);const pos=p=>[ox+p[0]*scale,oy+(paperH-p[1])*scale];let last=null;for(let e of result.events){if(e.i>idx)break;let a=pos(e.a),b=pos(e.b);ctx.beginPath();ctx.moveTo(...a);ctx.lineTo(...b);ctx.strokeStyle=e.draw?'#168c77':'#8ca6be';ctx.lineWidth=e.draw?1.65:1;ctx.setLineDash(e.draw?[]:[3,4]);ctx.stroke();last=b;}ctx.setLineDash([]);if(result.pauses.includes(idx)){ctx.fillStyle='rgba(15,37,46,.91)';ctx.fillRect(ox+8,oy+8,Math.min(paperW*scale-16,215),44);ctx.fillStyle='#78ddc0';ctx.font='bold 13px system-ui';ctx.textAlign='left';ctx.fillText('PARKED · TOOL CHANGE',ox+17,oy+35)}if(last){ctx.beginPath();ctx.arc(last[0],last[1],4,0,Math.PI*2);ctx.fillStyle='#f87171';ctx.fill();ctx.lineWidth=1.5;ctx.strokeStyle='#fff';ctx.stroke()}ctx.fillStyle='#7b93ac';ctx.font='11px monospace';ctx.textAlign='left';ctx.fillText('0,0',4,h-5)}
window.addEventListener('resize',draw);if(window.ResizeObserver)new ResizeObserver(draw).observe(canvas.parentElement);draw();})();
</script></body></html>'''


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print('%s - %s' % (self.address_string(), fmt % args))

    def respond(self, code, value, content_type):
        data = value.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if urlparse(self.path).path == '/':
            self.respond(200, HTML, 'text/html; charset=utf-8')
        else:
            self.respond(404, 'Not found', 'text/plain; charset=utf-8')

    def do_POST(self):
        if urlparse(self.path).path != '/convert':
            return self.respond(404, 'Not found', 'text/plain; charset=utf-8')
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if size <= 0 or size > MAX_BYTES * 2:
                raise ValueError('Request must be smaller than 4 MB.')
            data = json.loads(self.rfile.read(size))
            output = generate(data)
            self.respond(200, json.dumps(output), 'application/json; charset=utf-8')
        except (ValueError, TypeError, KeyError) as exc:
            self.respond(400, json.dumps({'error': str(exc)}), 'application/json; charset=utf-8')
        except Exception as exc:
            self.respond(500, json.dumps({'error': 'Unable to convert this SVG: ' + str(exc)[:100]}), 'application/json; charset=utf-8')


if __name__ == '__main__':
    print(f'Plotter Studio running at http://{HOST}:{PORT}')
    print('Press Ctrl+C to stop.')
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
        Timer(0.65, lambda: webbrowser.open(f'http://{HOST}:{PORT}')).start()
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nStopped.')
