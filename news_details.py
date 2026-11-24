"""Self-describing, bounded news metadata inside each new public JSON."""
from copy import deepcopy
from finance_agent.core import digest

VERSION='market-information-json-1'
SCOPES=('company','industry','market')
TYPED=('US_EQUITY','NASDAQ_LISTED','NYSE_LISTED')
LISTS=('industries','industry_impacts','entity_details','events','scope_evidence','impact_scope_evidence')


def attach_details(row,note,page,model):
    """No inference: persist already grounded selections before raw-source cleanup."""
    details={
        'schema_version':VERSION,'canonical_market':note['market'],
        'classification_contract':note.get('classification_contract'),
        'impact_scope':deepcopy(row['影响范围']),
        'market_scope':deepcopy(note.get('market_scope',[])),
        'industry_dictionary':deepcopy(note.get('industry_dictionary')),
        **{key:deepcopy(note.get(key,[])) for key in LISTS},
        'relation_quality_flags':deepcopy(note.get('relation_quality_flags',[])),
        'provenance':{'source_id':row['source_id'],'url':row['url'],
            'published_at':row['时间'],'source_body_hash':digest(page['text'].encode('utf-8')),
            'title_origin':page.get('title_origin'),
            'model_name':getattr(getattr(model,'cfg',None),'model',None),
            'model_digest':getattr(model,'model_digest',None),
            'prompt_version':getattr(model,'prompt_version',None),
            'code_version':getattr(model,'code_version',None),
            'llm_inferred_at':getattr(model,'inferred_by_source',{}).get(row['source_id'])},
        'historical_security_membership_verified':False,
    }
    details['payload_sha256']=digest(details)
    result=dict(row,market_information=details)
    validate_details(result)
    return result


def attach_audit_details(row,audit):
    """Export an already verified old audit; no claim of rereading a missing body."""
    from types import SimpleNamespace
    proxy=SimpleNamespace(cfg=SimpleNamespace(model=audit.get('model')),model_digest=audit.get('model_digest'),
        prompt_version=audit.get('prompt_version'),code_version=audit.get('code_version'),
        inferred_by_source={row['source_id']:audit.get('llm_inferred_at')})
    note=dict(audit,market=audit['canonical_market'])
    # attach_details is the ordinary live path; this export-only path preserves
    # the separately validated audit's original body hash without inventing text.
    result=attach_details(row,note,{'text':'','title_origin':audit.get('title_origin')},proxy)
    detail=result['market_information'];detail['provenance']['source_body_hash']=audit['source_body_hash']
    detail['payload_sha256']=digest({k:v for k,v in detail.items() if k!='payload_sha256'})
    validate_audit_details(result,audit)
    return result


def validate_details(row):
    details=row.get('market_information')
    if not isinstance(details,dict) or details.get('schema_version')!=VERSION:
        raise ValueError('Unsupported inline market-information schema')
    payload={key:value for key,value in details.items() if key!='payload_sha256'}
    if details.get('payload_sha256')!=digest(payload):raise ValueError('Inline news metadata checksum mismatch')
    if details.get('canonical_market') not in ('US','CN','GLOBAL'):raise ValueError('Invalid inline canonical market')
    if details.get('impact_scope')!=row.get('影响范围'):raise ValueError('Inline/public impact scopes conflict')
    if not isinstance(details.get('market_scope'),list) or not set(details['market_scope'])<=set(TYPED):
        raise ValueError('Invalid inline typed market scope')
    if details['market_scope'] and 'market' not in details['impact_scope']:
        raise ValueError('Typed market scope lacks public market scope')
    if details.get('historical_security_membership_verified') is not False:
        raise ValueError('A news extraction cannot verify historical stock membership')
    provenance=details.get('provenance',{})
    if (provenance.get('source_id'),provenance.get('url'),provenance.get('published_at'))!=(row['source_id'],row['url'],row['时间']):
        raise ValueError('Inline news metadata source identity mismatch')
    for key in LISTS:
        if not isinstance(details.get(key),list) or len(details[key])>256:
            raise ValueError('Unbounded inline news relations')
    for item in details['industries']+details['industry_impacts']:
        if item.get('industry_key') is not None:
            required=('industry_standard','industry_version','industry_code','industry_name_standard','dictionary_sha256')
            if not all(isinstance(item.get(key),str) and item[key] for key in required):
                raise ValueError('Selected inline industry lacks canonical dictionary fields')
    return details


def validate_audit_details(row,audit):
    details=validate_details(row)
    if details['canonical_market']!=audit.get('canonical_market'):raise ValueError('Inline/audit market mismatch')
    if details['impact_scope']!=audit.get('impact_scope',[]):raise ValueError('Inline/audit impact scope mismatch')
    if details['classification_contract']!=audit.get('classification_contract'):
        raise ValueError('Inline/audit classification contract mismatch')
    for key in ('industries','industry_impacts','events','entity_details','market_scope','scope_evidence','impact_scope_evidence','industry_dictionary'):
        expected=audit.get(key,[] if key!='industry_dictionary' else None)
        if details[key]!=expected:raise ValueError('Inline/audit relation mismatch: '+key)
    if details['provenance']['source_body_hash']!=audit.get('source_body_hash'):
        raise ValueError('Inline/audit source body mismatch')
    return True
