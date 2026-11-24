"""Bound per-article work and keep short-news discovery responsive."""
from contextlib import contextmanager


class ArticleWorkBudget(RuntimeError):
    pass


@contextmanager
def article_budget(model, limit):
    previous = getattr(model, '_article_work_budget', None)
    model._article_work_budget = (model.calls, limit) if limit else None
    try:
        yield
    finally:
        model._article_work_budget = previous


def check_article_budget(model):
    budget = getattr(model, '_article_work_budget', None)
    if budget and model.calls - budget[0] >= budget[1]:
        raise ArticleWorkBudget(f'单篇正文Qwen调用已达{budget[1]}次；保留已校验缓存，不保存不完整摘要')


def work_order(pending, scheduling, short_per_long=0):
    from collection_scheduling import fair_pending, bucket
    if not short_per_long:
        yield from fair_pending(pending, scheduling.get('last_bucket'))
        return
    short = iter(fair_pending({i:c for i,c in pending.items() if bucket(c)[3]!='long'}, scheduling.get('last_bucket')))
    long = iter(fair_pending({i:c for i,c in pending.items() if bucket(c)[3]=='long'}, scheduling.get('last_bucket')))
    regular, extensive = next(short, None), next(long, None)
    while regular is not None or extensive is not None:
        credits = scheduling.get('standard_since_long', 0)
        if extensive is not None and (regular is None or credits >= short_per_long):
            item = extensive
            scheduling['standard_since_long'] = 0
            yield item
            extensive = next(long, None)
        else:
            item = regular
            scheduling['standard_since_long'] = min(short_per_long, credits+1)
            yield item
            regular = next(short, None)


def prioritized_work_order(pending, scheduling, short_per_long=0, priority_years=()):
    """Serve candidates whose scheduling year is in priority_years first.

    The collection window and scope digest are unchanged, so no queued
    candidate is dropped or re-scoped; other years follow afterwards. The year
    is the same scheduling hint used by fair_pending (filing date or search
    year), never publication evidence.
    """
    from collection_scheduling import bucket
    years = {str(year) for year in priority_years}
    if not years:
        yield from work_order(pending, scheduling, short_per_long)
        return
    first = {i: c for i, c in pending.items() if bucket(c)[0] in years}
    yield from work_order(first, scheduling, short_per_long)
    yield from work_order({i: c for i, c in pending.items() if i not in first}, scheduling, short_per_long)


def compact_schema(schema):
    """Remove documentation annotations, preserving field names and every constraint."""
    if isinstance(schema, list):
        return [compact_schema(v) for v in schema]
    if not isinstance(schema, dict):
        return schema
    result = {}
    for key, value in schema.items():
        if key in {'title','description','default','examples'}:
            continue
        if key in {'properties','$defs','definitions','patternProperties','dependentSchemas'}:
            result[key] = {name:compact_schema(child) for name,child in value.items()}
        else:
            result[key] = compact_schema(value)
    return result
