"""Provider-selectable AI-assisted variables, independently constrained by the intent compiler."""
import json
import httpx

from nssa.compiler import desired_state, assert_state
from nssa.ai_json import response_object
from nssa.intent import fingerprint
from nssa.settings import api_key, model, provider, base_url, _SECRETS, RUNTIME


def generate(d, key=None, model_id=None, provider_id=None):
    selected = provider_id or provider()
    if selected not in ['deepseek','openrouter']:raise ValueError('Select DeepSeek or OpenRouter as the AI provider.')
    label='DeepSeek' if selected=='deepseek' else 'OpenRouter'
    key = key or api_key(selected)
    _SECRETS.add(key)
    if not key or '...' in key or '…' in key:
        raise ValueError(f'Enter a complete {label} API key in Settings or .env.')
    desired_state(d)  # Validate before contacting the provider.
    payload = {
        'model': model_id or model(selected), 'temperature': 0, 'max_tokens': 16000,
        'response_format': {'type': 'json_object'},
        'messages': [
            {'role': 'system', 'content': 'You translate arbitrary structured network intent into Cisco IOS Ansible variables. Device names, counts, addresses, topology and policies are user supplied. Return JSON only with keys host_vars (object), explanation (string), checks (array of strings). Translate the supplied structured requirements into Ansible host_vars using the supplied field schema, including null and empty fields and original device/interface/ACL order. Compute all values from the requirements: IPv4 netmasks and wildcard masks, ordered structured ACL rules, per-device VLANs, EIGRP or OSPF. Set ip_routing true for routers or switches with addressed layer-3 interfaces. Use interface names as default descriptions. Copy ACL rule fields exactly as supplied, sorting by sequence and omitting absent optional fields. Never produce ACL CLI text. Populate acl_in/acl_out from bindings; router_id defaults to null. Do not change the policy. Do not output playbook code, extra commands, credentials, or extra host_vars fields. Explain the topology, VLANs, selected routing protocols, and ACL rule order in explanation. The framework renders your returned host_vars with trusted Jinja2 templates. This is educational network automation.'},
            {'role': 'user', 'content': json.dumps({'requirements': generation_requirements(d), 'host_vars_schema': state_schema()})},
        ],
    }
    try:
        with httpx.Client(timeout=180, trust_env=False) as client:
            r = client.post(base_url(selected) + '/chat/completions', headers={'Authorization': f'Bearer {key}', 'X-Title': 'NSSA443 Network Lab'}, json=payload)
        if r.status_code != 200:
            messages = {401: f'{label} rejected the key.', 402: f'{label} needs credits for this model.', 429: f'{label} rate limit reached. Try again shortly.'}
            raise ValueError(messages.get(r.status_code, f'{label} returned HTTP {r.status_code}. Check the selected model and provider availability.'))
        body = r.json()
        if body.get('error'): raise ValueError(f'{label} reported a generation error; no artifacts were accepted.')
        choice = body['choices'][0]
        if choice.get('finish_reason')=='length':raise ValueError('AI response exceeded the output limit. Use a model with a larger output capacity or a smaller requirements file.')
        raw = choice['message']['content']
        result = response_object(raw)
        try:result['host_vars']=assert_state(d, result['host_vars'])
        except ValueError:
            path=RUNTIME/'ai-last-rejection.json';path.write_text(json.dumps(result['host_vars'],indent=2));path.chmod(0o600)
            raise
        if not isinstance(result.get('explanation'), str) or not isinstance(result.get('checks'), list):
            raise ValueError('AI response is missing the explanation or checks.')
        return result, {'source': label, 'provider': selected, 'model': body.get('model', payload['model']), 'completion_id': body.get('id'), 'usage': body.get('usage', {}), 'requirements_sha256': fingerprint(d), 'explanation': result['explanation'], 'checks': result['checks']}
    except httpx.HTTPError as exc:
        raise ValueError(f'Cannot reach {label}. Check the internet connection and retry.') from exc
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError('AI response was incomplete or invalid JSON. No artifacts were accepted. Retry generation.') from exc


def state_schema():
    return {
        '<device name, network devices only>': {
            'device_role': 'router | switch', 'ip_routing': 'boolean',
            'interfaces': [{'name':'string','description':'string','mode':'routed | access | trunk | subinterface | svi',
                'address':'IPv4 or null','netmask':'dotted mask or null','vlan':'integer or null',
                'allowed_vlans':['integers, or empty'],'acl_in':'name or null','acl_out':'name or null'}],
            'vlans':[{'id':'integer','name':'string'}], 'acls':[{'name':'string','rules':[{'seq':'integer','action':'permit | deny','protocol':'ip | tcp | udp | icmp','source':'CIDR | any','destination':'CIDR | any','source_port':'optional integer; omit when absent','destination_port':'optional integer; omit when absent','tcp_flags':'optional established; omit when absent','icmp_type':'optional echo-reply; omit when absent'}]}],
            'eigrp': {'asn':'integer','router_id':'IPv4 or null','networks':[{'network':'IPv4 network address','wildcard':'dotted hostmask'}], 'passive_interfaces':['names']} ,
            'ospf': {'process_id':'integer','router_id':'IPv4 or null','networks':[{'network':'IPv4 network address','wildcard':'dotted hostmask','area':'integer'}], 'passive_interfaces':['names']},
            'note': 'eigrp and ospf must be null when absent; omit this note field'
        }
    }


def generation_requirements(d):
    # The provider needs desired data-plane state, not credentials, connection details, or student metadata.
    return {
        'devices': {name: {field: value[field] for field in ['role','platform','interfaces']}
                    for name,value in d['devices'].items() if value['role']!='host'},
        'vlans': d['vlans'], 'routing': d['routing'], 'access_lists': d['access_lists'],
    }
