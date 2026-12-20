"""Post-run diagnosis only. No extra retrieval; preserve the original E1 predictions."""
import json, hashlib, sys, re
from pathlib import Path
from types import SimpleNamespace
from dataclasses import dataclass
import evidence as ev
root=Path(__file__).resolve().parent
out=root/'results'
read=lambda p:json.loads(p.read_text('utf8'))
catalog={x['id']:x['content'] for x in read(out/'numeric-documents.json')}
old=ev.N
arabic=r'\d+(?:\.\d+)?'
zh=r'[零〇一二两三四五六七八九十百千万]+'
revised=rf'(?:{arabic}|{zh}(?:点[零〇一二两三四五六七八九]+)?|半)'
def probe_number():
    return {t:ev.sufficient('片段: '+t,'最多取几个？',['count'])[0] for t in [
       '保留 Top-K 备选地点','默认取 5 个','最大取三十个','默认值为一点五','保留 Top-K 备选地点，请确认']}
result={}
for label,token in [('original',old),('numeral_fix',revised)]:
    ev.N=token
    saved={}
    for suite in ('original','numeric'):
        cases=read(out/(suite+'-cases.json'))
        actual={r['id']:r for r in cases if r['mode']=='E1'}
        rows={}
        for r in cases:
            if r['mode']!='E' or not r['payload'].get('query'):continue
            original=r['payload']['query']
            def snippets(keys):
                return [SimpleNamespace(metadata={'chunk_id':h},content=catalog[h]) for h in keys]
            hits,kinds,removed=ev.gate(original,snippets([x['chunk'] for x in r['returned']]))
            k=r['id']
            keys=[h.metadata['chunk_id'] for h in hits]
            if label=='original':
                assert keys==[h['chunk'] for h in actual[k]['returned']] and actual[k]['removed']==removed
            oracle=None
            if r['expected']:
                oracle=bool(ev.gate(original,snippets(r['evidence']))[0])
            rows[k]=dict(returned=keys,needs=kinds,oracle=oracle,removed=removed)
        saved[suite]=rows
    result[label]=dict(bench=saved,regression=probe_number(),pattern=token)
ev.N=old
diff={}
for suite,rows in result['original']['bench'].items():
    revised=result['numeral_fix']['bench'][suite]
    diff[suite]=[k for k in rows if rows[k]['returned']!=revised[k]['returned']]
result['changed']=diff
assert result['original']['regression']['保留 Top-K 备选地点']
assert not result['numeral_fix']['regression']['保留 Top-K 备选地点']
assert result['numeral_fix']['regression']['默认取 5 个'] and result['numeral_fix']['regression']['最大取三十个']
(out/'postcheck.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
print('Controlled replay and direct-gold checks',diff)
for key in ('original','numeric'):
    rows=result['original']['bench'][key]
    print(key,'target with active test',sum(bool(x['needs']) for x in rows.values() if x['oracle'] is not None),'direct-gold drops',[k for k,x in rows.items() if x['oracle'] is False])
