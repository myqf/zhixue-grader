"""Offline integration tests, isolated SQLite, no external model/platform calls."""
import os, tempfile, unittest, time
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from web import app as m

class WebTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.patch=patch.multiple(m,DB=Path(self.tmp.name)/"test.sqlite",MODE="demo",SECURE=False,PUBLIC_REGISTER=False)
        self.patch.start()
        self.env=patch.dict(os.environ,{"ADMIN_PASSWORD":"test-admin-pw-1234","ADMIN_USERNAME":"admin"})
        self.env.start()
        m.rates.clear()
        self.client=TestClient(m.app)
        self.client.__enter__()
        self.assertEqual(self.client.post("/api/login",json={"username":"admin","password":"test-admin-pw-1234"}).status_code,200)
        self.headers={"X-CSRF-Token":self.client.get("/api/me").json()["csrf"]}
    def tearDown(self):
        self.client.__exit__(None,None,None)
        self.env.stop(); self.patch.stop(); self.tmp.cleanup()
    def post(self,path,body): return self.client.post("/api/"+path,json=body,headers=self.headers)
    def test_end_to_end(self):
        self.assertEqual(self.client.post("/api/admin/codes",json={"credits":12,"count":1}).status_code,403)
        code=self.post("admin/codes",{"credits":12,"count":1}).json()["codes"][0]
        self.assertEqual(self.post("redeem",{"code":code}).status_code,200)
        self.assertEqual(self.post("redeem",{"code":code}).status_code,400)
        self.assertEqual(self.client.get("/api/me").json()["balance"],12)
        aid=self.post("accounts",{"platform":"zhixue","alias":"a"}).json()["id"]
        pair=self.post(f"accounts/{aid}/pair",{}).json()["token"]
        self.assertEqual(self.client.post("/api/agent/report",json={"token":pair,"status":"verified"}).status_code,200)
        self.assertEqual(self.client.post("/api/agent/report",json={"token":pair,"status":"verified"}).status_code,401)
        self.assertEqual(self.client.get("/api/accounts").json()[0]["status"],"verified")
        data={"title":"数学周测","account":str(aid),"rubric":"测试评分标准","max_score":"15","demo_count":"3"}
        self.assertEqual(self.client.post("/api/jobs",data=data,files={"files":("private.jpg",b"fake","image/jpeg")},headers=self.headers).status_code,400)
        r=self.client.post("/api/jobs",data=data,headers=self.headers)
        self.assertEqual(r.status_code,200,r.text)
        jid=r.json()["id"]
        for _ in range(40):
            result=self.client.get(f"/api/jobs/{jid}").json()
            if result["job"]["status"]=="complete":break
            time.sleep(.1)
        self.assertEqual(result["job"]["status"],"complete")
        self.assertEqual(len(result["items"]),3)
        self.assertTrue(all(i["status"]=="done" for i in result["items"]))
        self.assertEqual(self.client.get("/api/me").json()["balance"],9)
        self.assertEqual(self.post(f"jobs/{jid}/review",{}).status_code,200)
        self.assertTrue(self.client.get(f"/api/jobs/{jid}").json()["job"]["reviewed"])
        self.assertEqual(self.post("admin/users",{"username":"teacher","password":"test-teacher-1234"}).status_code,200)
        other=TestClient(m.app)
        other.post("/api/login",json={"username":"teacher","password":"test-teacher-1234"})
        h={"X-CSRF-Token":other.get("/api/me").json()["csrf"]}
        self.assertEqual(other.get(f"/api/jobs/{jid}").status_code,404)
        self.assertEqual(other.get("/api/admin").status_code,403)
        self.assertEqual(other.post(f"/api/accounts/{aid}/pair",json={},headers=h).status_code,404)
        self.assertEqual(other.get("/api/accounts").json(),[])
    def test_failed_item_refund_and_insufficient_balance(self):
        code=self.post("admin/codes",{"credits":2,"count":1}).json()["codes"][0]
        self.post("redeem",{"code":code})
        aid=self.post("accounts",{"platform":"qitian","alias":"test"}).json()["id"]
        data={"title":"测试","account":str(aid),"rubric":"测试","max_score":"15","demo_count":"3"}
        self.assertEqual(self.client.post("/api/jobs",data=data,headers=self.headers).status_code,409)
        self.assertEqual(self.client.get("/api/jobs").json(),[])
        data["demo_count"]="2"
        with patch.object(m,"evaluate",side_effect=RuntimeError("mock error")):
            jid=self.client.post("/api/jobs",data=data,headers=self.headers).json()["id"]
            for _ in range(40):
                r=self.client.get(f"/api/jobs/{jid}").json()
                if r["job"]["status"]=="complete":break
                time.sleep(.1)
        self.assertTrue(all(i["status"]=="failed" for i in r["items"]))
        self.assertEqual(self.client.get("/api/me").json()["balance"],2)
        self.assertEqual(sum(row["delta"] for row in self.client.get("/api/ledger").json()),2)
    def test_cancel_refund_and_csv(self):
        code=self.post("admin/codes",{"credits":8,"count":1}).json()["codes"][0]
        self.post("redeem",{"code":code})
        aid=self.post("accounts",{"platform":"zhixue","alias":"cancel"}).json()["id"]
        data={"title":"模拟取消","account":str(aid),"rubric":"测试","max_score":"15","demo_count":"8"}
        with patch.object(m,"evaluate",side_effect=lambda r:(time.sleep(.4) or (1,"=unsafe"))):
            jid=self.client.post("/api/jobs",data=data,headers=self.headers).json()["id"]
            r=self.post(f"jobs/{jid}/cancel",{})
            self.assertEqual(r.status_code,200)
            self.assertGreaterEqual(r.json()["refunded"],7)
            for _ in range(30):
                j=self.client.get(f"/api/jobs/{jid}").json()
                if j["job"]["status"]=="cancelled": break
                time.sleep(.1)
            self.assertEqual(j["job"]["status"],"cancelled")
            self.assertEqual(self.client.get("/api/me").json()["balance"],sum(x["status"]=="cancelled" for x in j["items"]))
            self.assertEqual(self.post(f"jobs/{jid}/cancel",{}).status_code,409)
            csv=self.client.get(f"/api/jobs/{jid}/csv")
            self.assertEqual(csv.status_code,200)
            self.assertIn("答卷序号",csv.text)
            if any(x["status"]=="done" for x in j["items"]):
                self.assertIn("'=unsafe",csv.text)
if __name__=="__main__":unittest.main()
