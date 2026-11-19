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


@pytest.mark.parametrize('read_request',[{'operation':'search','query':'reassurance'}, {'operation':'capabilities'},
    {'operation':'sections','object_id':'object','revision':'revision','offset':0}])
def test_reader_cannot_execute_an_unreviewed_followup(read_request):
    again = {'action':'read','requests':[read_request]}
    result = qa.ReviewedAnswer(QUESTION,Backend(),Model([READ,again])).run()
    assert result['status']=='failed' and result['service_requests']==1
    assert 'reviewer authorization' in result['error']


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
        assert payload['frozen_targets']==[{'id':'q1','quote':QUESTION}]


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
