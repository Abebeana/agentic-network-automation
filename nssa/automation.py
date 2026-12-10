"""Appliance binding and topology preparation used by the lab run."""
from copy import deepcopy

from nssa import intent, lab, runner, workspace
from nssa.gns3 import GNS3, port_for
from nssa.outcome import DeviceError
from nssa.settings import ROOT


def template_ports(template):
    """Return port names only when the template itself defines them."""
    if template.get('template_type')!='qemu' or not isinstance(template.get('adapters'),int) or template['adapters']<1:return None
    fmt=template.get('port_name_format')
    if not isinstance(fmt,str) or '{0}' not in fmt:return None
    if '{1}' in fmt:
        segment=template.get('port_segment_size')
        if not isinstance(segment,int) or segment<1:return None
    else:segment=0
    ports=[]
    for adapter in range(template['adapters']):
        try:name=fmt.format(adapter%segment,adapter//segment) if segment else fmt.format(adapter,0)
        except (IndexError,KeyError,ValueError):return None
        if adapter==0 and template.get('first_port_name'):name=template['first_port_name']
        ports.append({'name':name,'adapter_number':adapter,'port_number':0})
    return {'name':template.get('name',template.get('template_id')),'node_id':template['template_id'],'ports':ports}


def ports_fit(device,template):
    virtual=template_ports(template)
    management=device.get('management',{}).get('interface')
    if not virtual or not management:return False
    interfaces=[i['name'] for i in device['interfaces']
                if i.get('mode') in ('routed','access','trunk') and not i['name'].lower().startswith('loopback')]
    interfaces.append(management)
    try:
        for interface in interfaces:
            _,adapter,_=port_for(virtual,interface,{})
            if adapter>=template['adapters']:return False
    except (ValueError,KeyError,TypeError):return False
    return True


def select_templates(d,g,progress=lambda x:None):
    """Bind an appliance only when exactly one installed template proves it has the required ports."""
    updated=deepcopy(d);nodes=g.mapped_nodes(d);templates=None
    for name,device in updated['devices'].items():
        binding=device.setdefault('gns3',{})
        if device['role']=='host':
            binding.pop('template_id',None)
            continue
        if name in nodes or binding.get('node_id'):continue
        if templates is None:templates=g.templates()
        if binding.get('template_id'):
            chosen=next((item for item in templates if item.get('template_id')==binding['template_id']),None)
            if chosen is None:raise DeviceError(name,f"template {binding['template_id']} is not installed.")
            if chosen.get('category')!=device['role'] or not ports_fit(device,chosen):
                raise DeviceError(name,f"template {binding['template_id']} cannot address the required interfaces.")
            continue
        matches=[item for item in templates if item.get('category')==device['role'] and item.get('template_type') in ('qemu','dynamips','iou') and ports_fit(device,item)]
        if len(matches)!=1:
            labels=', '.join(sorted(item.get('name') or item.get('template_id','') for item in matches)) or 'none'
            raise DeviceError(name,f"{len(matches)} installed {device['role']} templates can address its interfaces ({labels}). Bind one template_id.")
        binding['template_id']=matches[0]['template_id']
        progress(name+': selected '+str(matches[0].get('name') or matches[0]['template_id']))
    return updated


def bind_appliances(d,progress=lambda x:None):
    intent.validate(d)
    if intent.fingerprint(workspace.active())!=intent.fingerprint(d):
        raise ValueError('The saved design changed. Start again with the current requirements.')
    updated=select_templates(d,GNS3.for_intent(d),progress)
    if updated!=d:workspace.save(updated,expected_sha=intent.fingerprint(d))
    return updated


def prepare(d,progress=lambda x:None):
    with runner.exclusive(reentrant=True):
        updated=bind_appliances(d,progress)
        return lab.prepare(updated,progress=progress)


def deploy(d,progress=lambda x:None,clicked_at=None,key=None,model_id=None,provider_id=None):
    from nssa.lab_run import finish_saved
    return finish_saved(d,progress,clicked_at,key,model_id,provider_id)
