"""Public synthetic tests: scope, review publication, accounting and transport."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

SCRIPTS = Path(os.environ.get('M_MEMORY_REVIEWED_TEST_SCRIPTS',Path(__file__).resolve().parents[1] / 'skills/m-memory/scripts'))
sys.path.insert(0, str(SCRIPTS))
import reviewed_answer as qa


class Backend:
    library = '11111111-1111-4111-8111-111111111111'
    def __init__(self, responses=None):
        self.requests, self.bytes = 0, 0
        self.responses = list(responses or [{'results':[{'object_id':'object','revision':'revision','snippet':'Daily export is available for retained readings.'}]}])
    def local_config(self):
        return {'library_id':self.library,'index':{'method':'fts'}}
    def read(self, request):
        self.requests += 1
        response = {'readiness_scope':'implementation','methods':[]} if request['operation']=='capabilities' else self.responses.pop(0)
        self.bytes += len(qa.encoded(response).encode())
        return response


class Model:
    def __init__(self, replies):
        self.replies, self.usage, self.inputs = list(replies), [], []
    def __call__(self, role, payload, timeout):
        self.inputs.append((role,payload))
        self.usage.append({'role':role,'calls':1,'usage':{'totalTokens':10}})
        reply = self.replies.pop(0)
        if isinstance(reply,Exception): raise reply
        return reply


QUESTION = 'Can daily readings be exported?'
READ = {'action':'read','targets':[{'id':'q1','quote':QUESTION,'requires_live':False,'requires_corpus':True}],'requests':[{'operation':'search','query':'daily export'}]}
CLAIM = {'type':'supported','target':'q1','text':'Daily readings can be exported.',
         'support':[{'evidence':'s1'}]}
ANSWER = {'action':'answer','claims':[CLAIM]}
APPROVE = {'approved':True,'issues':[]}


def prepared():
    flow = qa.ReviewedAnswer(QUESTION,Backend(),Model([]))
    flow.targets = [{'id':'q1','quote':QUESTION}]
    flow.fetch(READ['requests'][0])
    return flow


def test_one_read_and_review_needs_three_completions_and_reviews_exact_output():
    model = Model([READ,ANSWER,APPROVE])
    result = qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved'
    assert result['provider_calls']==result['model_invocations']==3
    assert result['service_requests']==1
    assert model.inputs[0][0]=='planner'  # first read and target freeze share one completion
    assert model.inputs[-1][1]['rendered_answer']==result['answer']
    assert result['answer_sha256']==result['reviews'][-1]['rendered_sha256']
    assert 'span_sha256' in result['reviews'][0]['claims'][0]['support'][0]


def test_independent_batch_counts_every_service_read_without_extra_planner():
    read = {**READ,'requests':[{'operation':'search','query':'daily export'},{'operation':'capabilities'}]}
    backend = Backend([{'results':[{'object_id':'object','revision':'revision','snippet':'Daily export is available for retained readings.'}]},{'export_ready':True}])
    result = qa.ReviewedAnswer(QUESTION,backend,Model([read,ANSWER,APPROVE])).run()
    assert result['status']=='approved' and result['service_requests']==2 and result['provider_calls']==3


def test_exact_duplicate_read_reuses_only_task_memory():
    flow = prepared()
    flow.fetch(READ['requests'][0])
    assert flow.backend.requests==1 and len(flow.evidence)==2
    assert flow.progress[-1]['reuse_evidence']=='r1'


def test_unknown_is_bounded_and_cannot_carry_conditional_absence():
    flow = prepared()
    valid = {'type':'unverified','target':'q1','evidence':['r1']}
    text = flow.render([valid])
    assert 'listed reads' in text and 'does not establish absence' in text
    for extra in ('text','quote','conclusion'):
        with pytest.raises(ValueError,match='free-form'):
            flow.validate([{**valid,extra:'If it happened, it was not recorded in the library.'}])
    with pytest.raises(ValueError,match='actual read'):
        flow.validate([{**valid,'evidence':['b0']}])


def test_claims_cannot_invent_targets_evidence_or_span_references():
    flow = prepared()
    for claim in [{'type':'unverified','target':'unasked','evidence':['r1']},
                  {**CLAIM,'support':[{'evidence':'r99'}]},
                  {**CLAIM,'support':[{'evidence':'s99'}]}]:
        with pytest.raises(ValueError): flow.validate([claim])


def test_structured_config_uses_actual_observation_without_special_claim_kind():
    flow = prepared()
    claim = {**CLAIM,'text':'The selected configured method is fts.','support':[{'evidence':'b0'}]}
    assert flow.validate([claim])==[claim]


def test_empty_search_receipt_can_support_a_bounded_statement_about_that_read():
    flow = qa.ReviewedAnswer(QUESTION,Backend([{'results':[]}]),Model([]))
    flow.targets = [{'id':'q1','quote':QUESTION}]
    flow.fetch(READ['requests'][0])
    claim = {**CLAIM,'text':'This search returned no results.','support':[{'evidence':'r1'}]}
    assert flow.validate([claim])==[claim]


def test_output_keeps_scope_metadata_but_not_observed_source_bodies():
    model = Model([READ,ANSWER,APPROVE])
    result = qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert 'Daily export is available for retained readings.' not in json.dumps(result)
    flow = prepared()
    text = flow.render([{'type':'unverified','target':'q1','evidence':['r1']}])
    assert Backend.library in text and 'configured_index' in text


def test_rejections_never_publish_or_silently_trim_an_answer():
    reject = {'approved':False,'issues':[{'claim_index':0,'reason':'not supported'}]}
    model = Model([READ,ANSWER,reject,ANSWER,reject])
    result = qa.ReviewedAnswer(QUESTION,Backend(),model,limits=qa.Limits(reviews=2)).run()
    assert result['status']=='failed' and 'answer' not in result
    assert result['provider_calls']==5 and len(result['reviews'])==2


def test_invalid_draft_cost_is_retained():
    bad = {'action':'answer','claims':[{**CLAIM,'support':[{'evidence':'s99'}]}]}
    result = qa.ReviewedAnswer(QUESTION,Backend(),Model([READ,bad,ANSWER,APPROVE])).run()
    assert result['status']=='approved' and result['provider_calls']==4
    assert result['validation_errors']


def test_invalid_batch_and_service_errors_fail_explicitly():
    result = qa.ReviewedAnswer(QUESTION,Backend(),Model([{**READ,'requests':[]}])).run()
    assert result['status']=='failed' and result['service_requests']==0
    backend = Backend()
    backend.read = lambda request: (_ for _ in ()).throw(qa.MemoryError('unavailable; no local fallback'))
    result = qa.ReviewedAnswer(QUESTION,backend,Model([READ])).run()
    assert result['status']=='failed' and 'answer' not in result


def test_model_limit_counts_failed_attempts_without_an_unreviewed_fallback():
    result = qa.ReviewedAnswer(QUESTION,Backend(),Model([READ,ANSWER]),limits=qa.Limits(model_calls=2)).run()
    assert result['status']=='failed' and result['provider_calls']==2 and 'answer' not in result


def test_missing_submission_gets_one_counted_format_repair():
    model = Model([qa.StructuredSubmissionError('missing result'),READ,ANSWER,APPROVE])
    result = qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved' and result['provider_calls']==result['model_invocations']==4
    assert model.inputs[0][1]['question']==model.inputs[1][1]['question']
    assert 'submission_feedback' in model.inputs[1][1]


def test_format_repair_is_bounded_and_uses_original_model_budget():
    model = Model([qa.StructuredSubmissionError('first'),qa.StructuredSubmissionError('second')])
    result = qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='failed' and result['provider_calls']==2 and 'answer' not in result
    model = Model([qa.StructuredSubmissionError('first')])
    result = qa.ReviewedAnswer(QUESTION,Backend(),model,limits=qa.Limits(model_calls=1)).run()
    assert result['status']=='failed' and result['provider_calls']==1


def transport_result(stderr_receipt=False, exit_code=73, receipt=True):
    event = {'type':'message_end','message':{'role':'assistant','content':[], 'usage':{'totalTokens':23}}}
    marker = json.dumps({'memory_answer_submission':{'approved':True,'issues':[]}}) if receipt else ''
    stdout, stderr = json.dumps(event)+'\n', ''
    if stderr_receipt: stderr = marker
    else: stdout += marker
    return subprocess.CompletedProcess([],exit_code,stdout=stdout,stderr=stderr)


@pytest.mark.parametrize('stderr_receipt',[False,True])
def test_transport_requires_executed_receipt_and_accepts_pi_stream_redirection(stderr_receipt):
    model = qa.PiModel({'command':['pi'],'provider':'selected','model':'selected'})
    with patch.object(qa.subprocess,'run',return_value=transport_result(stderr_receipt)) as run:
        assert model('reviewer',{'private_body':'do not place in argv'},10)['approved']
    command = run.call_args.args[0]
    assert 'do not place in argv' not in ' '.join(command)
    assert 'do not place in argv' in run.call_args.kwargs['input']
    assert '--no-session' in command and '--no-builtin-tools' in command and '--no-mcp' in command
    assert model.usage[0]['calls']==1


def test_transport_navigation_schema_uses_only_observed_identity_and_byte_continuation():
    model=qa.PiModel({'command':['pi'],'provider':'selected','model':'selected'})
    payload={'source_spans':{'s1':{'object_id':'o','revision':'r','next_start_byte':7291,'reader_link_targets':['rules/export.md']}},'source_links':{'l1':'rules/export.md'},
             'frozen_targets':[{'id':'q1','quote':QUESTION}],'max_read_batch':1}
    with patch.object(qa.subprocess,'run',return_value=transport_result()) as run:
        model('reader',payload,10)
    env=run.call_args.kwargs['env']
    assert json.loads(env['MEMORY_ANSWER_SOURCES'])==[['s1',['start','next']]]
    assert json.loads(env['MEMORY_ANSWER_LINKS'])==['l1']
    assert json.loads(env['MEMORY_ANSWER_TARGETS'])==['q1'] and env['MEMORY_ANSWER_BATCH']=='1'


def test_transport_offers_only_unread_source_parts_and_stable_claim_refs():
    model=qa.PiModel({'command':['pi'],'provider':'selected','model':'selected'})
    payload={'source_spans':{'s1':{'object_id':'o','revision':'r'},
                            's2':{'object_id':'o','revision':'r','start_byte':0,'next_start_byte':400},
                            's3':{'object_id':'o','revision':'r','start_byte':400,'next_start_byte':800}},
             'claims':[{'claim_ref':'c0','type':'supported'}]}
    with patch.object(qa.subprocess,'run',return_value=transport_result()) as run:model('reviewer',payload,10)
    env=run.call_args.kwargs['env']
    assert json.loads(env['MEMORY_ANSWER_SOURCES'])==[['s3',['next']]]
    assert json.loads(env['MEMORY_ANSWER_CLAIMS'])==['c0']


@pytest.mark.parametrize('exit_code,receipt',[(0,True),(73,False),(-1,False)])
def test_transport_failure_is_not_accepted_or_hidden_in_usage(exit_code,receipt):
    model = qa.PiModel({'command':['pi'],'provider':'selected','model':'selected'})
    with patch.object(qa.subprocess,'run',return_value=transport_result(exit_code=exit_code,receipt=receipt)):
        with pytest.raises(RuntimeError): model('reader',{},10)
    assert model.usage[0]['calls']==1 and not model.usage[0]['accepted']


def read_client():
    selected = '11111111-1111-4111-8111-111111111111'
    index = {'id':'22222222-2222-4222-8222-222222222222','revision':'33333333-3333-4333-8333-333333333333','method':'fts','token_file':'not-for-model'}
    calls = []
    client = SimpleNamespace(config={'indexes':{selected:index}},library=lambda value: selected)
    client.search = lambda *args,**kwargs: calls.append(('search',kwargs)) or {'results':[]}
    client.capabilities = lambda: calls.append(('capabilities',{})) or {'section_search':{'object_revisions':{'response_echo':True}}}
    return client,calls


def test_adapter_honors_selected_method_scope_categories_and_redacts_config():
    client,calls = read_client()
    backend = qa.MemoryReads(client,target='source',categories=['rules'])
    backend.read({'operation':'search','query':'export','category':'rules'})
    assert calls[0][1]['method']=='fts' and calls[0][1]['target']=='source'
    assert 'token_file' not in qa.encoded(backend.local_config())
    for request in [{'operation':'delete','object_id':'x'}, {'operation':'search','query':'export','category':'other'},
                    {'operation':'search','query':'export','target':'both'},
                    {'operation':'sections','object_id':'x','revision':'x'}]:
        with pytest.raises(ValueError): backend.read(request)
    assert len(calls)==1


def test_lazy_capability_probe_counts_against_same_service_budget():
    client,calls = read_client()
    backend = qa.MemoryReads(client,target='source',limits=qa.Limits(service_requests=1))
    backend.seen['object']='revision'
    with pytest.raises(qa.RetrievalBudgetExceeded):
        backend.read({'operation':'search','query':'export','object_revisions':{'object':'revision'}})
    assert backend.requests==1 and calls==[('capabilities',{})]


def test_revision_echo_mismatch_is_explicit_failure():
    client,_ = read_client()
    backend = qa.MemoryReads(client,target='source')
    backend.seen['object']='revision'
    with pytest.raises(ValueError,match='echo mismatch'):
        backend.read({'operation':'search','query':'export','object_revisions':{'object':'revision'}})
    assert backend.requests==2


def test_index_status_reads_supported_collection_endpoint_and_keeps_selected_index():
    client,calls = read_client()
    selected = client.config['indexes'][client.library(None)]
    def request(method,path,**kwargs):
        calls.append((method,path))
        return [{'id':'other'},dict(selected)]
    client.request = request
    backend = qa.MemoryReads(client,target='source')
    result = backend.read({'operation':'index_status'})
    assert calls==[('GET','section-indexes')] and result['index']['id']==selected['id']
    assert backend.requests==1


def test_every_frozen_factual_request_requires_an_answer():
    flow = prepared()
    flow.targets.append({'id':'q2','quote':QUESTION})
    with pytest.raises(ValueError,match='unanswered'):flow.validate([CLAIM])


def test_category_meanings_are_caller_data_and_not_a_universal_taxonomy():
    client,calls = read_client()
    backend = qa.MemoryReads(client,target='source',categories={'custom-rules':'Effective normative policies'})
    assert backend.local_config()['category_descriptions']=={'custom-rules':'Effective normative policies'}
    backend.read({'operation':'search','query':'export','category':'custom-rules'})
    assert calls[0][1]['category']=='custom-rules'


def test_explicit_per_query_method_preserves_binding_default_and_scope():
    client,calls = read_client()
    backend = qa.MemoryReads(client,target='source',allowed_methods=['bm25'])
    backend.read({'operation':'search','query':'export','method':'bm25'})
    assert calls[0][1]['method']=='bm25' and calls[0][1]['target']=='source'
    assert backend.local_config()['selected_method']=='fts'
    restricted = qa.MemoryReads(client,target='source')
    with pytest.raises(ValueError,match='caller-selected methods'):
        restricted.read({'operation':'search','query':'export','method':'bm25'})


def test_unverified_target_cannot_append_supported_audit_assertions():
    flow = prepared()
    unknown = {'type':'unverified','target':'q1','evidence':['r1']}
    with pytest.raises(ValueError,match='unverified target'):
        flow.validate([unknown,CLAIM])
    with pytest.raises(ValueError,match='unverified target'):
        flow.validate([unknown,unknown])


def test_distinct_question_targets_can_mix_known_facts_and_bounded_unknown():
    flow = prepared()
    flow.targets.append({'id':'q2','quote':QUESTION})
    unknown = {'type':'unverified','target':'q2','evidence':['r1']}
    assert flow.validate([CLAIM,unknown])==[CLAIM,unknown]


def test_span_ids_resolve_to_the_actual_hit_without_counting_array_positions():
    flow = prepared()
    observation,hit = flow.resolve('s1')
    assert observation['id']=='r1' and hit['object_id']=='object'
    assert flow.evidence[1]['response']['results'][0]['reader_ref']=='s1'


def test_literal_hints_are_syntactic_input_terms_without_topic_matching():
    assert qa.literal_terms('What does AB_X_7 mean on 2033-04-05?')==['AB_X_7','2033-04-05']
    assert qa.literal_terms('a plain question about everyday notes')==[]


def test_read_budget_closure_preserves_known_answer_and_still_reviews_it():
    backend = Backend()
    original_read = backend.read
    def bounded(request):
        if backend.requests>=1:raise qa.RetrievalBudgetExceeded('limit')
        return original_read(request)
    backend.read = bounded
    again = {'operation':'capabilities'}
    reject = {'approved':False,'issues':[{'claim_index':0,'reason':'Need current readiness.'}],
              'next_read':{'target':'q1','evidence':['b0'],'reason':'Need current readiness.','requests':[again]}}
    model = Model([READ,ANSWER,reject,ANSWER,APPROVE])
    result = qa.ReviewedAnswer(QUESTION,backend,model).run()
    assert result['status']=='approved' and result['retrieval_closed']
    assert result['provider_calls']==5 and result['service_requests']==1
    assert result['unexecuted_reads']==[again]
    assert model.inputs[-2][1]['retrieval_closed']


def test_budget_closure_does_not_convert_service_outage_into_unknown():
    backend = Backend()
    backend.read = lambda request: (_ for _ in ()).throw(qa.MemoryError('unavailable'))
    result = qa.ReviewedAnswer(QUESTION,backend,Model([READ])).run()
    assert result['status']=='failed' and not result['retrieval_closed'] and 'answer' not in result


def test_configuration_answer_needs_no_service_probe():
    claim = {**CLAIM,'text':'The configured method is fts.','support':[{'evidence':'b0'}]}
    answer = {'action':'answer','targets':READ['targets'],'claims':[claim]}
    result = qa.ReviewedAnswer(QUESTION,Backend(),Model([answer,APPROVE])).run()
    assert result['status']=='approved' and result['service_requests']==0 and result['provider_calls']==2


@pytest.mark.parametrize('read_request',[{'operation':'search','query':'reassurance'}, {'operation':'capabilities'}])
def test_reader_cannot_execute_an_unreviewed_followup(read_request):
    again = {'action':'read','requests':[read_request]}
    model=Model([READ,again,ANSWER,APPROVE])
    result = qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved' and result['service_requests']==1
    assert 'reviewer authorization' in model.inputs[2][1]['feedback'][0]['protocol_error']


def test_observed_source_navigation_precedes_answer_review_without_an_extra_audit():
    response = {'results':[{'object_id':'object','revision':'revision','snippet':'Daily exports also include corrections.'}]}
    backend = Backend([response,response])
    nav = {'action':'read','requests':[{'operation':'object_chunk','object_id':'object','revision':'revision'}]}
    result = qa.ReviewedAnswer(QUESTION,backend,Model([READ,nav,ANSWER,APPROVE])).run()
    assert result['status']=='approved' and result['provider_calls']==4 and result['service_requests']==2


def test_failed_scope_check_cannot_be_overridden_by_approved_boolean():
    check={'claim_index':0,'source_supported':True,'target_relevant':False,'scope_consistent':True}
    verdict={**APPROVE,'claim_checks':[check]}
    model=Model([READ,ANSWER,verdict,ANSWER,{**APPROVE,'claim_checks':[{**check,'target_relevant':True}]}])
    result=qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved' and result['provider_calls']==5 and result['service_requests']==1
    assert result['reviews'][0]['controller_issues']['failed_claim_checks']==[check]


def test_oversized_navigation_batch_can_be_corrected_without_executing_it():
    bad={'action':'read','requests':[{'operation':'object_chunk','object_id':'object','revision':'revision'}]*3}
    model=Model([READ,bad,ANSWER,APPROVE])
    result=qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved' and result['service_requests']==1
    assert 'no reads executed' in model.inputs[2][1]['feedback'][0]['protocol_error']


def test_relative_library_links_are_navigation_only_and_cannot_escape():
    text = '[rule](../rules/export.md#limits) [site](https://example.com/a) [escape](../../../secret.md) [absolute](/other.md) [back](..%5Csecret.md)'
    assert qa.observed_links('notes/topic.md',text)=={'rules/export.md'}
    assert qa.observed_links('notes/topic.md','See `rules/export.md` and `../rules/other.md`.')=={'rules/export.md','notes/rules/export.md','rules/other.md'}


def test_explicit_reference_root_mapping_is_not_a_guessed_project_prefix():
    roots={'origin/manuals/':'policies/'}
    text='See `origin/manuals/export.md` and [outside](https://example.com/a.md)'
    assert qa.observed_links('notes/entry.md',text,roots)=={'policies/export.md'}
    assert qa.observed_links('notes/entry.md','[escape](origin/manuals/../../../secret.md)',roots)==set()
    assert qa.observed_links('notes/entry.md','[escape](origin/manuals/../secret.md)',roots)==set()
    client,_=read_client()
    client.config['reference_roots']={client.library(None):{'../invalid/':''}}
    with pytest.raises(ValueError,match='reference roots'):qa.MemoryReads(client,target='source')


def test_initial_category_is_caller_configuration_and_never_model_guessing():
    client,calls=read_client()
    backend=qa.MemoryReads(client,target='source',categories=['rules'],initial_category='rules')
    model=Model([READ,APPROVE])
    result=qa.ReviewedAnswer(QUESTION,backend,model).run()
    assert result['status']=='approved' and calls[0][1]['category']=='rules'
    assert backend.local_config()['initial_category']=='rules'
    with pytest.raises(ValueError,match='caller-selected'):qa.MemoryReads(client,target='source',categories=['rules'],initial_category='guessed')
    bad={**READ,'requests':[{'operation':'search','query':'export','category':'rules'}]}
    result=qa.ReviewedAnswer(QUESTION,Backend(),Model([bad])).run()
    assert result['status']=='failed' and result['service_requests']==0 and 'caller' in result['error']


def test_initial_category_union_is_explicit_one_query_and_not_a_project_taxonomy():
    client,calls=read_client()
    def search(*args,**kwargs):
        calls.append(kwargs)
        return {'results':[],'metadata_any':kwargs['extra']['metadata_any']}
    client.search=search
    backend=qa.MemoryReads(client,target='source',categories=['alpha','beta','archive'],initial_categories=['alpha','beta'])
    result=qa.ReviewedAnswer(QUESTION,backend,Model([READ,APPROVE])).run()
    assert result['status']=='approved' and result['service_requests']==1
    assert calls[0]['extra']['metadata_any']==[{'category':'alpha'},{'category':'beta'}]
    assert calls[0]['category'] is None and backend.local_config()['initial_categories']==['alpha','beta']
    with pytest.raises(ValueError,match='caller-selected'):qa.MemoryReads(client,target='source',categories=['alpha'],initial_categories=['other'])


def test_query_language_is_explicit_generic_configuration_not_an_answer_default():
    client,_=read_client()
    assert qa.MemoryReads(client,target='source').local_config()['query_language'] is None
    assert qa.MemoryReads(client,target='source',query_language='fr-CA').local_config()['query_language']=='fr-CA'
    with pytest.raises(ValueError,match='language tag'):qa.MemoryReads(client,target='source',query_language='language/override')


def test_title_ranking_is_opt_in_and_never_replaces_term_search():
    client,calls=read_client()
    with pytest.raises(ValueError,match='permitted BM25'):qa.MemoryReads(client,target='source',title_rerank=True)
    client.search=lambda *args,**kwargs:calls.append(kwargs) or {'results':[],'rerank':(kwargs.get('extra') or {}).get('rerank')}
    backend=qa.MemoryReads(client,target='source',allowed_methods=['bm25'],title_rerank=True)
    backend.read({'operation':'search','method':'bm25','query':'orchid irrigation'})
    backend.read({'operation':'search','method':'fts','query':'orchid'})
    assert calls[0]['extra']=={'rerank':'title-coverage-v1'} and calls[1]['extra'] is None
    assert backend.local_config()['document_rerank']=='title-coverage-v1'


def test_source_and_link_handles_resolve_actual_identity_without_model_transcription():
    flow=prepared()
    flow.backend.responses.append({'results':[{'object_id':'object','revision':'revision','snippet':'Daily export includes corrections.'}]})
    flow.fetch({'operation':'read_source','source_ref':'s1'})
    assert flow.trace[-1]['request']=={'operation':'object_chunk','object_id':'object','revision':'revision','start_byte':0}
    flow.fetch({'operation':'read_source','source_ref':'s1','part':'start'})
    assert flow.backend.requests==2  # same canonical request reuses task evidence
    with pytest.raises(ValueError,match='actual continuation'):flow.fetch({'operation':'read_source','source_ref':'s1','part':'next'})
    with pytest.raises(ValueError,match='actual source ref'):flow.fetch({'operation':'read_source','source_ref':'invented'})
    with pytest.raises(ValueError,match='actual link ref'):flow.fetch({'operation':'follow_link','link_ref':'invented'})


def test_processed_link_is_removed_from_navigation_without_losing_its_evidence():
    flow=prepared();flow.link_refs={'l1':'rules/export.md'}
    assert flow.model_view()['source_links']=={'l1':'rules/export.md'}
    flow.backend.responses.append({'method':'exact','truncated':False,'results':[]})
    flow.fetch({'operation':'follow_link','link_ref':'l1'})
    assert flow.model_view()['source_links']=={}
    assert flow.model_view()['observations'][-1]['response']['results']==[]
    assert flow.model_view()['source_spans']['s1']['snippet']


def test_model_budget_counts_internal_provider_completions_and_passes_remaining_budget():
    class Repairs(Model):
        def __call__(self,*args):
            reply=super().__call__(*args)
            self.usage[-1]['calls']=3
            return reply
    model=Repairs([READ])
    result=qa.ReviewedAnswer(QUESTION,Backend(),model,limits=qa.Limits(model_calls=3)).run()
    assert result['status']=='failed' and result['provider_calls']==3 and result['model_invocations']==1
    assert 'model budget' in result['error'] and model.inputs[0][1]['remaining_model_calls']==3


def test_scope_anchor_is_verbatim_user_context_and_not_a_source_fact():
    read={**READ,'targets':[{**READ['targets'][0],'context_quote':'daily readings'}]}
    model=Model([read,ANSWER,APPROVE])
    result=qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved'
    assert model.inputs[1][1]['frozen_targets']==[{'id':'q1','quote':QUESTION,'context_quote':'daily readings','request_context':QUESTION}]
    read={**read,'targets':[{**read['targets'][0],'context_quote':'not in the user request'}]}
    result=qa.ReviewedAnswer(QUESTION,Backend(),Model([read])).run()
    assert result['status']=='failed' and result['service_requests']==0


def test_material_omission_blocks_approval_even_when_written_claim_is_supported():
    check={'q1':{'complete':False,'missing_conditions':['Export applies only to retained readings.']}}
    corrected={'action':'answer','claims':[{**CLAIM,'text':'Retained daily readings can be exported.'}]}
    model=Model([READ,ANSWER,{**APPROVE,'target_checks':check},corrected,
                 {**APPROVE,'target_checks':{'q1':{'complete':True,'missing_conditions':[]}}}])
    result=qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved' and result['provider_calls']==5 and result['service_requests']==1
    assert result['reviews'][0]['controller_issues']['incomplete_targets']==check


def test_dependent_clause_retains_original_preceding_action_even_with_broad_planner_anchor():
    flow=prepared()
    flow.question='Under the export contract, can guests export readings? What checks apply? Can retention change?'
    flow.targets=[{'id':'q1','quote':'What checks apply?','context_quote':'export contract'}]
    target=flow.factual_targets()[0]
    assert target['request_context']=='Under the export contract, can guests export readings? What checks apply?'
    assert 'retention' not in target['request_context']


def test_opt_in_source_gap_read_acquires_observed_original_before_first_reader():
    hit={'object_id':'object','revision':'revision','snippet':'Export contract overview.'}
    backend=Backend([{'results':[hit]},{'results':[{**hit,'snippet':'Retained daily readings may be exported.'}]}])
    backend.source_gap_read=True
    answer={'action':'answer','claims':[{**CLAIM,'text':'Retained daily readings may be exported.','support':[{'evidence':'s2'}]}]}
    model=Model([READ,answer,APPROVE])
    result=qa.ReviewedAnswer(QUESTION,backend,model).run()
    assert result['status']=='approved' and result['provider_calls']==3 and result['service_requests']==2
    assert result['automatic_source_gap_reads']==1 and result['trace'][-1]['request']['operation']=='object_chunk'
    assert [role for role,_ in model.inputs]==['planner','reader','reviewer']


@pytest.mark.parametrize('mode',['unverified','supported'])
def test_source_gap_guard_resolves_actual_claim_references_and_skips_acquired_source(mode):
    flow=prepared();flow.backend.source_gap_read=True
    claim={'type':'unverified','target':'q1','evidence':['r1']} if mode=='unverified' else {**CLAIM,'support':[{'evidence':'s1'}]}
    gap=flow.source_gap_candidate([claim])
    assert gap=={'operation':'object_chunk','object_id':'object','revision':'revision','start_byte':0}
    flow.backend.responses.append({'results':[{'object_id':'object','revision':'revision','snippet':'Original source.'}]})
    flow.fetch(gap)
    assert flow.source_gap_candidate([claim]) is None


def test_source_gap_read_does_not_add_requests_to_successful_empty_discovery():
    backend=Backend([{'results':[]}]);backend.source_gap_read=True
    model=Model([READ,APPROVE])
    result=qa.ReviewedAnswer(QUESTION,backend,model).run()
    assert result['status']=='approved' and result['service_requests']==1 and result['provider_calls']==2
    assert result['automatic_source_gap_reads']==0


def test_source_gap_read_respects_existing_request_budget():
    client,calls=read_client()
    hit={'object_id':'44444444-4444-4444-8444-444444444444','revision':'55555555-5555-4555-8555-555555555555','snippet':'Daily readings can be exported.'}
    client.search=lambda *args,**kwargs:calls.append('search') or {'results':[hit]}
    client.request=lambda *args,**kwargs:calls.append('unexpected read')
    limits=qa.Limits(service_requests=1)
    backend=qa.MemoryReads(client,target='source',source_gap_read=True,limits=limits)
    model=Model([READ,ANSWER,APPROVE])
    result=qa.ReviewedAnswer(QUESTION,backend,model,limits=limits).run()
    assert result['status']=='approved' and result['service_requests']==1
    assert result['retrieval_closed'] and result['automatic_source_gap_reads']==0
    assert calls==['search']


@pytest.mark.parametrize('truncated,count,expected',[(False,1,3),(True,1,2),(False,2,2)])
def test_follow_link_acquires_only_one_unambiguous_complete_lookup_result(truncated,count,expected):
    flow=prepared();flow.link_refs={'l1':'rules/export.md'}
    hit={'object_id':'export','revision':'r','title':'rules/export.md','snippet':'Export rules'}
    flow.backend.responses.extend([{'method':'exact','truncated':truncated,'results':[dict(hit) for _ in range(count)]},
                                   {'results':[{**hit,'snippet':'Full export rule','start_byte':0,'end_byte':16,'next_start_byte':None}]}])
    flow.fetch({'operation':'follow_link','link_ref':'l1'})
    assert flow.backend.requests==expected
    if expected==3:
        assert flow.trace[-1]['request']=={'operation':'object_chunk','object_id':'export','revision':'r','start_byte':0}
        flow.fetch({'operation':'follow_link','link_ref':'l1'})
        assert flow.backend.requests==3


def test_first_discovery_query_count_is_explicit_and_metadata_does_not_consume_it():
    two={**READ,'requests':[{'operation':'search','query':'daily export'},{'operation':'search','query':'weekly import'}]}
    result=qa.ReviewedAnswer(QUESTION,Backend(),Model([two])).run()
    assert result['status']=='failed' and result['service_requests']==0 and 'query budget' in result['error']
    hit={'results':[{'object_id':'object','revision':'revision','snippet':'Daily export is available.'}]}
    result=qa.ReviewedAnswer(QUESTION,Backend([hit,hit]),Model([two,ANSWER,APPROVE]),limits=qa.Limits(initial_queries=2)).run()
    assert result['status']=='approved' and result['service_requests']==2


def test_title_navigation_requires_permission_observation_and_ready_index():
    client,calls=read_client()
    library=client.library(None)
    cfg={'method':'exact','library_id':library,'effective_state':'ready','effective_target':'both','revision':'33333333-3333-4333-8333-333333333333'}
    client.request=lambda *args,**kwargs: calls.append(('config',args)) or [cfg]
    client.lookup_title=lambda title,**kwargs: calls.append(('lookup',kwargs)) or {'method':'exact','results':[{'library_id':library,'object_id':'o','revision':'r','title':title,'snippet':'Full export rule'}]}
    request={'operation':'lookup_title','title':'rules/export.md'}
    backend=qa.MemoryReads(client,target='source',allow_title_lookup=True)
    with pytest.raises(ValueError,match='observed link'):backend.read(request)
    backend.link_targets.add(request['title'])
    result=backend.read(request)
    assert backend.requests==2 and backend.seen['o']=='r'
    assert result['results'][0]['title']==request['title']
    backend.read(request)
    assert backend.requests==3  # config discovery is task-local, not repeated
    restricted=qa.MemoryReads(client,target='source')
    restricted.link_targets.add(request['title'])
    with pytest.raises(ValueError,match='explicit permission'):restricted.read(request)
    cfg['effective_state']='unavailable'
    cold=qa.MemoryReads(client,target='source',allow_title_lookup=True)
    cold.link_targets.add(request['title'])
    with pytest.raises(ValueError,match='no fallback'):cold.read(request)
    assert cold.requests==1


def test_chunk_checks_revision_utf8_bounds_and_actual_continuation():
    client,calls=read_client()
    oid='22222222-2222-4222-8222-222222222222'
    rev='33333333-3333-4333-8333-333333333333'
    raw={'object_id':oid,'revision':rev,'start_byte':0,'end_byte':3,'total_bytes':4,'next_start_byte':3,'chunk':'界'}
    client.request=lambda *args,**kwargs:calls.append(kwargs) or dict(raw)
    backend=qa.MemoryReads(client,target='source')
    request={'operation':'object_chunk','object_id':oid,'revision':rev}
    with pytest.raises(ValueError,match='observed'):backend.read(request)
    backend.seen[oid]=rev
    first=backend.read(request)
    assert first['results'][0]['content_scope']=='object_chunk'
    with pytest.raises(ValueError,match='continuation'):backend.read({**request,'start_byte':2})
    raw.update(start_byte=3,end_byte=4,next_start_byte=None,chunk='x')
    backend.read({**request,'start_byte':3})
    raw['revision']='changed'
    with pytest.raises(ValueError,match='revision/identity changed'):backend.read(request)
    assert backend.requests==3
    raw.update(revision=rev,start_byte=0,end_byte=2,chunk='界')
    with pytest.raises(ValueError,match='UTF-8'):backend.read(request)


def test_reviewer_can_approve_finite_unknown_without_executing_proposal():
    unknown = {'type':'unverified','target':'q1','evidence':['r1']}
    proposal = {'target':'q1','evidence':['r1'],'reason':'Perhaps another record exists',
                'requests':[{'operation':'search','query':'other records'}]}
    answer = {'action':'answer','claims':[unknown],'next_read':proposal}
    model = Model([READ,answer,APPROVE])
    backend = Backend([{'results':[{'object_id':'object','revision':'revision','snippet':'An inspection occurred; this note does not address export.'}]}])
    result = qa.ReviewedAnswer(QUESTION,backend,model).run()
    assert result['status']=='approved' and result['service_requests']==1 and result['provider_calls']==3
    assert model.inputs[-1][1]['reader_proposed_next_read']==proposal


def test_review_authorized_lookup_can_resolve_a_real_gap_before_publication():
    unknown = {'action':'answer','claims':[{'type':'unverified','target':'q1','evidence':['r1']}]}
    request = {'operation':'search','query':'specific missing condition'}
    reject = {'approved':False,'issues':[{'claim_index':0,'reason':'The observed clause points to a necessary exception.'}],
              'next_read':{'target':'q1','evidence':['s1'],'reason':'Read the referenced exception','requests':[request]}}
    backend = Backend([{'results':[{'object_id':'object','revision':'revision','snippet':'Daily export: see the calibration exception.'}]},
                       {'results':[{'object_id':'object','revision':'revision','snippet':'Daily export is available unless calibration is pending.'}]}])
    corrected = {'action':'answer','claims':[{**CLAIM,'text':'Daily export is available unless calibration is pending.','support':[{'evidence':'s2'}]}]}
    model = Model([READ,unknown,reject,corrected,APPROVE])
    result = qa.ReviewedAnswer(QUESTION,backend,model).run()
    assert result['status']=='approved' and result['provider_calls']==5 and result['service_requests']==2
    assert result['trace'][-1]['request']==request
    assert 'unless calibration' in result['answer'] and len(result['reviews'])==2


@pytest.mark.parametrize('field,value',[('target','invented'),('evidence',['s999']),('reason','')])
def test_followup_authorization_requires_real_target_evidence_and_gap(field,value):
    flow = prepared()
    proposal = {'target':'q1','evidence':['s1'],'reason':'A concrete missing condition','requests':[{'operation':'search','query':'exception'}]}
    with pytest.raises(ValueError):flow.authorized_read({**proposal,field:value})
    assert flow.backend.requests==1


def test_live_probe_authorized_by_review_is_not_replaced_by_historical_evidence():
    reject = {'approved':False,'issues':[{'claim_index':0,'reason':'A dated record cannot establish current readiness.'}],
              'next_read':{'target':'q1','evidence':['b0'],'reason':'Current readiness requires the selected service capabilities.',
                           'requests':[{'operation':'capabilities'}]}}
    live = {'action':'answer','claims':[{**CLAIM,'support':[{'evidence':'r2'}]}]}
    backend = Backend()
    model = Model([READ,ANSWER,reject,live,APPROVE])
    result = qa.ReviewedAnswer(QUESTION,backend,model).run()
    assert result['status']=='approved' and result['service_requests']==2 and result['provider_calls']==5
    assert result['trace'][-1]['request']=={'operation':'capabilities'}


def test_repeated_live_probe_reuses_only_this_task_observation():
    flow = prepared()
    flow.fetch({'operation':'capabilities'})
    flow.fetch({'operation':'capabilities'})
    assert flow.backend.requests==2
    assert flow.progress[-1]['reuse_evidence']=='r2'


def test_planned_live_target_fetches_once_in_the_first_read_round():
    read = {**READ,'targets':[{**READ['targets'][0],'requires_live':True}],
            'requests':[{'operation':'capabilities'}]}
    live = {'action':'answer','claims':[{**CLAIM,'support':[{'evidence':'r1'}]}]}
    model = Model([read,live,APPROVE])
    result = qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved' and result['service_requests']==1 and result['provider_calls']==3
    assert len(result['trace'])==1 and result['trace'][0]['request']=={'operation':'capabilities'}


def test_mixed_live_and_source_requirements_preserve_the_source_followup():
    read = {**READ,'targets':[{**READ['targets'][0],'requires_live':True}]}
    provisional = {'action':'answer','claims':[{**CLAIM,'support':[{'evidence':'r1'}]}]}
    reject = {'approved':False,'issues':[{'claim_index':0,'reason':'The normative policy must still be read.'}],
              'next_read':{'target':'q1','evidence':['b0'],'reason':'The request needs the stored policy.','requests':READ['requests']}}
    model = Model([read,provisional,reject,ANSWER,APPROVE])
    result = qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved' and result['service_requests']==2 and result['provider_calls']==5
    assert [x['request']['operation'] for x in result['trace']]==['capabilities','search']
    assert result['deferred_initial_reads']==READ['requests']


def test_metadata_only_live_question_defers_source_discovery_until_review():
    read = {**READ,'targets':[{**READ['targets'][0],'requires_live':True,'requires_corpus':False}]}
    answer = {'action':'answer','claims':[{**CLAIM,'support':[{'evidence':'r1'}]}]}
    result = qa.ReviewedAnswer(QUESTION,Backend(),Model([read,answer,APPROVE])).run()
    assert result['status']=='approved' and result['provider_calls']==3 and result['service_requests']==1
    assert result['deferred_initial_reads']==READ['requests']
    assert [x['request']['operation'] for x in result['trace']]==['capabilities']


def test_review_can_recover_a_documentary_requirement_missed_by_planner():
    read = {**READ,'targets':[{**READ['targets'][0],'requires_live':True,'requires_corpus':False}]}
    answer = {'action':'answer','claims':[{**CLAIM,'support':[{'evidence':'r1'}]}]}
    reject = {'approved':False,'issues':[{'claim_index':0,'reason':'The question asks for the normative exception as well.'}],
              'next_read':{'target':'q1','evidence':['b0'],'reason':'Retrieve the governing policy exception.','requests':READ['requests']}}
    corrected = {'action':'answer','claims':[{**CLAIM,'support':[{'evidence':'s1'}]}]}
    result = qa.ReviewedAnswer(QUESTION,Backend(),Model([read,answer,reject,corrected,APPROVE])).run()
    assert result['status']=='approved' and result['provider_calls']==5 and result['service_requests']==2
    assert result['trace'][-1]['request']==READ['requests'][0]


def test_empty_corpus_search_proposes_only_a_reviewed_finite_template():
    model = Model([READ,APPROVE])
    result = qa.ReviewedAnswer(QUESTION,Backend([{'results':[]}]),model).run()
    assert result['status']=='approved' and result['provider_calls']==2 and result['service_requests']==1
    assert result['automatic_empty_candidates']==1
    assert [role for role,_ in model.inputs]==['planner','reviewer']
    assert 'does not establish absence' in result['answer']
    assert result['answer']==model.inputs[-1][1]['rendered_answer']


def test_empty_search_shortcut_does_not_bypass_a_rejected_query_or_known_answer():
    reject = {'approved':False,'issues':[{'claim_index':0,'reason':'The query is overconstrained.'}],
              'next_read':{'target':'q1','evidence':['r1'],'reason':'Use a focused query.','requests':[{'operation':'search','query':'export'}]}}
    backend = Backend([{'results':[]},{'results':[{'object_id':'object','revision':'revision','snippet':'Daily export is supported.'}]}])
    model = Model([READ,reject,ANSWER,APPROVE])
    result = qa.ReviewedAnswer(QUESTION,backend,model).run()
    assert result['status']=='approved' and result['provider_calls']==4 and result['service_requests']==2
    assert 'Daily readings can be exported.' in result['answer'] and len(result['reviews'])==2


def test_mixed_configuration_target_is_not_marked_unknown_by_empty_search():
    config_target = {'id':'q2','quote':QUESTION,'requires_live':False,'requires_corpus':False}
    read = {**READ,'targets':[*READ['targets'],config_target]}
    claims = [{'type':'unverified','target':'q1','evidence':['r1']},
              {**CLAIM,'target':'q2','text':'The configured method is fts.','support':[{'evidence':'b0'}]}]
    result = qa.ReviewedAnswer(QUESTION,Backend([{'results':[]}]),Model([read,{'action':'answer','claims':claims},APPROVE])).run()
    assert result['status']=='approved' and result['provider_calls']==3 and result['automatic_empty_candidates']==0


def test_an_empty_result_does_not_publish_without_review_approval():
    reject = {'approved':False,'issues':[{'claim_index':0,'reason':'Not relevant.'}]}
    result = qa.ReviewedAnswer(QUESTION,Backend([{'results':[]}]),Model([READ,reject]),limits=qa.Limits(reviews=1)).run()
    assert result['status']=='failed' and 'answer' not in result and result['provider_calls']==2


def test_scope_contains_all_actual_receipts_without_model_written_audit():
    flow = prepared()
    flow.fetch({'operation':'capabilities'})
    text = flow.render([{**CLAIM,'support':[{'evidence':'b0'}]}])
    scope = json.loads(text.split('Read scope: ')[1])
    assert [r['id'] for r in scope['reads']]==['b0','r1','r2']


def test_planner_scope_flags_are_not_given_authority_in_later_model_turns():
    model = Model([READ,ANSWER,APPROVE])
    result = qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved'
    for role,payload in model.inputs[1:]:
        assert payload['frozen_targets']==[{'id':'q1','quote':QUESTION,'request_context':QUESTION}]


def test_independent_live_audit_prevents_approving_documents_as_current_runtime():
    approval = {**APPROVE,'live_targets':['q1']}
    live_answer = {'action':'answer','claims':[{**CLAIM,'support':[{'evidence':'r2'}]}]}
    model = Model([READ,ANSWER,approval,live_answer,approval])
    result = qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved' and result['provider_calls']==5 and result['service_requests']==2
    assert result['reviews'][0]['controller_issues']=={'missing_live_support':['q1']}
    assert result['trace'][-1]['request']=={'operation':'capabilities'}


def test_live_audit_does_not_accept_uncertainty_before_a_live_read():
    unknown = {'action':'answer','claims':[{'type':'unverified','target':'q1','evidence':['r1']}]}
    approval = {**APPROVE,'live_targets':['q1']}
    result = qa.ReviewedAnswer(QUESTION,Backend(),Model([READ,unknown,approval]),limits=qa.Limits(reviews=1)).run()
    assert result['status']=='failed' and 'answer' not in result


def test_declared_unbounded_absence_cannot_publish_or_trigger_absence_scouting():
    bad = {'action':'answer','claims':[{**CLAIM,'text':'If daily export exists, no record of it is stored anywhere in this library.'}]}
    verdict = {**APPROVE,'unbounded_absence_claims':[0],
               'next_read':{'target':'q1','evidence':['r1'],'reason':'Prove absence.','requests':[{'operation':'search','query':'everything'}]}}
    unknown = {'action':'answer','claims':[{'type':'unverified','target':'q1','evidence':['r1']}]}
    backend = Backend([{'results':[{'object_id':'object','revision':'revision','snippet':'An inspection note; no export policy is provided by this note.'}]}])
    result = qa.ReviewedAnswer(QUESTION,backend,Model([READ,bad,verdict,unknown,APPROVE])).run()
    assert result['status']=='approved' and result['service_requests']==1 and result['provider_calls']==5
    assert 'does not establish absence' in result['answer']
    assert result['reviews'][0]['controller_issues']['unbounded_absence_claims']==[0]


def test_invalid_absence_audit_indices_fail_closed():
    result = qa.ReviewedAnswer(QUESTION,Backend(),Model([READ,ANSWER,{**APPROVE,'unbounded_absence_claims':[999]}])).run()
    assert result['status']=='failed' and 'answer' not in result


def test_independent_normative_target_is_read_alongside_live_metadata():
    question = 'What is the current implementation scope, and what does the retention policy require?'
    targets = [{'id':'q1','quote':'current implementation scope','requires_live':True,'requires_corpus':False},
               {'id':'q2','quote':'what does the retention policy require','requires_live':False,'requires_corpus':True}]
    read = {'action':'read','targets':targets,'requests':[{'operation':'search','query':'retention policy'}]}
    claims = [{'type':'supported','target':'q1','text':'Readiness is reported at implementation scope.','support':[{'evidence':'r1'}]},
              {'type':'supported','target':'q2','text':'Retain records for 5 days.','support':[{'evidence':'s1'}]}]
    backend = Backend([{'results':[{'object_id':'object','revision':'revision','snippet':'Retain records for 5 days.'}]}])
    model = Model([read,{'action':'answer','claims':claims},{**APPROVE,'live_targets':['q1']}])
    result = qa.ReviewedAnswer(question,backend,model).run()
    assert result['status']=='approved' and result['provider_calls']==3 and result['service_requests']==2
    assert not result['deferred_initial_reads'] and len(result['validation_errors'])==0


@pytest.mark.parametrize('approved,issues',[(True,[]),(False,[])])
def test_followup_never_executes_without_an_explicit_material_rejection(approved,issues):
    verdict = {'approved':approved,'issues':issues,
               'next_read':{'target':'q1','evidence':['r1'],'reason':'Need more','requests':[{'operation':'search','query':'second'}]}}
    result = qa.ReviewedAnswer(QUESTION,Backend(),Model([READ,ANSWER,verdict])).run()
    assert result['status']=='failed' and result['service_requests']==1 and 'answer' not in result


def test_section_continuation_uses_returned_ordinals_not_requested_page_size():
    hits=[{'object_id':'object','revision':'revision','ordinal':n,'snippet':'A policy clause.'} for n in (0,1)]
    flow=qa.ReviewedAnswer(QUESTION,Backend([{'results':hits,'truncated':True}]),Model([]))
    flow.fetch({'operation':'sections','object_id':'object','revision':'revision','offset':0,'limit':3})
    assert flow.evidence[-1]['response']['reader_next_offset']==2


def test_prompt_shares_identical_spans_without_discarding_original_query_results():
    base={'object_id':'object','revision':'revision','section_id':'section','snippet':'An actual policy condition.'}
    backend=Backend([{'results':[{**base,'score':1}]},{'results':[{**base,'score':2}]}])
    flow=qa.ReviewedAnswer(QUESTION,backend,Model([]))
    flow.fetch({'operation':'search','query':'one'})
    flow.fetch({'operation':'search','query':'two'})
    assert len(flow.span_refs)==1
    view=flow.model_view()
    assert view['source_spans']['s1']['snippet']==base['snippet']
    assert [e['response']['results'][0]['reader_ref'] for e in view['observations'][1:]]==['s1','s1']
    assert [e['response']['results'][0]['score'] for e in flow.evidence[1:]]==[1,2]
    assert all(e['response']['results'][0]['snippet']==base['snippet'] for e in flow.evidence[1:])


def test_source_sharing_never_merges_different_revisions_contents_or_metadata():
    base={'object_id':'object','revision':'revision','section_id':'section','snippet':'An actual policy condition.'}
    hits=[base,{**base,'revision':'new'},{**base,'snippet':'A later exception.'},{**base,'object_id':'other'}]
    flow=qa.ReviewedAnswer(QUESTION,Backend([{'results':hits}]),Model([]))
    flow.fetch({'operation':'search','query':'one'})
    assert len(flow.model_view()['source_spans'])==4


def bundled_client():
    client,calls=read_client()
    library=client.library(None)
    hit={'library_id':library,'object_id':'44444444-4444-4444-8444-444444444444','revision':'55555555-5555-4555-8555-555555555555',
         'title':'rules/export.md','snippet':'daily','start_byte':0,'end_byte':5,'total_bytes':10,'next_start_byte':5,'content_scope':'object_chunk'}
    result={'representation':'source-first-v1','source_read':'acquired','results':[hit]}
    client.search=lambda *args,**kwargs:calls.append(('search',kwargs)) or result
    return client,calls,hit,result


def test_bundled_original_is_reused_and_continuation_keeps_actual_utf8_cursor():
    client,calls,hit,result=bundled_client()
    client.request=lambda *args,**kwargs:calls.append(('chunk',kwargs)) or {'object_id':hit['object_id'],'revision':hit['revision'],'start_byte':5,'end_byte':10,'total_bytes':10,'next_start_byte':None,'chunk':' data'}
    backend=qa.MemoryReads(client,target='source',method='bm25',source_first=True,source_gap_read=True)
    flow=qa.ReviewedAnswer(QUESTION,backend,Model([]))
    flow.fetch({'operation':'search','query':'daily export'})
    flow.fetch({'operation':'read_source','source_ref':'s1','part':'start'})
    assert backend.requests==1 and flow.source_gap_candidate([{'type':'unverified','evidence':['r1']}]) is None
    flow.fetch({'operation':'read_source','source_ref':'s1','part':'next'})
    assert backend.requests==2 and calls[1][1]['params']=={'start_byte':5}
    assert [h['snippet'] for h in flow.model_view()['source_spans'].values()]==['daily',' data']


@pytest.mark.parametrize('mutation',[{'end_byte':6},{'next_start_byte':4},{'content_scope':'whole_object'},{'library_id':'other'}])
def test_malformed_bundled_coverage_is_not_accepted(mutation):
    client,_,hit,_=bundled_client();hit.update(mutation)
    backend=qa.MemoryReads(client,target='source',method='bm25',source_first=True)
    with pytest.raises(ValueError):backend.read({'operation':'search','query':'daily'})


def test_bundled_title_lookup_does_not_fetch_the_original_again():
    flow=prepared();flow.link_refs={'l1':'rules/export.md'}
    hit={'object_id':'export','revision':'r','title':'rules/export.md','snippet':'Full rule','start_byte':0,'end_byte':9,'total_bytes':9,'next_start_byte':None,'content_scope':'whole_object'}
    flow.backend.responses.append({'method':'exact','representation':'source-first-v1','source_read':'acquired','truncated':False,'results':[hit]})
    flow.fetch({'operation':'follow_link','link_ref':'l1'})
    assert flow.backend.requests==2


def test_irrelevant_whole_claim_is_removed_then_exact_filtered_answer_is_reviewed():
    extra={**CLAIM,'text':'An unrelated operational example.'}
    check={'source_supported':True,'target_relevant':True,'scope_consistent':True}
    reject={'approved':False,'issues':[{'claim_index':1,'reason':'Unrequested example.'}],
            'claim_checks':{'c0':check,'c1':{**check,'target_relevant':False}},
            'target_checks':{'q1':{'complete':True,'missing_conditions':[]}}}
    draft={'action':'answer','claims':[CLAIM,extra]}
    model=Model([READ,draft,reject,APPROVE])
    result=qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved' and result['provider_calls']==4 and result['automatic_claim_prunes']==1
    assert [role for role,_ in model.inputs]==['planner','reader','reviewer','reviewer']
    assert model.inputs[-1][1]['claims']==[{**CLAIM,'claim_ref':'c0'}]
    assert model.inputs[-1][1]['rendered_answer']==result['answer'] and 'operational example' not in result['answer']


def test_transport_excludes_configuration_from_unverified_evidence_but_keeps_supported_refs():
    model=qa.PiModel({'command':['pi'],'provider':'selected','model':'selected'})
    payload={'observations':[{'id':'b0','request':{'operation':'local_config'},'response':{}},
                             {'id':'r1','request':{'operation':'search'},'response':{'results':[]}}]}
    with patch.object(qa.subprocess,'run',return_value=transport_result()) as run:model('reader',payload,10)
    env=run.call_args.kwargs['env']
    assert json.loads(env['MEMORY_ANSWER_READS'])==['r1']
    assert json.loads(env['MEMORY_ANSWER_REFS'])==['b0','r1']


def test_automatic_prune_never_publishes_without_fresh_approval():
    check={'source_supported':True,'target_relevant':True,'scope_consistent':True}
    reject={'approved':False,'issues':[{'claim_index':1,'reason':'Unrequested example.'}],
            'claim_checks':{'c0':check,'c1':{**check,'target_relevant':False}},
            'target_checks':{'q1':{'complete':True,'missing_conditions':[]}}}
    model=Model([READ,{'action':'answer','claims':[CLAIM,{**CLAIM,'text':'An unrelated example.'}]},reject,
                 {'approved':False,'issues':[{'claim_index':0,'reason':'A material condition remains missing.'}]}])
    result=qa.ReviewedAnswer(QUESTION,Backend(),model,limits=qa.Limits(reviews=2)).run()
    assert result['status']=='failed' and 'answer' not in result and result['provider_calls']==4


def test_automatic_prune_cannot_remove_the_only_claim_for_a_target():
    reject={'approved':False,'issues':[{'claim_index':0,'reason':'Wrong subject.'}],
            'claim_checks':{'c0':{'source_supported':True,'target_relevant':False,'scope_consistent':True}},
            'target_checks':{'q1':{'complete':True,'missing_conditions':[]}}}
    model=Model([READ,ANSWER,reject,ANSWER,APPROVE])
    result=qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved' and result['automatic_claim_prunes']==0 and result['provider_calls']==5
    assert model.inputs[-2][0]=='reader'


def test_explicit_query_script_is_passed_to_pi_with_only_original_quoted_exemptions():
    client,_=read_client();backend=qa.MemoryReads(client,target='source',query_language='en',query_script='latin')
    model=qa.PiModel({'command':['pi'],'provider':'selected','model':'selected'})
    payload={'question':'What does "花园" permit?','observations':[{'id':'b0','request':{'operation':'local_config'},'response':backend.local_config()}]}
    with patch.object(qa.subprocess,'run',return_value=transport_result()) as run:model('planner',payload,10)
    env=run.call_args.kwargs['env']
    assert env['MEMORY_ANSWER_QUERY_LANGUAGE']=='en' and env['MEMORY_ANSWER_QUERY_SCRIPT']=='latin'
    assert json.loads(env['MEMORY_ANSWER_METHODS'])==['fts']
    assert json.loads(env['MEMORY_ANSWER_QUERY_LITERALS'])==['花园']
    assert qa.MemoryReads(client,target='source').local_config()['query_script'] is None
    with pytest.raises(ValueError):qa.MemoryReads(client,target='source',query_script='guess')


def test_source_first_keeps_bounded_secondary_evidence_and_checks_its_character_range():
    client,_,_,result=bundled_client()
    excerpt={'library_id':client.library(None),'object_id':'66666666-6666-4666-8666-666666666666','revision':'77777777-7777-4777-8777-777777777777',
             'section_id':'88888888-8888-4888-8888-888888888888','ordinal':0,'title':'Other rule','snippet':'Later exception.','content_scope':'section_excerpt','start_char':40,'end_char':56,'snippet_truncated':True}
    result['results'].append(excerpt)
    backend=qa.MemoryReads(client,target='source',method='bm25',source_first=True)
    assert backend.read({'operation':'search','query':'daily'})['results'][1]['snippet']=='Later exception.'
    excerpt['end_char']+=1
    with pytest.raises(ValueError,match='candidate excerpt'):backend.read({'operation':'search','query':'daily'})


def test_spent_read_budget_is_closed_before_the_next_model_turn_without_a_failed_probe():
    model=Model([READ,ANSWER,APPROVE])
    output=qa.ReviewedAnswer(QUESTION,Backend(),model,limits=qa.Limits(service_requests=1)).run()
    assert output['status']=='approved' and output['provider_calls']==3 and output['service_requests']==1
    assert output['retrieval_closed'] and output['proactive_budget_closures']==1 and output['unexecuted_reads']==[]
    assert model.inputs[1][1]['retrieval_closed'] and model.inputs[2][1]['retrieval_closed']




def test_opt_in_short_tail_is_acquired_before_first_reader_without_extra_model_turn():
    client,calls,hit,result=bundled_client()
    client.request=lambda *args,**kwargs:calls.append(('tail',kwargs)) or {'object_id':hit['object_id'],'revision':hit['revision'],'start_byte':5,'end_byte':10,'total_bytes':10,'next_start_byte':None,'chunk':' data'}
    backend=qa.MemoryReads(client,target='source',method='bm25',source_first=True,source_tail_bytes=5)
    answer={'action':'answer','claims':[{**CLAIM,'support':[{'evidence':'s1'},{'evidence':'s2'}]}]}
    model=Model([{**READ,'requests':[{'operation':'search','query':'daily'}]},answer,APPROVE])
    output=qa.ReviewedAnswer(QUESTION,backend,model).run()
    assert output['status']=='approved' and output['provider_calls']==3 and output['service_requests']==2
    assert output['automatic_source_tails']==1
    assert list(model.inputs[1][1]['source_spans'])==['s1','s2']


def test_short_tail_never_loops_when_json_wrapping_still_leaves_a_partial_result():
    client,calls,hit,result=bundled_client()
    client.request=lambda *args,**kwargs:calls.append(('tail',kwargs)) or {'object_id':hit['object_id'],'revision':hit['revision'],'start_byte':5,'end_byte':8,'total_bytes':10,'next_start_byte':8,'chunk':' da'}
    backend=qa.MemoryReads(client,target='source',method='bm25',source_first=True,source_tail_bytes=5)
    flow=qa.ReviewedAnswer(QUESTION,backend,Model([]));flow.fetch({'operation':'search','query':'daily'})
    assert backend.requests==2 and flow.automatic_source_tails==1
    assert flow.model_view()['source_spans']['s2']['next_start_byte']==8


def test_short_tail_respects_request_budget_and_keeps_observed_partial_source():
    client,calls,hit,result=bundled_client()
    client.request=lambda *args,**kwargs:calls.append(('unexecuted',kwargs))
    limits=qa.Limits(service_requests=1)
    backend=qa.MemoryReads(client,target='source',method='bm25',source_first=True,source_tail_bytes=5,limits=limits)
    output=qa.ReviewedAnswer(QUESTION,backend,Model([READ,ANSWER,APPROVE]),limits=limits).run()
    assert output['status']=='approved' and output['service_requests']==1 and output['retrieval_closed']
    assert output['automatic_source_tails']==0 and calls[0][0]=='search' and len(calls)==1
    assert output['unexecuted_reads'][0]['start_byte']==5


@pytest.mark.parametrize('maximum,expected',[(1,2),(2,3)])
def test_selected_source_can_acquire_consecutive_actual_cursors_in_one_model_step(maximum,expected):
    client,calls,hit,_=bundled_client()
    hit.update(total_bytes=12,next_start_byte=5)
    def chunk(*args,**kwargs):
        start=kwargs['params']['start_byte'];calls.append(('chunk',start))
        end=8 if start==5 else 12
        return {'object_id':hit['object_id'],'revision':hit['revision'],'start_byte':start,'end_byte':end,
                'total_bytes':12,'next_start_byte':end if end<12 else None,'chunk':'猫' if start==5 else 'defg'}
    client.request=chunk
    backend=qa.MemoryReads(client,target='source',source_first=True,source_read_chunks=maximum)
    flow=qa.ReviewedAnswer(QUESTION,backend,Model([]))
    flow.fetch({'operation':'search','query':'daily export'})
    assert backend.requests==1  # discovery never starts the selected-source policy
    flow.fetch({'operation':'read_source','source_ref':'s1','part':'next'})
    assert backend.requests==expected
    assert flow.selected_source_continuations==maximum-1
    assert calls[1:]==[('chunk',5)]+([('chunk',8)] if maximum==2 else [])


def test_selected_source_continuation_obeys_shared_budget_and_retains_first_chunk():
    client,_,hit,_=bundled_client();hit.update(total_bytes=12,next_start_byte=5)
    client.request=lambda *a,**k:{'object_id':hit['object_id'],'revision':hit['revision'],'start_byte':5,
                                 'end_byte':8,'total_bytes':12,'next_start_byte':8,'chunk':'abc'}
    limits=qa.Limits(service_requests=2)
    backend=qa.MemoryReads(client,target='source',source_first=True,source_read_chunks=2,limits=limits)
    flow=qa.ReviewedAnswer(QUESTION,backend,Model([]),limits=limits)
    flow.fetch({'operation':'search','query':'daily'})
    with pytest.raises(qa.RetrievalBudgetExceeded) as error:flow.fetch({'operation':'read_source','source_ref':'s1','part':'next'})
    assert backend.requests==2 and flow.selected_source_continuations==0
    assert error.value.unexecuted_request['start_byte']==8
    assert any(x['hit'].get('snippet')=='abc' for x in flow.span_refs.values())


@pytest.mark.parametrize('count,truncated,expected',[(1,False,3),(2,False,2),(1,True,2)])
def test_selected_link_acquires_only_unique_untruncated_source_continuations(count,truncated,expected):
    flow=prepared();flow.backend.source_read_chunks=2;flow.link_refs={'l1':'rules/export.md'}
    hit={'object_id':'export','revision':'r','title':'rules/export.md','snippet':'first','start_byte':0,
         'end_byte':5,'total_bytes':10,'next_start_byte':5,'content_scope':'object_chunk'}
    flow.backend.responses += [{'method':'exact','truncated':truncated,'results':[hit]*count},
                               {'results':[{**hit,'start_byte':5,'end_byte':10,'next_start_byte':None,'snippet':' last'}]}]
    flow.fetch({'operation':'follow_link','link_ref':'l1'})
    assert flow.backend.requests==expected


@pytest.mark.parametrize('value',[0,-1,True,1.5,9])
def test_selected_source_chunk_limit_is_explicit_and_bounded(value):
    client,_,_,_=bundled_client()
    with pytest.raises(ValueError,match='shared request limit'):qa.MemoryReads(client,target='source',source_read_chunks=value)


def test_transport_counts_tool_failures_and_elapsed_time_without_copying_error_bodies():
    model=qa.PiModel({'command':['pi'],'provider':'selected','model':'selected'})
    result=transport_result()
    result.stdout=json.dumps({'type':'tool_execution_end','isError':True,'result':{'private_body':'do not copy'}})+'\n'+result.stdout
    with patch.object(qa.subprocess,'run',return_value=result):model('reader',{'observations':[]},10)
    assert model.usage[0]['tool_errors']==1 and model.usage[0]['seconds']>=0
    assert 'private_body' not in qa.encoded(model.usage)


def test_selected_chunk_limit_does_not_recursively_start_another_short_tail():
    client,_,hit,_=bundled_client();hit.update(total_bytes=14,next_start_byte=5)
    def chunk(*args,**kwargs):
        start=kwargs['params']['start_byte'];end={5:9,9:12}[start]
        return {'object_id':hit['object_id'],'revision':hit['revision'],'start_byte':start,'end_byte':end,
                'total_bytes':14,'next_start_byte':end,'chunk':'a'*(end-start)}
    client.request=chunk
    backend=qa.MemoryReads(client,target='source',source_first=True,source_tail_bytes=4,source_read_chunks=2)
    flow=qa.ReviewedAnswer(QUESTION,backend,Model([]))
    flow.fetch({'operation':'search','query':'daily'})
    flow.fetch({'operation':'read_source','source_ref':'s1','part':'next'})
    assert backend.requests==3 and flow.automatic_source_tails==0
    assert max(h['hit'].get('end_byte',0) for h in flow.span_refs.values())==12


def test_selected_continuation_rejects_a_changed_revision_after_the_first_chunk():
    client,_,hit,_=bundled_client();hit.update(total_bytes=14,next_start_byte=5)
    def chunk(*args,**kwargs):
        start=kwargs['params']['start_byte']
        return {'object_id':hit['object_id'],'revision':hit['revision'] if start==5 else 'changed',
                'start_byte':start,'end_byte':start+3,'total_bytes':14,'next_start_byte':start+3,'chunk':'abc'}
    client.request=chunk
    backend=qa.MemoryReads(client,target='source',source_first=True,source_read_chunks=2)
    flow=qa.ReviewedAnswer(QUESTION,backend,Model([]))
    flow.fetch({'operation':'search','query':'daily'})
    with pytest.raises(ValueError,match='revision/identity'):flow.fetch({'operation':'read_source','source_ref':'s1','part':'next'})
    assert backend.requests==3 and len(flow.evidence)==3
    assert all(s['hit']['revision']==hit['revision'] for s in flow.span_refs.values())


def test_first_opened_candidate_does_not_consume_its_next_block_automatically():
    flow=prepared();flow.backend.source_read_chunks=2
    flow.backend.responses.append({'results':[{'object_id':'object','revision':'revision','snippet':'first',
        'content_scope':'object_chunk','start_byte':0,'end_byte':5,'total_bytes':30,'next_start_byte':5}]})
    flow.fetch({'operation':'read_source','source_ref':'s1','part':'start'})
    assert flow.backend.requests==2 and flow.selected_source_continuations==0
    assert flow.trace[-1]['request']['start_byte']==0


def test_explicit_title_index_revision_avoids_per_task_config_discovery_without_a_fallback():
    client,calls=read_client()
    revision='22222222-2222-4222-8222-222222222222'
    client.config['title_index_config_revisions']={client.library(None):revision}
    def title_lookup(title,**kwargs):
        calls.append(kwargs)
        return {'method':'exact','truncated':False,'results':[]}
    client.lookup_title=title_lookup
    backend=qa.MemoryReads(client,target='source',allow_title_lookup=True)
    backend.link_targets.add('rules/export.md')
    backend.read({'operation':'lookup_title','title':'rules/export.md'})
    assert backend.requests==1 and calls==[{'library':backend.library,'target':'source','index_revision':revision}]
    assert backend.local_config()['title_index_config_revision']==revision
    def stale(*args,**kwargs):raise qa.MemoryError('stale index configuration',status=409)
    client.lookup_title=stale
    with pytest.raises(qa.MemoryError):backend.read({'operation':'lookup_title','title':'rules/export.md'})
    assert backend.requests==2  # no config rediscovery, source fetch or method fallback


@pytest.mark.parametrize('pins',[[],{'unselected-library':'22222222-2222-4222-8222-222222222222'}])
def test_explicit_title_index_revision_cannot_select_a_different_library(pins):
    client,_=read_client();client.config['title_index_config_revisions']=pins
    with pytest.raises(ValueError,match='selected read libraries'):qa.MemoryReads(client,target='source')


def test_matched_navigation_uses_observed_ordinal_and_actual_section_continuation():
    flow=prepared();flow.backend.source_section_window=3
    flow.span_refs['s1']['hit'].update(ordinal=7,section_id='observed')
    flow.backend.responses += [{'results':[{'object_id':'object','revision':'revision','ordinal':n,'snippet':str(n)} for n in (7,8)],'truncated':True},
                               {'results':[{'object_id':'object','revision':'revision','ordinal':9,'snippet':'last'}],'truncated':False}]
    flow.fetch({'operation':'read_source','source_ref':'s1','part':'matched'})
    assert flow.trace[-1]['request']=={'operation':'sections','object_id':'object','revision':'revision','offset':7,'limit':3}
    last=next(k for k,s in flow.span_refs.items() if s['hit'].get('ordinal')==8)
    flow.fetch({'operation':'read_source','source_ref':last,'part':'next_section'})
    assert flow.trace[-1]['request']['offset']==9 and flow.backend.requests==3


def test_matched_navigation_requires_permission_and_an_actual_position():
    flow=prepared()
    with pytest.raises(ValueError,match='explicitly enabled'):flow.fetch({'operation':'read_source','source_ref':'s1','part':'matched'})
    flow.backend.source_section_window=3
    with pytest.raises(ValueError,match='observed position'):flow.fetch({'operation':'read_source','source_ref':'s1','part':'matched'})
    with pytest.raises(ValueError,match='observed position'):flow.fetch({'operation':'read_source','source_ref':'s1','part':'next_section'})
    assert flow.backend.requests==1


def test_index_span_reads_share_response_budget_and_check_revision_and_position():
    client,calls=read_client();client.budget=512
    backend=qa.MemoryReads(client,target='source',source_section_window=3)
    oid='33333333-3333-4333-8333-333333333333';rev='44444444-4444-4444-8444-444444444444'
    backend.seen[oid]=rev
    row={'object_id':oid,'revision':rev,'ordinal':2,'snippet':'A current rule.'}
    response={'index_revision':backend.index['revision'],'results':[row]}
    client.request=lambda *args,**kwargs:calls.append(kwargs) or response
    request={'operation':'sections','object_id':oid,'revision':rev,'offset':2,'limit':3}
    output=backend.read(request)
    assert calls[0]['params']=={'expected_revision':rev,'offset':2,'limit':3,'budget_bytes':512}
    assert output['results'][0]['content_scope']=='index_span' and output['results'][0]['library_id']==backend.library
    response['index_revision']='changed'
    with pytest.raises(ValueError,match='index revision changed'):backend.read(request)
    response['index_revision']=backend.index['revision'];row['ordinal']=1
    with pytest.raises(ValueError,match='position mismatch'):backend.read(request)


def test_transport_offers_matched_only_until_that_span_is_acquired():
    model=qa.PiModel({'command':['pi'],'provider':'selected','model':'selected'})
    hit={'object_id':'object','revision':'revision','ordinal':7,'section_id':'section','snippet':'A matched excerpt.'}
    payload={'observations':[{'id':'b0','request':{'operation':'local_config'},'response':{'source_section_window':3}}],
             'source_spans':{'s1':hit}}
    with patch.object(qa.subprocess,'run',return_value=transport_result()) as run:model('reader',payload,10)
    assert json.loads(run.call_args.kwargs['env']['MEMORY_ANSWER_SOURCES'])==[['s1',['matched']]]
    payload['source_spans']['s2']={**hit,'content_scope':'index_span','snippet':'The full matching span.'}
    with patch.object(qa.subprocess,'run',return_value=transport_result()) as run:model('reader',payload,10)
    assert all('matched' not in parts for _,parts in json.loads(run.call_args.kwargs['env']['MEMORY_ANSWER_SOURCES']))


def test_byte_start_is_available_after_an_empty_budgeted_matching_window():
    model=qa.PiModel({'command':['pi'],'provider':'selected','model':'selected'})
    payload={'observations':[{'id':'b0','request':{'operation':'local_config'},'response':{'source_section_window':3}},
                             {'id':'r2','request':{'operation':'sections','object_id':'object','revision':'revision','offset':7,'limit':3},'response':{'results':[],'truncated':True}}],
             'source_spans':{'s1':{'object_id':'object','revision':'revision','ordinal':7,'section_id':'section','snippet':'A partial search excerpt.'}}}
    with patch.object(qa.subprocess,'run',return_value=transport_result()) as run:model('reader',payload,10)
    assert json.loads(run.call_args.kwargs['env']['MEMORY_ANSWER_SOURCES'])==[['s1',['start']]]


def coherent_review(approved=True):
    return {'approved':approved,'issues':[],
            'claim_checks':{'c0':{'source_supported':True,'target_relevant':True,'scope_consistent':True}},
            'target_checks':{'q1':{'complete':True,'missing_conditions':[]}}}


def test_conflicting_review_is_rechecked_without_reading_or_rewriting_the_answer():
    conflict={**coherent_review(False),'next_read':{'target':'q1','evidence':['s1'],'reason':'Verify again',
              'requests':[{'operation':'search','query':'unnecessary assurance'}]}}
    model=Model([READ,ANSWER,conflict,coherent_review()])
    result=qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved' and result['service_requests']==1 and result['provider_calls']==4
    assert result['automatic_review_repairs']==1
    assert [r for r,_ in model.inputs]==['planner','reader','reviewer','reviewer']
    assert model.inputs[-1][1]['rendered_answer']==model.inputs[-2][1]['rendered_answer']==result['answer']
    assert 'No additional read' in model.inputs[-1][1]['review_protocol_feedback']


def test_repeated_conflicting_review_never_becomes_an_implicit_approval_or_read():
    conflict={**coherent_review(False),'next_read':{'target':'q1','evidence':['s1'],'reason':'Verify again',
              'requests':[{'operation':'search','query':'unnecessary assurance'}]}}
    result=qa.ReviewedAnswer(QUESTION,Backend(),Model([READ,ANSWER,conflict,conflict])).run()
    assert result['status']=='failed' and result['service_requests']==1 and result['automatic_review_repairs']==1
    assert 'answer' not in result


def test_review_repair_can_find_a_real_scope_error_and_require_revision():
    conflict=coherent_review(False)
    bad={'approved':False,'issues':[{'claim_index':0,'reason':'A scope error needs correction'}],
         'claim_checks':{'c0':{'source_supported':True,'target_relevant':True,'scope_consistent':False}},
         'target_checks':{'q1':{'complete':True,'missing_conditions':[]}}}
    model=Model([READ,ANSWER,conflict,bad,ANSWER,coherent_review()])
    result=qa.ReviewedAnswer(QUESTION,Backend(),model).run()
    assert result['status']=='approved' and result['provider_calls']==6 and result['service_requests']==1
    assert len(result['reviews'])==3 and result['automatic_review_repairs']==1


def test_missing_condition_without_a_material_read_rejection_is_repaired_before_fetching():
    proposal={'target':'q1','evidence':['s1'],'reason':'An explicit later condition is unread',
              'requests':[{'operation':'search','query':'specific condition'}]}
    conflict={**coherent_review(False),'target_checks':{'q1':{'complete':False,'missing_conditions':['A concrete later condition']}},'next_read':proposal}
    repaired={**conflict,'issues':[{'claim_index':0,'reason':'Read the concrete later condition'}]}
    backend=Backend([{'results':[{'object_id':'object','revision':'revision','snippet':'rule'}]}, {'results':[]}])
    model=Model([READ,ANSWER,conflict,repaired,ANSWER,coherent_review()])
    result=qa.ReviewedAnswer(QUESTION,backend,model).run()
    assert result['status']=='approved' and result['service_requests']==2 and result['automatic_review_repairs']==1
    assert len(result['reviews'])==3 and result['provider_calls']==6


@pytest.mark.parametrize('value',[-1,4,True,'3'])
def test_source_section_window_is_explicit_and_bounded(value):
    client,_=read_client()
    with pytest.raises(ValueError,match='0..3'):qa.MemoryReads(client,target='source',source_section_window=value)
