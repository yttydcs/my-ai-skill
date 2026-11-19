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
READ = {'action':'read','targets':[{'id':'q1','quote':QUESTION}],'requests':[{'operation':'search','query':'daily export'}]}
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
    assert result['service_requests']==2  # fixed protocol discovery plus content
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
    assert result['status']=='failed' and result['service_requests']==1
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
        if backend.requests>=2:raise qa.RetrievalBudgetExceeded('limit')
        return original_read(request)
    backend.read = bounded
    again = {'action':'read','requests':[{'operation':'search','query':'another query'}]}
    model = Model([READ,again,ANSWER,APPROVE])
    result = qa.ReviewedAnswer(QUESTION,backend,model).run()
    assert result['status']=='approved' and result['retrieval_closed']
    assert result['provider_calls']==4 and result['service_requests']==2
    assert result['unexecuted_reads']==again['requests']
    assert model.inputs[-2][1]['retrieval_closed']


def test_budget_closure_does_not_convert_service_outage_into_unknown():
    backend = Backend()
    backend.read = lambda request: (_ for _ in ()).throw(qa.MemoryError('unavailable'))
    result = qa.ReviewedAnswer(QUESTION,backend,Model([])).run()
    assert result['status']=='failed' and not result['retrieval_closed'] and 'answer' not in result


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
