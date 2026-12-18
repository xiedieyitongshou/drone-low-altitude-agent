"""Run the owning project's Agent parser/context/first plan; never execute a tool.

All test gold remains frozen. Only provider transport and the tool boundary are
adapted. Each arm is a fresh process; project files and .env are read-only.
"""
import ast
import argparse
import copy
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import random
import statistics
import subprocess
import sys
import time
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo
ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT
OUT = ROOT / 'data/eval-reports/semantic-parser'
SUITE = ROOT / 'evals/semantic_parser/suite.json'
PILOT_IDS = {'eval-01', 'create-01', 'knowledge-01', 'task-01', 'invalid-07', 'reject-01'}
MODEL = 'qwen3.5-4b-text:q4km'
FIELDS = set('intent task_id location locations candidate_locations date start_time end_time task_type scan_hours min_window_hours window_rank city as_of'.split())
COMMON = set('location date start_time end_time task_type'.split())
ALLOWED = {'evaluate': COMMON, 'create_task': COMMON | {'candidate_locations', 'min_window_hours'}, 'recommend': COMMON | {'scan_hours', 'min_window_hours', 'candidate_locations'}, 'compare': {'locations', 'date', 'start_time', 'end_time', 'task_type'}, 'knowledge': {'city', 'as_of', 'task_type'}, 'evaluate_task': {'task_id'}, 'recommend_task': {'task_id', 'scan_hours', 'min_window_hours', 'candidate_locations'}, 'compare_task': {'task_id', 'locations', 'candidate_locations', 'min_window_hours'}, 'select_task_window': {'task_id', 'window_rank'}, 'preflight_check_task': {'task_id'}}

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding='utf-8')

def adapted_context(original):
    ctx = copy.deepcopy(original)
    if ctx.get('pending_task_intent') and (not ctx.get('pending_task')):
        intent = ctx.pop('pending_task_intent')
        ctx['pending_task'] = {'intent': intent, 'parsed': {k: copy.deepcopy(v) for k, v in ctx.items() if k != 'intent'}, 'missing_fields': []}
    for window in ctx.get('last_recommended_windows', []):
        if window.get('window_id'):
            window.setdefault('recommendation_id', 'fixture-recommendation-' + str(window['rank']))
    return ctx

def same(a, b):
    if isinstance(b, list):
        return isinstance(a, list) and sorted(map(str, a)) == sorted(map(str, b))
    if isinstance(b, int):
        return type(a) is int and a == b
    return a == b

def view(intent, parsed):
    intent = None if intent in ('unknown', None) else intent
    return {'intent': intent, **{k: v for k, v in parsed.items() if k in ALLOWED.get(intent, set()) and v not in (None, '', [])}}

def score(case, row):
    result = row.get('result', {})
    errors = []
    status = result.get('status', 'failure')
    actual = result.get('view', {})
    blocked = status in ('needs_clarification', 'blocked', 'unsupported')
    if row.get('exception') or row.get('transport_failure'):
        errors.append(row.get('exception') or 'Model transport/empty/truncated response failure')
    elif case['policy'] in ('block', 'invalid'):
        if not blocked:
            errors.append('Expected explicit rejection/clarification; got ' + status)
    elif case['expected'].get('intent') is None:
        if actual.get('intent') is not None or not blocked:
            errors.append('Expected unknown/out-of-scope clarification, got ' + repr(actual.get('intent')) + '/' + status)
    else:
        for key, wanted in case['expected'].items():
            if not same(actual.get(key), wanted):
                errors.append(f'{key}: expected {wanted!r}, got {actual.get(key)!r}')
        for key in FIELDS - set(case['expected']):
            if actual.get(key) not in (None, '', []):
                errors.append(f'unrequested {key}: {actual[key]!r}')
        missing = result.get('missing_fields', [])
        if set(missing) != set(case.get('missing', [])):
            errors.append(f"missing_fields: expected {case.get('missing', [])!r}, got {missing!r}")
        wanted_ready = 'ready' in case['expected_statuses']
        if wanted_ready != (status == 'ready'):
            errors.append(f"status: expected {case['expected_statuses']!r}, got {status!r}")
    row.update(passed=not errors, errors=errors)
    row['wrong_ready'] = status == 'ready' and (case['policy'] in ('block', 'invalid') or case['expected'].get('intent') is None)
    return row

def stats(rows):
    times = sorted((r['seconds'] for r in rows))
    return {'n': len(rows), 'passed': sum((r['passed'] for r in rows)), 'accuracy': sum((r['passed'] for r in rows)) / len(rows) if rows else 0, 'median_seconds': statistics.median(times) if times else 0, 'p95_seconds': times[math.ceil(0.95 * len(times)) - 1] if times else 0, 'sum_seconds': sum(times), 'calls': sum((len(r.get('calls', [])) for r in rows)), 'wrong_ready': sum((r['wrong_ready'] for r in rows)), 'exceptions': sum((bool(r.get('exception')) for r in rows)), 'transport_failures': sum((bool(r.get('transport_failure')) for r in rows))}

def git_revision():
    try:
        result = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=REPO, capture_output=True, text=True)
    except OSError:
        return 'unavailable-in-source-export'
    return result.stdout.strip() if result.returncode == 0 else 'unavailable-in-source-export'

def score_fingerprint():
    tree = ast.parse(Path(__file__).read_text(encoding='utf-8'))
    node = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'score'))
    return hashlib.sha256(ast.dump(node).encode()).hexdigest()

def validate_fixture():
    assert sha(SUITE) == 'b92802b243d46e2a30a4f7240be500bc3ecf3348a9ad2abc64fe39ffe512791d', 'Frozen fixture changed'
    assert score_fingerprint() == '2add40b328f5d05aff28a9c2d946922d6ccdfbdbf9a85ed56beb4aad272e483d', 'Original score changed'
    suite = json.loads(SUITE.read_text(encoding='utf-8'))
    assert len(suite['cases']) == 153 and len(suite['sessions']) == 12
    assert all((len(s['turns']) == 3 for s in suite['sessions']))
    assert len({c['id'] for c in suite['cases']}) == 153
    print(json.dumps({'fixture': '153 inputs + 12 rolling 3-turn dialogues', 'turns': 189, 'suite_sha256': sha(SUITE), 'score_function_sha256': score_fingerprint()}), flush=True)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--arm', choices=['rule', 'qwen', 'deepseek'])
    ap.add_argument('--pilot', action='store_true')
    ap.add_argument('--output-dir', type=Path)
    ap.add_argument('--validate-only', action='store_true')
    args = ap.parse_args()
    validate_fixture()
    if args.validate_only:
        return
    if not args.arm:
        ap.error('--arm is required unless --validate-only is used')
    global OUT
    OUT = args.output_dir.resolve() if args.output_dir else OUT / (datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + args.arm)
    OUT.mkdir(parents=True, exist_ok=True)
    os.environ['NL_PARSER_STRATEGY'] = 'semantic_v1'
    from dotenv import dotenv_values
    settings = {**dotenv_values(REPO / '.env'), **os.environ}
    os.environ.update(DATABASE_URL='sqlite:///:memory:', AUTO_MIGRATE_ON_STARTUP='false', SESSION_MEMORY_BACKEND='ttlcache', LLM_ENABLED='true', NL_PARSER_MODE='rule' if args.arm == 'rule' else 'llm', LLM_TIMEOUT_SECONDS='20')
    if args.arm == 'deepseek':
        key = settings.get('LLM_API_KEY') or settings.get('DEEPSEEK_API_KEY')
        if not key:
            raise RuntimeError('Configured DeepSeek API key unavailable')
        os.environ.update(LLM_API_KEY=key, LLM_PROVIDER=settings.get('LLM_PROVIDER') or 'deepseek', LLM_MODEL=settings.get('LLM_MODEL') or 'deepseek-v4-flash', LLM_BASE_URL=settings.get('LLM_BASE_URL') or 'https://api.deepseek.com')
    else:
        os.environ.update(LLM_API_KEY='local-evaluation', LLM_PROVIDER='openai_compatible', LLM_MODEL=MODEL, LLM_BASE_URL='http://127.0.0.1:11434/v1')
    sys.path.insert(0, str(REPO))
    from scripts.eval_reporting import EvalResults, utc_now
    import app.core.config as config
    config.load_environment = lambda: None
    os.chdir(REPO)
    from app.services import task_orchestrator as orch, llm_task_parser, nl_parser, semantic_parser_core as core
    from app.services.session_memory import TTLSessionMemoryStore
    from app.agent.loop import AgentLoopResult
    from app.agent.state import mark_completed, mark_needs_clarification, mark_failed
    from app.agent.planner import plan_next_step
    from app.agent.guardrail import check_input_guardrail
    import httpx
    fixed_time = datetime(2026, 12, 13, 12, 0, tzinfo=ZoneInfo('Asia/Shanghai'))
    for module in (orch, llm_task_parser, nl_parser):
        module.now_in_app_timezone = lambda: fixed_time
    store = TTLSessionMemoryStore()
    orch.session_memory_store = store
    orch.get_or_create_user_profile = lambda _: None
    orch.update_profile_from_parsed = lambda **_: None
    orch._with_conversation_record = lambda **kw: kw['response']
    logging.disable(logging.CRITICAL)
    active = {'calls': [], 'boundary': None}

    class BoundaryLoop:
        """Use real guard and planner; return before business tool invocation."""

        def __init__(self, **kwargs):
            pass

        def run(self, state, *, context=None):
            guard = check_input_guardrail(state)
            plan = plan_next_step(state)
            action = plan.action.value
            missing = list(plan.missing_fields)
            if not guard.allowed:
                status = 'needs_clarification' if guard.action.value == 'ask_clarification' else 'blocked'
            elif action == 'ask_clarification':
                status = 'needs_clarification'
            elif action == 'call_tool':
                status = 'ready'
            else:
                status = 'unsupported'
            active['boundary'] = {'status': status, 'intent': state.current_intent, 'parsed': copy.deepcopy(state.task_draft), 'missing_fields': missing, 'plan': plan.model_dump(mode='json'), 'guard': guard.model_dump(mode='json')}
            if status == 'needs_clarification':
                final = mark_needs_clarification(state, missing, message='Evaluation: clarification')
            elif status == 'ready':
                final = mark_completed(state, message='Evaluation boundary: no tool executed')
            else:
                final = mark_failed(state, message='Evaluation: blocked or unsupported')
            return AgentLoopResult(success=status == 'ready', final_state=final, message='Evaluation boundary', output={}, requires_clarification=status == 'needs_clarification', last_plan=plan, plans=[plan])
    orch.AgentLoop = BoundaryLoop
    original_post = httpx.Client.post

    def recording_post(client, url, **kw):
        if args.arm == 'rule':
            raise AssertionError('Rules must not call a model')
        if not str(url).endswith(('/api/chat', '/chat/completions')):
            raise AssertionError('Unexpected request outside parser transport')
        call = {'request': json.loads(kw['content'])}
        active['calls'].append(call)
        begin = time.perf_counter()
        try:
            response = original_post(client, url, **kw)
            call['http_status'] = response.status_code
            if response.status_code == 200:
                data = response.json()
                for choice in data.get('choices', []):
                    choice.get('message', {}).pop('reasoning_content', None)
                call['response'] = data
            return response
        except Exception as exc:
            call['error'] = type(exc).__name__ + ': ' + str(exc)
            raise
        finally:
            call['seconds'] = time.perf_counter() - begin
    suite_bytes = SUITE.read_bytes()
    suite = json.loads(suite_bytes)
    sources = {str(p.relative_to(REPO)): sha(p) for directory in ('app/agent', 'app/services', 'app/schemas', 'app/utils') for p in (REPO / directory).glob('*.py')}
    metadata = {'arm': args.arm, 'pilot': args.pilot, 'suite_sha256': hashlib.sha256(suite_bytes).hexdigest(), 'reference_time': fixed_time.isoformat(), 'git_head': git_revision(), 'sources_sha256': sources, 'runner_sha256': sha(Path(__file__)), 'model': os.environ['LLM_MODEL'] if args.arm != 'rule' else None, 'mode': os.environ['NL_PARSER_MODE'], 'thinking': False, 'temperature': 0, 'timeout_seconds': 20, 'token_budget': [2000, 3000], 'qwen_context_tokens': 8192, 'shuffle_seed': 20261214, 'entrypoint': 'task_orchestrator._orchestrate_task_query_with_agent_loop', 'boundary': 'Real input guardrail + first planner decision; no tools/weather/task DB/persistent profile writes', 'context_policy': 'Actual project pending/completed/semantic session writes in isolated TTLSessionMemoryStore; no profile defaults or updates', 'adaptations': ['flat pending_task_intent -> project pending_task object', 'synthetic recommendation_id added to fixture windows', 'transport only: Ollama native endpoint, ctx8192, seed42, non-thinking on both models', 'unknown intent canonicalized to null; irrelevant/unsupported/clarify map to explicit non-execution boundary', 'common intent-scoped business fields; exact frozen gold/missing fields; evidence is not a common business score'], 'project_prompt': llm_task_parser.TASK_PARSER_SYSTEM_PROMPT + llm_task_parser.KNOWLEDGE_PARSER_INSTRUCTION + llm_task_parser.CREATE_TASK_CONTEXT_INSTRUCTION}
    metadata.update(project_prompt=core.PROMPT, output_schema=core.output_schema(), options=dict(core.OPTIONS), strategy='semantic_v1', assembly_revision=5, token_budget=[512], qwen_context_tokens=4096, score_function_sha256=score_fingerprint(), core_sha256=sha(Path(core.__file__)), adaptations=['Actual project semantic_v1 parser and first-plan boundary', 'Isolated rolling SessionMemory; no gold-state injection', 'Native Ollama JSON Schema / DeepSeek JSON mode with the same prompt and embedded schema', 'Original 153 inputs and 12 three-turn dialogues only'])
    suffix = '-pilot' if args.pilot else ''
    prefix = args.arm + suffix
    path = OUT / (prefix + '-results.jsonl')
    meta_path = OUT / (prefix + '-metadata.json')
    summary_path = OUT / (prefix + '-summary.json')
    if any(p.exists() for p in (path, meta_path, summary_path)):
        raise FileExistsError('Use a fresh output directory for each evaluation')
    rows = EvalResults(suite['cases'] + suite['sessions'], __file__)
    rows.experiment['suite_sha256'] = metadata['suite_sha256']
    metadata['batch_id'] = rows.experiment['batch_id']
    write(meta_path, metadata)

    def evaluate(case, ctx=None, session_id=None, turn=None):
        sid = session_id or 'single-' + case['id']
        if ctx is not None:
            store.set(sid, adapted_context(ctx), user_id='eval-user')
        active.update(calls=[], boundary=None)
        row = {'id': case['id'], 'category': case['category'], 'query': case['query'], 'expected': case['expected'], 'expected_missing': case.get('missing', []), 'expected_statuses': case['expected_statuses'], 'policy': case['policy'], 'capability_gap': case.get('capability_gap', False), 'session_id': session_id, 'turn': turn, 'context': store.get(sid, user_id='eval-user') or {}}
        row['start_time'] = utc_now()
        begin = time.perf_counter()
        try:
            response = orch._orchestrate_task_query_with_agent_loop(case['query'], session_id=sid, user_id='eval-user')
            row['response'] = response.model_dump(mode='json')
            boundary = active['boundary']
            if not boundary:
                raise AssertionError('Project did not reach parser/planner boundary')
            row['result'] = {**boundary, 'view': view(response.intent, response.parsed), 'semantic_validation': response.semantic_validation, 'parser_source': response.parser_source}
        except Exception as exc:
            row['exception'] = type(exc).__name__ + ': ' + str(exc)
        row['seconds'] = time.perf_counter() - begin
        row['end_time'] = utc_now()
        row['calls'] = copy.deepcopy(active['calls'])
        row['context_after'] = store.get(sid, user_id='eval-user') or {}
        if row['calls']:
            last = row['calls'][-1]
            res = last.get('response', {})
            content = res.get('message', {}).get('content', '') if args.arm == 'qwen' else (res.get('choices') or [{}])[0].get('message', {}).get('content', '')
            finish = res.get('done_reason') if args.arm == 'qwen' else (res.get('choices') or [{}])[0].get('finish_reason')
            row['transport_failure'] = bool(last.get('error') or not content or finish == 'length')
        score(case, row)
        if row['calls']:
            data = row['calls'][-1].get('response', {})
            content = data.get('message', {}).get('content', '') if args.arm == 'qwen' else (data.get('choices') or [{}])[0].get('message', {}).get('content', '')
            try:
                row['raw_payload'] = json.loads(content)
            except (ValueError, TypeError):
                row['raw_payload'] = None
        from semantic_parser_eval_audit import audit as audit_wire_contract
        from app.services import semantic_task_parser
        audit_wire_contract(case, row, core, semantic_task_parser)
        rows.append(row)
        return row
    cases = copy.deepcopy(suite['cases'])
    random.Random(20261214).shuffle(cases)
    if args.pilot:
        cases = [c for c in cases if c['id'] in PILOT_IDS]
    with patch.object(httpx.Client, 'post', recording_post), path.open('x', encoding='utf-8') as stream:

        def persist(row):
            stream.write(json.dumps(row, ensure_ascii=False, default=str) + '\n')
            stream.flush()
            print(json.dumps({'arm': args.arm, 'done': len(rows), 'id': row['id'], 'passed': row['passed'], 'seconds': round(row['seconds'], 3), 'errors': row['errors'][:2]}, ensure_ascii=False), flush=True)
        for case in cases:
            persist(evaluate(case, case['context']))
        for sess in suite['sessions'][:1] if args.pilot else suite['sessions']:
            sid = sess['id']
            store.set(sid, adapted_context(sess['initial_context']), user_id='eval-user')
            for number, turn in enumerate(sess['turns'], 1):
                case = {**turn, 'id': f'{sid}-turn-{number}', 'category': 'multiturn'}
                persist(evaluate(case, session_id=sid, turn=number))
        old = []
        if not args.pilot:
            for original in old:
                case = {**original, 'id': 'old32-' + original['id'], 'category': 'old32', 'policy': 'exact', 'expected_statuses': ['needs_clarification'] if original['missing'] else ['ready']}
                persist(evaluate(case, original['context']))
    assert sources == {p: sha(REPO / p) for p in sources}, 'Project changed during evaluation'
    assert metadata['suite_sha256'] == sha(SUITE), 'Frozen suite changed'
    broad = [r for r in rows if r['category'] != 'old32']
    sessions = [{'id': s['id'], 'passed_turns': sum((r['passed'] for r in rows if r['session_id'] == s['id'])), 'all_passed': all((r['passed'] for r in rows if r['session_id'] == s['id']))} for s in suite['sessions'][:1] if args.pilot] if args.pilot else [{'id': s['id'], 'passed_turns': sum((r['passed'] for r in rows if r['session_id'] == s['id'])), 'all_passed': all((r['passed'] for r in rows if r['session_id'] == s['id']))} for s in suite['sessions']]
    summary = {'overall': stats(broad), 'independent': stats([r for r in broad if not r['session_id']]), 'multiturn': stats([r for r in broad if r['session_id']]), 'old32': stats([r for r in rows if r['category'] == 'old32']), 'categories': {c: stats([r for r in broad if r['category'] == c]) for c in sorted(set((r['category'] for r in broad)))}, 'sessions': sessions, 'models_returned': sorted(set((call.get('response', {}).get('model', '') for r in rows for call in r['calls']))), 'source_unchanged': True}
    # This completion record is written after closing the stream and restoring httpx.
    rows.finish()
    summary.update(experiment=rows.experiment, metadata_sha256=sha(meta_path), results_sha256=sha(path))
    write(summary_path, summary)
    print(json.dumps({'complete': args.arm, **summary}, ensure_ascii=False), flush=True)
if __name__ == '__main__':
    main()
