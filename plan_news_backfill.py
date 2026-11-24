"""Offline monthly coverage plan; does not search, crawl, queue, or call a model."""
import argparse,calendar,json
from collections import defaultdict
from datetime import date,datetime
from pathlib import Path
import yaml
from finance_agent.core import bounded,dump

ROOT=Path(__file__).resolve().parent


def make_plan(config,root):
    from structured_export import arrow
    _,pq=arrow()
    source=bounded(root/config['source'],root)
    articles=pq.read_table(source/'article_metadata.parquet').to_pylist()
    scopes={r['source_id'] for r in pq.read_table(source/'article_market_scopes.parquet').to_pylist()}
    impacts={r['source_id'] for r in pq.read_table(source/'article_industry_impacts.parquet').to_pylist()
             if r.get('industry_scope_status')=='automated_evidence_gate_passed_not_human_reviewed'}
    tasks=[]
    for dataset,limits in config['datasets'].items():
        first=date.fromisoformat(limits['start']);last=date.fromisoformat(limits['end']);month=first.replace(day=1)
        while month<=last:
            end=month.replace(day=calendar.monthrange(month.year,month.month)[1]);start=max(first,month);finish=min(last,end)
            for channel,ids in (('market',scopes),('industry',impacts)):
                present={r['source_id'] for r in articles if r['source_id'] in ids and start.isoformat()<=r['published_at'][:10]<=finish.isoformat()}
                goal=config['monthly_candidate_targets'][channel]
                if len(present)<goal:
                    tasks.append({'dataset':dataset,'channel':channel,'start':start.isoformat(),'end':finish.isoformat(),
                        'current_source_candidates':len(present),'planning_target':goal,'candidate_gap':goal-len(present),
                        'count_basis':'publication date; pre-mapping/pre-FinBERT; not final usable features',
                        'suggested_sources':[url.format(year=month.year) for url in config['official_archives']] if channel=='market' else
                            ['issuer investor-relations releases','industry regulator releases','dated industry supply/demand reports'],
                        'pit_rule':'Verify actual original publication; exclude delayed-release transcripts and revised historical data'})
            month=date(month.year+1,1,1) if month.month==12 else date(month.year,month.month+1,1)
    return sorted(tasks,key=lambda t:(t['current_source_candidates']!=0,t['start'],t['dataset'],t['channel']))


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--config',type=Path,default=ROOT/'news_backfill.yaml')
    args=parser.parse_args();config=yaml.safe_load(bounded(args.config,ROOT).read_text(encoding='utf-8'))
    tasks=make_plan(config,ROOT)
    out=bounded(ROOT/config['output_root']/ (datetime.now().astimezone().strftime('%Y%m%d_%H%M%S')+'_NASDAQ_NYSE_SP500_backfill'),ROOT)
    out.mkdir(parents=True,exist_ok=False)
    (out/'monthly_gaps.jsonl').write_text(''.join(json.dumps(t,ensure_ascii=False)+'\n' for t in tasks),encoding='utf-8')
    dump(out/'summary.json',{'gap_tasks':len(tasks),'model_calls':0,'network_requests':0,'paid_search_started':False,'final_coverage_verified':False})
    print(json.dumps({'output':str(out),'gap_tasks':len(tasks),'network_requests':0},ensure_ascii=False,indent=2))


if __name__=='__main__':main()
