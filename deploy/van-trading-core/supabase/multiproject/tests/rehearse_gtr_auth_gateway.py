"""Native Nginx, loopback-only, disposable Auth gateway fixture.

An echo backend proves routing and key admission, not GoTrue, provider state,
OTP delivery or production TLS. Never starts a live GTR service.
"""
import argparse
import http.client
import http.server
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tools"))
import bootstrap as b
import gtr_auth_profile as g


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        return sock.getsockname()[1]


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def handle_request(self):
        size=int(self.headers.get("Content-Length","0"))
        if size>4096:
            self.send_error(413);return
        body=self.rfile.read(size).decode() if size else ""
        raw=json.dumps({"path":self.path,"method":self.command,"host":self.headers.get("Host"),
                        "authorization":self.headers.get("Authorization"),"body":body}).encode()
        self.send_response(200)
        self.send_header("Content-Length",str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
    do_GET=do_POST=do_DELETE=handle_request


def rehearse(nginx):
    if os.geteuid()==0:raise RuntimeError("NON_ROOT_FIXTURE_REQUIRED")
    checks=[]
    def check(name,result):
        if not result:raise RuntimeError(name)
        checks.append(name);print("PASS "+name,flush=True)
    with tempfile.TemporaryDirectory(prefix="gtr-auth-nginx-") as temp:
        w=Path(temp)
        upstream=http.server.ThreadingHTTPServer(("127.0.0.1",0),Handler)
        thread=threading.Thread(target=upstream.serve_forever,daemon=True);thread.start()
        proc=None
        try:
            api=port()
            base=b.gateway(g.PROJECT,"fixture-anon","fixture-service")
            text=g.gateway(g.PROJECT,base).replace("listen 8080","listen 127.0.0.1:"+str(api))
            for suffix,pn in (("auth",9999),("rest",3000)):
                text=text.replace("tenant-nissan-gtr-"+suffix+":"+str(pn),"127.0.0.1:"+str(upstream.server_address[1]))
            buffers=w/"buffers";buffers.mkdir()
            cfg=w/"nginx.conf"
            cfg.write_text("\n".join(["daemon off;","master_process off;","pid "+str(w/"nginx.pid")+";",
                "error_log "+str(w/"error.log")+";","events { worker_connections 32; }","http { access_log off;",
                *["%s_temp_path %s;"%(k,buffers/k) for k in ("client_body","proxy","fastcgi","uwsgi","scgi")],text,"}"]))
            args=[nginx,"-p",str(w)+"/","-c",str(cfg)]
            subprocess.run(args+["-t"],check=True,timeout=10,capture_output=True)
            check("native_nginx_configuration",True)
            proc=subprocess.Popen(args,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            def call(path,method="GET",key=None,auth=None,host=g.PROJECT["hostname"],body=None):
                h={"Host":host}
                if key is not None:h["apikey"]=key
                if auth is not None:h["Authorization"]=auth
                if body is not None:h["Content-Type"]="application/json"
                c=http.client.HTTPConnection("127.0.0.1",api,timeout=3)
                try:
                    c.request(method,path,body=body,headers=h)
                    r=c.getresponse();data=r.read()
                    try:v=json.loads(data)
                    except ValueError:v=None
                    return r.status,v
                finally:c.close()
            for _ in range(40):
                if proc.poll() is not None:raise RuntimeError("NGINX_EXITED")
                try:call("/auth/v1/health");break
                except OSError:time.sleep(.1)
            else:raise RuntimeError("NGINX_NOT_READY")
            check("generic_auth_requires_key",call("/auth/v1/health")[0]==401)
            check("generic_rest_requires_key",call("/rest/v1/items")[0]==401)
            check("unknown_host_rejected",call("/auth/v1/authorize",host="wrong.invalid")[0]==421)
            check("authorize_preserves_query",call("/auth/v1/authorize?provider=google")[1]["path"]=="/authorize?provider=google")
            check("authorize_rejects_post",call("/auth/v1/authorize","POST")[0]==405)
            check("callback_get_no_key",call("/auth/v1/callback?code=fixture")[1]["path"]=="/callback?code=fixture")
            check("callback_post_preserves_body",call("/auth/v1/callback","POST",body='{"fixture":true}')[1]["body"]=='{"fixture":true}')
            check("callback_bearer_not_forwarded",call("/auth/v1/callback",auth="Bearer fixture-service")[1]["authorization"] is None)
            check("verify_get_no_key",call("/auth/v1/verify?token=fixture")[1]["path"]=="/verify?token=fixture")
            check("verify_post_requires_key",call("/auth/v1/verify","POST",body="{}")[0]==401)
            check("verify_post_invalid_key",call("/auth/v1/verify","POST",key="invalid",body="{}")[0]==401)
            check("verify_post_valid_key",call("/auth/v1/verify","POST",key="fixture-anon",body="{}")[1]["authorization"]=="Bearer fixture-anon")
            check("verify_delete_rejected",call("/auth/v1/verify","DELETE",key="fixture-anon")[0]==405)
            check("saml_stays_closed",call("/auth/v1/sso/saml/acs")[0]==503)
            check("other_auth_subpaths_remain_keyed",call("/auth/v1/callback/extra")[0]==401)
            check("functions_remain_closed",call("/functions/v1/auth-otp")[0]==503)
            check("storage_remains_closed",call("/storage/v1/object")[0]==503)
        finally:
            if proc is not None:
                proc.terminate()
                try:proc.wait(timeout=5)
                except subprocess.TimeoutExpired:proc.kill();proc.wait()
            upstream.shutdown();upstream.server_close();thread.join(timeout=3)
    return {"status":"PASS_NATIVE_NGINX_ROUTING_FIXTURE","check_count":len(checks),
            "checks":checks,"cleanup_completed":True,"real_gotrue":False,
            "production_effects":False}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--nginx",default="/usr/sbin/nginx")
    p.add_argument("--report",type=Path,required=True)
    a=p.parse_args()
    report=rehearse(a.nginx)
    with a.report.open("x",encoding="utf-8") as f:
        json.dump(report,f,indent=2);f.write("\n")
    print(json.dumps(report),flush=True)


if __name__=="__main__":main()
