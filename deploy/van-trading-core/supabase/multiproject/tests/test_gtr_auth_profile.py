"""Offline candidate contracts, not provider or runtime qualification."""
import base64
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tools"))
import bootstrap as b
import gtr_auth_profile as g

def hook(x):return "v1,whsec_"+base64.b64encode(x*32).decode()

class AuthProfile(unittest.TestCase):
    def setUp(self):
        self.p=dict(g.PROJECT);self.s=b.new_secrets()
        self.base=b.gateway(self.p,"fixture-anon","fixture-service")
        self.inputs=dict(google_client_ids="fixture.apps.googleusercontent.com",
                         google_secret="synthetic-google-secret",apple_client_ids=g.APPLE_ID,
                         apple_secret="fixture.payload.signature",email_hook_secret=hook(b"e"),
                         sms_hook_secret=hook(b"s"))
    def env(self):return g.auth_environment(self.p,self.s,self.inputs)
    def test_default_unchanged(self):
        self.assertEqual(b.auth_env(self.p,self.s)["GOTRUE_DISABLE_SIGNUP"],"true")
        self.assertIn("location = /auth/v1/callback { return 503; }",self.base)
    def test_origin(self):
        self.assertEqual(self.env()["GOTRUE_SITE_URL"],g.SITE)
        self.assertEqual(self.env()["GOTRUE_JWT_ISSUER"],g.ORIGIN+"/auth/v1")
    def test_redirects(self):
        v=self.env()["GOTRUE_URI_ALLOW_LIST"];self.assertEqual(v.split(","),list(g.REDIRECTS))
        self.assertNotIn("*",v);self.assertNotIn("localhost",v)
    def test_hook(self):
        e=self.env();self.assertEqual(e["GOTRUE_DISABLE_SIGNUP"],"false")
        self.assertEqual(e["GOTRUE_HOOK_BEFORE_USER_CREATED_ENABLED"],"true")
        self.assertEqual(e["GOTRUE_HOOK_BEFORE_USER_CREATED_URI"],"pg-functions://postgres/public/hook_before_user_created")
    def test_confirmations(self):
        e=self.env();self.assertEqual(e["GOTRUE_EXTERNAL_PHONE_ENABLED"],"true")
        for k in ("GOTRUE_MAILER_AUTOCONFIRM","GOTRUE_SMS_AUTOCONFIRM"):self.assertEqual(e[k],"false")
    def test_delivery_hooks(self):
        e=self.env()
        for c in ("email","sms"):
            p="GOTRUE_HOOK_SEND_"+c.upper();self.assertEqual(e[p+"_ENABLED"],"true")
            self.assertEqual(e[p+"_URI"],g.ORIGIN+"/functions/v1/auth-send-"+c+"-hook")
            self.assertEqual(e[p+"_SECRETS"],self.inputs[c+"_hook_secret"])
    def test_oauth(self):
        e=self.env()
        for k in ("GOOGLE","APPLE"):
            p="GOTRUE_EXTERNAL_"+k;self.assertEqual(e[p+"_ENABLED"],"true")
            self.assertEqual(e[p+"_SKIP_NONCE_CHECK"],"false");self.assertEqual(e[p+"_REDIRECT_URI"],g.ORIGIN+"/auth/v1/callback")
    def test_wrong_project(self):
        for k in self.p:
            p=dict(self.p);p[k]="wrong"
            with self.assertRaises(ValueError):g.auth_environment(p,self.s,self.inputs)
    def test_missing_inputs(self):
        for k in self.inputs:
            v=dict(self.inputs);v.pop(k)
            with self.assertRaises(ValueError):g.auth_environment(self.p,self.s,v)
    def test_unknown_input(self):
        self.inputs["override"]="true"
        with self.assertRaises(ValueError):self.env()
    def test_injection(self):
        for v in ("abc\nGOTRUE_DISABLE_SIGNUP=false","a$b","a#b"," abc"):
            self.inputs["google_secret"]=v
            with self.assertRaises(ValueError):self.env()
    def test_apple_audience(self):
        self.inputs["apple_client_ids"]="co.example.wrong"
        with self.assertRaises(ValueError):self.env()
    def test_invalid_hook(self):
        self.inputs["email_hook_secret"]="whsec_invalid"
        with self.assertRaises(ValueError):self.env()
    def test_distinct_hooks(self):
        self.inputs["email_hook_secret"]=self.inputs["sms_hook_secret"]
        with self.assertRaises(ValueError):self.env()
    def test_sql_scope(self):
        v=g.hook_grants_sql(self.p)
        for x in ("WRONG_PROJECT_DATABASE","WRONG_PROJECT_IDENTITY",g.HOOK_MD5,b.names(self.p)["auth"]):self.assertIn(x,v)
        self.assertNotIn("GRANT EXECUTE ON ALL",v);self.assertNotIn("ALTER ROLE",v)
    def test_gateway(self):
        v=g.gateway(self.p,self.base)
        for x in ("authorize","callback","verify"):
            self.assertIn("location = /auth/v1/"+x+" {",v)
            self.assertIn("proxy_pass http://tenant-nissan-gtr-auth:9999/"+x+";",v)
        for x in ("sso/saml/acs","sso/saml/metadata"):self.assertIn("location = /auth/v1/"+x+" { return 503; }",v)
    def test_generic_preserved(self):
        v=g.gateway(self.p,self.base)
        def tail(s):return s[s.index("    location ^~ /auth/v1/ {"):]
        self.assertEqual(tail(v),tail(self.base))
    def test_verify_post_key(self):
        v=g.gateway(self.p,self.base);self.assertIn('"POST:" 0;',v)
        i=v.index("    location = /auth/v1/verify {")
        self.assertIn("_verify_admit = 0",v[i:v.index("\n    }",i)])
    def test_browser_no_bearer(self):
        v=g.gateway(self.p,self.base)
        for x in ("authorize","callback"):
            i=v.index("    location = /auth/v1/"+x+" {")
            self.assertIn('proxy_set_header Authorization "";',v[i:v.index("\n    }",i)])
    def test_drift(self):
        for v in (self.base.replace("location = /auth/v1/verify { return 503; }",""),
                  self.base.replace("tenant-nissan-gtr-auth:9999/;","other:9999/;")):
            with self.assertRaises(ValueError):g.gateway(self.p,v)
    def test_receipt(self):
        v=g.compile_candidate(self.p,self.s,self.inputs,self.base)
        self.assertFalse(v["receipt"]["production_authorized"])
        self.assertNotIn(self.inputs["email_hook_secret"],str(v["receipt"]))
        self.assertEqual(v["edge-hook-env"]["auth-send-email-hook"]["SEND_EMAIL_HOOK_SECRET"],self.inputs["email_hook_secret"])

if __name__=="__main__":unittest.main()
