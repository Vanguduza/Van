"""Private, opt-in GTR Auth candidate compiler. No enrollment or deployment."""
from __future__ import annotations
import base64
import binascii
import re
import bootstrap as b

PROJECT = dict(slug="nissan-gtr", database="gtr_prod",
               project_uuid="53d39b5d-bf19-4cf1-9a5b-0904192d90d1",
               hostname="api.nissangtrauto.co.zw", loopback_port=18083, status="PLANNED")
ORIGIN = "https://" + PROJECT["hostname"]
SITE = "https://nissangtrauto.co.zw"
REDIRECTS = (SITE, SITE+"/auth/callback", "https://www.nissangtrauto.co.zw",
             "https://www.nissangtrauto.co.zw/auth/callback",
             "gtrcustomer://auth/callback", "gtr-customer://auth/callback")
APPLE_ID = "co.zw.nissangtr.customer"
HOOK_MD5 = "e45996e4af39a8f0755d259776776b13"
REQUIRED = {"google_client_ids", "google_secret", "apple_client_ids",
            "apple_secret", "email_hook_secret", "sms_hook_secret"}


def bind(project):
    if project != PROJECT:
        raise ValueError("GTR_AUTH_EXACT_PROJECT_REQUIRED")


def value(raw):
    if (not isinstance(raw,str) or not raw or len(raw)>8192 or raw!=raw.strip()
            or any(ord(c)<33 or ord(c)>126 or c in "$#'\"\\" for c in raw)):
        raise ValueError("GTR_AUTH_INVALID_PROVIDER_INPUT")
    return raw


def ids(raw, pattern):
    result = value(raw).split(",")
    if len(result)>16 or len(set(result))!=len(result) or not all(re.fullmatch(pattern,x) for x in result):
        raise ValueError("GTR_AUTH_INVALID_CLIENT_IDS")
    return result


def hook_key(raw):
    raw = value(raw)
    if not raw.startswith("v1,whsec_"):
        raise ValueError("GTR_AUTH_INVALID_HOOK_SECRET")
    try:
        key=base64.b64decode(raw[9:],validate=True)
    except (ValueError,binascii.Error):
        raise ValueError("GTR_AUTH_INVALID_HOOK_SECRET") from None
    if not 32<=len(key)<=64 or base64.b64encode(key).decode()!=raw[9:]:
        raise ValueError("GTR_AUTH_INVALID_HOOK_SECRET")
    return key


def auth_environment(project, credentials, providers):
    bind(project)
    if not isinstance(providers,dict) or set(providers)!=REQUIRED:
        raise ValueError("GTR_AUTH_COMPLETE_PROVIDER_INPUT_REQUIRED")
    google=ids(providers["google_client_ids"],r"[A-Za-z0-9_-]+\.apps\.googleusercontent\.com")
    apple=ids(providers["apple_client_ids"],r"[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)+")
    if APPLE_ID not in apple:
        raise ValueError("GTR_AUTH_APPLE_NATIVE_AUDIENCE_REQUIRED")
    gs=value(providers["google_secret"]); aps=value(providers["apple_secret"])
    if len(gs)<16 or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",aps):
        raise ValueError("GTR_AUTH_INVALID_OAUTH_SECRET_SHAPE")
    if hook_key(providers["email_hook_secret"])==hook_key(providers["sms_hook_secret"]):
        raise ValueError("GTR_AUTH_DISTINCT_HOOK_SECRETS_REQUIRED")
    env=b.auth_env(project,credentials)
    env.update({
        "GOTRUE_SITE_URL":SITE, "GOTRUE_URI_ALLOW_LIST":",".join(REDIRECTS),
        "GOTRUE_DISABLE_SIGNUP":"false", "GOTRUE_EXTERNAL_PHONE_ENABLED":"true",
        "GOTRUE_SMS_AUTOCONFIRM":"false",
        "GOTRUE_HOOK_BEFORE_USER_CREATED_ENABLED":"true",
        "GOTRUE_HOOK_BEFORE_USER_CREATED_URI":"pg-functions://postgres/public/hook_before_user_created",
    })
    for name, clients, secret in (("GOOGLE",google,gs),("APPLE",apple,aps)):
        prefix="GOTRUE_EXTERNAL_"+name
        env.update({prefix+"_ENABLED":"true",prefix+"_CLIENT_ID":",".join(clients),
                    prefix+"_SECRET":secret,prefix+"_REDIRECT_URI":ORIGIN+"/auth/v1/callback",
                    prefix+"_SKIP_NONCE_CHECK":"false"})
    for channel in ("email","sms"):
        prefix="GOTRUE_HOOK_SEND_"+channel.upper()
        env.update({prefix+"_ENABLED":"true",
                    prefix+"_URI":ORIGIN+"/functions/v1/auth-send-"+channel+"-hook",
                    prefix+"_SECRETS":providers[channel+"_hook_secret"]})
    b.env_text(env)
    return env


def hook_grants_sql(project):
    bind(project)
    login=b.ident(b.names(project)["auth"])
    fn="public.hook_before_user_created(jsonb)"
    return "\n".join([
        "\\set ON_ERROR_STOP on","BEGIN;","DO $guard$ BEGIN",
        f"IF current_database() <> {b.lit(project['database'])} THEN RAISE EXCEPTION 'WRONG_PROJECT_DATABASE'; END IF;",
        f"IF NOT EXISTS (SELECT FROM dial_private.project_identity WHERE singleton AND project_uuid={b.lit(project['project_uuid'])}::uuid AND issuer={b.lit(ORIGIN+'/auth/v1')}) THEN RAISE EXCEPTION 'WRONG_PROJECT_IDENTITY'; END IF;",
        f"IF NOT EXISTS (SELECT FROM pg_catalog.pg_proc WHERE oid=to_regprocedure({b.lit(fn)}) AND prorettype='jsonb'::regtype AND prosecdef AND md5(prosrc)={b.lit(HOOK_MD5)} AND proconfig=ARRAY['search_path=\"\"']::text[]) THEN RAISE EXCEPTION 'GTR_SIGNUP_HOOK_SOURCE_DRIFT'; END IF;",
        "END $guard$;",f"REVOKE ALL ON FUNCTION {fn} FROM PUBLIC, anon, authenticated, service_role;",
        f"GRANT USAGE ON SCHEMA public TO {login};",f"GRANT EXECUTE ON FUNCTION {fn} TO {login};",
        "COMMIT;",""])


def gateway(project, base):
    bind(project)
    var="$dial_"+project["project_uuid"].replace("-","")
    begin="    location ^~ /auth/v1/ {"
    if base.count(begin)!=1:
        raise ValueError("GTR_AUTH_GATEWAY_BASE_DRIFT")
    start=base.index(begin); end=base.index("\n    }",start)+6
    auth=base[start:end]
    guard='        if ('+var+'_key = "") { return 401; }'
    bearer="        proxy_set_header Authorization "+var+"_authorization;"
    upstream="        proxy_pass http://tenant-nissan-gtr-auth:9999/;"
    if any(auth.count(x)!=1 for x in (guard,bearer,upstream)):
        raise ValueError("GTR_AUTH_GATEWAY_BASE_DRIFT")
    if base.count("    server_name "+project["hostname"])!=1:
        raise ValueError("GTR_AUTH_GATEWAY_BASE_DRIFT")
    for path in ("authorize","callback","verify"):
        marker="    location = /auth/v1/"+path+" { return 503; }"
        if base.count(marker)!=1:
            raise ValueError("GTR_AUTH_GATEWAY_BASE_DRIFT")
        block=auth.replace(begin,"    location = /auth/v1/"+path+" {",1)
        block=block.replace(upstream,upstream[:-1]+path+";",1)
        if path=="verify":
            block=block.replace(guard,"        if ("+var+"_verify_admit = 0) { return 401; }",1)
            methods="GET|POST"
        else:
            block=block.replace(guard,"",1).replace(bearer,'        proxy_set_header Authorization "";',1)
            methods="GET|POST" if path=="callback" else "GET"
        block=block.replace("{\n",'{\n        if ($request_method !~ "^(?:'+methods+')$") { return 405; }\n',1)
        base=base.replace(marker,block,1)
    anchor="variables_hash_bucket_size 128;\n"
    if base.count(anchor)!=1:
        raise ValueError("GTR_AUTH_GATEWAY_BASE_DRIFT")
    mapping='map "$request_method:'+var+'_key" '+var+'_verify_admit { default 1; "POST:" 0; }\n'
    return base.replace(anchor,anchor+mapping,1)


def compile_candidate(project, credentials, providers, base_gateway):
    env=auth_environment(project,credentials,providers)
    return {"auth.env":b.env_text(env),"nginx.conf":gateway(project,base_gateway),
            "gtr-signup-hook-grants.sql":hook_grants_sql(project),
            "edge-hook-env":{
                "auth-send-email-hook":{"SEND_EMAIL_HOOK_SECRET":providers["email_hook_secret"]},
                "auth-send-sms-hook":{"SEND_SMS_HOOK_SECRET":providers["sms_hook_secret"]}},
            "receipt":{"status":"STAGED_GTR_AUTH_PROFILE_NOT_DEPLOYED",
                       "project_uuid":project["project_uuid"],"signup_hook_body_md5":HOOK_MD5,
                       "provider_acceptance_verified":False,"native_auth_qualified":False,
                       "production_authorized":False}}
