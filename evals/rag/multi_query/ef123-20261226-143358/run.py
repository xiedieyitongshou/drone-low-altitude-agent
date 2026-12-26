import json,sys,os,time,random,hashlib,re,difflib
from pathlib import Path
from regression import setup,describe,digest
from app.services import rag_e1_plus as ep,rag_bge,embedding_knowledge_store as emb,advice_retriever as retr
from app.services.knowledge_reranker import INDEX_LABELS,is_llm_enabled
import torch
torch.set_num_threads(2)
torch.set_num_interop_threads(1)
clock=time.perf_counter
suite=sys.argv[1]
assert Path.cwd()==Path('/tmp') and not is_llm_enabled() and ep.enabled()
meta,cases,old,req,snap=setup(suite)
qpath=Path('/exp/questions.json')
assert digest(qpath)=='26c935bcd8dc1eee7ec0e0bc8e2ca79daa3cbacb698ec92fc412fbd07bf38210'
questions=json.loads(qpath.read_bytes())
flat=sum(questions.values(),[])
assert len(questions)==17 and len(set(flat))==85 and all(len(a)==5 for a in questions.values())
def norm(s):return re.sub(r'[^\w]','',s).lower()
near=max((difflib.SequenceMatcher(None,norm(x),norm(y["payload"].get("query") or "")).ratio(),x,y['id']) for x in flat for y in cases)
assert near[0]<1
for folder,key in [('embedding','files'),('reranker','reranker_files')]:
 for name,value in meta[key].items():assert digest(Path('/models')/folder/name)==value
chunks=[emb.IndexedKnowledgeChunk(**x) for x in json.loads((snap.directory/'embedding_documents.json').read_bytes())]
assert set(questions)<=set(c.id for c in chunks)
t=clock()
model=rag_bge.models()
vec=model.documents(snap.directory,chunks)
loadtime=clock()-t
t=clock()
expanded=model._encode(flat)
index_ms=1000*(clock()-t)
extras={k:list(zip(v,expanded[5*i:5*i+5])) for i,(k,v) in enumerate(questions.items())}
byvec={id(v):c.id for v,c in zip(vec,chunks)}
bybody={INDEX_LABELS.sub('',c.content).strip():c.id for c in chunks}
assert len(bybody)==len(chunks)
cos=emb.cosine_similarity
orig_norm=ep.normalize
rank=model.rerank
embed=model.embed_texts
def record_query(texts):
 result=embed(texts)
 if not original:original.append(result[0])
 return result
modes=['F','F1','F2','F3']
bands={'F2':(.45,.55),'F3':(.40,.60)}
def calculate(data,single):
 if not data:return []
 if single:return [rank([pair])[0] for pair in data]
 return rank(data)
def assisted(pairs):
 keys=[bybody[t] for q,t in pairs]
 aux={i:(q,max((cos(original[0],w),s) for s,w in extras[k])[1]) for i,((q,t),k) in enumerate(zip(pairs,keys)) if k in extras}
 singles=mode=='F1'
 b=calculate(pairs,singles)
 a=dict(zip(aux,calculate(list(aux.values()),singles)))
 scores=[]
 for i,k in enumerate(keys):
  h=aux[i][1] if i in aux else None
  raw=(b[i]+a[i])/2 if h else b[i]
  final=raw
  redo=mode in bands and bands[mode][0]<=raw<=bands[mode][1]
  if redo:
   final=rank([pairs[i]])[0]
   if h:final=(final+rank([aux[i]])[0])/2
  trace[k]=dict(base=b[i],question=a.get(i),hit=h,raw=raw,score=final,redo=redo)
  scores.append(final)
 calls.append(dict(keys=keys,q=pairs[0][0]))
 return scores
hybrid=rag_bge.HybridKnowledgeRetriever
retrieve=hybrid.retrieve
def tracked(self,*args,**kwargs):
 result=retrieve(self,*args,**kwargs)
 candidates.append([s.metadata['chunk_id'] for s in result])
 return result
hybrid.retrieve=tracked
def one(g,c):
 global candidates,mode,calls
 mode=g;calls=[]
 candidates=[]
 global original,hits,trace
 original=[];hits={};trace={}
 key=c['id']
 ep.normalize=orig_norm
 emb.cosine_similarity=cos
 model.rerank=assisted
 model.embed_texts=record_query
 t=clock()
 r=retr.retrieve_knowledge_by_request(req[key])
 ms=(clock()-t)*1000
 m=r.retrieval_metadata
 assert r.retrieval_status in ('success','rewritten_success','fallback'),(key,m)
 assert m['retriever']=='hybrid' and m['pipeline']=='e1_plus' and m['index_version']==snap.version
 ids=[s.metadata['chunk_id'] for s in r.snippets]
 assert len(ids)==len(set(ids))
 assert all(a['llm_review_status'] in ('disabled','not_needed') for a in m['attempts'])
 assert not hits
 return dict(id=key,mode=g,candidates=candidates,suite=suite,query=c['payload'].get('query'),expected=c['expected'],gold=c.get('evidence',[]),returned=ids,status=r.retrieval_status,ms=round(ms,4),reason=m.get('reason_code'),calls=calls,trace=trace,route=[x.metadata.get('relevance_method') for x in r.snippets])
print(suite,len(cases),near,'model+docs',loadtime,'expansion ms',index_ms,flush=True)
for g in modes:
 for key in (['NA4','SZ1'] if suite=='original' else ['NP01','NN02']):
  one(g,next(c for c in cases if c['id']==key))
out=Path('/out')
(out/(suite+'-meta.json')).write_text(json.dumps(dict(near=near,model_and_docs_s=loadtime,expansion_ms=index_ms,version=meta['source_version'],docs=meta['documents'],chunks=len(chunks),vectors=len(vec)+len(expanded),cases=meta['cases_sha256']),ensure_ascii=False))
order=cases.copy()
random.Random(2612).shuffle(order)
with (out/(suite+'.jsonl')).open('x') as f:
 for i,c in enumerate(order):
  for j in ([0,1,3,2],[1,2,0,3],[2,3,1,0],[3,0,2,1])[i%4]:
   row=one(modes[j],c)
   print(json.dumps(row,ensure_ascii=False),file=f,flush=True)
  if (i+1)%10==0:print(suite,i+1,flush=True)
print('DONE',suite,flush=True)
