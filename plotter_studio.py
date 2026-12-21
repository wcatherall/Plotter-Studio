#!/usr/bin/env python3
"""Plotter Studio: SVG to G-code for pen plotters. Start: python plotter_studio.py"""
import io
import json
import math
import re
import webbrowser
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Timer

try:
    from svgelements import SVG, Shape, Path as SVGPath, Move
except ImportError:
    raise SystemExit('Install dependency: python -m pip install svgelements')

HOST, PORT = '127.0.0.1', 8765
# The point limit from earlier builds is lifted; the application is still bound by memory.
# Maximum exported G1 segments is configurable. Avoid allocating unlimited browser DOM rows.
MAX_GCODE_MOVES = 500_000


def num(data, key, default, lower, upper):
    try:
        val = float(data.get(key, default))
        if math.isfinite(val) and lower <= val <= upper:
            return val
    except (ValueError, TypeError):
        pass
    raise ValueError(f'{key} must be between {lower} and {upper}.')


def pen_code(data, key, default):
    val = str(data.get(key) or default).upper().strip()
    if not re.fullmatch(r'M\d+(?:\s+[A-Z][-+]?\d+(?:\.\d+)?){0,3}', val):
        raise ValueError(f'Invalid {key} command. Enter one M-code, such as M5 or M3 S1000.')
    return val


def decode_svg(svg_text, progress):
    if not isinstance(svg_text, str) or not svg_text.lstrip().startswith('<'):
        raise ValueError('Load a valid .svg file.')
    binary = svg_text.encode('utf-8')
    if b'<!DOCTYPE' in binary.upper() or b'<!ENTITY' in binary.upper():
        raise ValueError('SVG files with DOCTYPE / ENTITY declarations are unsupported.')
    progress(15, 'Reading SVG layers')
    try:
        root = ET.fromstring(binary)
    except ET.ParseError as exc:
        raise ValueError('Invalid SVG XML: ' + str(exc)) from exc
    if not root.tag.endswith('svg'):
        raise ValueError('This file does not contain an SVG root element.')
    ink = '{http://www.inkscape.org/namespaces/inkscape}'
    def tag(node):
        return node.tag.rsplit('}', 1)[-1]
    explicit = [el for el in root.iter() if tag(el) == 'g' and el.get(ink+'groupmode') == 'layer']
    top_groups = [el for el in root if tag(el) == 'g'] if not explicit else []
    groups = explicit if explicit else top_groups if len(top_groups) > 1 else []
    layer_ids = {id(el): index+1 for index, el in enumerate(groups)}
    layer_names={i+1:el.get(ink+'label') or el.get('id') or f'Layer {i+1}' for i,el in enumerate(groups)}
    existing={el.get('id') for el in root.iter() if el.get('id')}
    group_for={}; serial=0
    def walk(el, group=0):
        nonlocal serial
        group=layer_ids.get(id(el),group)
        if tag(el) in ('path','line','polyline','polygon','rect','circle','ellipse'):
            obj=el.get('id')
            if not obj:
                while True:
                    serial+=1
                    obj=f'_ps_{serial}'
                    if obj not in existing:
                        existing.add(obj)
                        break
                el.set('id',obj)
            group_for[obj]=group
        for child in el: walk(child,group)
    walk(root)
    progress(21,'Parsing vector geometry')
    svg=SVG.parse(io.BytesIO(ET.tostring(root,encoding='utf-8')),reify=True,ppi=96)
    try:
        box=svg.bbox()
        maxdim=max(box[2]-box[0],box[3]-box[1],0.001)
    except (ValueError,TypeError):
        maxdim=100
    pieces=[e for e in svg.elements() if isinstance(e,Shape)]
    if not pieces: raise ValueError('No vector shapes found. Convert text to paths first.')
    layer_paths={}; count=0
    for ind,element in enumerate(pieces):
        values=getattr(element,'values',{}) or {}
        if values.get('display')=='none' or values.get('visibility')=='hidden': continue
        try: paths=SVGPath(element)
        except (ValueError,TypeError,AttributeError): continue
        group=group_for.get(getattr(element,'id',None),0)
        current=[]
        def finish():
            nonlocal current
            if len(current)>1: layer_paths.setdefault(group,[]).append(current)
            current=[]
        for seg in paths:
            if isinstance(seg,Move):
                finish()
                try:
                    p=seg.end
                    point=(float(p.real),float(p.imag))
                    if all(map(math.isfinite,point)): current=[point]
                except (ValueError,TypeError,AttributeError): pass
                continue
            if not hasattr(seg,'point'): continue
            try: length=float(seg.length(error=0.2))
            except (ValueError,TypeError,AttributeError):
                try: length=abs(seg.end-seg.start)
                except (ValueError,TypeError,AttributeError): continue
            if not math.isfinite(length): continue
            # Adaptively sample source geometry. This is a quality setting, not a hard point count.
            steps=min(2000,max(1,math.ceil(length/max(maxdim/500,0.0001))))
            for j in range((1 if current else 0),steps+1):
                try:
                    p=seg.point(j/steps)
                    point=(float(p.real),float(p.imag))
                except (ValueError,TypeError,AttributeError,ZeroDivisionError): continue
                if all(map(math.isfinite,point)) and (not current or math.dist(current[-1],point)>1e-8):
                    current.append(point)
                    count+=1
        finish()
        if ind%max(1,len(pieces)//40)==0 or ind==len(pieces)-1:
            progress(22+31*(ind+1)/len(pieces),f'Processing SVG shape {ind+1} of {len(pieces)}')
    if not layer_paths: raise ValueError('No drawable paths found in the SVG.')
    return [(layer_names.get(k,'Artwork'),layer_paths[k]) for k in sorted(layer_paths)],count


def optimize_paths(paths, start=(0.,0.), progress=None):
    """Nearest-next greedy traversal per layer. Reverse open strokes when closer.
    For closed strokes, rotate the entry vertex to reduce pen-up travel.
    Never joins paths or changes their drawn geometry; does not cross layers.
    """
    remaining=list(range(len(paths)))
    result=[]
    here=start
    total=len(remaining)
    while remaining:
        best=None; best_d=float('inf'); reverse=False
        # O(n^2) greedy ordering, no dependency on scipy. Fast enough for typical drawings.
        for i in remaining:
            pts=paths[i]
            d0=(pts[0][0]-here[0])**2+(pts[0][1]-here[1])**2
            d1=(pts[-1][0]-here[0])**2+(pts[-1][1]-here[1])**2
            candidate=min(d0,d1)
            if candidate<best_d:
                best_d=candidate;best=i;reverse=d1<d0
        remaining.remove(best)
        src=paths[best]
        closed=len(src)>2 and math.dist(src[0],src[-1])<=1e-5
        if closed:
            ring=src[:-1]
            # Rotate the seam of closed contours to the nearest available point.
            j=min(range(len(ring)),key=lambda i:(ring[i][0]-here[0])**2+(ring[i][1]-here[1])**2)
            chosen=ring[j:]+ring[:j]+[ring[j]]
        else:
            chosen=list(reversed(src)) if reverse else src
        result.append(chosen)
        here=chosen[-1]
        if progress and (len(result)%max(1,total//25)==0 or not remaining):
            progress(len(result),total)
    return result


def convert(data, progress=lambda percent,message:None):
    width=num(data,'width',180,1,1500);height=num(data,'height',180,1,1500)
    margin=num(data,'margin',10,0,350)
    spacing=num(data,'spacing',data.get('step',0.8),0.05,10)
    feed=num(data,'feed',1500,1,20000);travel=num(data,'travel',3000,1,30000)
    if min(width,height)<=2*margin:raise ValueError('Margin must be less than half the paper size.')
    up=pen_code(data,'up','M5');down=pen_code(data,'down','M3 S1000')
    if up==down: raise ValueError('Pen-up and pen-down commands must differ.')
    raw_layers,source_points=decode_svg(data.get('svg'),progress)
    progress(54,'Scaling artwork to plot area')
    points=[p for _,paths in raw_layers for path in paths for p in path]
    minx=min(x for x,y in points);maxx=max(x for x,y in points)
    miny=min(y for x,y in points);maxy=max(y for x,y in points)
    spanx=maxx-minx;spany=maxy-miny
    if max(spanx,spany)<1e-10:raise ValueError('Artwork has no drawable extent.')
    scale=min((width-2*margin)/max(spanx,1e-10),(height-2*margin)/max(spany,1e-10))
    dx=(width-spanx*scale)/2;dy=(height-spany*scale)/2
    flip=data.get('flip',True) is not False
    def transform(p):return (dx+(p[0]-minx)*scale,dy+((maxy-p[1]) if flip else (p[1]-miny))*scale)
    layers=[(name,[[transform(p) for p in path] for path in paths]) for name,paths in raw_layers]
    lines=['; Plotter Studio','G21 ; mm','G90 ; absolute work coordinates',f'G0 F{travel:.0f}',up]
    events=[];pauses=[];pos=(0.,0.);draw_count=0;num_paths=0;previous_travel=0;optimized_travel=0
    layer_names=[name for name,_ in layers]
    for layer_i,(name,paths) in enumerate(layers):
        name=re.sub('[^A-Za-z0-9 _.,-]','',name)[:70] or f'Layer {layer_i+1}'
        lines.append(f'; Layer {layer_i+1}: {name}')
        # Before optimization, measure original order's travel within this layer.
        p0=pos
        for path in paths:
            previous_travel+=math.dist(p0,path[0]);p0=path[-1]
        def report(done,total):
            progress(56+15*(layer_i+((done/total) if total else 1))/len(layers),
                     f'Finding nearest path: layer {layer_i+1}/{len(layers)}, {done}/{total}')
        ordered=optimize_paths(paths,pos,report)
        for path in ordered:
            num_paths+=1
            first=path[0]
            optimized_travel+=math.dist(pos,first)
            lines.append(f'G0 X{first[0]:.3f} Y{first[1]:.3f} F{travel:.0f}')
            events.append({'i':len(lines)-1,'a':pos,'b':first,'draw':False,'layer':layer_i})
            pos=first
            lines.append(down)
            for pt in path[1:]:
                a=pos;length=math.dist(a,pt)
                if length<0.0005:continue
                n=max(1,math.ceil(length/spacing))
                for j in range(1,n+1):
                    b=(a[0]+(pt[0]-a[0])*j/n,a[1]+(pt[1]-a[1])*j/n)
                    lines.append(f'G1 X{b[0]:.3f} Y{b[1]:.3f} F{feed:.0f}')
                    events.append({'i':len(lines)-1,'a':pos,'b':b,'draw':True,'layer':layer_i})
                    pos=b;draw_count+=1
                    if draw_count>MAX_GCODE_MOVES:
                        raise ValueError('Exceeded 500,000 G-code drawing moves. Increase point spacing.')
            lines.append(up)
        lines.append(f'G0 X0.000 Y0.000 F{travel:.0f}')
        events.append({'i':len(lines)-1,'a':pos,'b':(0,0),'draw':False,'layer':layer_i})
        pos=(0.,0.)
        if layer_i<len(layers)-1:
            lines.append(f'; Change pen for layer {layer_i+2}')
            lines.append('M0');pauses.append(len(lines)-1)
        progress(72+25*(layer_i+1)/len(layers),f'Generated layer {layer_i+1} of {len(layers)}')
    lines.append('; End of plot')
    progress(99,'Finalizing preview')
    return {'gcode':'\n'.join(lines)+'\n','lines':lines,'events':events,'pauses':pauses,'layerNames':layer_names,
            'stats':{'layers':len(layers),'paths':num_paths,'moves':draw_count,
                     'width':width,'height':height,'drawingWidth':round(spanx*scale,1),
                     'drawingHeight':round(spany*scale,1),'sourcePoints':source_points,
                     'travelBefore':round(previous_travel,1),'travelAfter':round(optimized_travel,1)}}

HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Plotter Studio</title>
<style>
:root{color-scheme:dark;--bg:#0d1522;--panel:#172537;--border:#30455c;--ink:#edf4fc;--muted:#a8bdd2;--accent:#78dcbc;--blue:#8eb9ee}*{box-sizing:border-box}body{background:var(--bg);color:var(--ink);font:14px system-ui,Segoe UI,sans-serif;margin:0}header{padding:22px max(16px,3vw);border-bottom:1px solid var(--border);display:flex;justify-content:space-between;gap:10px;align-items:center}.tag{color:var(--accent);font-size:11px;letter-spacing:2px;text-transform:uppercase;font-weight:750}h1{font-size:27px;letter-spacing:-.8px;margin:3px 0}p{color:var(--muted);margin:5px 0}main{display:grid;grid-template-columns:minmax(270px,350px) minmax(0,1fr);gap:18px;padding:20px max(16px,3vw);max-width:1600px;margin:0 auto}section{min-width:0}.box{background:var(--panel);border:1px solid var(--border);border-radius:15px;padding:17px;margin:0 0 16px;box-shadow:0 6px 24px #0002}.title{font-weight:750;font-size:15px;margin-bottom:15px}.badge{display:inline-grid;place-items:center;width:24px;height:24px;border-radius:8px;margin-right:7px;background:#274c42;color:var(--accent);font-size:12px}label{display:block;font-size:12px;color:#d4e2ef;font-weight:650;margin:0 0 6px}input[type=number],input[type=text],select{width:100%;padding:9px;color:var(--ink);background:#0b192b;border:1px solid #4b6078;border-radius:8px;font:inherit}input:focus-visible,button:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:2px}.row{display:grid;grid-template-columns:1fr 1fr;gap:10px}.field{margin-bottom:11px}.drop{display:block;text-align:center;cursor:pointer;border:2px dashed #536e88;background:#152a40;border-radius:11px;padding:25px 10px}.drop.drag,.drop:hover{border-color:var(--accent);background:#1c3850}.drop input{display:none}.drop strong{display:block;margin-top:7px;overflow-wrap:anywhere}.drop small{display:block;color:var(--muted);margin-top:7px}.check{display:flex;align-items:center;gap:8px;font-weight:500;color:var(--ink);margin:8px 0 14px}.check input{accent-color:var(--accent)}button{cursor:pointer;border:1px solid #4f6780;background:#2a425a;color:var(--ink);border-radius:9px;padding:9px 12px;font:700 13px system-ui}button.primary{width:100%;background:var(--accent);color:#06261e;border-color:var(--accent)}button:disabled{opacity:.4;cursor:not-allowed}.status,.hint{margin-top:9px;color:var(--muted);font-size:12px;line-height:1.6}.error{color:#ffa3a3}.progress{border-radius:10px;border:1px solid #426077;background:#0d1b2a;padding:9px;margin-top:10px}.progrow{display:flex;justify-content:space-between;gap:6px;color:var(--muted);font-size:12px}.track{height:9px;background:#253b50;border-radius:8px;overflow:hidden;margin:8px 0 4px}.fill{height:100%;width:0;background:linear-gradient(90deg,#38aeba,var(--accent));transition:width .13s}.headrow{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px}.controlrow{display:flex;gap:14px;align-items:center;flex-wrap:wrap;margin-top:13px}.controlrow label{margin:0;display:flex;gap:7px;align-items:center}.controlrow input{accent-color:var(--accent)}.preview{height:min(56vh,540px);min-height:330px;overflow:hidden;margin-top:13px;background:#0d1a29;border:1px solid #43596d;border-radius:11px}canvas{display:block;width:100%;height:100%;cursor:grab;touch-action:none}canvas.dragging{cursor:grabbing}.scrub{display:flex;align-items:center;gap:12px;margin-top:14px}.scrub input{flex:1;accent-color:var(--accent);min-width:40px}.mono{font:12px ui-monospace,Consolas,monospace;color:#c4d9e9}.stats{display:flex;gap:9px;margin-top:12px;flex-wrap:wrap}.stat{padding:8px 10px;background:#22354a;border-radius:8px;color:#d2e3ed;font-size:12px}.stat b{color:#fff}.layers{display:flex;gap:9px;flex-wrap:wrap;margin-top:10px}.layer{display:flex;gap:8px;align-items:center;padding:8px 10px;background:#21354a;border-radius:8px;color:var(--ink);font-size:12px}.layer input{width:29px;height:25px;border:0;background:transparent;cursor:pointer}.code{height:250px;overflow:auto;margin-top:12px;border-radius:9px;background:#091522;border:1px solid #354b61;font:12px/22px ui-monospace,Consolas,monospace}.line{display:flex;min-width:max-content;padding:0 12px;cursor:pointer}.line span:first-child{min-width:58px;color:#7d96ad;user-select:none}.line:hover{background:#2b4760}.line.active{background:#225547;color:#f2fffa}.codejump{width:100px!important;margin-left:7px}.small{font-size:11px;color:var(--muted)}footer{color:#8da3b8;font-size:12px;text-align:center;padding:0 16px 25px}@media(max-width:940px){main{grid-template-columns:1fr}.preview{height:420px}}@media(max-width:470px){.box{padding:13px}.preview{height:275px;min-height:270px}.scrub{gap:8px}.codejump{width:70px!important}}
</style></head><body><header><div><div class="tag">Vector → motion</div><h1>Plotter Studio ↗</h1><p>SVG to plotter G-code with optimized pen-up travel.</p></div><span class="tag">Local workspace</span></header>
<main><section><div class="box"><div class="title"><span class="badge">1</span> Artwork</div><label class="drop" id="drop"><input id="file" type="file" accept=".svg,image/svg+xml"><span style="color:#78dcbc;font-size:30px">⇧</span><strong id="fileText">Choose or drop an SVG</strong><small>No SVG file-size cap; extremely complex jobs use more memory.</small></label><div class="status" id="fileInfo">Load an SVG to begin.</div></div>
<div class="box"><div class="title"><span class="badge">2</span> Plot layout</div><div class="field"><label for="paperPreset">Paper / envelope size</label><select id="paperPreset"><option value="custom">Custom</option><optgroup label="US paper"><option value="letter">Letter · 216 × 280 mm</option><option value="legal">Legal · 216 × 356 mm</option><option value="tabloid">Tabloid · 279 × 432 mm</option><option value="half">Half Letter · 140 × 216 mm</option><option value="executive">Executive · 184 × 267 mm</option></optgroup><optgroup label="ISO / European paper"><option value="a2">A2 · 420 × 594 mm</option><option value="a3">A3 · 297 × 420 mm</option><option value="a4">A4 · 210 × 297 mm</option><option value="a5">A5 · 148 × 210 mm</option><option value="a6">A6 · 105 × 148 mm</option><option value="a7">A7 · 74 × 105 mm</option><option value="b5">B5 · 176 × 250 mm</option></optgroup><optgroup label="US envelopes"><option value="env6">#6¾ · 92 × 165 mm</option><option value="env9">#9 · 98 × 225 mm</option><option value="env10">#10 · 105 × 241 mm</option><option value="enva2">A2 invitation · 111 × 146 mm</option><option value="enva7">A7 invitation · 133 × 184 mm</option><option value="envcatalog">9 × 12 catalog · 229 × 305 mm</option></optgroup><optgroup label="European envelopes"><option value="dl">DL · 110 × 220 mm</option><option value="c4">C4 · 229 × 324 mm</option><option value="c5">C5 · 162 × 229 mm</option><option value="c6">C6 · 114 × 162 mm</option></optgroup></select></div>
<div class="field"><label for="orientation">Paper orientation</label><select id="orientation"><option value="portrait">Portrait</option><option value="landscape">Landscape</option></select></div><div class="row"><div class="field"><label for="width">Width · mm</label><input id="width" type="number" min="1" max="1500" value="180"></div><div class="field"><label for="height">Height · mm</label><input id="height" type="number" min="1" max="1500" value="180"></div><div class="field"><label for="margin">Margin · mm</label><input id="margin" type="number" min="0" max="350" value="10"></div><div class="field"><label for="spacing">Point spacing · mm</label><input id="spacing" type="number" min="0.05" max="10" step="0.1" value="0.8"></div><div class="field"><label for="feed">Drawing feed · mm/min</label><input id="feed" type="number" min="1" max="20000" value="1500"></div><div class="field"><label for="travel">Travel feed · mm/min</label><input id="travel" type="number" min="1" max="30000" value="3000"></div></div><label class="check"><input id="flip" type="checkbox" checked> Flip SVG Y direction</label></div>
<div class="box"><div class="title"><span class="badge">3</span> Pen controls</div><div class="row"><div class="field"><label for="up">Pen up command</label><input id="up" type="text" value="M5"></div><div class="field"><label for="down">Pen down command</label><input id="down" type="text" value="M3 S1000"></div></div><p class="hint">Paths are reordered within each layer. Pen lifts, returns to work X0 Y0, then M0 pauses between layers.</p><button type="button" id="generate" class="primary">Generate G-code →</button><div class="status" role="status" id="status">Ready.</div><div class="progress" id="progressBox" hidden><div class="progrow"><span id="stage">Preparing</span><b id="percent">0%</b></div><div class="track" role="progressbar" id="meter" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"><div class="fill" id="fill"></div></div></div></div></section>
<section><div class="box"><div class="headrow"><div class="title" style="margin:0"><span class="badge">4</span> Toolpath preview</div><button type="button" id="resetView">Reset view</button></div><div class="controlrow"><label><input type="checkbox" id="travelLines" checked> Show travel lines</label><span class="small">Wheel: zoom · Left-drag: pan</span></div><div class="preview"><canvas id="canvas" aria-label="Toolpath preview; scroll to zoom and drag to pan"></canvas></div><div class="scrub"><button type="button" id="play" disabled>▶ Play</button><input id="scrubber" type="range" min="0" max="1" value="0" disabled aria-label="Scrub through G-code"><span class="mono" id="position">0 / 0</span></div><div class="stats" id="stats"><span class="stat">Your toolpath appears here.</span></div></div>
<div class="box"><div class="headrow"><div class="title" style="margin:0"><span class="badge">5</span> Layer colors</div><span class="small">Click a swatch to choose a color</span></div><div class="layers" id="layers"><span class="hint">Generate a toolpath to see layers.</span></div></div>
<div class="box"><div class="headrow"><div class="title" style="margin:0"><span class="badge">6</span> G-code</div><div><label for="jump" style="display:inline">Go to line</label><input id="jump" class="codejump" type="number" min="1" value="1" disabled><button type="button" id="download" disabled>↓ Download</button></div></div><div class="code" id="code" tabindex="0" aria-label="G-code lines"><div class="line">Generate to see G-code.</div></div><p class="hint">The code panel shows commands near the selected step. Use the timeline or line-number field for large files.</p></div></section></main><footer>Check tool-change commands, work origin and motion clearance before running on hardware.</footer>
<script>
(()=>{'use strict';const $=id=>document.getElementById(id);const canvas=$('canvas'),ctx=canvas.getContext('2d');let svg='',fileName='drawing',result=null,idx=0,playing=false,frame=0,lastTick=0,zoom=1,panX=0,panY=0,dragging=false,dragOld=null;let colors={};
const sizes={letter:[216,280],legal:[216,356],tabloid:[279,432],half:[140,216],executive:[184,267],a2:[420,594],a3:[297,420],a4:[210,297],a5:[148,210],a6:[105,148],a7:[74,105],b5:[176,250],env6:[92,165],env9:[98,225],env10:[105,241],enva2:[111,146],enva7:[133,184],envcatalog:[229,305],dl:[110,220],c4:[229,324],c5:[162,229],c6:[114,162]};let storage=null;try{storage=localStorage}catch(e){}const KEY='plotter_studio_layout_v3',COLOR_KEY='plotter_studio_colors_v3';
const settingIds=['paperPreset','orientation','width','height','margin','spacing','feed','travel','flip','up','down','travelLines'];
function save(){try{let v={};for(let id of settingIds){let el=$(id);v[id]=el.type==='checkbox'?el.checked:el.value}storage&&storage.setItem(KEY,JSON.stringify(v))}catch(e){}}
function presetValues(){let p=sizes[$('paperPreset').value];if(!p)return;const [w,h]=$('orientation').value==='portrait'?p:[p[1],p[0]];$('width').value=w;$('height').value=h;save()}
function syncPreset(){const w=Number($('width').value),h=Number($('height').value);for(let [key,p] of Object.entries(sizes)){if(w===p[0]&&h===p[1]){$('paperPreset').value=key;$('orientation').value='portrait';return}if(w===p[1]&&h===p[0]){$('paperPreset').value=key;$('orientation').value='landscape';return}}$('paperPreset').value='custom'}
$('paperPreset').addEventListener('change',presetValues);$('orientation').addEventListener('change',()=>{if(sizes[$('paperPreset').value])presetValues();else{let a=$('width').value;$('width').value=$('height').value;$('height').value=a;save()}});
for(let id of settingIds){if(['paperPreset','orientation'].includes(id))continue;$(id).addEventListener('input',()=>{if(id==='width'||id==='height')syncPreset();if(id==='travelLines')draw();save()})}
try{let data=JSON.parse(storage&&storage.getItem(KEY)||'null');if(data){for(let id of settingIds){let el=$(id),val=data[id];if(val===undefined)continue;if(el.type==='checkbox'){if(typeof val==='boolean')el.checked=val}else if(el.type==='number'){let n=Number(val);if(Number.isFinite(n)&&String(val)!==''&&(!el.min||n>=+el.min)&&(!el.max||n<=+el.max))el.value=val}else if(typeof val==='string'){el.value=val}}}let saved=JSON.parse(storage&&storage.getItem(COLOR_KEY)||'null');if(saved instanceof Object)colors=saved}catch(e){}syncPreset();
function message(text,error=false){$('status').textContent=text;$('status').className='status'+(error?' error':'')}
function prog(n,label){$('progressBox').hidden=false;$('fill').style.width=Math.max(0,Math.min(n,100))+'%';$('percent').textContent=Math.round(n)+'%';$('stage').textContent=label;$('meter').setAttribute('aria-valuenow',String(Math.round(n)))}
function stop(){playing=false;cancelAnimationFrame(frame);$('play').textContent='▶ Play'}
function loadFile(f){if(!f||!/\.svg$/i.test(f.name)){message('Select an SVG file.',true);return}stop();result=null;svg='';$('download').disabled=true;$('play').disabled=true;$('scrubber').disabled=true;fileName=f.name.replace(/\.svg$/i,'');$('fileText').textContent=f.name;$('fileInfo').textContent='Reading '+(f.size/1048576).toFixed(2)+' MB';prog(0,'Loading file');let reader=new FileReader();reader.onprogress=e=>e.lengthComputable&&prog(e.loaded/e.total*10,'Loading file');reader.onload=()=>{svg=String(reader.result||'');prog(10,'Loaded');message('SVG loaded. Generate to preview.');$('fileInfo').textContent=f.name+' · '+(f.size/1048576).toFixed(2)+' MB'};reader.onerror=()=>message('Cannot read SVG.',true);reader.readAsText(f)}
$('file').addEventListener('change',e=>loadFile(e.target.files[0]));let drop=$('drop');for(let op of ['dragenter','dragover'])drop.addEventListener(op,e=>{e.preventDefault();drop.classList.add('drag')});for(let op of ['dragleave','drop'])drop.addEventListener(op,e=>{e.preventDefault();drop.classList.remove('drag')});drop.addEventListener('drop',e=>loadFile(e.dataTransfer.files[0]));
async function generate(){if(!svg){message('Load an SVG file first.',true);return}stop();result=null;$('generate').disabled=true;$('download').disabled=true;let body={svg,flip:$('flip').checked};for(let id of ['width','height','margin','spacing','feed','travel','up','down'])body[id]=$(id).value;prog(10,'Submitting SVG');message('Optimizing and generating G-code…');try{let response=await fetch('/convert',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});if(!response.ok||!response.body)throw Error('Conversion request failed');const reader=response.body.getReader(),decoder=new TextDecoder();let buf='',doneMessage=false;for(;;){let {value,done}=await reader.read();if(done)break;buf+=decoder.decode(value,{stream:true});let e;while((e=buf.indexOf('\n'))>=0){let raw=buf.slice(0,e);buf=buf.slice(e+1);if(!raw)continue;let row=JSON.parse(raw);if(row.type==='progress')prog(row.percent,row.message);else if(row.type==='done'){result=row.result;doneMessage=true}else if(row.type==='error')throw Error(row.message)}}if(!doneMessage)throw Error('Converter ended unexpectedly');prog(100,'Complete');codeStart=-1;codeEnd=-1;idx=result.lines.length-1;$('scrubber').max=idx;$('scrubber').value=idx;$('scrubber').disabled=false;$('play').disabled=false;$('download').disabled=false;$('jump').disabled=false;$('jump').max=result.lines.length;zoom=1;panX=panY=0;createLayers();stats();draw();update();message('G-code ready. '+result.stats.layers+' layer(s), '+result.stats.paths+' paths.')}catch(e){message(e.message,true);prog(0,'Conversion stopped')}finally{$('generate').disabled=false}}
$('generate').addEventListener('click',generate);
const palette=['#167e74','#b64f79','#35769e','#d08e21','#7665c6','#ce624e','#53842e','#ad6dba'];
function layerKey(i){return i+':'+result.layerNames[i]}
function colorFor(i){return colors[layerKey(i)]||palette[i%palette.length]}
function createLayers(){const parent=$('layers');parent.replaceChildren();result.layerNames.forEach((name,i)=>{let box=document.createElement('label'),swatch=document.createElement('input'),text=document.createElement('span');box.className='layer';swatch.type='color';swatch.value=colorFor(i);swatch.setAttribute('aria-label','Color for '+name);text.textContent=(i+1)+'. '+name;box.append(swatch,text);parent.append(box);swatch.addEventListener('input',()=>{colors[layerKey(i)]=swatch.value;try{storage&&storage.setItem(COLOR_KEY,JSON.stringify(colors))}catch(e){}draw()})})}
function stats(){let s=result.stats;let entries=[['Layers',s.layers],['Paths',s.paths],['G1 moves',s.moves],['Original travel',s.travelBefore+' mm'],['Optimized travel',s.travelAfter+' mm']];$('stats').replaceChildren();for(let [k,v] of entries){let el=document.createElement('span'),b=document.createElement('b');el.className='stat';b.textContent=v;el.append(k+': ',b);$('stats').append(el)}}
let codeStart=-1,codeEnd=-1;function showCode(){if(!result)return;let begin=Math.max(0,idx-80),end=Math.min(result.lines.length,begin+180);if(end-begin<180)begin=Math.max(0,end-180);if(begin!==codeStart||end!==codeEnd){codeStart=begin;codeEnd=end;const parent=$('code'),fragment=document.createDocumentFragment();parent.replaceChildren();for(let n=begin;n<end;n++){let row=document.createElement('div'),a=document.createElement('span'),b=document.createElement('span');row.className='line';row.dataset.line=n;a.textContent=String(n+1).padStart(5,' ')+'  ';b.textContent=result.lines[n];row.append(a,b);fragment.append(row)}parent.append(fragment)}let current=$('code').querySelector('.active');if(current)current.classList.remove('active');let selected=$('code').children[idx-begin];if(selected){selected.classList.add('active');selected.scrollIntoView({block:'nearest'})}}
function update(){if(!result)return;$('scrubber').value=idx;$('position').textContent=(idx+1)+' / '+result.lines.length+(result.pauses.includes(idx)?' · CHANGE PEN':'');$('jump').value=idx+1;showCode();if(!playing&&result.pauses.includes(idx))$('play').textContent='▶ Resume'}
$('code').addEventListener('click',e=>{let row=e.target.closest('[data-line]');if(!row||!result)return;stop();idx=+row.dataset.line;update();draw()});$('jump').addEventListener('change',()=>{if(!result)return;stop();const raw=Number($('jump').value);idx=Number.isFinite(raw)?Math.max(0,Math.min(result.lines.length-1,Math.trunc(raw)-1)):0;update();draw()});$('scrubber').addEventListener('input',()=>{if(!result)return;stop();idx=+$('scrubber').value;update();draw()});
$('play').addEventListener('click',()=>{if(!result)return;if(playing){stop();return}if(idx>=result.lines.length-1)idx=0;else if(result.pauses.includes(idx))idx++;playing=true;lastTick=0;$('play').textContent='Ⅱ Pause';function tick(t){if(!playing)return;if(!lastTick)lastTick=t;if(t-lastTick>30){let last=Math.min(result.lines.length-1,idx+Math.max(1,Math.floor((t-lastTick)/10)));let pause=result.pauses.find(i=>i>idx&&i<=last);idx=pause===undefined?last:pause;draw();update();lastTick=t;if(pause!==undefined){stop();$('play').textContent='▶ Resume';return}}if(idx>=result.lines.length-1)stop();else frame=requestAnimationFrame(tick)}frame=requestAnimationFrame(tick)});
$('download').addEventListener('click',()=>{if(!result)return;let url=URL.createObjectURL(new Blob([result.gcode],{type:'text/plain'})),a=document.createElement('a');a.href=url;a.download=fileName+'.gcode';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)});
function sizeCanvas(){let w=canvas.clientWidth,h=canvas.clientHeight,dpr=window.devicePixelRatio||1;if(!w||!h)return null;let cw=Math.round(w*dpr),ch=Math.round(h*dpr);if(canvas.width!==cw||canvas.height!==ch){canvas.width=cw;canvas.height=ch}ctx.setTransform(dpr,0,0,dpr,0,0);return [w,h]}
function mapping(){if(!result)return null;let w=canvas.clientWidth,h=canvas.clientHeight,s=result.stats,b=Math.min((w-42)/s.width,(h-42)/s.height),px=(w-b*s.width)/2,py=(h-b*s.height)/2;return{w,h,s,b,px,py}}
function projected(pt,m){return [(m.px+pt[0]*m.b-m.w/2)*zoom+m.w/2+panX,(m.py+(m.s.height-pt[1])*m.b-m.h/2)*zoom+m.h/2+panY]}
function draw(){let dims=sizeCanvas();if(!dims)return;let [w,h]=dims;ctx.fillStyle='#0d1a29';ctx.fillRect(0,0,w,h);if(!result){ctx.fillStyle='#90a8c1';ctx.font='14px system-ui';ctx.textAlign='center';ctx.fillText('Load an SVG to see its toolpath',w/2,h/2);return}let m=mapping(),a=projected([0,m.s.height],m),r=m.b*zoom;ctx.fillStyle='#fcfffc';ctx.fillRect(a[0],a[1],m.s.width*r,m.s.height*r);ctx.strokeStyle='#526b84';ctx.strokeRect(a[0],a[1],m.s.width*r,m.s.height*r);let last=null;for(let item of result.events){if(item.i>idx)break;if(!item.draw&&!$('travelLines').checked){last=projected(item.b,m);continue}let a=projected(item.a,m),b=projected(item.b,m);ctx.beginPath();ctx.moveTo(...a);ctx.lineTo(...b);ctx.strokeStyle=item.draw?colorFor(item.layer):'#78a0bf';ctx.lineWidth=item.draw?1.6:1;ctx.setLineDash(item.draw?[]:[3,4]);ctx.stroke();last=b}ctx.setLineDash([]);if(last){ctx.beginPath();ctx.arc(last[0],last[1],4,0,2*Math.PI);ctx.fillStyle='#f76f70';ctx.fill();ctx.strokeStyle='#fff';ctx.stroke()}if(result.pauses.includes(idx)){ctx.fillStyle='rgba(10,43,43,.92)';ctx.fillRect(14,14,215,42);ctx.fillStyle='#78dcbc';ctx.font='bold 13px system-ui';ctx.textAlign='left';ctx.fillText('PARKED · CHANGE PEN',24,39)}}
canvas.addEventListener('wheel',e=>{if(!result)return;e.preventDefault();let rect=canvas.getBoundingClientRect(),x=e.clientX-rect.left,y=e.clientY-rect.top;let factor=Math.exp(-Math.max(-200,Math.min(200,e.deltaY))*0.0015),next=Math.max(.25,Math.min(30,zoom*factor));let ratio=next/zoom;panX=x-canvas.clientWidth/2-(x-canvas.clientWidth/2-panX)*ratio;panY=y-canvas.clientHeight/2-(y-canvas.clientHeight/2-panY)*ratio;zoom=next;draw()},{passive:false});
canvas.addEventListener('pointerdown',e=>{if(e.button!==0)return;dragging=true;dragOld=[e.clientX,e.clientY];canvas.classList.add('dragging');canvas.setPointerCapture(e.pointerId)});canvas.addEventListener('pointermove',e=>{if(!dragging)return;panX+=e.clientX-dragOld[0];panY+=e.clientY-dragOld[1];dragOld=[e.clientX,e.clientY];draw()});function endPan(){dragging=false;canvas.classList.remove('dragging')}canvas.addEventListener('pointerup',endPan);canvas.addEventListener('pointercancel',endPan);$('resetView').addEventListener('click',()=>{zoom=1;panX=panY=0;draw()});window.addEventListener('resize',draw);if(window.ResizeObserver)new ResizeObserver(draw).observe(canvas.parentElement);draw();
})();
</script></body></html>
'''

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path!='/':return self.send_error(404)
        self.send_response(200)
        body=HTML.encode('utf-8')
        self.send_header('Content-Type','text/html; charset=utf-8')
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path!='/convert':return self.send_error(404)
        try:
            n=int(self.headers.get('Content-Length','0'))
            if n<=0:raise ValueError('No request payload')
            command=json.loads(self.rfile.read(n))
        except (ValueError,TypeError) as exc:
            return self.send_error(400,str(exc))
        self.send_response(200)
        self.send_header('Content-Type','application/x-ndjson; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Accel-Buffering','no')
        self.end_headers()
        def send(data):
            self.wfile.write((json.dumps(data,separators=(',',':'))+'\n').encode('utf-8'))
            self.wfile.flush()
        def progress(pct,label):send({'type':'progress','percent':round(pct,1),'message':label})
        try:send({'type':'done','result':convert(command,progress)})
        except Exception as exc:send({'type':'error','message':str(exc)[:300]})

if __name__=='__main__':
    server=ThreadingHTTPServer((HOST,PORT),Handler)
    print(f'Plotter Studio running: http://{HOST}:{PORT}')
    print('Press Ctrl+C to stop.')
    Timer(0.5,lambda:webbrowser.open(f'http://{HOST}:{PORT}')).start()
    try:server.serve_forever()
    except KeyboardInterrupt:print('\nStopped.')
    finally:server.server_close()
