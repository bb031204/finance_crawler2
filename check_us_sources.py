"""Inspect the added US sources; --network performs bounded public reads only."""
import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from time import monotonic

ROOT=Path(__file__).resolve().parent


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--network',action='store_true',help='Read source entry pages with configured proxy/robots; no search or inference')
    p.add_argument('--limit',type=int,default=0,help='0=all catalog entries')
    p.add_argument('--timeout',type=int,default=15)
    args=p.parse_args()
    if args.limit<0 or not 5<=args.timeout<=120:p.error('limit >= 0; timeout 5..120')
    from simple_crawler import load_config
    from web_sources import Sources
    cfg=load_config(ROOT/'config.yaml')
    catalog=json.loads((ROOT/'us_source_catalog.json').read_text(encoding='utf-8'))
    rows=catalog['new_sources'][:args.limit or None]
    def check(row):
        local=cfg.model_copy(deep=True)
        local.fetch.timeout_seconds=min(args.timeout,cfg.fetch.timeout_seconds)
        source=Sources(local,ROOT);started=monotonic()
        result={k:row[k] for k in ('domain','category','entry_url')}
        result['allowed_by_config']=source.allowed(row['entry_url'],'US')
        result['network_checked']=False
        try:
            if not result['allowed_by_config']:result['status']='outside_config'
            elif not args.network:result['status']='configured_not_network_checked'
            else:
                result['network_checked']=True
                raw,info=source.http.get(row['entry_url'],allowed=source.domains('US') or None,
                                         excluded=cfg.search.exclude_domains)
                result.update(status='entry_downloaded',bytes=len(raw),content_type=info.get('content_type'),
                              resolved_url=info.get('url'),article_extraction_verified=False)
        except Exception as error:
            result.update(status='unavailable_this_check',error_type=type(error).__name__,
                          reason=str(error)[:180])
        finally:source.close()
        result['seconds']=round(monotonic()-started,2)
        print(json.dumps(result,ensure_ascii=False),flush=True)
        return result
    # Each worker has its own HTTP client. Normal access limits remain active.
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(check,rows))
    report={'created_at':datetime.now().astimezone().isoformat(),'network_requested':args.network,
            'sources':results,'paid_search_requests':0,'qwen_calls':0,'formal_news_writes':0,
            'limitations':'Entry accessibility is not full article, source-date or semantic acceptance. No access restrictions are bypassed.'}
    directory=ROOT/'logs/source_checks';directory.mkdir(parents=True,exist_ok=True)
    output=directory/(datetime.now().astimezone().strftime('%Y%m%d_%H%M%S')+'_US_sources.json')
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print('report='+str(output))


if __name__=='__main__':main()
