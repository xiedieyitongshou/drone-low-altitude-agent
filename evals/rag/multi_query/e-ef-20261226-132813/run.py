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
def multi(q,v):
 k=byvec[id(v)]
 base=cos(q,v)
 if k not in extras:return base
 score,hit=max((cos(q,w),s) for s,w in extras[k])
 hits.setdefault(k,[]).append([round(base,6),round(score,6),hit])
 return max(base,score)
def assisted(pairs):
 base=rank(pairs)
 aux=[]
 for i,(query,text) in enumerate(pairs):
  k=bybody[text]
  if k in extras:
   hit=hits[k][0][2] if k in hits else max((cos(original[0],w),s) for s,w in extras[k])[1]
   aux.append((i,query,hit,k))
 if aux:
  scores=rank([(q,h) for _,q,h,_ in aux])
  for (i,q,h,k),s in zip(aux,scores):
   trace[k]=[base[i],s,h]
   base[i]=(base[i]+s)/2
 return base
hybrid=rag_bge.HybridKnowledgeRetriever
retrieve=hybrid.retrieve
def tracked(self,*args,**kwargs):
 result=retrieve(self,*args,**kwargs)
 candidates.append([s.metadata['chunk_id'] for s in result])
 return result
hybrid.retrieve=tracked
def one(g,c):
 global candidates
 candidates=[]
 global original,hits,trace
 original=[];hits={};trace={}
 key=c['id']
 ep.normalize=orig_norm
 emb.cosine_similarity=cos if g=='F' else multi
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
 assert g=='E' or not hits
 return dict(id=key,mode=g,candidates=candidates,suite=suite,query=c['payload'].get('query'),expected=c['expected'],gold=c.get('evidence',[]),returned=ids,status=r.retrieval_status,ms=round(ms,4),reason=m.get('reason_code'),hits=hits,aux=trace,route=[x.metadata.get('relevance_method') for x in r.snippets])
print(suite,len(cases),near,'model+docs',loadtime,'expansion ms',index_ms,flush=True)
for g in 'EF':
 for key in (['P01','SZ1'] if suite=='original' else ['NP01','NN02']):
  one(g,next(c for c in cases if c['id']==key))
out=Path('/out')
(out/(suite+'-meta.json')).write_text(json.dumps(dict(near=near,model_and_docs_s=loadtime,expansion_ms=index_ms,version=meta['source_version'],docs=meta['documents'],chunks=len(chunks),vectors=len(vec)+len(expanded),cases=meta['cases_sha256']),ensure_ascii=False))
order=cases.copy()
random.Random(2612).shuffle(order)
with (out/(suite+'.jsonl')).open('x') as f:
 for turn in range(2):
  for i,c in enumerate(order):
   for g in ('EF','FE')[(i+turn)%2]:
    row=one(g,c)
    row['turn']=turn+1
    print(json.dumps(row,ensure_ascii=False),file=f,flush=True)
   if (i+1)%20==0:print(suite,turn+1,i+1,flush=True)
print('DONE',suite,flush=True)
