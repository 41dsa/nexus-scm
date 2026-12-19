"""从 docs/PLAN.md 获取可执行任务和关联需求。Python 3.9+，仅标准库。"""
import argparse,json,re,sys
from pathlib import Path
home=Path(__file__).resolve().parent
docs=home/'docs'
sys.path.insert(0,str(docs/'AI开发'))
sys.dont_write_bytecode=True
from extract import blocks,pages,extract
tasks={}
for row in (docs/'PLAN.md').read_text(encoding='utf8').splitlines():
    if not row.startswith('- ['):continue
    m=re.fullmatch(r'- \[([ xX])\] \*\*([A-Z]\d\d)\*\* (.+)',row)
    if not m:raise ValueError(row)
    mark,k,rest=m.groups()
    if k in tasks:raise ValueError(k)
    title,dep,keys,goal=rest.split(' | ')
    tasks[k]=(mark!=' ',title,dep.split(),keys.split(),goal)
def deps(k):
    for x in tasks[k][2]:
        if x.startswith('ALL-'):
            yield from (y for y in tasks if y.startswith(x[4:]))
        elif x!='-':yield x
def pending(k):return [x for x in deps(k) if not tasks[x][0]]
def check():
    if not __debug__:raise RuntimeError('请关闭 Python 优化模式后执行结构检查')
    visited=set()
    def walk(k,chain):
        if k in chain:raise ValueError('依赖环 '+str(chain+[k]))
        if k in visited:return
        for dep in deps(k):walk(dep,chain+[k])
        if tasks[k][0] and pending(k):raise ValueError('前置未完成 '+k)
        visited.add(k)
    walk('R03',[])
    assert visited==set(tasks) and len(tasks)==94,set(tasks)-visited
    spec=json.loads((docs/'Nexus-OpenAPI.json').read_text(encoding='utf8'))
    db=(docs/'Nexus-SCM.sql').read_text(encoding='utf8')
    names=re.search(r"const pages='([^']+)'",(docs/'Nexus-SCM.html').read_text(encoding='utf8'))[1].split()
    assert len(names)==len(pages)==63
    keys={x for item in tasks.values() for x in item[3]}
    assert keys<=blocks.keys() and pages.keys()<=keys
    for prefix,n in [('SCM-AT-',30),('BP-',13),('NFR-',6)]:
        assert len([x for x in keys if x.startswith(prefix)])==n,prefix
    seen=set();ops=set();tables=set();reqs=set();tests=set()
    for k,v in pages.items():
        n=int(k[-2:]);assert names[n-1]==v.splitlines()[0].split(' / ')[-1]
        assert k in tasks['P'+k[-2:]][3] and '#p'+str(n-1) in v
        assert all(x in blocks for x in v.split('- 关联 ')[-1].split())
        seen.update(re.findall(r'SCM-FR-[A-Z]+-\d+',v))
        for verb,path in re.findall(r'(GET|POST) (/[^\s]+)',v):assert verb.lower() in spec['paths'][path]
    for methods in spec['paths'].values():
        for op in methods.values():
            assert op['operationId'] not in ops
            ops.add(op['operationId']);tables.update(op['x-tables']);reqs.update(op['x-requirements']);tests.update(op['x-tests'])
    assert len(ops)==201 and seen==reqs and len(seen)==345
    assert {x.replace('-FR-','-TC-') for x in seen}==tests
    assert tables==set(re.findall(r'CREATE TABLE ([\w.]+)',db)) and len(tables)==88
    assert len(set(re.findall('SCM-NFR-[0-9]{3}',extract(['NFR-%02d'%i for i in range(1,7)]))))==40
    print('结构核对通过。94 项任务，63 页，345 功能与测试，201 操作，88 表，30 场景，40 质量条件。')
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('key',nargs='?',choices=tasks)
    p.add_argument('--check',action='store_true')
    p.add_argument('--next',action='store_true')
    args=p.parse_args()
    if args.check:check()
    if args.next or not (args.key or args.check):
        print('当前可开始',[(k,t[1]) for k,t in tasks.items() if not t[0] and not pending(k)])
    if args.key:
        k=args.key
        done,title,dep,keys,goal=tasks[k]
        print(k,title,'已完成' if done else '未完成','待完成前置',pending(k))
        print(goal)
        if k.startswith('P'):print('每项 SCM-FR 对应同后缀 SCM-TC，含正常、异常和跨页测试。按 docs/DESIGN_SYSTEM.md 验收界面。')
        print(extract(keys))
