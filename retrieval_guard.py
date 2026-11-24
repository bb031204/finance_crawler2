"""Keep financial retrieval separate from internal modelling instructions."""
import re
from finance_agent.core import digest,now

# Only specific pipeline phrases. General AI, NLP, models, forecasts and company brands remain valid.
PROJECT_PATTERNS=(r'市场文本编码',r'股票时序网络',r'下一交易日收益率预测',
                  r'\bStockMixer\b',r'\bmarket\s+text\s+encod(?:ing|er)\b',
                  r'\bstock\s+(?:time[- ]series|temporal)\s+network\b')


def project_context_leak(query,monitoring):
    if not isinstance(query,str):return False
    explicit=str(monitoring.model_dump())
    return any(re.search(pattern,query,re.I) and not re.search(pattern,explicit,re.I) for pattern in PROJECT_PATTERNS)


def repair_cached_pair(rows,direction,market,monitoring,progress,task_index):
    """Invalidate only the currently needed bad plan, never a completed HTTP task."""
    retained=[]
    for row in rows:
        if row.get('direction')==direction and row.get('market')==market and project_context_leak(row.get('query'),monitoring):
            progress.setdefault('query_repairs',[]).append({'task_index':task_index,'direction':direction,'market':market,
                'reason':'project_context_leak','rejected_query_sha256':digest(row['query']),'at':now()})
        else:retained.append(row)
    return retained
