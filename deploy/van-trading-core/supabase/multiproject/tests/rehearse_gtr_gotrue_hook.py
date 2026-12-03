#!/usr/bin/env python3
"""Real PG17/GoTrue/PostgREST/Nginx signup-hook fixture, network-none CI only.

The original native harness still runs its separate 112-check acceptance.
All credentials here are temporary synthetic fixture values. Never run this
script against an existing database, a real provider, or a production network.
"""
from __future__ import annotations
import base64
import hashlib
import os
from pathlib import Path
import secrets
import signal
import time
from rehearse_native import Rehearsal, main, b
import gtr_auth_profile as g

SQL=Path(__file__).with_name('gtr_signup_hook_fixture.sql')
SOURCE_SHA='0eac04fa468b68cbb08b99521ee5b72b94947ed66435a909de368f65b181b753'
DENIAL='Public signup is disabled. Use the Nissan GTR Auto Supabase Auth flow or Google/Apple sign-in.'

def fixture_hook_key():
    return 'v1,whsec_'+base64.b64encode(secrets.token_bytes(32)).decode()

def validate_hook(raw):
    if hashlib.sha256(raw.rstrip(b'\n')).hexdigest()!=SOURCE_SHA:
        raise ValueError('GTR_EXACT_APP_HOOK_SOURCE_REQUIRED')
    return raw.decode('utf-8')

def exact_projects(projects):
    if len(projects)!=2 or sorted(p['slug'] for p in projects)!=['fixture-project','nissan-gtr']:
        raise ValueError('EXACT_TWO_DISTINCT_FIXTURE_PROJECTS_REQUIRED')
    result=[dict(g.PROJECT) if p['slug']=='nissan-gtr' else dict(p) for p in projects]
    for field in ('slug','database','project_uuid','hostname','loopback_port'):
        if len({p[field] for p in result})!=2:
            raise ValueError('FIXTURE_PROJECT_COLLISION_'+field)
    return result

class GTRHookRehearsal(Rehearsal):
    def __init__(self,args):
        super().__init__(args)
        self.check('network_namespace_has_only_loopback',
                   set(os.listdir('/sys/class/net'))=={'lo'})
        self.projects=exact_projects(self.projects)
        p=next(p for p in self.projects if p['slug']=='nissan-gtr');s=self.secret[p['slug']]
        self.keys[p['slug']]={
            'anon':b.token(p,s['jwt'],'anon',public_anon_days=365),
            'service_role':b.token(p,s['jwt'],'service_role')}
        for path in (Path(__file__),SQL,Path(g.__file__)):
            self.source_hashes[str(path.relative_to(Path(__file__).resolve().parents[1]))]=hashlib.sha256(path.read_bytes()).hexdigest()

    def stop(self,label):
        proc=self.process_by_label[label]
        if proc.poll() is None:
            os.killpg(proc.pid,signal.SIGTERM);proc.wait(timeout=8)
        self.check(label+'_old_process_stopped',proc.poll() is not None)

    def setup(self):
        super().setup()
        p=next(p for p in self.projects if p['slug']=='nissan-gtr');slug=p['slug'];s=self.secret[slug];ep=self.endpoints[slug]
        self.check('exact_gtr_project_identity',p==g.PROJECT)
        self.sql(validate_hook(SQL.read_bytes()),db=p['database'])
        self.sql(g.hook_grants_sql(p),db=p['database'])
        self.check('canonical_hook_grants_installed',True)
        self.stop(slug+'-auth')
        providers=dict(google_client_ids='fixture.apps.googleusercontent.com',
                       google_secret=secrets.token_urlsafe(32),apple_client_ids=g.APPLE_ID,
                       apple_secret='fixture.payload.signature',
                       email_hook_secret=fixture_hook_key(),sms_hook_secret=fixture_hook_key())
        ae=g.auth_environment(p,s,providers)
        ae.update(GOTRUE_DB_DATABASE_URL=b.connection(p,s,'auth','127.0.0.1',self.pgport),
                  GOTRUE_API_HOST='127.0.0.1',GOTRUE_API_PORT=str(ep['auth']),
                  PORT=str(ep['auth']),GOTRUE_DB_MIGRATIONS_PATH=str(self.args.auth_bin.parent/'migrations'))
        proc=self.spawn([self.args.auth_bin],ae,slug+'-profile-auth',self.args.auth_bin.parent)
        self.wait_http(proc,ep['auth'],'/health')
        self.check('real_gotrue_profile_started',True)
        self.stop(slug+'-nginx')
        original=self.work/(slug+'-nginx.conf')
        base=b.gateway(p,self.keys[slug]['anon'],self.keys[slug]['service_role'])
        compiled=g.gateway(p,base)
        def loopback(txt):
            txt=txt.replace('listen 8080','listen 127.0.0.1:'+str(ep['api']))
            for kind,pn in [('auth',9999),('rest',3000)]:
                txt=txt.replace('tenant-'+slug+'-'+kind+':'+str(pn),'127.0.0.1:'+str(ep[kind]))
            return txt
        old=original.read_text()
        self.check('exact_original_gateway_binding',old.count(loopback(base))==1)
        cfg=self.work/(slug+'-profile-nginx.conf');cfg.write_text(old.replace(loopback(base),loopback(compiled),1))
        self.check('real_gtr_gateway_configuration',self.run([self.args.nginx,'-t','-p',str(self.work)+'/', '-c',cfg]).returncode==0)
        proc=self.spawn([self.args.nginx,'-p',str(self.work)+'/', '-c',cfg],{},slug+'-profile-nginx')
        self.wait_http(proc,ep['api'],'/auth/v1/health',{'Host':p['hostname'],'apikey':self.keys[slug]['anon']})

    def exercise(self):
        p=next(p for p in self.projects if p['slug']=='nissan-gtr');neighbor=next(p for p in self.projects if p['slug']=='fixture-project');slug=p['slug'];service=self.keys[slug]['service_role']
        pw=secrets.token_urlsafe(32)
        self.check('empty_fixture_auth',self.sql('SELECT count(*) FROM auth.users',db=p['database']).stdout.strip()=='0')
        code,body=self.api(p,'/auth/v1/signup','POST',{'email':'public@fixture.invalid','password':pw})
        self.check('public_email_signup_hook_denied',code==403 and DENIAL in str(body))
        code,body=self.api(p,'/auth/v1/signup','POST',{'email':'forged@fixture.invalid','password':pw,
            'data':{'provider':'google','gtr_provisioned_via':'supabase_auth_edge'}})
        self.check('user_metadata_cannot_bypass_hook',code==403 and DENIAL in str(body))
        self.check('rejected_signups_created_no_users',self.sql('SELECT count(*) FROM auth.users',db=p['database']).stdout.strip()=='0')
        provision={'email':'provisioned@fixture.invalid','password':pw,'email_confirm':True,
                   'app_metadata':{'gtr_provisioned_via':'supabase_auth_edge'}}
        code,_=self.api(p,'/auth/v1/admin/users','POST',provision)
        self.check('anon_cannot_provision',code in (401,403))
        code,_=self.api(p,'/auth/v1/admin/users','POST',provision,bearer=self.keys[neighbor['slug']]['service_role'])
        self.check('neighbor_service_cannot_provision',code in (401,403))
        code,user=self.api(p,'/auth/v1/admin/users','POST',provision,bearer=service)
        self.check('server_provisioned_user_created',code in (200,201) and bool((user or {}).get('id')))
        self.check('server_metadata_persisted',self.sql("SELECT count(*) FROM auth.users WHERE raw_app_meta_data->>'gtr_provisioned_via'='supabase_auth_edge'",db=p['database']).stdout.strip()=='1')
        code,session=self.api(p,'/auth/v1/token?grant_type=password','POST',{'email':provision['email'],'password':pw})
        self.check('provisioned_password_login',code==200 and bool((session or {}).get('access_token')))
        bearer=session['access_token']
        code,_=self.api(p,'/rest/v1/notes','POST',{'id':1,'owner_id':user['id'],'body':'gtr-fixture'},bearer=bearer)
        self.check('gtr_profile_rls_owner_insert',code==201)
        code,rows=self.api(p,'/rest/v1/notes?select=body',bearer=bearer)
        self.check('gtr_profile_rls_owner_read',code==200 and rows==[{'body':'gtr-fixture'}])
        code,_=self.api(neighbor,'/rest/v1/notes',bearer=bearer)
        self.check('gtr_profile_cross_tenant_denied',code in (401,403))
        self.check('neighbor_auth_remains_empty',self.sql('SELECT count(*) FROM auth.users',db=neighbor['database']).stdout.strip()=='0')
        self.check('only_one_gtr_fixture_user',self.sql('SELECT count(*) FROM auth.users',db=p['database']).stdout.strip()=='1')

    def additional_evidence(self):
        return dict(scope='DISPOSABLE_NATIVE_GTR_SIGNUP_HOOK_PROFILE_NOT_PRODUCTION',
                    exact_application_hook_sha256=SOURCE_SHA,synthetic_providers=True,
                    real_provider_acceptance=False,production_changes=False,
                    not_tested=['real Google/Apple tokens or redirects','real email/SMS delivery','production provider custody',
                                'staff first-use activation','shared production gateway/TLS','full data migration'])

if __name__=='__main__':
    raise SystemExit(main(GTRHookRehearsal))
