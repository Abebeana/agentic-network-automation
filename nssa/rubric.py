"""Assignment coverage is guidance, not a restriction on the general engine."""
def coverage(d):
    roles=[v['role'] for v in d['devices'].values()];kinds={c['kind'] for c in d['verification']}
    return [
        {'requirement':'Structured requirements and editable topology','covered':bool(d['devices'])},
        {'requirement':'Final example: 5 routers, 2 access switches, 4 hosts','covered':roles.count('router')>=5 and roles.count('switch')>=2 and roles.count('host')>=4},
        {'requirement':'VLAN and inter-VLAN gateways','covered':len(d['vlans'])>=2 and sum(i['mode'] in ['subinterface','svi'] for v in d['devices'].values() for i in v['interfaces'])>=2},
        {'requirement':'EIGRP between multiple routers (final rubric)','covered':any(r['protocol']=='eigrp' and len(r['devices'])>=2 for r in d['routing'])},
        {'requirement':'ACL policy and an automated blocked-path check','covered':bool(d['access_lists']) and any(c.get('expect')=='deny' for c in d['verification'])},
        {'requirement':'Routing, VLAN, reachability and ACL test definitions','covered':{'route','vlans','ping','adjacency'}<=kinds and any(c.get('expect')=='deny' for c in d['verification'])},
        {'requirement':'Deployment-to-Reachability timing definition','covered':bool(d.get('performance',{}).get('ping_check'))},
    ]
