"""Report local CLI login-check status, never credentials or student records."""
import argparse, json, subprocess, sys, urllib.request
from pathlib import Path
from urllib.parse import urlsplit
from src.platforms import PLATFORMS
from src.profiles import account_name

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--server",required=True)
    p.add_argument("--platform",choices=PLATFORMS,required=True)
    p.add_argument("--account",type=account_name,required=True)
    p.add_argument("--token",required=True)
    a=p.parse_args()
    u=urlsplit(a.server)
    if u.username or u.password or u.query or u.fragment or u.path not in ("","/") or not u.hostname or not (u.scheme=="https" or (u.scheme=="http" and u.hostname in ("127.0.0.1","localhost","::1"))):
        p.error("Use the trusted HTTPS workspace address, or localhost for testing")
    cmd=[sys.executable,str(Path(__file__).resolve().parent.parent/"zx.py"),"--platform",a.platform,"--account",a.account,"check-login"]
    # The teacher runs the check locally with their own authorized login.
    try: code=subprocess.run(cmd,timeout=90).returncode
    except subprocess.TimeoutExpired: code=3
    result="verified" if code==0 else "expired" if code==2 else "unknown"
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*args,**kw): return None
    req=urllib.request.Request(a.server.rstrip("/")+"/api/agent/report",data=json.dumps({"token":a.token,"status":result}).encode(),headers={"Content-Type":"application/json"})
    try:
        with urllib.request.build_opener(NoRedirect()).open(req,timeout=15) as r: r.read()
        print("已上报本地检测状态（未发送 Cookie 或账户凭据）：",result)
    except Exception:
        print("上报失败，检查服务器地址或重新生成配对码",file=sys.stderr)
        return 1
    return 0

if __name__=="__main__": sys.exit(main())
