"""Render a readable topology for any declared device names and counts."""
from html import escape
import math


def topology_svg(d,nodes=None):
    nodes=nodes or {};positions={};y=65;parts=[]
    for role in ['router','switch','host']:
        names=[n for n,v in d['devices'].items() if v['role']==role]
        for index,name in enumerate(names):
            row=index//6;chunk=names[row*6:row*6+6];x=(index%6+1)*1000/(len(chunk)+1)
            positions[name]=(x,y+row*125)
        if names:y+=math.ceil(len(names)/6)*125+35
    svg=[f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 {max(200,y)}" role="img" aria-label="Network requirements topology"><title>{escape(d["project"]["name"])}: {len(positions)} devices</title><rect width="1000" height="100%" fill="#fff"/>']
    for link in d['links']:
        a,b=link['endpoints'];x1,y1=positions[a['device']];x2,y2=positions[b['device']]
        active=all(nodes.get(e['device'],{}).get('status')=='started' for e in (a,b));color='#9bb9df' if active else '#dce4ef'
        title=' ↔ '.join(e['device']+' '+e['interface'] for e in (a,b))
        svg.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="2"><title>{escape(title)}</title></line>')
    for name,(x,y) in positions.items():
        role=d['devices'][name]['role'];status='#159477' if nodes.get(name,{}).get('status')=='started' else '#a3adbc'
        if role=='router':svg.append(f'<circle cx="{x}" cy="{y}" r="23" fill="#edf3ff" stroke="#2458db" stroke-width="1.5"/><path d="M{x-10} {y}h20 M{x} {y-10}v20" stroke="#2458db" stroke-width="2"/>')
        else:svg.append(f'<rect x="{x-27}" y="{y-18}" width="54" height="36" rx="5" fill="{"#edf8f8" if role=="switch" else "#f4f7fc"}" stroke="#73849b"/>')
        svg.append(f'<circle cx="{x+21}" cy="{y-18}" r="5" fill="{status}" stroke="white" stroke-width="2"/><text x="{x}" y="{y+40}" font-family="sans-serif" font-size="12" font-weight="700" text-anchor="middle" fill="#182940">{escape(name)}</text><text x="{x}" y="{y+57}" font-family="sans-serif" font-size="10" text-anchor="middle" fill="#66788f">{role}</text>')
    return ''.join(svg)+'</svg>'
