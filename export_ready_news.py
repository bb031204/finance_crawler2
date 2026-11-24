"""Freeze source-grounded public JSON/audits for StockMixer. No crawling or inference."""
import argparse
import copy
import json
from datetime import datetime,timezone
from pathlib import Path

ROOT=Path(__file__).resolve().parent
from finance_agent.core import bounded,digest,dump,now
from market_scope import validate_pack
from news_details import attach_audit_details,validate_audit_details


def freeze_ready(root,output,base_batch=None):
    root=Path(root).resolve();output=bounded(output,root)
    output.relative_to(root/'data_enriched')
    if output.exists():raise ValueError('Use a new output version')
    def inventory():
        return {path.relative_to(root).as_posix() for market in ('US','GLOBAL')
                for path in (root/'data'/market).glob('*.json')}
    source_inventory=inventory()
    pins={};selected={};failures={};base_ids=set()
    def read(path):
        path=bounded(path,root);data=path.read_bytes();pins[path]=digest(data)
        return json.loads(data.decode('utf-8-sig'))
    def accept(row,audit,pack,origin):
        if audit.get('record_hash')!=digest(row):raise ValueError('export_audit_record_hash_mismatch')
        proof_audit=dict(audit)
        if origin=='accepted_retrace':
            proof_audit.update(entity_details=[],events=[])
        validate_pack(pack,row,proof_audit)
        if audit.get('classification_contract')!='dictionary-scope-replacement-1':
            raise ValueError('export_requires_fresh_scope_and_dictionary_classification')
        canonical=audit.get('canonical_market')
        if canonical not in ('US','GLOBAL'):raise ValueError('export_invalid_canonical_market')
        if 'market_information' not in row:
            row=attach_audit_details(row,audit)
        validate_audit_details(row,audit)
        previous=audit['record_hash'];audit=copy.deepcopy(audit);pack=copy.deepcopy(pack)
        audit.update(record_hash=digest(row),export_original_record_hash=previous,
                     export_origin=origin,exported_at=now())
        pack.update(record_hash=digest(row),derived_from_record_hash=previous)
        audit['evidence_pack']={'path':'adapted/evidence/'+row['source_id']+'.json','sha256':None,'schema_version':pack['schema_version']}
        selected[row['source_id']]=(row,audit,pack)
        failures.pop(row['source_id'],None)
    if base_batch:
        base=bounded(base_batch,root)
        progress=read(base/'progress.json');acceptance=read(base/'acceptance.json');manifest=read(base/'manifest.json')
        if progress['pending'] or acceptance.get('passed') is not True:raise ValueError('Base retrace is not completed/accepted')
        if manifest.get('classification_contract')!='dictionary-scope-replacement-1':raise ValueError('Base contract is obsolete')
        def read_base(path):
            relative=path.relative_to(base).as_posix()
            if relative not in manifest['files']:raise ValueError('Base source is not pinned')
            value=read(path)
            if pins[path]!=manifest['files'][relative]:raise ValueError('Accepted base source changed')
            return value
        for path in sorted((base/'analysis').glob('*.json')):
            value=read_base(path);sid=value['source_id'];base_ids.add(sid)
            if value['status']!='completed':
                failures[sid]={'status':'needs_review','error_code':value.get('error_code','base_requires_review')};continue
            row=read_base(base/'adapted/data/US'/(sid+'.json'))
            audit=read_base(base/'adapted/audit'/(sid+'.json'));pack=read_base(base/'adapted/evidence'/(sid+'.json'))
            accept(row,audit,pack,'accepted_retrace')
    records={}
    for market in ('US','GLOBAL'):
        for path in sorted((root/'data'/market).glob('*.json')):
            row=read(path);sid=row['source_id']
            if sid in records and digest(records[sid])!=digest(row):raise ValueError('Conflicting production replicas')
            records[sid]=row
    for sid,row in records.items():
        if 'market_information' not in row:
            if sid not in selected:failures.setdefault(sid,{'status':'needs_review','error_code':'legacy_record_requires_existing_enrichment'})
            continue
        audit=read(root/'.runtime/simple/audit'/(sid+'.json'))
        proof=bounded(root/audit['evidence_pack']['path'],root)
        pack=read(proof)
        if pins[proof]!=audit['evidence_pack']['sha256']:raise ValueError('Production evidence hash mismatch')
        accept(row,audit,pack,'collector_inline_json')
    if not selected:raise ValueError('No accepted source-grounded news; original records were not modified')
    # All input versions must remain stable, including a producer that might still append new articles.
    if any(digest(path.read_bytes())!=pin for path,pin in pins.items()):raise ValueError('Sources changed during export')
    if inventory()!=source_inventory:raise ValueError('Source inventory changed during export; pause collection and retry')
    output.mkdir(parents=True,exist_ok=False)
    fingerprint=digest({str(path.relative_to(root)):pin for path,pin in pins.items()})
    from structured_export import project,schemas,arrow,validate_tables
    records_out=[]
    for sid,(row,audit,pack) in sorted(selected.items()):
        proof=output/'adapted/evidence'/(sid+'.json');dump(proof,pack)
        audit['evidence_pack']['sha256']=digest(proof.read_bytes())
        dump(output/'adapted/data/US'/(sid+'.json'),row)
        if audit['canonical_market']=='GLOBAL':dump(output/'adapted/data/GLOBAL'/(sid+'.json'),row)
        dump(output/'adapted/audit'/(sid+'.json'),audit)
        dump(output/'analysis'/(sid+'.json'),{'source_id':sid,'status':'completed','fingerprint':fingerprint,
             'audit':audit,'source_trace':{'status':audit['export_origin']},'feature_available_at':audit.get('feature_available_at')})
        records_out.append((audit['canonical_market'],row,audit))
    for sid,item in failures.items():dump(output/'analysis'/(sid+'.json'),dict(item,source_id=sid,fingerprint=fingerprint))
    tables=project(records_out);validate_tables(tables);pa,pq=arrow()
    for name,schema in schemas().items():
        path=output/'structured'/(name+'.parquet');path.parent.mkdir(exist_ok=True)
        pq.write_table(pa.Table.from_pylist(tables[name],schema=schema),path,compression='zstd')
    total=len(selected)+len(failures)
    progress={'total':total,'processed':total,'pending':0,'status_counts':{'completed':len(selected),'needs_review':len(failures)},
        'created_at':now(),'training_ready':False,'original_inputs_unchanged':True,'snapshot_only':True}
    dump(output/'progress.json',progress);dump(output/'live_progress.json',dict(progress,state='finished'))
    dump(output/'run.json',{'kind':'collector_ready_snapshot_v1','total':total,'fingerprint':fingerprint,
        'classification_contract':'dictionary-scope-replacement-1','model_calls':0,'network_requests':0,
        'base_retrace':str(base_batch) if base_batch else None,'source_files_sha256':{str(k.relative_to(root)):v for k,v in pins.items()}})
    files={p.relative_to(output).as_posix():digest(p.read_bytes()) for p in output.rglob('*') if p.is_file()}
    dump(output/'manifest.json',dict(progress,kind='collector_ready_snapshot_v1',files=files,
        classification_contract='dictionary-scope-replacement-1',strict_historical_PIT=False))
    dump(output/'acceptance.json',{'passed':True,'total':total,'processed':total,'pending':0,'completed':len(selected),
        'errors':[],'model_calls':0,'network_requests':0,'strict_historical_PIT':False,'final_finbert_panel_verified':False})
    return {'output':str(output),'completed':len(selected),'needs_review':len(failures),'model_calls':0,'network_requests':0}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=ROOT/'config.yaml')
    parser.add_argument('--output',type=Path)
    parser.add_argument('--base-retrace',type=Path,help='Optional completed accepted historical retrace to retain alongside new inline JSON')
    args=parser.parse_args()
    from simple_crawler import load_config
    cfg=load_config(bounded(args.config,ROOT)).market_information
    base=args.base_retrace or (ROOT/cfg.ready_export_base_retrace if cfg.ready_export_base_retrace else None)
    output=args.output or ROOT/cfg.ready_export_root/(datetime.now().astimezone().strftime('%Y%m%d_%H%M%S')+'_US_GLOBAL_collector_ready_v1')
    report=freeze_ready(ROOT,output,base)
    dump(ROOT/'data_enriched/ready_exports/latest.json',report)
    print(json.dumps(report,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
