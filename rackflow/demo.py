"""End-to-end demonstration of the two-cabinet drying-rack turnover backend.

Act 1 launches two REAL cabinet server subprocesses (甲柜 A / 乙柜 B) with
independent SQLite files and ports, walks the required story over HTTP, kills
cabinet A to simulate a disconnect, performs the cross-cabinet receipt and
re-lending at B from the carried credential, restarts A, and shows eventual
convergence.

Act 2 runs the receive-versus-change-back race in-process with a fault bus and
prints both possible orderings and their outcomes.

Run::

    cd /workspace
    python3 -m rackflow.demo
    python3 -m rackflow.demo --workdir /tmp/rack-demo   # keep the files
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .node import CabinetNode
from .transport import FaultyTransport, InProcessTransport
from .errors import RackError

REPO_ROOT = Path(__file__).resolve().parent.parent
SECRET = "demo-shared-secret"


# ---------------------------------------------------------------------------
# tiny HTTP helper
# ---------------------------------------------------------------------------

class Http:
    def __init__(self, port: int):
        self.port = port

    def call(self, method: str, path: str, body=None, headers=None):
        payload = None
        hdrs = {"Accept": "application/json"}
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json; charset=utf-8"
        if headers:
            hdrs.update(headers)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            data = json.loads(raw.decode("utf-8")) if raw else None
            return resp.status, data
        finally:
            conn.close()

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body):
        return self.call("POST", path, body)

    def wait_health(self, cab: str, timeout: float = 20):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                status, data = self.get("/health")
                if status == 200 and data.get("cabinet") == cab:
                    return
                last = data
            except OSError as exc:
                last = exc
            time.sleep(0.2)
        raise RuntimeError(f"cabinet {cab} not healthy: {last}")


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def ok(cond: bool, message: str) -> None:
    if not cond:
        raise AssertionError("断言失败: " + message)
    print(f"    ✓ {message}")


def step(title: str) -> None:
    print(f"\n── {title}")


# ---------------------------------------------------------------------------
# Act 1: real subprocess pair + partition story
# ---------------------------------------------------------------------------

def run_act_one(workdir: Path) -> None:
    print("\n########## 第一幕：真实双柜进程 + 甲柜断线异地收架与再出借 ##########")
    (workdir / "rack_roster.json").write_text(json.dumps({
        "racks": [
            {"code": "R-01", "home_cabinet": "A"},
            {"code": "R-02", "home_cabinet": "A"},
            {"code": "R-03", "home_cabinet": "B"},
        ]
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    port_a, port_b = free_port(), free_port()
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    common = [sys.executable, "-m", "rackflow.server", "--secret", SECRET,
              "--seed", str(workdir / "rack_roster.json"),
              "--relay-interval", "1"]
    log_a = open(workdir / "cabinet-a.log", "wb")
    log_b = open(workdir / "cabinet-b.log", "wb")
    proc_a = subprocess.Popen(
        common + ["--cabinet", "A", "--db", str(workdir / "a.sqlite3"),
                  "--port", str(port_a), "--peer", f"B=http://127.0.0.1:{port_b}"],
        cwd=str(REPO_ROOT), env=env, stdout=log_a, stderr=subprocess.STDOUT)
    proc_b = subprocess.Popen(
        common + ["--cabinet", "B", "--db", str(workdir / "b.sqlite3"),
                  "--port", str(port_b), "--peer", f"A=http://127.0.0.1:{port_a}"],
        cwd=str(REPO_ROOT), env=env, stdout=log_b, stderr=subprocess.STDOUT)
    api_a, api_b = Http(port_a), Http(port_b)
    try:
        api_a.wait_health("A")
        api_b.wait_health("B")
        print(f"    甲柜 A : http://127.0.0.1:{port_a}  db={workdir/'a.sqlite3'}")
        print(f"    乙柜 B : http://127.0.0.1:{port_b}  db={workdir/'b.sqlite3'}")
        print(f"    日志   : {workdir/'cabinet-a.log'} / cabinet-b.log")

        step("1. 开张查询：两柜各自的起始库存")
        sa, da = api_a.get("/racks")
        sb, db_ = api_b.get("/racks")
        ok(sa == 200 and {r["rack"] for r in da["racks"]} == {"R-01", "R-02"},
           "甲柜起始可借 R-01、R-02（每件只有一个起始归属）")
        ok(sb == 200 and {r["rack"] for r in db_["racks"]} == {"R-03"},
           "乙柜起始可借 R-03")

        step("2. 联网时办理两笔跨柜借用（借用人 + 归还柜），取得交接凭据")
        s, b1 = api_a.post("/loans", {"request_id": "DEMO-B1", "rack": "R-01",
                                      "borrower": "甲工位·王同学", "return_cabinet": "B"})
        ok(s == 201 and b1["cross"]["sync"] == "sent", f"R-01 借出至乙柜，约定已同步（{b1['loan']['loan_no']}）")
        s, b2 = api_a.post("/loans", {"request_id": "DEMO-B2", "rack": "R-02",
                                      "borrower": "甲工位·李同学", "return_cabinet": "B"})
        ok(s == 201, f"R-02 借出至乙柜（{b2['loan']['loan_no']}）")
        tok1, tok2 = b1["cross"]["credential"], b2["cross"]["credential"]
        loan_a1, loan_a2 = b1["loan"]["loan_no"], b2["loan"]["loan_no"]

        step("3. 甲柜停机（模拟断线/分别停机）")
        proc_a.terminate()
        proc_a.wait(timeout=10)
        log_a.close()
        try:
            api_a.get("/health")
            a_down = False
        except OSError:
            a_down = True
        ok(a_down, "甲柜进程已停止，端口无响应；乙柜仍在服务")

        step("4. 乙柜凭随架交接凭据异地收架（甲柜无需在线）")
        s, r1 = api_b.post("/racks/R-01/receive", {
            "request_id": "DEMO-R1", "credential": tok1,
            "inspection": "passed", "inspector": "乙柜·赵验收"})
        ok(s == 201 and r1["rack"]["status"] == "available",
           f"R-01 收架合格 {r1['receipt']['receipt_no']}，进入乙柜可借库存")
        s, r2 = api_b.post("/racks/R-02/receive", {
            "request_id": "DEMO-R2", "credential": tok2,
            "inspection": "pending", "inspector": "乙柜·赵验收"})
        ok(s == 201 and r2["rack"]["status"] == "receive_pending",
           "R-02 登记为接收待检，留在乙柜")
        s, blocked = api_b.post("/loans", {"request_id": "DEMO-TRY", "rack": "R-02",
                                            "borrower": "急借", "return_cabinet": "B"})
        ok(s == 409 and blocked["error"]["code"] == "rack_not_borrowable",
           "待检架借出被拒绝（复检合格前不可借）")
        s, ir = api_b.post("/racks/R-02/reinspect",
                           {"request_id": "DEMO-I2", "result": "passed",
                            "inspector": "乙柜·钱复检"})
        ok(s == 200 and ir["rack"]["status"] == "available", "R-02 复检合格 → 可借")

        step("5. 乙柜再次出借 R-01（下一位学生）")
        s, relend = api_b.post("/loans", {"request_id": "DEMO-B3", "rack": "R-01",
                                           "borrower": "乙工位·周同学",
                                           "return_cabinet": "B"})
        ok(s == 201 and relend["loan"]["loan_no"] == "LOAN-B-0001",
           f"R-01 在乙柜再次借出：新借单 {relend['loan']['loan_no']}，旧单 {loan_a1} 仍可查")

        step("6. 重送同一收架请求号：查回初次结果，不重复加库存")
        s, replay = api_b.post("/racks/R-01/receive", {
            "request_id": "DEMO-R1", "credential": tok1,
            "inspection": "passed", "inspector": "乙柜·赵验收"})
        ok(s == 201 and replay["receipt"]["receipt_no"] == r1["receipt"]["receipt_no"],
           "幂等返回第一次收架记录")

        step("7. 甲柜用同一数据库重启；乙柜重发排队的结算消息")
        log_a = open(workdir / "cabinet-a.log", "ab")
        proc_a = subprocess.Popen(
            common + ["--cabinet", "A", "--db", str(workdir / "a.sqlite3"),
                      "--port", str(port_a), "--peer", f"B=http://127.0.0.1:{port_b}"],
            cwd=str(REPO_ROOT), env=env, stdout=log_a, stderr=subprocess.STDOUT)
        api_a.wait_health("A")
        ok(True, "甲柜重启完成，SQLite 持久记录保留")
        # Give the background relay a moment, then flush explicitly.
        time.sleep(0.5)
        s, relay = api_b.post("/admin/relay", {})
        kinds = [d["kind"] for d in relay["delivered"]]
        ok("settlement" in kinds, f"乙柜 outbox 重发成功（{kinds}）")

        step("8. 甲柜最终查到异地归还柜与验收结果；已转出的架不会回潮为可借")
        s, ra1 = api_a.get("/racks/R-01")
        ok(ra1["status"] == "transferred_out" and ra1["location_cabinet"] == "B"
           and ra1["inspection"] == "passed",
           f"甲柜 R-01 = {ra1['status_text']}，归还柜=乙，验收=合格")
        s, la1 = api_a.get(f"/loans/{loan_a1}")
        ok(la1["status"] == "closed_cross"
           and la1["close_detail"]["return_cabinet"] == "B",
           f"旧借单 {loan_a1} 已异地办结并记录归还柜/验收")
        s, ra2 = api_a.get("/racks/R-02")
        ok(ra2["status"] == "transferred_out", "甲柜 R-02 = 已转出")
        s, denied = api_a.post("/loans", {"request_id": "DEMO-A-AGAIN", "rack": "R-01",
                                          "borrower": "甲", "return_cabinet": "A"})
        ok(s == 409 and denied["error"]["code"] == "rack_not_borrowable",
           "甲柜试图再次借出 R-01 被拒（即使乙柜已再次借出该架）")
        s, rb1 = api_b.get("/racks/R-01")
        ok(rb1["status"] == "on_loan" and rb1["current_loan_no"] == "LOAN-B-0001",
           "乙柜侧 R-01 仍是新借单 LOAN-B-0001 的在借状态")
        print("\n    第一幕通过：断线异地收架 → 复检/合格 → 再出借 → 原柜最终一致且不回潮。")
    finally:
        for proc in (proc_a, proc_b):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
        for fh in (log_a, log_b):
            try:
                fh.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Act 2: deterministic race in-process with a fault bus
# ---------------------------------------------------------------------------

def run_act_two(workdir: Path) -> None:
    print("\n########## 第二幕：收架与改回竞争（故障总线，两种受理顺序） ##########")
    dir_a = str(workdir / "race-a.sqlite3")
    dir_b = str(workdir / "race-b.sqlite3")
    A = CabinetNode("A", dir_a, secret=SECRET, auto_relay=False)
    B = CabinetNode("B", dir_b, secret=SECRET, auto_relay=False)
    bus = FaultyTransport(InProcessTransport({"A": A, "B": B}))
    A.transport, B.transport = bus, bus
    try:
        # ---- Order A: receive first, change-back fails -------------------
        step("顺序 A：乙柜先收架，迟到的改回取消被拒 → 改回明确失败")
        A.register_racks({"racks": [{"code": "R-10", "home_cabinet": "A"}]})
        bp, st = A.borrow_rack({"request_id": "DEMO2-B1", "rack": "R-10",
                                "borrower": "竞争学生", "return_cabinet": "B"})
        assert st == 201
        A.relay_outbox()  # agreement push online
        token = bp["cross"]["credential"]
        loan_no = bp["loan"]["loan_no"]
        cb, st = A.apply_changeback({"request_id": "DEMO2-CB1", "loan_no": loan_no,
                                     "reason": "改回甲柜"})
        assert st == 201 and cb["changeback"]["status"] == "pending"
        print("    改回申请待处理；取消消息暂未送达乙柜")
        rcv, st = B.receive_rack({"request_id": "DEMO2-R1", "rack": "R-10",
                                  "credential": token, "inspection": "passed"})
        assert st == 201
        ok(rcv["rack"]["status"] == "available", "乙柜收架先受理，R-10 进入可借")
        A.relay_outbox()  # deliver cancellation now
        cb_view = A.get_changeback(cb["changeback"]["change_no"])
        ok(cb_view["status"] == "failed"
           and cb_view["detail"]["decision"] == "already_received",
           "乙柜答复已收架 → 改回申请明确失败")
        B.relay_outbox()
        ok(A.get_rack("R-10")["status"] == "transferred_out",
           "结算后甲柜 R-10 = 已转出")

        # ---- Order B: change-back completes first, old credential rejected -
        step("顺序 B：改回先办妥，旧凭据送到乙柜被拒绝，架回甲柜")
        A.register_racks({"racks": [{"code": "R-11", "home_cabinet": "A"}]})
        bp2, st = A.borrow_rack({"request_id": "DEMO2-B2", "rack": "R-11",
                                 "borrower": "竞争学生", "return_cabinet": "B"})
        assert st == 201
        A.relay_outbox()
        token2 = bp2["cross"]["credential"]
        loan_no2 = bp2["loan"]["loan_no"]
        cb2, st = A.apply_changeback({"request_id": "DEMO2-CB2",
                                      "loan_no": loan_no2})
        assert st == 201
        A.relay_outbox()  # cancellation decided at B before any receipt
        cb2_view = A.get_changeback(cb2["changeback"]["change_no"])
        ok(cb2_view["status"] == "completed", "改回在竞争中先办妥")
        try:
            B.receive_rack({"request_id": "DEMO2-R2", "rack": "R-11",
                            "credential": token2, "inspection": "passed"})
            raise AssertionError("旧凭据应当被拒绝")
        except RackError as exc:
            ok(exc.code == "credential_revoked",
               f"旧凭据收架被拒：{exc.code}（{exc.message}）")
        recv, st = A.receive_rack({"request_id": "DEMO2-RA", "rack": "R-11",
                                   "loan_no": loan_no2, "inspection": "passed"})
        ok(st == 201 and recv["rack"]["status"] == "available",
           "架按改回安排回甲柜收架合格，重新可借")
        print("\n    第二幕通过：竞争结果由指定柜的完整受理顺序唯一决定，")
        print("    重复/迟到/乱序消息由 request_id、message_id 与状态机共同吸收。")
    finally:
        A.close()
        B.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="烘干架双柜周转端到端演示")
    parser.add_argument("--workdir", default=None,
                        help="演示工作目录（默认自动创建临时目录并保留路径输出）")
    args = parser.parse_args(argv)
    workdir = Path(args.workdir) if args.workdir else Path(
        tempfile.mkdtemp(prefix="rackflow-demo-"))
    workdir.mkdir(parents=True, exist_ok=True)
    print(f"rackflow 演示工作目录: {workdir}")
    run_act_one(workdir)
    run_act_two(workdir)
    print("\n================ DEMO OK ================")
    print("自动化测试：python3 -m unittest discover -s tests -v")
    print("调用说明：docs/RACK_API.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
