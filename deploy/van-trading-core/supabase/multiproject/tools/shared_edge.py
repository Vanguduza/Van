#!/usr/bin/env python3
"""Staged ONE-runtime Edge Functions registry/gateway compiler; never deploys.

Runtime source must be pre-bundled/self-contained. New deployments are immutable
and worker identity includes code, secret, authority and permission digests.
The private registry contains actual project credentials; never publish it.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import pathlib
import re
import secrets
from urllib.parse import urlsplit
import bootstrap as b
import shared_storage as st
import recovery

VERSION='1.76.2'
SOURCE_COMMIT='db47af5264be7a6e649d9488cc4f3f0da16ff875'
AMD64_IMAGE_DIGEST='sha256:b331c6422f4f4bebd6052357da5f3c87610128c8cb530390ca024eb68cf4bf2e'
KIND='DIAL_SHARED_EDGE_PRIVATE_REGISTRY_V1'
MAX_REGISTRY_BYTES=16*1024*1024
# The private source envelope can include JSON escape overhead and descriptors.
# Keep this bound local to Edge; do not expand recovery/credential reader limits.
MAX_EDGE_PRIVATE_INPUT_BYTES=32*1024*1024
NAME=re.compile(r'^[a-z][a-z0-9-]{1,47}$')
ENV=re.compile(r'^[A-Z][A-Z0-9_]{0,63}$')
FUNCTION_FIELDS={'name','source','auth','env','net_allow','memory_mb','timeout_ms','cpu_ms','allow_service_role'}
CALLBACK_FIELDS={'methods','handler_source_sha256','contract_id','required_env'}
RESERVED={'SUPABASE_URL','SUPABASE_PUBLIC_URL','SUPABASE_ANON_KEY','SUPABASE_SERVICE_ROLE_KEY','DIAL_PROJECT_ID'}


def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False)


def load_edge_private_json(path: pathlib.Path):
    """Read a bounded UTF-8 Edge source envelope via the private file boundary."""
    with recovery.private_directory(path.parent) as directory:
        fd=recovery.open_private_file(directory,path.name)
        try:
            before=os.fstat(fd)
            if not 0<before.st_size<=MAX_EDGE_PRIVATE_INPUT_BYTES:
                raise ValueError('EDGE_PRIVATE_INPUT_SIZE_INVALID')
            raw=bytearray()
            while True:
                chunk=os.read(fd,min(1024*1024,MAX_EDGE_PRIVATE_INPUT_BYTES+1-len(raw)))
                if not chunk:break
                raw.extend(chunk)
                if len(raw)>MAX_EDGE_PRIVATE_INPUT_BYTES:
                    raise ValueError('EDGE_PRIVATE_INPUT_TOO_LARGE')
            after=os.fstat(fd)
            if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(
                after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns) or len(raw)!=before.st_size:
                raise ValueError('EDGE_PRIVATE_INPUT_CHANGED_DURING_READ')
            def reject_constant(value):
                raise ValueError('EDGE_PRIVATE_INPUT_NONFINITE_JSON')
            return json.loads(raw.decode('utf-8',errors='strict'),
                object_pairs_hook=b.render.unique_object,parse_constant=reject_constant)
        finally:
            os.close(fd)


def project_host(p):
    b.render.validate({'schema_version':1,'target_installation':b.render.ROOT,
        'allowed_postgres_service':'db','projects':[p]})
    return p['project_uuid'].replace('-','')+'.edge.internal'


def runtime_secrets(projects):
    ps=st.validate_projects(projects)
    return {'health_key':secrets.token_urlsafe(48),
        'gateway_keys':{p['project_uuid']:secrets.token_urlsafe(48) for p in ps}}


def endpoint(p,url):
    if not isinstance(url,str):raise ValueError('EDGE_API_ENDPOINT_REQUIRED')
    u=urlsplit(url)
    if (u.scheme!='http' or u.username or u.password or u.query or u.fragment or
        u.path not in ('','/') or u.hostname not in ('tenant-'+p['slug']+'-api','127.0.0.1') or
        u.port is None or not 1<=u.port<=65535):raise ValueError('EDGE_EXACT_PROJECT_API_ENDPOINT_REQUIRED')
    return f'{u.hostname}:{u.port}'


def origins_checked(origins):
    if not isinstance(origins,list) or len(origins)>16 or len(set(origins))!=len(origins):
        raise ValueError('EDGE_ORIGIN_ALLOWLIST_INVALID')
    for origin in origins:
        u=urlsplit(origin)
        if u.scheme!='https' or u.username or u.password or u.path or u.query or u.fragment or not u.hostname:
            raise ValueError('EDGE_ORIGIN_ALLOWLIST_INVALID')
        if origin!='https://'+u.netloc or '*' in origin:raise ValueError('EDGE_ORIGIN_ALLOWLIST_INVALID')
    return origins


def callback_routes(descriptors):
    """Explicit transport declarations for independently authenticated handlers.

    A provider callback may lack a Supabase API key. The exact route injects
    ONLY the public anon credential and removes caller Authorization. The
    pinned handler, not this gateway, must authenticate its own signature or
    challenge. This compiler neither proves provider authentication nor admits
    any real callback; the existing native release boundary must do that.
    """
    routes={}
    for f in descriptors:
        if not isinstance(f,dict) or 'callback_ingress' not in f:continue
        policy=f['callback_ingress']
        name=f.get('name')
        if not isinstance(name,str) or not NAME.fullmatch(name) or name in routes or f.get('auth')!='apikey':
            raise ValueError('EDGE_CALLBACK_REQUIRES_EXPLICIT_ANON_TRANSPORT')
        if not isinstance(policy,dict) or set(policy)!=CALLBACK_FIELDS:
            raise ValueError('EDGE_CALLBACK_CONTRACT_FIELDS_INVALID')
        if policy['methods'] not in (['POST'],['GET','POST']):
            raise ValueError('EDGE_CALLBACK_METHODS_INVALID')
        if not isinstance(policy['contract_id'],str) or not re.fullmatch(r'[a-z0-9][a-z0-9.-]{2,63}',policy['contract_id']):
            raise ValueError('EDGE_CALLBACK_CONTRACT_ID_REQUIRED')
        source=f.get('source')
        if not isinstance(source,str) or policy['handler_source_sha256']!=hashlib.sha256(source.encode()).hexdigest():
            raise ValueError('EDGE_CALLBACK_EXACT_HANDLER_DIGEST_REQUIRED')
        env=f.get('env')
        required=policy['required_env']
        if (not isinstance(env,dict) or not isinstance(required,list) or not 1<=len(required)<=8
            or any(not isinstance(k,str) or not ENV.fullmatch(k) or k in RESERVED for k in required)
            or len(required)!=len(set(required))
            or any(not isinstance(env.get(k),str) or not env[k].strip() for k in required)):
            raise ValueError('EDGE_CALLBACK_REQUIRED_PROVIDER_CONFIGURATION_MISSING')
        if any('ALLOW_UNVERIFIED_LOCAL' in k for k in env):
            raise ValueError('EDGE_CALLBACK_LOCAL_BYPASS_FLAG_FORBIDDEN')
        routes[name]=dict(policy)
    return routes


def function(p,credentials,descriptor,api_url):
    if not isinstance(descriptor,dict) or set(descriptor) not in (FUNCTION_FIELDS,FUNCTION_FIELDS|{'callback_ingress'}):
        raise ValueError('EDGE_FUNCTION_FIELDS_INVALID')
    callback_routes([descriptor])
    f=dict(descriptor)
    f.pop('callback_ingress',None)
    if not isinstance(f['name'],str) or not NAME.fullmatch(f['name']):raise ValueError('EDGE_FUNCTION_NAME_INVALID')
    if not isinstance(f['source'],str) or not 1<=len(f['source'].encode())<=1048576 or '\0' in f['source']:
        raise ValueError('EDGE_BUNDLED_SOURCE_INVALID')
    if f['auth'] not in ('user','service_role','apikey'):raise ValueError('EDGE_AUTH_MODE_NOT_QUALIFIED')
    for field,low,high in [('memory_mb',32,128),('timeout_ms',250,10000),('cpu_ms',50,2000)]:
        if type(f[field]) is not int or not low<=f[field]<=high:raise ValueError('EDGE_LIMIT_INVALID')
    if type(f['allow_service_role']) is not bool:raise ValueError('EDGE_SERVICE_CAPABILITY_EXPLICIT_BOOL_REQUIRED')
    if not isinstance(f['env'],dict) or len(f['env'])>48:raise ValueError('EDGE_FUNCTION_ENV_INVALID')
    env={}
    for k,v in f['env'].items():
        if (not isinstance(k,str) or not ENV.fullmatch(k) or k in RESERVED or
            k.startswith(('DENO_','LD_','NODE_','DIAL_EDGE_')) or
            not isinstance(v,str) or len(v.encode())>16384 or '\0' in v):raise ValueError('EDGE_FUNCTION_ENV_INVALID')
        env[k]=v
    api=endpoint(p,api_url)
    # Provider callbacks use the canonical TLS hostname; database RPCs use the private gateway.
    env.update(DIAL_PROJECT_ID=p['project_uuid'],SUPABASE_URL=api_url.rstrip('/'),
               SUPABASE_PUBLIC_URL='https://'+p['hostname'],SUPABASE_ANON_KEY=credentials['anon_key'])
    if f.pop('allow_service_role'):env['SUPABASE_SERVICE_ROLE_KEY']=credentials['service_role_key']
    if not isinstance(f['net_allow'],list) or len(f['net_allow'])>15:raise ValueError('EDGE_EGRESS_ALLOWLIST_INVALID')
    for n in f['net_allow']:
        if not isinstance(n,str) or not re.fullmatch(r'[a-z0-9][a-z0-9.-]*:[1-9][0-9]{0,4}',n) or int(n.rsplit(':',1)[1])>65535:
            raise ValueError('EDGE_EGRESS_ALLOWLIST_INVALID')
        # Extra targets are explicit owner-reviewed public DNS hosts only. No
        # loopback, cluster service, private IP or sibling project auto access.
        host=n.rsplit(':',1)[0]
        import ipaddress
        try:ipaddress.ip_address(host);raise ValueError('EDGE_RAW_IP_EGRESS_REFUSED')
        except ValueError as exc:
            if str(exc)=='EDGE_RAW_IP_EGRESS_REFUSED':raise
        if host in ('localhost','db','functions','meta','storage','realtime') or host.endswith(('.internal','.local')) or host.startswith('tenant-'):
            raise ValueError('EDGE_SIBLING_INTERNAL_EGRESS_REFUSED')
    f['net_allow']=sorted(set([api]+f['net_allow']));f['env']=env
    f['source_sha256']=hashlib.sha256(f['source'].encode()).hexdigest()
    f['revision']=hashlib.sha256(canonical({'project_uuid':p['project_uuid'],**f}).encode()).hexdigest()
    return f


def registry(projects,credentials,shared,functions,api_endpoints,allowed_origins,worker_root):
    ps=st.validate_projects(projects);ids={p['project_uuid'] for p in ps}
    if (not isinstance(shared,dict) or set(shared)!={'health_key','gateway_keys'} or
        any(set(x)!=ids for x in (credentials,shared['gateway_keys'],functions,api_endpoints,allowed_origins))):
        raise ValueError('EDGE_EXACT_PROJECT_BINDINGS_REQUIRED')
    values=[st.strong_secret(shared['health_key'])]+[st.strong_secret(x) for x in shared['gateway_keys'].values()]
    if len(set(values))!=len(values):raise ValueError('EDGE_CONTROL_SECRETS_MUST_DIFFER')
    if not isinstance(worker_root,str) or not worker_root.startswith('/') or '..' in pathlib.PurePosixPath(worker_root).parts or '\0' in worker_root:
        raise ValueError('EDGE_PRIVATE_WORKER_ROOT_REQUIRED')
    result=[];signers=set()
    for p in ps:
        ident=p['project_uuid'];c=credentials[ident]
        if not isinstance(c,dict) or set(c)!={'project_uuid','jwt_secret','anon_key','service_role_key'} or c['project_uuid']!=ident:
            raise ValueError('EDGE_PROJECT_CREDENTIAL_FIELDS_INVALID')
        st.validate_credential_keys(p,c)
        if c['jwt_secret'] in signers:raise ValueError('EDGE_PROJECT_SIGNER_REUSE_REFUSED')
        signers.add(c['jwt_secret'])
        if not isinstance(functions[ident],list) or not 1<=len(functions[ident])<=32:raise ValueError('EDGE_FUNCTION_COUNT_INVALID')
        fs=[function(p,c,f,api_endpoints[ident]) for f in functions[ident]]
        if len({x['name'] for x in fs})!=len(fs):raise ValueError('EDGE_DUPLICATE_FUNCTION')
        result.append({'project_uuid':ident,'hostname':p['hostname'],'internal_host':project_host(p),
            'gateway_key':shared['gateway_keys'][ident],'jwt_secret':c['jwt_secret'],
            'anon_key':c['anon_key'],'service_role_key':c['service_role_key'],
            'issuer':'https://'+p['hostname']+'/auth/v1','audience':'authenticated',
            'allowed_origins':origins_checked(allowed_origins[ident]),'functions':sorted(fs,key=lambda x:x['name'])})
    out={'schema_version':1,'kind':KIND,'worker_root':worker_root,'health_key':shared['health_key'],'projects':result}
    if len((canonical(out)+'\n').encode('utf-8'))>MAX_REGISTRY_BYTES:raise ValueError('EDGE_REGISTRY_TOO_LARGE')
    return out


def gateway(p,credentials,gateway_key,api_url,base_config=None,upstream='functions:9000',*,callbacks=None):
    st.validate_credential_keys(p,credentials);st.strong_secret(gateway_key)
    if not re.fullmatch(r'[A-Za-z0-9_-]{48,128}',gateway_key):raise ValueError('EDGE_INGRESS_SECRET_INVALID')
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]*:[1-9][0-9]{0,4}',upstream) or int(upstream.rsplit(':',1)[1])>65535:
        raise ValueError('EDGE_UPSTREAM_INVALID')
    text=base_config if base_config is not None else b.gateway(p,credentials['anon_key'],credentials['service_role_key'])
    marker='    location ^~ /functions/v1/ { return 503; }'
    if text.count(marker)!=1:raise ValueError('EDGE_BASE_ROUTE_NOT_UNQUALIFIED')
    internal=endpoint(p,api_url).split(':')[0]
    old='    server_name '+p['hostname']+';'
    if text.count(old)!=1:raise ValueError('EDGE_PROJECT_GATEWAY_IDENTITY_DRIFT')
    text=text.replace(old,'    server_name '+p['hostname']+' '+internal+';',1)
    old_pattern='^'+re.escape(p['hostname'])+'(?::[0-9]{1,5})?$'
    new_pattern='^(?:'+re.escape(p['hostname'])+'|'+re.escape(internal)+')(?::[0-9]{1,5})?$'
    if text.count(old_pattern)!=1:raise ValueError('EDGE_GATEWAY_HOST_GUARD_DRIFT')
    text=text.replace(old_pattern,new_pattern,1)
    lines=['    location ^~ /functions/v1/ {','        proxy_http_version 1.1;',
        '        proxy_set_header Connection "";',
        '        proxy_set_header Host '+project_host(p)+';',
        '        proxy_set_header X-Dial-Edge-Gateway '+gateway_key+';',
        '        proxy_set_header X-Tenant-ID "";','        proxy_set_header X-Project-ID "";',
        '        proxy_set_header X-Dial-Project-ID "";','        proxy_set_header Forwarded "";',
        '        proxy_set_header X-Forwarded-Host "";','        proxy_set_header X-Forwarded-Path "";',
        '        proxy_set_header X-Forwarded-Prefix "";','        proxy_set_header X-Dial-Edge-Health "";',
        '        client_max_body_size 1m;','        proxy_connect_timeout 5s;','        proxy_read_timeout 15s;',
        '        proxy_pass http://'+upstream+'/;', '    }']
    callback_lines=[]
    if callbacks is not None:
        if not isinstance(callbacks,dict) or len(callbacks)>32:
            raise ValueError('EDGE_CALLBACK_ROUTES_INVALID')
        for name,policy in sorted(callbacks.items()):
            if (not isinstance(name,str) or not NAME.fullmatch(name) or not isinstance(policy,dict)
                or set(policy)!=CALLBACK_FIELDS or policy['methods'] not in (['POST'],['GET','POST'])
                or not isinstance(policy['handler_source_sha256'],str)
                or not re.fullmatch(r'[a-f0-9]{64}',policy['handler_source_sha256'])
                or not isinstance(policy['contract_id'],str)
                or not re.fullmatch(r'[a-z0-9][a-z0-9.-]{2,63}',policy['contract_id'])):
                raise ValueError('EDGE_CALLBACK_ROUTES_INVALID')
            # Exact callback location only; no general missing-key fallback.
            # Preserve signature headers and the original body/query untouched.
            methods='|'.join(policy['methods'])
            callback_lines.extend([
                '    location = /functions/v1/'+name+' {',
                '        if ($request_method !~ "^(?:'+methods+')$") { return 405; }',
                *lines[1:-2],
                '        proxy_set_header apikey '+credentials['anon_key']+';',
                '        proxy_set_header Authorization "";',
                '        proxy_pass http://'+upstream+'/'+name+';',
                '    }',
                '    location ^~ /functions/v1/'+name+'/ { return 404; }',
            ])
    return text.replace(marker,'\n'.join(callback_lines+lines),1)


def overlay(*, target_platform='linux/amd64', donor_idle_timeout_ms=None):
    image=b.target_image(target_platform,'functions','supabase/edge-runtime@'+AMD64_IMAGE_DIGEST)
    memory=['    mem_limit: 512m']
    timeout=11000
    if target_platform=='linux/arm64':
        if type(donor_idle_timeout_ms) is not int or not 1<=donor_idle_timeout_ms<=2147483647:
            raise ValueError('EDGE_OBSERVED_IDLE_TIMEOUT_REQUIRED')
        memory=[]  # Inherit the memory limit from the donor Compose service.
        timeout=donor_idle_timeout_ms
    elif donor_idle_timeout_ms is not None:
        raise ValueError('EDGE_DONOR_TIMEOUT_REQUIRES_ARM64_PROFILE')
    return '\n'.join(['# Candidate only: preserve original functions by explicit registration before rollout.',
        'services:','  functions:',f'    image: {image}',
        *memory,'    cpus: 1.0','    pids_limit: 128',
        '    security_opt: ["no-new-privileges:true"]','    cap_drop: ["ALL"]',
        '    environment:',
        '      DIAL_EDGE_REGISTRY: /etc/dial-supabase/edge/registry.json',
        '      DIAL_EDGE_REGISTRY_SHA256: "${DIAL_EDGE_REGISTRY_SHA256:?exact private registry hash required}"',
        *['      '+k+': ""' for k in ('JWT_SECRET','SUPABASE_JWKS','SUPABASE_URL','SUPABASE_PUBLIC_URL','SUPABASE_ANON_KEY','SUPABASE_SERVICE_ROLE_KEY','SUPABASE_PUBLISHABLE_KEYS','SUPABASE_SECRET_KEYS','SUPABASE_DB_URL','VERIFY_JWT')],
        '    volumes:','      - /etc/dial-supabase/edge/registry.json:/etc/dial-supabase/edge/registry.json:ro',
        '      - /opt/dial-supabase/edge/main:/home/deno/dial-main:ro',
        f'    command: ["start", "--main-service", "/home/deno/dial-main", "--policy", "per_worker", "--max-parallelism", "4", "--request-wait-timeout", "2000", "--user-worker-request-idle-timeout", "{timeout}", "--request-read-timeout", "5000"]',''])


def compile_bundle(projects,private,base_gateways=None,*,target_platform='linux/amd64',donor_idle_timeout_ms=None):
    required={'credentials','shared','functions','api_endpoints','allowed_origins','worker_root'}
    if not isinstance(private,dict) or set(private)!=required:raise ValueError('EDGE_PRIVATE_INPUT_FIELDS_INVALID')
    config=registry(projects,**private)
    raw=canonical(config)+'\n';digest=hashlib.sha256(raw.encode()).hexdigest()
    outputs={'registry.json':raw,'shared-edge.overlay.yml':overlay(target_platform=target_platform,donor_idle_timeout_ms=donor_idle_timeout_ms),
        'shared-edge.compose.env':'DIAL_EDGE_REGISTRY_SHA256='+digest+'\n'}
    for p in st.validate_projects(projects):
        pid=p['project_uuid']
        outputs[p['slug']+'.nginx.conf']=gateway(p,private['credentials'][pid],private['shared']['gateway_keys'][pid],private['api_endpoints'][pid],None if base_gateways is None else base_gateways[pid],callbacks=callback_routes(private['functions'][pid]))
    outputs['edge-candidate.json']=json.dumps({'kind':'EDGE_PRIVATE_CANDIDATE_NOT_DEPLOYED','registry_sha256':digest,
        'project_uuids':[p['project_uuid'] for p in projects],'edge_runtime_services_added':0,'postgres_servers_added':0,
        'callback_transport_contracts':{p['project_uuid']:callback_routes(private['functions'][p['project_uuid']]) for p in projects},
        'provider_authentication_qualified':False,
        'production_deploy_authorized':False,'upstream_version':VERSION if target_platform=='linux/amd64' else '1.77.9',
        'upstream_source_commit':SOURCE_COMMIT if target_platform=='linux/amd64' else None,
        'files':{n:hashlib.sha256(t.encode()).hexdigest() for n,t in outputs.items()}},indent=2,sort_keys=True)+'\n'
    return outputs


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest',type=pathlib.Path,required=True)
    parser.add_argument('--private-input',type=pathlib.Path,required=True)
    parser.add_argument('--out',type=pathlib.Path,required=True)
    parser.add_argument('--target-platform',choices=b.TARGET_PLATFORMS,default='linux/amd64')
    parser.add_argument('--donor-idle-timeout-ms',type=int)
    a=parser.parse_args(argv)
    try:
        projects,_=b.render.load_manifest(a.manifest);private=load_edge_private_json(a.private_input)
        out=compile_bundle(projects,private,target_platform=a.target_platform,donor_idle_timeout_ms=a.donor_idle_timeout_ms);b.render.write_bundle(a.out,out)
        print('PRIVATE_EDGE_CANDIDATE_WRITTEN_NOT_DEPLOYED')
        return 0
    except (ValueError,KeyError,TypeError,OSError,OverflowError,RecursionError):
        print('REFUSED_EDGE_CANDIDATE')
        return 2

if __name__=='__main__':raise SystemExit(main())
