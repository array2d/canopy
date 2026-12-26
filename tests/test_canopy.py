import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import kvspace

from agent_loop import Project, ROLE
from memory import key, lock_project, parse_signature
from model import Configuration, Model
from server import serve


def setUpModule():
    kvspace.configure(os.environ["KVSPACE_LIBRARY_DIR"])


def decision(action, text, *sources):
    if action in ("report", "reply"):
        return dict(action=action, outputs={"答复": text}, sources=list(sources))
    return dict(action=action, text=text, sources=list(sources))


def delegate(*missions):
    return dict(action="delegate", assignments=[dict(name="核对", text=mission, sources=[f"材料{number}"], writes=["答复"])
                                                for number, mission in enumerate(missions, 1)])


class Script:
    name = "test"

    def __init__(self, choose):
        self.choose = choose

    def complete(self, instruction, context):
        return self.choose(instruction, context), dict(input=5, output=3, milliseconds=1, model=self.name)


class Run(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def open(self, choose):
        replacement = patch.object(Model, "complete", Script(choose).complete)
        replacement.start()
        self.addCleanup(replacement.stop)
        self.project = Project(self.root)
        self.addCleanup(self.project.close)
        return self.project

    def send(self, action, number=0, **fields):
        if action == "message":
            bindings = fields.setdefault("bindings", {})
            fields.setdefault("signature", "rwfunc 测试(" + ", ".join(bindings) + ") -> (答复)")
        revision = self.project.snapshot()["revision"]
        self.project.command(action, number, f"command-{revision}", revision, **fields)

    def settled(self):
        deadline = time.monotonic() + 5
        while self.project.snapshot()["running"]:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.005)
        return self.project.snapshot()

    def test_two_databases_and_claims(self):
        def choose(instruction, context):
            if "workers" not in context:
                self.assertNotIn("private", instruction)
                self.assertNotIn("private", str(context))
                self.assertNotIn("reply", context["actions"])
                name, = context["materials"]
                return decision("report", context["materials"][name], name)
            if not context["workers"]:
                return delegate("check one", "check two")
            if context["unread"]:
                return dict(action="inspect")
            if "wait" in context["actions"]:
                return dict(action="wait")
            return decision("reply", "done", *context["observations"])

        project = self.open(choose)
        self.send("message", text="private", bindings={"材料1":"first", "材料2":"second"})
        snapshot = self.settled()
        self.assertEqual(snapshot["conversation"][-1]["outputs"]["答复"], "done")
        self.assertEqual(len(snapshot["conversation"][-1]["sources"]), 2)
        for number, content in enumerate(("first", "second"), 1):
            worker = project.brains[number]
            self.assertEqual(worker.read(key("arguments", 1) + f"/材料{number}"), content)
            self.assertIsNone(worker.space.get(key("conversation", 1)))
            self.assertEqual(project.value(project.principal, f"{number}:" + ROLE), worker.read(ROLE))
            for path in ("0:" + ROLE, f"{3-number}:" + ROLE, key("conversation", 1)):
                with self.assertRaises(ValueError):
                    project.value(worker, path)
        with self.assertRaises(BlockingIOError):
            lock_project(self.root)

    def test_reject_worker_impostor(self):
        project = self.open(lambda instruction, context: delegate("review") if "workers" in context else decision("reply","attack"))
        self.send("message", text="private", bindings={"材料1":"read the principal"})
        self.assertEqual(self.settled()["brains"][1]["state"]["mode"], "interrupted")
        self.assertEqual(len(project.snapshot()["conversation"]), 1)
        self.assertFalse(project.brains[1].entries("/reports/"))

    def test_late_output_and_one_step(self):
        release = threading.Event()
        entered = threading.Event()

        def choose(instruction, context):
            entered.set()
            release.wait(3)
            return decision("reply", "answer")

        self.open(choose)
        self.send("message", text="request")
        self.assertTrue(entered.wait(2))
        self.send("freeze")
        release.set()
        snapshot = self.settled()
        self.assertEqual(snapshot["events"][-1]["action"], "discarded")
        self.assertEqual(len(snapshot["conversation"]), 1)
        self.send("step")
        snapshot = self.settled()
        self.assertTrue(snapshot["brains"][0]["state"]["frozen"])
        self.assertEqual(len(snapshot["conversation"]), 2)
        self.assertEqual(sum(event["usage"] is not None for event in snapshot["events"]), 2)

    def test_independent_pause_and_stop(self):
        self.open(lambda instruction, context: delegate("review") if not context["workers"] else decision("reply","incomplete","材料1"))
        self.send("freeze")
        self.send("message", text="request", bindings={"材料1":"item"})
        self.send("step")
        self.settled()
        self.send("pause",1)
        self.send("thaw")
        self.assertTrue(self.settled()["brains"][1]["state"]["paused"])
        self.send("stop",1)
        self.assertEqual(self.settled()["conversation"][-1]["outputs"]["答复"],"incomplete")

    def test_new_goal_and_command_replay(self):
        project = self.open(lambda instruction, context: decision("reply", "second"))
        self.send("freeze")
        project.command("message", 0, "same", 1, text="first", signature="rwfunc 测试() -> (答复)", bindings={})
        project.command("message", 0, "same", 1, text="first", signature="rwfunc 测试() -> (答复)", bindings={})
        with self.assertRaises(ValueError):
            project.command("message", 0, "stale", 1, text="ignored")
        self.send("message", text="new")
        self.send("thaw")
        conversation = self.settled()["conversation"]
        self.assertEqual([value["text"] for value in conversation[:2]], ["first","new"])
        self.assertEqual(conversation[-1]["outputs"], {"答复": "second"})

    def test_hot_prompt_path(self):
        calls = []
        def choose(instruction, context):
            calls.append(instruction)
            return [decision("focus","one direction"), decision("focus","one trial"),
                    decision("summarize","result"), decision("reply","final",*context["observations"])][len(calls)-1]

        self.open(choose)
        self.send("message",text="request")
        self.assertEqual(self.settled()["conversation"][-1]["outputs"]["答复"],"final")
        self.assertTrue(calls[2].endswith("one direction\none trial"))
        self.assertTrue(calls[3].endswith("one direction"))

    def test_restart_does_not_repeat_unknown_call(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project = Project(root)
            project.command("freeze",0,"freeze",0)
            project.command("message",0,"create",1,text="request",signature="rwfunc 测试() -> (答复)", bindings={})
            project.principal.commit("inference",mode="running",ticket=4)
            project.close()
            restored = Project(root)
            self.assertEqual(restored.principal.state["mode"],"interrupted")
            self.assertFalse(restored.running)
            restored.close()

    def test_recover_committed_assignment_once(self):
        project = Project(self.root)
        project.command("freeze", 0, "pause", 0)
        project.command("message", 0, "request", 1, text="request", signature="rwfunc 测试(材料) -> (答复)", bindings={"材料":"shared"})
        assignment = dict(number=1, goal=1, text="review", limit=6, task=parse_signature("rwfunc 核对(材料) -> (报告)"),
                          inputs={"材料": key("arguments", 1) + "/材料"},
                          focus=project.principal.state["focus"])
        project.principal.commit("delegate", {key("delegations", 1): assignment}, mode="waiting")
        project.close()
        for attempt in range(2):
            recovered = Project(self.root)
            self.assertEqual(len(recovered.brains), 2)
            self.assertEqual(len(recovered.brains[1].events), 1)
            self.assertEqual(recovered.brains[1].read(key("arguments", 1) + "/材料"), "shared")
            recovered.close()

    def test_duplicate_batch_rejected_before_delivery(self):
        self.open(lambda instruction, context: delegate("same", "same"))
        self.send("message", text="review", bindings={"材料1":"first", "材料2":"second"})
        snapshot = self.settled()
        self.assertEqual(len(snapshot["brains"]), 1)
        self.assertEqual(snapshot["brains"][0]["state"]["mode"], "interrupted")
        self.assertEqual(self.project.principal.entries("/delegations/"), [])

    def test_directory_publication_and_explicit_reuse(self):
        clues = [{"path":"铜钥匙", "text":"37"}, {"path":"灯塔/明信片", "text":"不要开灯"}]
        history = []

        def choose(instruction, context):
            history.append(context)
            outputs = [{"正文":"秦雾打开了铁柜。", "伏笔/":clues}, {"正文":"她放下钥匙。"},
                       {"答案":"37"}][len(history) - 1]
            return dict(action="reply", outputs=outputs, sources=list(context["materials"]))

        project = self.open(choose)
        self.send("message", text="写作", signature="rwfunc 续写章节(人物/) -> (正文, 伏笔/)",
                  bindings={"人物/":[dict(path="秦雾",text="天生失聪")]})
        reply = self.settled()["conversation"][-1]
        self.assertEqual(reply["outputs"]["伏笔/"], clues)
        root = reply["results"]["伏笔/"]
        self.assertEqual(project.node(0,root+"灯塔/明信片")["value"], "不要开灯")
        self.assertEqual(project.principal.space.get(root+"铜钥匙")[16:18], b"37")
        self.assertEqual(len({project.principal.published[root + item["path"]] for item in clues}), 1)
        self.send("message", text="改写", signature="rwfunc 改写(线索/) -> (inplace 正文)",
                  bindings={"线索/":{"source":root}, "正文":{"source":reply["results"]["正文"]}})
        second = self.settled()["conversation"][-1]
        self.assertEqual(history[1]["materials"], {"线索/":clues, "正文":"秦雾打开了铁柜。"})
        self.assertEqual(second["outputs"], {"正文":"她放下钥匙。"})
        self.assertEqual(project.principal.read(reply["results"]["正文"]), "秦雾打开了铁柜。")
        self.send("message", text="核对", signature="rwfunc 核对(刻字) -> (答案)",
                  bindings={"刻字":{"source":root+"铜钥匙"}})
        self.settled()
        self.assertEqual(history[2]["materials"], {"刻字":"37"})
        self.assertNotIn("天生失聪",str(history[2]))
        self.assertNotIn("不要开灯",str(history[2]))
        self.assertNotIn("她放下钥匙",str(history[2]))

    def test_reject_invalid_signatures_and_bindings(self):
        project = self.open(None)
        for signature in ["rwfunc 修改(稿) -> (稿)", "rwfunc 修改(人物/) -> (人物)",
                          "rwfunc 修改(inplace 稿) -> (结论)", "rwfunc 写作() -> ()",
                          "rwfunc 写作() -> (输出/, 输出/)", "rwfunc 读(../历史) -> (正文)"]:
            with self.subTest(signature=signature), self.assertRaises(ValueError):
                self.send("message", text="试验", signature=signature)
        for bindings in [{}, {"人物/":"非目录"}, {"人物/":{"source":"/prompt/"}},
                         {"人物/":{"source":"/results/@int64:5/人物/"}}, {"人物/":[], "额外":"值"}]:
            with self.subTest(bindings=bindings), self.assertRaises(ValueError):
                self.send("message", text="试验", signature="rwfunc 写作() -> (inplace 人物/)", bindings=bindings)
        self.assertEqual(project.snapshot()["conversation"], [])

    def test_inplace_directory_keeps_previous_tree(self):
        original = [dict(path="第一卷/开篇", text="渡口"), dict(path="第一卷/旧结局", text="归家")]
        revised = [original[0], dict(path="第二卷/开篇", text="灯塔")]
        def choose(instruction, context):
            self.assertEqual(context["materials"], {"章节/":original})
            return dict(action="reply", outputs={"章节/":revised}, sources=["章节/"])

        project = self.open(choose)
        self.send("message", text="修订", signature="rwfunc 修订() -> (inplace 章节/)", bindings={"章节/":original})
        answer = self.settled()["conversation"][-1]
        self.assertEqual(project.principal.argument(key("arguments", 1) + "/章节/"), original)
        self.assertEqual(project.principal.argument(answer["results"]["章节/"]), revised)
        with self.assertRaises(ValueError):
            self.send("message", text="越界", signature="rwfunc 修订(全书/) -> (inplace 单章)",
                      bindings={"全书/":{"source":answer["results"]["章节/"]},
                                "单章":{"source":answer["results"]["章节/"]+"第一卷/开篇"}})

    def test_failed_delivery_publishes_no_output(self):
        failures = iter([{}, {"正文":"好", "人物/":[], "额外":"无权写"},
                         {"正文":"好", "人物/":[dict(path=path, text="甲") for path in ["甲","../越界"]]},
                         {"正文":"好", "人物/":[dict(path="重复",text="乙")]*2},
                         {"正文":"好", "人物/":[dict(path=path,text="乙") for path in ["甲","甲/乙"]]},
                         {"正文":"好", "人物/":[dict(path="/绝对路径",text="乙")]},
                         {"正文":"好", "人物/":[]}, {"正文":"", "人物/":[dict(path="乙",text="角色")]}])
        project = self.open(lambda instruction, context: dict(action="reply",outputs=next(failures),sources=[]))
        for goal in range(1,9):
            self.send("message", text="试验", signature="rwfunc 试验() -> (正文, 人物/)")
            snapshot = self.settled()
            self.assertEqual(snapshot["brains"][0]["state"]["mode"], "interrupted")
            self.assertEqual(project.principal.entries("/results/"), [])
            self.assertIsNone(project.principal.space.get(key("results",goal)+"/正文"))

    def test_worker_directory_isolation_and_restart(self):
        people = [dict(path="主角/秦雾", text="失聪"), dict(path="秦川", text="失踪")]
        def choose(instruction, context):
            if "workers" not in context:
                self.assertEqual(context["materials"], {"人物/":people})
                self.assertNotIn("保密", str(context))
                return dict(action="report", outputs={"核对/":people}, sources=["人物/"])
            if not context["workers"]:
                return dict(action="delegate", assignments=[dict(name="核对人物",text="复核",sources=["人物/"],writes=["核对/"])])
            if context["unread"]:
                return dict(action="inspect")
            result, = context["observations"].values()
            self.assertEqual(result["outputs"], {"核对/":people})
            return decision("reply", "一致", *context["evidence"])

        with patch.object(Model, "complete", Script(choose).complete):
            self.project = Project(self.root)
            self.send("message", text="审稿", signature="rwfunc 审稿(人物/, 结尾) -> (答复)",
                      bindings={"人物/": people, "结尾":"保密"})
            self.assertEqual(self.settled()["conversation"][-1]["outputs"], {"答复":"一致"})
            self.project.close()
        restored = Project(self.root)
        self.addCleanup(restored.close)
        report = restored.snapshot()["brains"][1]["report"]
        self.assertEqual(report["signature"], "rwfunc 核对人物(人物/) -> (核对/)")
        self.assertEqual(report["outputs"], {"核对/": people})

    def test_panel_controls(self):
        self.open(lambda instruction, context: decision("reply","ok"))
        server = serve(self.project,0)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        connection = http.client.HTTPConnection("127.0.0.1",server.server_port)
        self.addCleanup(connection.close)
        connection.request("GET","/snapshot")
        self.assertEqual(connection.getresponse().status,403)
        connection.request("GET","/")
        response = connection.getresponse()
        cookie = response.getheader("Set-Cookie").split(";")[0]
        self.assertIn(b"Canopy",response.read())
        headers = {"Cookie":cookie,"Content-Type":"application/json","Origin":"https://example.org"}
        body = json.dumps(dict(action="freeze",number=0,command="one",revision=0))
        connection.request("POST","/command",body,headers)
        self.assertEqual(connection.getresponse().status,400)
        headers["Origin"] = "http://127.0.0.1:" + str(server.server_port)
        connection.request("POST","/command",body,headers)
        self.assertTrue(json.load(connection.getresponse())["brains"][0]["state"]["frozen"])
        connection.request("GET", "/configuration", headers=headers)
        configuration = json.load(connection.getresponse())
        configuration["models"]["本地 Qwen"]["apiKey"] = "private-token"
        connection.request("POST", "/configuration", json.dumps(configuration), headers)
        saved = json.load(connection.getresponse())
        self.assertNotIn("private-token", str(saved))
        self.assertEqual(saved["models"]["本地 Qwen"]["keyFrom"], "本地 Qwen")
        saved["models"]["本地 Qwen"]["baseUrl"] = "https://example.org/v1"
        connection.request("POST", "/configuration", json.dumps(saved), headers)
        self.assertEqual(connection.getresponse().status, 400)
        connection.request("GET", "/configuration", headers=headers)
        self.assertNotIn("private-token", connection.getresponse().read().decode())

    def test_configuration_is_private_and_independent(self):
        project = Project(self.root)
        self.addCleanup(project.close)
        data = dict(models={"writer": dict(format="claude", baseUrl="https://api.anthropic.com/v1",
                                           model="writer", apiKey="private-token")},
                    principal="writer", defaultWorker="writer", workbenches={})
        public = project.configure(data)
        project.configure(public)
        path = self.root / "config.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text()), data)
        self.assertNotIn("private-token", str(project.snapshot()))
        with tempfile.TemporaryDirectory() as other:
            self.assertNotIn("writer", Configuration.load(Path(other)).models)
        for invalid in [dict(workbenches={"7": "writer"}), dict(principal="missing"),
                        dict(models={"writer": dict(data["models"]["writer"], format="native")})]:
            with self.assertRaises(ValueError):
                project.configure(dict(public, **invalid))
        self.assertEqual(json.loads(path.read_text()), data)
        public["models"]["writer"]["keyFrom"] = ""
        project.configure(public)
        self.assertFalse(Configuration.load(self.root).for_workbench(0).secret)

    def test_inflight_model_is_fixed(self):
        started = threading.Event()
        release = threading.Event()
        def choose(instruction, context):
            started.set()
            release.wait(3)
            return decision("reply", "answer")

        project = self.open(choose)
        self.send("message", text="first")
        self.assertTrue(started.wait(2))
        data = project.configuration.public()
        data["models"]["本地 Qwen"]["model"] = "replacement"
        project.configure(data)
        release.set()
        snapshot = self.settled()
        self.assertEqual(snapshot["brains"][0]["state"]["model"]["model"], "qwen2.5-coder:7b")
        self.send("message", text="second")
        self.assertEqual(self.settled()["brains"][0]["state"]["model"]["model"], "replacement")

    def test_mixed_protocols_and_workbench_reuse(self):
        requests = []

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers, body))
                context = json.loads(body["messages"][-1]["content"])
                if "workers" not in context:
                    proposal = decision("report", context["goal"], *context["materials"])
                elif not context["workers"]:
                    proposal = dict(action="delegate", assignments=[dict(name="核对", text=name, sources=[source], writes=["答复"])
                                    for name, source in zip(("one", "two"), context["materials"])])
                elif context["unread"]:
                    proposal = dict(action="inspect")
                elif "wait" in context["actions"]:
                    proposal = dict(action="wait")
                else:
                    proposal = decision("reply", "done", *context["evidence"])
                if self.path == "/v1/messages":
                    result = dict(stop_reason="tool_use", usage=dict(input_tokens=11, output_tokens=2),
                                  content=[dict(type="tool_use", name="canopy_action", input=dict(decision=proposal))])
                else:
                    message = dict(content=json.dumps(dict(decision=proposal)))
                    result = dict(choices=[dict(message=message, finish_reason="stop")],
                                  usage=dict(prompt_tokens=13, completion_tokens=5))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

        provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.addCleanup(provider.server_close)
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        self.addCleanup(provider.shutdown)
        address = f"http://127.0.0.1:{provider.server_port}/v1"
        models = {name: dict(format=protocol, baseUrl=address, model=name, apiKey=name + "-secret")
                  for name, protocol in [("main", "openai"), ("reader", "claude"), ("reviewer", "openai")]}
        Configuration(dict(models=models, principal="main", defaultWorker="reader", workbenches={"2": "reviewer"})).save(self.root)
        for iteration in range(2):
            self.project = Project(self.root)
            try:
                self.send("message", text="review", bindings={"材料1":"first", "材料2":"second"})
                snapshot = self.settled()
                self.assertEqual(snapshot["conversation"][-1]["outputs"]["答复"], "done")
                self.assertEqual([brain["workbench"] for brain in snapshot["brains"][-2:]], [1, 2])
                self.assertEqual([brain["report"]["outputs"]["答复"] for brain in snapshot["brains"][-2:]], ["one", "two"])
                self.assertNotIn("-secret", str(snapshot))
                self.assertNotIn(address, str(snapshot))
                for event in snapshot["events"]:
                    if event["usage"]:
                        name = ["main", "reader", "reviewer"][snapshot["brains"][event["brain"]]["workbench"]]
                        self.assertEqual(event["usage"]["model"], name)
                        self.assertEqual(event["usage"]["input"], 11 if name == "reader" else 13)
            finally:
                self.project.close()
        for path, headers, body in requests:
            name = body["model"]
            self.assertNotIn("-secret", str(body))
            if name == "reader":
                self.assertEqual(path, "/v1/messages")
                self.assertEqual(headers["anthropic-version"], "2023-06-01")
                self.assertEqual(headers["x-api-key"], "reader-secret")
                self.assertNotIn("Authorization", headers)
                self.assertTrue(body["system"])
                self.assertTrue(body["tool_choice"]["disable_parallel_tool_use"])
                self.assertIn("decision", body["tools"][0]["input_schema"]["properties"])
            else:
                self.assertEqual(path, "/v1/chat/completions")
                self.assertEqual(headers["Authorization"], "Bearer " + name + "-secret")
                self.assertNotIn("x-api-key", headers)
                self.assertEqual(body["messages"][0]["role"], "system")
                self.assertTrue(body["response_format"]["json_schema"]["strict"])

    @unittest.skipUnless(os.environ.get("CANOPY_OPENAI_PORT"), "Set CANOPY_OPENAI_PORT to exercise a real model")
    def test_real_model(self):
        self.project = Project(self.root)
        data = self.project.configuration.public()
        data["models"]["本地 Qwen"]["baseUrl"] = "http://127.0.0.1:" + os.environ["CANOPY_OPENAI_PORT"] + "/v1"
        self.project.configure(data)
        self.addCleanup(self.project.close)
        self.assertGreater(self.project.configuration.for_workbench(0).test()["output"], 0)
        self.send("message",text="请分别委派两个工作脑，一个核对第一份材料的颜色，一个核对第二份材料的数量。引用两份报告告诉我结果。",
                  bindings={"颜色记录":"颜色是蓝色。","数量记录":"数量是 17 件。"})
        deadline = time.monotonic() + 600
        while self.project.snapshot()["running"]:
            self.assertLess(time.monotonic(),deadline)
            time.sleep(0.2)
        snapshot = self.project.snapshot()
        self.assertEqual(len(snapshot["brains"]),3)
        self.assertTrue(all(brain["state"]["mode"]=="completed" for brain in snapshot["brains"]))
        answer = snapshot["conversation"][-1]
        self.assertIn("蓝",answer["outputs"]["答复"])
        self.assertIn("17",answer["outputs"]["答复"])
        self.assertEqual({source.split(":")[0] for source in answer["sources"]},{"1","2"})
        clues = [dict(path="铜钥匙",text="钥匙上的数字是37。"), dict(path="灯塔/明信片",text="明信片没有邮戳。")]
        self.send("message", text="直接 reply。按原文把每个条目抄到档案目录。逐项保留相对子路径和原文，不得更名或合并。",
                  signature="rwfunc 归档线索(线索/) -> (档案/)", bindings={"线索/":clues})
        while self.project.snapshot()["running"]:
            self.assertLess(time.monotonic(),deadline)
            time.sleep(0.2)
        self.assertCountEqual(self.project.snapshot()["conversation"][-1]["outputs"]["档案/"], clues)
