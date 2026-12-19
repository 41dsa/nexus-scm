"""Nexus SCM 按任务取用设计资料。仅用 Python 3 标准库，只读本地文件。"""
from pathlib import Path
import re,json,argparse
here=Path(__file__).resolve().parent
root=here.parent
def read(n):
    return (here/n if (here/n).exists() else root/n).read_text(encoding='utf8')
blocks={b.split()[0]:'## '+b.strip() for b in read('开发索引.md').split('\n## ')[1:]}
pages={k:v for k,v in blocks.items() if k.startswith('FR-')}
def extract(keys,light=False):
    use=[]
    for x in keys:
        if x.isdigit(): x='FR-%02d'%int(x)
        if x in blocks: chosen=[x]
        else: chosen=[k for k,v in pages.items() if x in v.splitlines()[0] or x in v.splitlines()[2].split()[1] or x.startswith('SCM-FR-') and x in v]
        if not chosen: raise ValueError('未找到页面或条目 '+x)
        for k in chosen:
            use.append(k)
            if k in pages and not light:
                use.extend(x for x in pages[k].split('- 关联 ')[-1].split() if not x.startswith('BP-'))
    return '\n\n'.join(blocks[k] for k in dict.fromkeys(use))
def api_slice(path):
    spec=json.loads(read('Nexus-OpenAPI.json'))
    result={'servers':spec['servers'],'path':path,'operations':spec['paths'][path]}
    refs={}
    def visit(x):
        if isinstance(x,list):
            for y in x:visit(y)
        if isinstance(x,dict):
            if '$ref' in x and x['$ref'] not in refs:
                y=spec
                for part in x['$ref'][2:].split('/'):y=y[part]
                refs[x['$ref']]=y
                visit(y)
            for v in x.values():visit(v)
    visit(result)
    result['reference_dictionary']=refs
    return json.dumps(result,ensure_ascii=False,separators=(',',':'))
def sql_slice(t):
    sql=read('Nexus-SCM.sql')
    if t not in re.findall(r'CREATE TABLE ([\w.]+) ',sql):raise ValueError(t)
    base=re.search(r'CREATE TABLE '+re.escape(t)+r' \(.*?\n\);',sql,re.S).group()
    items=[l for l in sql.splitlines() if l.startswith(('CREATE INDEX','CREATE UNIQUE INDEX','ALTER TABLE','CREATE TRIGGER','CREATE POLICY')) and ' '+t+' ' in l]
    for f in sorted(set(re.findall(r'EXECUTE FUNCTION ([\w.]+)\(', ' '.join(items)))):
        items.append(re.search(r'CREATE FUNCTION '+re.escape(f)+r'\(\).*?\$\$;',sql,re.S).group())
    return '-- 仅供阅读，非独立迁移\n'+'\n'.join([base]+items)
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('keys',nargs='*',help='页号、模块名、功能或规则编号')
    p.add_argument('--light',action='store_true',help='仅定位，不展开规则和验收')
    p.add_argument('--api',action='append',default=[],help='单条接口路径，省略 /api')
    p.add_argument('--table',action='append',default=[],help='模块.表名')
    p.add_argument('--list',action='store_true',help='全部可用条目')
    a=p.parse_args()
    if a.list:print('\n'.join(v.splitlines()[0] for v in blocks.values()))
    if not any([a.keys,a.list,a.api,a.table]):p.print_help()
    try:
        if a.keys:print(extract(a.keys,a.light))
        for x in a.api:print(api_slice(x))
        for x in a.table:print(sql_slice(x))
    except (ValueError,KeyError,OSError) as e:p.error(str(e))
