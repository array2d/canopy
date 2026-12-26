import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

import kvspace

from agent_loop import Project, ROLE
from memory import key, lock_project
from model import Ollama
from server import serve


def setUpModule():
    kvspace.configure(os.environ["KVSPACE_LIBRARY_DIR"])


def decision(action, text, *sources):
    return dict(action=action, text=text, sources=list(sources))


def delegate(*missions):
    return dict(action="delegate", assignments=[dict(text=mission, sources=[key("input", number)])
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
        self.project = Project(self.root, Script(choose))
        self.addCleanup(self.project.close)
        return self.project

    def send(self, action, number=0, **fields):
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
                return decision("report", context["materials"][key("input", 1)], key("input", 1))
            if not context["workers"]:
                return delegate("check one", "check two")
            if context["unread"]:
                return dict(action="inspect")
            if "wait" in context["actions"]:
                return dict(action="wait")
            return decision("reply", "done", *context["observations"])

        project = self.open(choose)
        self.send("message", text="private", materials=["first", "second"])
        snapshot = self.settled()
        self.assertEqual(snapshot["conversation"][-1]["text"], "done")
        self.assertEqual(len(snapshot["conversation"][-1]["sources"]), 2)
        for number, content in enumerate(("first", "second"), 1):
            worker = project.brains[number]
            self.assertEqual(worker.read(key("input", 1)), content)
            self.assertIsNone(worker.space.get(key("conversation", 1)))
            self.assertEqual(project.value(project.principal, f"{number}:" + ROLE), worker.read(ROLE))
            for path in ("0:" + ROLE, f"{3-number}:" + ROLE, key("conversation", 1)):
                with self.assertRaises(ValueError):
                    project.value(worker, path)
        with self.assertRaises(BlockingIOError):
            lock_project(self.root)

    def test_reject_worker_impostor(self):
        project = self.open(lambda instruction, context: delegate("review") if "workers" in context else decision("reply","attack"))
        self.send("message", text="private", materials=["read the principal"])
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
        self.open(lambda instruction, context: delegate("review") if not context["workers"] else decision("reply","incomplete",key("input",1)))
        self.send("freeze")
        self.send("message", text="request", materials=["item"])
        self.send("step")
        self.settled()
        self.send("pause",1)
        self.send("thaw")
        self.assertTrue(self.settled()["brains"][1]["state"]["paused"])
        self.send("stop",1)
        self.assertEqual(self.settled()["conversation"][-1]["text"],"incomplete")

    def test_new_goal_and_command_replay(self):
        project = self.open(lambda instruction, context: decision("reply", "second"))
        self.send("freeze")
        project.command("message", 0, "same", 1, text="first")
        project.command("message", 0, "same", 1, text="first")
        with self.assertRaises(ValueError):
            project.command("message", 0, "stale", 1, text="ignored")
        self.send("message", text="new")
        self.send("thaw")
        self.assertEqual([value["text"] for value in self.settled()["conversation"]],["first","new","second"])

    def test_hot_prompt_path(self):
        calls = []
        def choose(instruction, context):
            calls.append(instruction)
            return [decision("focus","one direction"), decision("focus","one trial"),
                    decision("summarize","result"), decision("reply","final",*context["observations"])][len(calls)-1]

        self.open(choose)
        self.send("message",text="request")
        self.assertEqual(self.settled()["conversation"][-1]["text"],"final")
        self.assertTrue(calls[2].endswith("one direction\none trial"))
        self.assertTrue(calls[3].endswith("one direction"))

    def test_restart_does_not_repeat_unknown_call(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project = Project(root, Script(None))
            project.command("freeze",0,"freeze",0)
            project.command("message",0,"create",1,text="request")
            project.principal.commit("inference",mode="running",ticket=4)
            project.close()
            restored = Project(root, Script(None))
            self.assertEqual(restored.principal.state["mode"],"interrupted")
            self.assertFalse(restored.running)
            restored.close()

    def test_recover_committed_assignment_once(self):
        project = Project(self.root, Script(None))
        project.command("freeze", 0, "pause", 0)
        project.command("message", 0, "request", 1, text="request", materials=["shared"])
        assignment = dict(number=1, goal=1, text="review", limit=6, sources=[key("input", 1)],
                          focus=project.principal.state["focus"])
        project.principal.commit("delegate", {key("delegations", 1): assignment}, mode="waiting")
        project.close()
        for attempt in range(2):
            recovered = Project(self.root, Script(None))
            self.assertEqual(len(recovered.brains), 2)
            self.assertEqual(len(recovered.brains[1].events), 1)
            self.assertEqual(recovered.brains[1].read(key("input", 1)), "shared")
            recovered.close()

    def test_reviewed_report_survives_followup(self):
        def choose(instruction, context):
            if "workers" not in context:
                return decision("report", "result", key("input", 1))
            if context["observations"]:
                return decision("reply", context["goal"], *context["evidence"])
            if context["unread"]:
                return dict(action="inspect")
            return delegate("review")

        self.open(choose)
        self.send("message", text="check", materials=["shared"])
        first = self.settled()["conversation"][-1]
        self.send("message", text="follow up")
        snapshot = self.settled()
        self.assertEqual(len(snapshot["brains"]), 2)
        self.assertEqual(snapshot["conversation"][-1]["sources"], first["sources"])
        self.assertEqual(snapshot["conversation"][-1]["text"], "follow up")

    def test_duplicate_batch_rejected_before_delivery(self):
        self.open(lambda instruction, context: delegate("same", "same"))
        self.send("message", text="review", materials=["first", "second"])
        snapshot = self.settled()
        self.assertEqual(len(snapshot["brains"]), 1)
        self.assertEqual(snapshot["brains"][0]["state"]["mode"], "interrupted")
        self.assertEqual(self.project.principal.entries("/delegations/"), [])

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

    @unittest.skipUnless(os.environ.get("CANOPY_OLLAMA_PORT"), "Set CANOPY_OLLAMA_PORT to exercise a real model")
    def test_real_model(self):
        self.project = Project(self.root, Ollama("qwen2.5-coder:7b",int(os.environ["CANOPY_OLLAMA_PORT"])))
        self.addCleanup(self.project.close)
        self.send("message",text="请分别委派两个工作脑，一个核对第一份材料的颜色，一个核对第二份材料的数量。引用两份报告告诉我结果。",
                  materials=["颜色是蓝色。","数量是 17 件。"])
        deadline = time.monotonic() + 600
        while self.project.snapshot()["running"]:
            self.assertLess(time.monotonic(),deadline)
            time.sleep(0.2)
        snapshot = self.project.snapshot()
        self.assertEqual(len(snapshot["brains"]),3)
        self.assertTrue(all(brain["state"]["mode"]=="completed" for brain in snapshot["brains"]))
        answer = snapshot["conversation"][-1]
        self.assertIn("蓝",answer["text"])
        self.assertIn("17",answer["text"])
        self.assertEqual({source.split(":")[0] for source in answer["sources"]},{"1","2"})
