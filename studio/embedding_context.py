"""Opt-in local embedding reranker for the already bounded lexical context.
No external service, install, arbitrary model or persistent vector store.
Runs through the same GPU worker as the Qwen roles.
"""
import http.client
import json
import math
from . import context_mode,qwen

MODEL='embeddinggemma:latest'


def _embed(payload):
    c=http.client.HTTPConnection('127.0.0.1',11434,timeout=90)
    try:
        c.request('POST','/api/embed',json.dumps(payload,ensure_ascii=False).encode(),{'Content-Type':'application/json'})
        r=c.getresponse();raw=r.read(2_000_001)
        if r.status!=200 or len(raw)>2_000_000:raise ValueError('Local embedding failed.')
        result=json.loads(raw)
        if not isinstance(result,dict):raise ValueError('Invalid embedding response.')
        return result
    except (OSError,http.client.HTTPException,ValueError) as exc:
        raise ValueError('Локальная embeddinggemma недоступна или вернула ошибку.') from None
    finally:c.close()


def available():
    try:
        rows=qwen._ollama('tags').get('models',[])
        return isinstance(rows,list) and any(isinstance(r,dict) and r.get('name')==MODEL and not r.get('remote_host') and not r.get('remote_model') and isinstance(r.get('details'),dict) and r['details'].get('format')=='gguf' for r in rows)
    except (ValueError,OSError):return False


def _rank(reply,count):
    vectors=reply.get('embeddings')
    if reply.get('model',MODEL)!=MODEL or not isinstance(vectors,list) or len(vectors)!=count+1:raise ValueError('Invalid local vectors.')
    if not vectors or not isinstance(vectors[0],list) or not 1<=len(vectors[0])<=4096:raise ValueError('Invalid dimension.')
    dim=len(vectors[0]);unit=[]
    for vector in vectors:
        if not isinstance(vector,list) or len(vector)!=dim or not all(type(x) in (float,int) and math.isfinite(x) and abs(x)<=1e6 for x in vector):raise ValueError('Invalid vector.')
        norm=math.sqrt(sum(x*x for x in vector))
        if not math.isfinite(norm) or norm<=0:raise ValueError('Invalid vector norm.')
        unit.append([x/norm for x in vector])
    scores=[{'id':i,'score':round(max(-1,min(1,sum(a*b for a,b in zip(unit[0],v)))),6)} for i,v in enumerate(unit[1:],1)]
    return sorted(scores,key=lambda x:(-x['score'],x['id']))


def rerank(root,query,model=MODEL):
    if model!=MODEL:raise ValueError('Only installed local embeddinggemma is allowed.')
    pack=context_mode.build_context(root,query,max_chars=6000,limit=8)
    if not context_mode.verify_context(root,pack):raise ValueError('Context changed.')
    base={'mode':'lexical_then_embedding','model':MODEL,'context':pack,'ranking':[],'input_tokens':0,'output_tokens':0}
    if not pack['sources']:return base
    if not qwen._busy.acquire(blocking=False):raise ValueError('Local GPU is busy.')
    try:
        if not available():raise ValueError('Install local embeddinggemma before selecting this route.')
        info=qwen._ollama('show',{'model':MODEL})
        if not isinstance(info,dict) or info.get('remote_host') or info.get('remote_model') or not isinstance(info.get('capabilities'),list) or 'embedding' not in info['capabilities']:raise ValueError('Local embedding model unavailable.')
        # Only the existing safe bounded source pack; no automatic cloud or full-repo embedding.
        reply=_embed({'model':MODEL,'input':[query]+[s['text'] for s in pack['sources']],'truncate':False})
        ranking=_rank(reply,len(pack['sources']))
        tokens=reply.get('prompt_eval_count');tokens=tokens if type(tokens) is int and 0<=tokens<=2**31-1 else None
        if not context_mode.verify_context(root,pack):raise ValueError('Context changed.')
        return base|{'ranking':ranking,'input_tokens':tokens}
    finally:qwen._busy.release()


def verify_rerank(root,result):
    try:
        if not isinstance(result,dict) or set(result)!={'mode','model','context','ranking','input_tokens','output_tokens'} or result.get('mode')!='lexical_then_embedding' or result.get('model')!=MODEL:return False
        pack=result['context'];rank=result['ranking']
        if not context_mode.verify_context(root,pack) or not isinstance(rank,list) or len(rank)!=len(pack['sources']):return False
        if any(not isinstance(r,dict) or set(r)!={'id','score'} or type(r['id']) is not int or type(r['score']) not in (int,float) or not math.isfinite(r['score']) or not -1<=r['score']<=1 for r in rank):return False
        return set(r['id'] for r in rank)==set(s['id'] for s in pack['sources']) and rank==sorted(rank,key=lambda x:(-x['score'],x['id']))
    except (ValueError,TypeError,KeyError,OSError):return False
