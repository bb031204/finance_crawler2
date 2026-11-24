"""Validate model scope evidence structurally; never infer a scope from keywords."""
import math
import re
LEXICAL='lexical_v1'
SEMANTIC='semantic_evidence_v2'
POLICIES=(LEXICAL,SEMANTIC)
def compact(value):return re.sub(r'\s+',' ',value).strip()

def scope_claim(note,scope,source,minimum=.75):
    if scope not in note.get('impact_scope',[]):return None
    good=[]
    for row in note.get('impact_scope_evidence',[]):
        if not isinstance(row,dict) or row.get('scope')!=scope:continue
        quote=row.get('quote');reason=row.get('rationale');score=row.get('confidence')
        if (isinstance(quote,str) and 8<=len(quote)<=180 and compact(quote) in compact(source)
                and isinstance(reason,str) and 8<=len(reason)<=300
                and not isinstance(score,bool) and isinstance(score,(int,float))
                and math.isfinite(score) and minimum<=score<=1):good.append(row)
    return sorted(good,key=lambda r:(-r['confidence'],r['quote']))[0] if good else None

def check_policy(value):
    if value not in POLICIES:raise ValueError('Unsupported relation grounding policy')
    return value
