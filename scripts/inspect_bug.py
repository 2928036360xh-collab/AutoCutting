import json, sys
d=json.load(open(sys.argv[1]))
c=d['case']
print('query:',c.get('query'),'topology:',c.get('topology'),'seed_size:',c.get('seed_size'),'blocks:',c.get('blocks'),'strategy:',c.get('strategy'))
print('inline_triage:',d.get('inline_triage'))
print('cypher:',d['reproduction'].get('cypher'))
for x in d['differential']:
    print('a=',x['backend_a'],'b=',x['backend_b'],'only_a=',len(x['only_in_a']),'only_b=',len(x['only_in_b']))
    print(' a sample:',x['only_in_a'][:5])
    print(' b sample:',x['only_in_b'][:5])
print('per_backend rows:',{k:(len(v) if isinstance(v,list) else v) for k,v in d['per_backend'].items()})
