import json,collections,csv,sys
G={}
for l in open('reread.ndjson',encoding='utf-8'):
    r=json.loads(l)
    if r['found'] and r['genre']: G[r['catalog_id']]=r['genre'][1]
FAM={
 'House':['House','Deep House','Tech House','Afro House','Organic House','Jackin House','Funky House','Bass House','Progressive House','Melodic House & Techno','Indie Tech','Minimal / Deep Tech','Nu Disco / Disco','Indie Dance','Latin Electronic','Amapiano'],
 'Techno':['Techno (Peak Time / Driving)','Techno (Raw / Deep / Hypnotic)','Hard Techno','Electro (Classic / Detroit / Modern)'],
 'Trance':['Trance (Main Floor)','Trance (Raw / Deep / Hypnotic)','Psy-Trance'],
 'Bass':['Drum & Bass','Dubstep','140 / Deep Dubstep / Grime','Breaks / Breakbeat / UK Bass','UK Garage / Bassline','Bass / Club','Trap / Future Bass'],
 'Hard':['Hard Dance / Hardcore / Neo Rave'],
 'Mainstage/Pop':['Mainstage','Dance / Pop','Pop'],
 'Chill':['Electronica','Ambient / Experimental','Downtempo'],
 'Open':['Hip-Hop','R&B','Rock','Latin','Caribbean','African','Brazilian Funk','Country'],
 'Tools':['DJ Tools / Acapellas','DJ Edits'],
}
F={g:f for f,gs in FAM.items() for g in gs}
nb=collections.defaultdict(list)
for row in csv.reader(open(sys.argv[1])):
    if len(row)!=3 or not row[0].isdigit(): continue
    q,c,d=int(row[0]),int(row[1]),float(row[2])
    if c!=q: nb[q].append((c,d))
print("queries",len(nb))
def run(k,mind=0.0,weighted=False):
    res=[]
    for q,ns in nb.items():
        lab=[(G[c],d) for c,d in ns if c in G and d>=mind][:k]
        if not lab: res.append((q,None,0,0)); continue
        v=collections.Counter()
        for g,d in lab: v[g]+= (1-d) if weighted else 1
        g,s=v.most_common(1)[0]; res.append((q,g,s/sum(v.values()),len(lab)))
    return res
def report(name,res):
    ok=sum(1 for q,g,c,n in res if g==G[q]); fo=sum(1 for q,g,c,n in res if g and F[g]==F[G[q]])
    print(f"{name}: genre {ok/len(res)*100:.1f}%  famille {fo/len(res)*100:.1f}%")
    return res
labcov=[sum(1 for c,d in ns if c in G)/len(ns) for ns in nb.values()]
print(f"part des voisins avec genre Beatport: {sum(labcov)/len(labcov)*100:.0f}%")
near=sum(1 for ns in nb.values() for c,d in ns[:1] if d<0.01); print("1er voisin quasi identique (d<0.01):",near)
for k in (1,5,10,20,50): report(f"k={k}",run(k))
report("k=20 pondéré",run(20,weighted=True))
best=report("k=20 sans quasi-doublons (d>=0.01)",run(20,0.01))
print("\nprécision vs couverture (k=20, sans quasi-doublons), seuil = part du vote:")
for t in (0,0.3,0.4,0.5,0.6,0.7,0.8,0.9):
    s=[x for x in best if x[1] and x[2]>=t]
    if s: print(f"  vote>={t:.1f}: couverture {len(s)/len(best)*100:5.1f}%  genre juste {sum(1 for q,g,c,n in s if g==G[q])/len(s)*100:5.1f}%  famille {sum(1 for q,g,c,n in s if F[g]==F[G[q]])/len(s)*100:5.1f}%")
print("\npar genre (k=20 sans quasi-doublons):")
pg=collections.defaultdict(lambda:[0,0]); conf=collections.defaultdict(collections.Counter)
for q,g,c,n in best:
    t=G[q]; pg[t][0]+=1; pg[t][1]+=(g==t)
    if g!=t: conf[t][g]+=1
for t,(n,o) in sorted(pg.items(),key=lambda x:-x[1][1]/x[1][0]):
    top=", ".join(f"{k} {v}" for k,v in conf[t].most_common(2))
    print(f"  {o/n*100:5.1f}%  {t:38s} confondu avec: {top}")
freq=collections.Counter(G.values()); tot=sum(freq.values())
w=sum(freq[t]/tot*o/n for t,(n,o) in pg.items())
pf=collections.defaultdict(lambda:[0,0])
for q,g,c,n in best: pf[G[q]][0]+=1; pf[G[q]][1]+=(g is not None and F[g]==F[G[q]])
wf=sum(freq[t]/tot*o/n for t,(n,o) in pf.items())
print(f"\nestimation pondérée par la vraie répartition des genres: genre {w*100:.1f}%  famille {wf*100:.1f}%")
