import json, collections, sys
rows=[json.loads(l) for l in open(sys.argv[1],encoding='utf-8')]
n=len(rows); found=[r for r in rows if r['found']]
print("rows",n,"found",len(found),"not_found",n-len(found))
dup=len(rows)-len({r['catalog_id'] for r in rows}); print("dup catalog_id",dup)
g=collections.Counter(r['genre'][1] for r in found if r['genre'])
print("distinct genres",len(g)); 
for k,v in g.most_common(): print(f"  {v:7d} {v/len(found)*100:5.1f}%  {k}")
sub=[r for r in found if r['sub_genre']]
print("with sub",len(sub),f"{len(sub)/len(found)*100:.1f}%")
sg=collections.Counter((r['genre'][1],r['sub_genre'][1] if isinstance(r['sub_genre'],list) else str(r['sub_genre'])) for r in sub)
bygen=collections.Counter(r['genre'][1] for r in sub)
print("sub rate by genre (genres with any sub):")
for k,v in bygen.most_common(): print(f"  {k}: {v}/{g[k]} = {v/g[k]*100:.0f}%")
print("distinct subs",len(sg))
for k,v in sg.most_common(15): print("  ",v,k)
# stored vs current
st=collections.Counter(); trans=collections.Counter(); nostore=0; multi=0
for r in found:
    s=r['stored'] or []
    cur=r['genre'][1] if r['genre'] else None
    if not s: nostore+=1; continue
    if len(s)>1: multi+=1
    if cur in s: st['match']+=1
    else:
        st['differs']+=1; trans[(s[0],cur)]+=1
print("stored empty",nostore,"multi",multi,dict(st))
print("top transitions stored -> current:")
for (a,b),v in trans.most_common(30): print(f"  {v:6d}  {a} -> {b}")
# differs by id decile
buckets=collections.defaultdict(lambda:[0,0])
for r in found:
    s=r['stored'] or []
    if not s: continue
    b=r['catalog_id']//150000
    buckets[b][0]+=1; buckets[b][1]+= (r['genre'][1] not in s)
print("differs by catalog_id band (150k):")
for b in sorted(buckets): t,d=buckets[b]; print(f"  {b*150}k-{(b+1)*150}k: {d}/{t} = {d/t*100:.2f}%")
# stored values not Beatport genres
bpnames=set(g)
nonbp=collections.Counter(x for r in found for x in (r['stored'] or []) if x not in bpnames)
print("stored values not in current BP genre names:",sum(nonbp.values()))
for k,v in nonbp.most_common(15): print("  ",v,k)
