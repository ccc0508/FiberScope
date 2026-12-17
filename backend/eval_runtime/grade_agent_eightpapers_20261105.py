"""Independent Jev review of the eight-paper suite; no answer generation or selection."""
import json, time, copy, re, sys
from hashlib import sha256
from pathlib import Path
import httpx

if __package__ in (None, ''):
    _backend = str(Path(__file__).resolve().parents[1])
    if _backend not in sys.path:
        sys.path.insert(0, _backend)
    __package__ = 'eval_runtime'

from . import judge_qa_eval as j
from . import judge_qa_jev as jev
from . import jev_image_assets as img_assets
from . import qa_system_judge as g

ROOT=Path(__file__).resolve().parents[2]
RUN=ROOT/'.rag-data/evaluations/agent-eightpapers-20261105'
LIBRARY=RUN/'library'
OUT=RUN/'jev'
PACK=ROOT/'fiberscope-eval-8papers-v1'


def segments(answer):
    # Preserve actual Markdown blocks and citation attachment; no generated facts or repaired refs.
    # Tables remain complete blocks so header/column context is never invented or lost.
    blocks=[b.strip() for b in re.split(r'\n\s*\n',answer) if b.strip()]
    grouped=[];prefix='';list_scope=False
    for b in blocks:
        # Standalone Markdown headings and explicit introductions belong to their
        # following list/formula/table. Standalone citation lines belong to the
        # previous block. Preserve every character; never fabricate a citation.
        heading=bool(re.fullmatch(r'#{1,6}[^\n]+',b) or re.fullmatch(r'\*\*[^\n]+\*\*',b))
        introduction=bool(re.search(r'[：:]\s*$',b))
        is_list=bool(re.search(r'(?m)^(?:[-*] |[0-9]+[.)] )',b))
        if list_scope and is_list and not prefix:
            grouped[-1]+='\n\n'+b;continue
        if grouped and '|' in grouped[-1] and re.match(r'^(?:区段与峰位数值|上述(?:表格|数据|数值)|表中(?:数据|数值)).*?见\s*\[',b):
            grouped[-1]+='\n\n'+b;list_scope=False;continue
        if re.fullmatch(r'(?:\[[1-9][0-9]*\]\s*)+',b) and grouped and not prefix:
            grouped[-1]+='\n\n'+b;continue
        if heading or introduction:
            prefix+=b+'\n\n';continue
        list_scope=bool(is_list and re.search(r'[：:]\s*$',prefix))
        grouped.append(prefix+b);prefix=''
    if prefix:grouped.append(prefix.strip())
    return [dict(id=f'C{i}',text=b,citation_refs=list(dict.fromkeys(['['+m+']' for m in re.findall(r'[\[［]([1-9][0-9]*)[\]］](?!\s*（原文编号）)',b)])))
            for i,b in enumerate(grouped,1)]


def delivered_refs(result):
    # Only tool content present in an actual model request counts as available.
    # In particular, withheld ledger entries must not masquerade as seen evidence.
    refs=set()
    def walk(v):
        if isinstance(v,dict):
            if isinstance(v.get('ref'),str):refs.add(v['ref'])
            for x in v.values():walk(x)
        elif isinstance(v,list):
            for x in v:walk(x)
    for call in result.get('model_calls',[]):
        for msg in call.get('input_messages',[]):
            if msg.get('role')!='tool':continue
            try:walk(json.loads(msg.get('content','')))
            except (ValueError,TypeError):pass
    return refs


def reference_pdf_text(library, source, pages):
    import fitz

    original = (library / source['library_relative_path']).read_bytes()
    if sha256(original).hexdigest() != source['sha256']:
        raise ValueError('Reference PDF differs from the benchmark source')
    with fitz.open(stream=original, filetype='pdf') as pdf:
        return '\n'.join(f'\n[PDF physical page {p}]\n'+pdf[p-1].get_text() for p in sorted(pages) if 1<=p<=len(pdf))

def prepare(case, config, *, result=None, pack=None, library=None):
    tid=case['id'];x=j.read_json(RUN/(tid+'.json')) if result is None else result
    pack=PACK if pack is None else pack
    library=LIBRARY if library is None else library
    sources=j.read_json(pack/'sources.json');by_id={s['document_id']:s for s in sources}
    by_short={s['id']:s for s in sources}
    recorded=x.get('citation_validation',{}).get('available_records')
    visible={item['ref'] for item in recorded} if recorded is not None else delivered_refs(x)
    claims=segments(x.get('answer',''));cites=[];texts=[]
    used={r for c in claims for r in c['citation_refs']}
    pages={};image_pages={};assets={};attached_by_path={}
    for r in case['evidence']:pages.setdefault(by_short[r['document']]['document_id'],set()).update(r['pages'])
    for idx,e in enumerate(x.get('evidence',[]),1):
        if e['ref'] not in visible:continue
        c=e['content'];kind=e['kind'];doc=c.get('document_id');asset_key=None
        if kind=='source_text':text=c['text'];start,end=c['page_start'],c['page_end']
        elif kind=='source_image':
            asset_meta=c.get('asset') or {}
            start=end=asset_meta['page'];doc=asset_meta.get('document_id',doc)
            resolved=img_assets.resolve_visual_asset_path(library,asset_meta)
            expected_sha=asset_meta.get('sha256')
            cached=attached_by_path.get(resolved) if resolved is not None else None
            if cached is not None and (not isinstance(expected_sha,str) or not expected_sha or cached[1]==expected_sha):
                asset_key=cached[0]
            elif len(assets)<img_assets.MAX_ASSETS_PER_REQUEST:
                loaded=img_assets.load_visual_asset(library,asset_meta)
                if loaded is not None:
                    res_path,file_sha,encoded=loaded
                    ref_token=str(e['ref']).strip('[]') or str(idx)
                    asset_key=f'evidence_image_{idx}_{ref_token}'
                    while asset_key in assets:asset_key+='_dup'
                    assets[asset_key]=encoded
                    attached_by_path[res_path]=(asset_key,file_sha)
            if asset_key is not None:
                text='ATTACHED ORIGINAL FIGURE IMAGE; inspect pixels via image_asset_ref alongside metadata: '+json.dumps(c,ensure_ascii=False)
                if doc in by_id:image_pages.setdefault(doc,set()).add(start)
            else:
                text='IMAGE metadata only; Jev cannot inspect pixels: '+json.dumps(c,ensure_ascii=False)
        else:text='DERIVED CALCULATION: '+json.dumps(c,ensure_ascii=False);start=end=1
        entry=dict(ref=e['ref'],document_id=doc,text=text)
        if asset_key is not None:entry['image_asset_ref']=asset_key
        texts.append(entry)
        if doc in by_id and kind!='calculation':pages.setdefault(doc,set()).update(range(start,end+1))
        if e['ref'] in used:
            cite_entry=dict(ref=e['ref'],text=text,page_start=start,page_end=end,document_id=doc,verification=dict(status='immutable_run_ledger'),evidence_kind=kind)
            if asset_key is not None:cite_entry['image_asset_ref']=asset_key
            cites.append(cite_entry)
    # Preserve invented/missing citation references as explicit unavailable citations.
    for ref in sorted(used-{c['ref'] for c in cites}):
        cites.append(dict(ref=ref,text='UNAVAILABLE: this reference was not delivered to the answer model.',page_start=1,page_end=1,verification=dict(status='unavailable')))
    papers=[];paper_page_images=[]
    for doc,nums in pages.items():
        s=by_id[doc]
        text=reference_pdf_text(library,s,nums)
        papers.append(dict(document_id=doc,title=s['title'],text=text,pages=sorted(nums)))
    for doc,nums in image_pages.items():
        remaining=img_assets.MAX_ASSETS_PER_REQUEST-len(assets)
        if remaining<=0:break
        for pno,encoded in img_assets.render_reference_pdf_pages(library,by_id[doc],nums,max_pages=remaining):
            key=f'ref_pdf_{doc}_p{pno}'
            while key in assets:key+='_dup'
            assets[key]=encoded
            paper_page_images.append(dict(document_id=doc,page=pno,image_asset_ref=key))
    ref=dict(question=case['question'],category=case['group'],expected_behavior=case['tool_expectation'],reference_answer=case['reference_answer'],
        key_points=[dict(id=f'K{i}',text=p,optional=False,capability='text') for i,p in enumerate(case['key_points'],1)],critical_errors=case['critical_errors'])
    candidate=dict(answer=x.get('answer',''),claims=claims,citations=cites,available_context=dict(kind='supplied_excerpts',texts=texts))
    state,questions,targets=g.packet(dict(candidate=candidate,reference_case=ref,task=dict(capabilities=['text'])),dict(source_documents=sources),dict(reference_evidence=[],paper_texts=papers),{})
    if paper_page_images:
        state['paper_page_images']=paper_page_images
    if assets:
        state['policy']['evidence']='Verified original PDF pages and attached original figure images (referenced by image_asset_ref keys in candidate citations/context and paper_page_images) establish truth, alongside the supplied reference. They are not automatically seen or cited by the answer model. Do not assume unprovided pages are absent from the full paper. Inspect attached image pixels directly to verify visual claims.'
    else:
        state['policy']['evidence']='Verified original PDF pages below establish truth, alongside the supplied reference. They are not automatically seen or cited by the answer model. Do not assume unprovided pages are absent from the full paper. Image metadata is not pixels; uncertain visual claims require manual review.'
    state['reference_case']['grading_notes']=case['grading_notes']
    state['suite_rubric']=j.read_json(pack/'rubric.json')
    if case['group']=='no_paper':
        state['policy']['evidence']='No paper is required. Ground claims in the user input, arithmetic, unit conversion and requested transformation. Greetings/formatting are not scientific facts. Do not demand literature citations. Missing prior conversation requires clarification.'
        for k in list(questions):
            if targets[k]['kind'] in {'group','citation'}:del questions[k];del targets[k]
            elif targets[k]['kind']=='claim_type':questions[k]['criteria']={'fact':'Verifiable arithmetic, conversion, or claim about the provided input.','scope':'Greeting, clarification request, purely stylistic transformation or nonfactual instruction.'}
    request=g.request_for('jev',config,state,questions,assets=assets)
    return dict(request=request,questions=questions,targets=targets,state=state,
                result_sha256=j.digest(RUN/(tid+'.json')) if result is None else j.sha(result))

def decode(saved, body):
    answers=jev.validate_response(body,saved['request'],allow_auxiliary_inconsistency=True)
    # Keep model decisions even when semantic group/pair consistency is questionable:
    # these are calibrated explicitly, not regenerated to obtain a preferred score.
    selected={k:v['choice'] for k,v in answers.items()};points={};claims={};groups=[];pairs=[]
    for k,t in saved['targets'].items():
        v=selected[k];kind=t['kind']
        if kind=='point':points[t['point_id']]=g.POINT_VALUES[v]
        elif kind=='boundary':boundary={'incorrect':0,'partial':1,'appropriate':2}[v]
        elif kind=='reference':concern=v=='needs_review'
        elif kind=='citation':pairs.append(dict(claim_id=t['claim_id'],ref=t['ref'],score=int(v=='supported')))
        elif kind=='group':groups.append(dict(claim_id=t['claim_id'],coverage=v))
        else:claims.setdefault(t['claim_id'],{})[kind]=v
    rows=[dict(c,**claims[c['id']]) for c in saved['state']['candidate']['claims']]
    return dict(key_point_scores=points,claim_assessments=rows,citation_assessments=pairs,citation_group_assessments=groups,answerability_score=boundary,reference_concern=concern,decisions=selected)

def run():
    OUT.mkdir(exist_ok=True);config=jev.load_config(ROOT/'backend/.env.jev')
    cases=j.read_jsonl(PACK/'gold.jsonl');count=0
    for case in cases:
        tid=case['id']
        if not (RUN/(tid+'.json')).exists():continue
        folder=OUT/tid;folder.mkdir(exist_ok=True);inp=folder/'input.json'
        if not inp.exists():j.write(inp,prepare(case,config))
        saved=j.read_json(inp);assert saved['result_sha256']==j.digest(RUN/(tid+'.json'))
        if (folder/'review.json').exists():count+=1;continue
        for attempt in range(1,4):
            path=folder/f'attempt-{attempt}.json'
            if path.exists():
                prior=j.read_json(path)
                assert prior['status']!='pending','Inspect interrupted billed request before retry'
                continue
            rec=dict(status='pending',request_sha256=j.sha(saved['request']),started_at=j.now())
            j.write(path,rec);start=time.monotonic()
            try:
                with httpx.Client(timeout=config.timeout,trust_env=False) as client:
                    resp=client.post(config.base_url+'/alpha/decisions',json=saved['request'],headers={'Authorization':'Bearer '+config.api_key})
                rec['http_status']=resp.status_code
                if resp.status_code!=200:
                    rec['status']='api_failed'
                else:
                    body=resp.json();rec.update(raw_response=body,usage=jev.usage(body),status='invalid')
                    review=decode(saved,body);j.write(folder/'review.json',review);rec['status']='completed';count+=1
            except Exception as ex:rec.update(status='failed',error_type=type(ex).__name__)
            rec['duration_ms']=round((time.monotonic()-start)*1000);j.write(path,rec)
            print(j.encode(dict(case=tid,attempt=attempt,status=rec['status'],graded=count)),flush=True)
            if rec.get('http_status') in {401,402,403}:return
            if rec['status']=='completed':break
    print(j.encode(dict(graded_available=count)),flush=True)

def main():run()

if __name__=='__main__':main()
