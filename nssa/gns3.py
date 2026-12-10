"""GNS3 API adapter with explicit, user-owned device bindings."""
import re
import httpx
from nssa.settings import gns3_url, project_id, gns3_headers, redact


def docker_node_name(name):
    value=re.sub(r'-+','-',re.sub(r'[^a-z0-9-]+','-',name.lower())).strip('-')
    if not value:value='endpoint'
    if not value[0].isalpha():value='host-'+value
    return value[:63].rstrip('-')


class GNS3:
    def __init__(self,url=None,project=None):
        self.url=(url or gns3_url()).rstrip('/');self.project=project or project_id()
        if not self.url.endswith('/v3'):raise ValueError('GNS3 3.x requires a server URL ending in /v3.')

    @classmethod
    def for_intent(cls,d):
        g=d.get('gns3',{})
        if not g.get('project_id'):raise ValueError('Choose a project from the sidebar.')
        return cls(g.get('url'),g['project_id'])

    def request(self,method,path,data=None):
        from nssa.runner import checkpoint
        checkpoint()
        try:
            r=httpx.request(method,self.url+path,json=data,headers=gns3_headers(self.url),timeout=60,trust_env=False);r.raise_for_status()
            return r.json() if r.content else None
        except (httpx.HTTPError,ValueError) as exc:
            status=getattr(getattr(exc,'response',None),'status_code',None)
            response=getattr(exc,'response',None);detail=''
            if response is not None:
                try:
                    body=response.json();detail=str(body.get('detail',body)) if isinstance(body,dict) else str(body)
                except ValueError:detail=response.text
            suffix=': '+redact(detail)[:800] if detail else ''
            raise ValueError(f'GNS3 request failed{f" (HTTP {status})" if status else ""}{suffix}. Check the server, project and appliance templates.') from exc

    def version(self):
        result=self.request('GET','/version')
        if not str(result.get('version','')).startswith('3.'):raise ValueError('A GNS3 3.x server is required.')
        return result
    def projects(self):return self.request('GET','/projects')
    def templates(self):return self.request('GET','/templates')
    def endpoint(self,path=''):
        if not self.project:raise ValueError('No GNS3 project selected.')
        return f'/projects/{self.project}{path}'
    def nodes(self):return self.request('GET',self.endpoint('/nodes'))
    def links(self):return self.request('GET',self.endpoint('/links'))
    def mapped_nodes(self,d=None):
        nodes=self.nodes()
        if d is None:return {n['name']:n for n in nodes}
        result={}
        for name,v in d['devices'].items():
            b=v.get('gns3',{});matches=[n for n in nodes if n['node_id']==b['node_id']] if b.get('node_id') else [n for n in nodes if n['name']==b.get('name',name)]
            if not matches and v['role']=='host' and not b.get('node_id'):
                expected=docker_node_name(b.get('name',name))
                matches=[n for n in nodes if n['node_type'] in {'docker','vpcs'} and n['name']==expected]
            if len(matches)>1:raise ValueError(f'Ambiguous GNS3 node binding for {name}. Set node_id.')
            if matches:result[name]=matches[0]
        return result
    def start(self):return self.request('POST',self.endpoint('/nodes/start'))
    def create_node(self,**data):return self.request('POST',self.endpoint('/nodes'),data)
    def update_node(self,node_id,**data):return self.request('PUT',self.endpoint(f'/nodes/{node_id}'),data)
    def link(self,a,adapter_a,b,adapter_b,port_a=0,port_b=0):
        return self.request('POST',self.endpoint('/links'),{'nodes':[{'node_id':a,'adapter_number':adapter_a,'port_number':port_a},{'node_id':b,'adapter_number':adapter_b,'port_number':port_b}]})


def port_for(node,interface,binding=None):
    explicit=(binding or {}).get('ports',{}).get(interface)
    if explicit:return (node['node_id'],explicit['adapter'],explicit.get('port',0))
    def short(s):
        for full,abbr in [('TenGigabitEthernet','Te'),('GigabitEthernet','Gi'),('FastEthernet','Fa'),('Ethernet','Eth')]:s=s.replace(full,abbr)
        return s.lower()
    matches=[p for p in node.get('ports',[]) if short(p['name'])==short(interface)]
    if len(matches)!=1:raise ValueError(f'{node["name"]}: port {interface} not found. Add an explicit gns3.ports mapping.')
    p=matches[0];return node['node_id'],p['adapter_number'],p['port_number']


def save_topology(d,folder):
    """Save a GNS3 topology definition, without disk images or private device configs."""
    from pathlib import Path
    import json
    from nssa.settings import redact
    g=GNS3.for_intent(d);meta=g.request('GET',g.endpoint())
    node_keys=['compute_id','console','console_auto_start','console_type','custom_adapters','first_port_name','height','label','locked','name','node_id','node_type','port_name_format','port_segment_size','properties','symbol','template_id','width','x','y','z']
    nodes=[]
    for raw in g.nodes():
        node={k:v for k,v in raw.items() if k in node_keys}
        props=node.get('properties',{});props.pop('container_id',None)
        for key in list(props):
            if any(s in key.lower() for s in ['password','secret','token']):props.pop(key)
        if 'environment' in props:props['environment']='NSSA_ROLE=endpoint' if raw.get('node_type')=='docker' else ''
        nodes.append(node)
    links=[{k:v for k,v in l.items() if k in ['filters','link_id','link_style','nodes','suspend']} for l in g.links()]
    version=g.version()['version']
    topology={'name':meta['name'],'project_id':g.project,'revision':10,'version':version,'type':'topology','auto_start':False,'auto_close':False,'topology':{'nodes':nodes,'links':links,'computes':[],'drawings':[]}}
    (Path(folder)/'topology.gns3').write_text(redact(json.dumps(topology,indent=2)))
