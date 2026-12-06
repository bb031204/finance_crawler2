"""Versioned, bounded schemas for market relations and downstream exports."""
from typing import Literal
from datetime import datetime,timezone
from pydantic import BaseModel,ConfigDict,Field

SCHEMA_VERSION='1.1'
EXTRACTION_VERSION='market-relations-3-semantic'
EVENT_TYPES=('earnings','guidance','corporate_action','product_business','regulation_policy',
    'monetary_fiscal','macro_economy','industry_supply_demand','market_structure','risk_incident','other','unknown')
EventType=Literal['earnings','guidance','corporate_action','product_business','regulation_policy',
    'monetary_fiscal','macro_economy','industry_supply_demand','market_structure','risk_incident','other','unknown']
EntityType=Literal['company','issuer','subsidiary','brand','organization','unknown']
EntityRole=Literal['issuer','subject','customer','supplier','partner','competitor','mentioned','unknown']
ImpactRole=Literal['subject','potential_beneficiary','cost_exposure','demand_exposure','supply_exposure','regulatory_exposure','mentioned_only','unknown']
Direction=Literal['positive_conditional','negative_conditional','mixed','neutral','uncertain']


class Strict(BaseModel):
    model_config=ConfigDict(extra='forbid',hide_input_in_errors=True)


class DataInterfaceConfig(Strict):
    schema_version:Literal['1.1']='1.1'
    export_parquet:bool=True
    preserve_legacy_json:Literal[True]=True
    directory:str='structured'
    export_every_records:int=Field(default=50,ge=1,le=10000)
    export_interval_seconds:int=Field(default=300,ge=10,le=3600)
    compact_transaction_journal:bool=False


class IndustryDictionaryConfig(Strict):
    grounding_policy:Literal['lexical_v1','semantic_evidence_v2']='lexical_v1'
    semantic_anchor_count:int=Field(default=0,ge=0,le=11)
    min_confidence:float=Field(default=.75,ge=.5,le=1)
    enabled: bool = False
    directory: str = 'industry_data'
    candidate_limit: int = Field(default=12,ge=1,le=32)
    active_standards: list[Literal['SEC-SIC','TRSR-INDUSTRY','SP500-SECTOR']] = Field(default_factory=lambda:['SEC-SIC'],min_length=1)


class MarketInformationConfig(Strict):
    inline_json_details:bool=True
    ready_export_base_retrace:str|None=None
    ready_export_root:str='data_enriched/ready_exports'
    scope_min_confidence:float=Field(default=0.75,ge=0.75,le=1)
    multi_label_scope:Literal[True]=True
    allowed_scopes:list[Literal['company','industry','market']]=Field(default_factory=lambda:['company','industry','market'],min_length=1)
    preserve_unmapped_entities:Literal[True]=True
    allow_null_ticker:Literal[True]=True
    require_evidence_for_inferred_industry:Literal[True]=True
    industry_standard:str|None=None
    industry_standard_version:str|None=None
    industry_mapping_enabled:Literal[False]=False
    industry_dictionary:IndustryDictionaryConfig=Field(default_factory=IndustryDictionaryConfig)


class RawContentConfig(Strict):
    retain_after_success:Literal[False]=False
    delete_after_verified_commit:Literal[True]=True
    pending_cache_ttl_hours:float=Field(default=24,gt=0,le=24)
    delete_full_prompt_cache_after_success:Literal[True]=True
    audit_cleanup_result:Literal[True]=True


class EventNote(Strict):
    event_type:EventType='unknown'
    subject:str|None=Field(default=None,max_length=160)
    action:str|None=Field(default=None,max_length=160)
    object:str|None=Field(default=None,max_length=160)
    key_period:str|None=Field(default=None,max_length=100)
    key_values:str|None=Field(default=None,max_length=160)
    conditions:str|None=Field(default=None,max_length=180)
    evidence_type:Literal['explicit','inferred']='explicit'
    quote:str=Field(min_length=1,max_length=180)


class IndustryImpactNote(Strict):
    industry_key:str|None=Field(default=None,max_length=80)
    industry_scope_quote:str|None=Field(default=None,max_length=180)
    industry_name_original:str=Field(min_length=1,max_length=100)
    event_index:int|None=Field(default=None,ge=0)
    impact_role:ImpactRole='unknown'
    direction:Direction='uncertain'
    mechanism:str=Field(min_length=1,max_length=220)
    horizon:Literal['short','medium','long','unknown']='unknown'
    evidence_type:Literal['explicit','inferred']='inferred'
    confidence:float|None=Field(default=None,ge=0,le=1)
    quote:str=Field(min_length=1,max_length=180)


class ImpactScopeEvidence(Strict):
    scope:Literal['company','industry','market']
    quote:str=Field(min_length=8,max_length=180)
    rationale:str=Field(min_length=8,max_length=300)
    confidence:float=Field(ge=0,le=1)


def public_schema_version(row):
    if 'market_information' in row:return 'public-market-information-12-v1'
    if 'title' in row and '股票实体' in row:return 'public-title-11'
    if 'title' in row:return 'legacy-title-time-8' if '时间信息' in row else 'legacy-title-7'
    if '股票实体' in row:return 'legacy-analysis-10'
    return 'legacy-time-7' if '时间信息' in row else 'legacy-6'


def feature_is_available(row,cutoff):
    """A publication date never substitutes for observed feature availability."""
    value=row.get('feature_available_at') or row.get('时间信息',{}).get('feature_available_at')
    if not value:return False
    def stamp(x):
        if isinstance(x,str):x=datetime.fromisoformat(x.replace('Z','+00:00'))
        if not isinstance(x,datetime) or x.tzinfo is None:raise ValueError('cutoff和可用时间须为带时区时刻')
        return x.astimezone(timezone.utc)
    return stamp(value)<stamp(cutoff)


class MarketScopeEvidence(Strict):
    scope:Literal['US_EQUITY','NASDAQ_LISTED','NYSE_LISTED']
    evidence_quote:str=Field(min_length=8,max_length=350)
    rationale:str=Field(min_length=8,max_length=300)
    confidence:float=Field(ge=0,le=1)
    evidence_basis:str|None=None
    original_evidence_verified:bool=False
    original_evidence_quote:str|None=None
    summary_evidence_quote:str|None=None
    scope_status:str|None=None
    confidence_interpretation:str|None=None


# ---------- Phase 2 config-reversible enrichment schemas ----------

class SupplyChainWindowConfig(Strict):
    start:str
    end:str
    resolution_dir:str


def _default_supply_chain_windows():
    return {
        'NASDAQ':SupplyChainWindowConfig(start='2012-01-01',end='2017-12-08',resolution_dir='NASDAQ_2013_2017'),
        'SP500':SupplyChainWindowConfig(start='2015-01-01',end='2022-05-25',resolution_dir='SP500_2016_2022'),
        'NYSE':SupplyChainWindowConfig(start='2012-01-01',end='2017-12-08',resolution_dir='NYSE_2013_2017'),
    }


class Edgar10KSupplyChainConfig(Strict):
    enabled:bool=False
    datasets:list[Literal['NASDAQ','SP500','NYSE']]=Field(default_factory=lambda:['NASDAQ','SP500','NYSE'],min_length=1)
    resolution_root:str='data_enriched/edgar_8k'
    output_root:str='data_enriched/supply_chain_10k'
    interval_seconds:float=Field(default=0.25,ge=0.1,le=5.0)
    max_retries:int=Field(default=3,ge=1,le=6)
    max_filings_per_cik:int=Field(default=10,ge=1,le=30)
    min_revenue_pct:float=Field(default=10.0,ge=1.0,le=100.0)
    use_local_qwen:bool=False
    window_overrides:dict[str,SupplyChainWindowConfig]=Field(default_factory=_default_supply_chain_windows)


class FredSeriesConfig(Strict):
    id:str=Field(min_length=1,max_length=40)
    name:str=Field(min_length=1,max_length=60)
    kind:Literal['rate_diff','log_diff','level']='rate_diff'


def _default_fred_series():
    return [
        FredSeriesConfig(id='DGS2',name='treasury_2y',kind='rate_diff'),
        FredSeriesConfig(id='DGS10',name='treasury_10y',kind='rate_diff'),
        FredSeriesConfig(id='T10Y2Y',name='yield_curve_10y2y',kind='rate_diff'),
        FredSeriesConfig(id='T10YIE',name='breakeven_inflation_10y',kind='rate_diff'),
        FredSeriesConfig(id='BAA10Y',name='baa_credit_spread_10y',kind='rate_diff'),
        FredSeriesConfig(id='VIXCLS',name='vix_close',kind='log_diff'),
        FredSeriesConfig(id='DCOILWTICO',name='wti_crude',kind='log_diff'),
        FredSeriesConfig(id='DTWEXBGS',name='usd_broad_index',kind='log_diff'),
    ]


class FredMacroShocksConfig(Strict):
    enabled:bool=False
    output_dir:str='data_enriched/fred_macro/US_daily_2012_2022'
    start_date:str='2012-01-01'
    end_date:str='2022-05-31'
    zscore_window_days:int=Field(default=60,ge=5,le=504)
    timeout_seconds:int=Field(default=30,ge=5,le=120)
    use_proxy:bool=True
    series:list[FredSeriesConfig]=Field(default_factory=_default_fred_series,min_length=1)


class FomcPolicyDiffConfig(Strict):
    enabled:bool=False
    official_events_path:str='data_enriched/official_events/US_macro_2013_2022/official_events.jsonl'
    output_dir:str='data_enriched/official_events/US_fomc_diff_2013_2022'
    use_local_qwen:bool=False


class Legacy4kIMAdapterConfig(Strict):
    enabled:bool=False
    raw_regions:list[Literal['US','GLOBAL']]=Field(default_factory=lambda:['US','GLOBAL'],min_length=1)
    output_dir:str='data_enriched/phase2_im_adapted/US_GLOBAL_im_v1'
    exclude_sec_from_im:bool=True
    prefer_sec_sic_over_sp500_sector:bool=True
    edgar_8k_root:str='data_enriched/edgar_8k'
    supply_chain_root:str='data_enriched/supply_chain_10k'
    fred_daily_path:str='data_enriched/fred_macro/US_daily_2012_2022/fred_macro_daily.jsonl'
    fomc_diff_path:str='data_enriched/official_events/US_fomc_diff_2013_2022/fomc_policy_diff.jsonl'
    industry_dictionary_path:str='industry_data_semantic_20261120/industry_dictionary.jsonl'
    macro_surprise_z_threshold:float=Field(default=1.5,ge=0.5,le=5.0)


class Phase2EnrichmentConfig(Strict):
    enabled:bool=False
    edgar_10k_supply_chain:Edgar10KSupplyChainConfig=Field(default_factory=Edgar10KSupplyChainConfig)
    fred_macro_shocks:FredMacroShocksConfig=Field(default_factory=FredMacroShocksConfig)
    fomc_policy_diff:FomcPolicyDiffConfig=Field(default_factory=FomcPolicyDiffConfig)
    legacy_4k_im_adapter:Legacy4kIMAdapterConfig=Field(default_factory=Legacy4kIMAdapterConfig)
