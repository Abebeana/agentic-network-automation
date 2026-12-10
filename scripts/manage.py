"""Command-line access to the same generic workflow used by the web interface."""
import argparse
import json
from pathlib import Path
from nssa.ai import generate
from nssa.compiler import write_artifacts
from nssa.intent import load,dump
from nssa.gns3 import GNS3
from nssa.lab import prepare,create_project,ensure_endpoint_image
from nssa.lab_run import finish_saved
from nssa.runner import verify,exclusive
from nssa.settings import ROOT


def main():
    p=argparse.ArgumentParser(description='Generic AI-assisted GNS3 / Ansible network automation')
    p.add_argument('action',choices=['validate','projects','templates','create-project','build-hosts','prepare','generate','compile','deploy','verify'])
    p.add_argument('--requirements',type=Path,default=ROOT/'requirements.yaml')
    p.add_argument('--artifacts',type=Path,default=ROOT/'ansible')
    args=p.parse_args()
    try:
        d=load(args.requirements)
        if args.action=='validate':print(f'Valid: {len(d["devices"])} devices, {len(d["verification"])} checks.');return
        if args.action in ['projects','templates']:
            g=GNS3(d.get('gns3',{}).get('url'));print(json.dumps(getattr(g,args.action)(),indent=2));return
        if args.action=='build-hosts':
            with exclusive():print(ensure_endpoint_image(progress=print,rebuild=True))
            return
        if args.action=='create-project':
            with exclusive():
                updated=create_project(d);args.requirements.write_text(dump(updated))
            print('Created GNS3 project '+updated['gns3']['project_id']+' and saved its binding.');return
        if args.action=='prepare':
            with exclusive():prepare(d,progress=print)
        elif args.action=='generate':
            with exclusive():
                result,provenance=generate(d);write_artifacts(d,args.artifacts,result['host_vars'],provenance)
            print('AI-generated artifacts validated and saved.')
        elif args.action=='compile':
            with exclusive():write_artifacts(d,args.artifacts)
            print('Offline compiler artifacts saved. The AI demonstration step has not been performed.')
        else:
            result=finish_saved(d,print) if args.action=='deploy' else verify(d,print)
            print(json.dumps({key:value for key,value in result.items() if key!='steps'},indent=2,default=str))
            if result.get('verified') is not True and result.get('status')!='passed':raise SystemExit(1)
    except ValueError as exc:p.exit(1,str(exc)+'\n')


if __name__=='__main__':main()
