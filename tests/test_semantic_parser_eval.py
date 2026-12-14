"""Keep the published regression cohort and strict scoring reproducible."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture(scope='module')
def evaluator():
    path=Path(__file__).resolve().parents[1]/'scripts/semantic_parser_eval.py'
    spec=importlib.util.spec_from_file_location('published_semantic_eval',path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_original_cohort_and_scorer_fingerprints(evaluator):
    evaluator.validate_fixture()
    suite=json.loads(evaluator.SUITE.read_text(encoding='utf-8'))
    assert len(suite['cases'])==153 and sum(len(s['turns']) for s in suite['sessions'])==36


@pytest.mark.parametrize('actual,status,missing,transport,passed',[
    ({'intent':'recommend','scan_hours':48},'ready',[],False,True),
    ({'intent':'recommend','scan_hours':48.0},'ready',[],False,False),
    ({'intent':'recommend','scan_hours':48,'city':'extra'},'ready',[],False,False),
    ({'intent':'recommend','scan_hours':48},'needs_clarification',['location'],False,False),
    ({'intent':'recommend','scan_hours':48},'ready',[],True,False),
])
def test_scoring_requires_exact_fields_types_state_and_successful_transport(evaluator,actual,status,missing,transport,passed):
    case={'policy':'exact','expected':{'intent':'recommend','scan_hours':48},'missing':[],'expected_statuses':['ready']}
    row={'result':{'view':deepcopy(actual),'status':status,'missing_fields':missing},'transport_failure':transport}
    evaluator.score(case,row)
    assert row['passed'] is passed


def test_malformed_output_does_not_earn_a_correct_invalid_input_rejection(evaluator):
    path=Path(__file__).resolve().parents[1]/'scripts/semantic_parser_eval_audit.py'
    spec=importlib.util.spec_from_file_location('published_semantic_eval_audit',path)
    audit=importlib.util.module_from_spec(spec);spec.loader.exec_module(audit)
    from app.services import semantic_parser_core as core,semantic_task_parser as adapter
    case={'policy':'invalid','expected':{'intent':None},'expected_statuses':['needs_clarification']}
    row={'context':{},'query':'验证无效参数','raw_payload':{'action':'not-a-valid-action','values':{}},
         'result':{'status':'needs_clarification','view':{'intent':None},'semantic_validation':{'error_kind':'output_contract'}}}
    evaluator.score(case,row)
    audit.audit(case,row,core,adapter)
    assert not row['passed']


@pytest.mark.parametrize('unavailable',['missing-executable','not-a-repository'])
def test_source_export_does_not_require_git(evaluator,monkeypatch,unavailable):
    def run(*args,**kwargs):
        if unavailable=='missing-executable':
            raise FileNotFoundError('git is not installed')
        from types import SimpleNamespace
        return SimpleNamespace(returncode=128,stdout='')
    monkeypatch.setattr(evaluator.subprocess,'run',run)
    assert evaluator.git_revision()=='unavailable-in-source-export'
