"""Append count-only batch metrics; never persist article text or model responses."""
import json,os
from collections import Counter
from datetime import datetime,timezone
from pathlib import Path

SESSION=datetime.now(timezone.utc).isoformat()


def record_batch(root,report,number,run_id=None):
    current=datetime.now(timezone.utc)
    try:seconds=max(0,(current-datetime.fromisoformat(report['started_at'].replace('Z','+00:00'))).total_seconds())
    except (KeyError,ValueError,TypeError):seconds=None
    counts={k:report.get(k,0) for k in ('searched','found','candidates_new','considered','saved','new_json','updated_json','skipped','pending','work_budget_deferred')}
    numeric={'requests','prompt_tokens','completion_tokens','seconds','length_stops'}
    def usage(value):return {k:v for k,v in value.items() if k in numeric and type(v) in (int,float)}
    row={'at':current.isoformat(),'run_id':run_id or f'{os.getpid()}:{SESSION}','batch':number,
         'elapsed_seconds':seconds,**counts,'model_usage':usage(report.get('model_usage',{})),
         'model_usage_by_purpose':{k:usage(v) for k,v in report.get('model_usage_by_purpose',{}).items()},
         'outcome_counts':dict(Counter(i.get('outcome','unknown') for i in report.get('item_results',[]))),
         'reason_counts':dict(Counter(i.get('reason_code') for i in report.get('item_results',[]) if i.get('reason_code')))}
    path=Path(root)/'logs/throughput_batches.jsonl';path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('a',encoding='utf-8') as stream:stream.write(json.dumps(row,ensure_ascii=False,separators=(',',':'))+'\n')
    return row
