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

from agent_loop import MINISTER, Project, ROLE
from memory import configure_storage, key, lock_project, parse_signature
from model import Configuration, Model
from server import serve


def setUpModule():
    configure_storage()


def decision(action, text, *sources):
    if action in ("report", "reply"):
        return dict(action=action, outputs={"答复": text}, sources=list(sources))
    return dict(action=action, text=text, sources=list(sources))


def subplan(final, *workers):
    return dict(action="plan", final=final, workers=[dict(signature=signature, text=text) for signature, text in workers])


def plan(final="rwfunc 回答() -> (答复)", *workers, **materials):
    return dict(subplan(final, *workers), materials=[dict(name=name, text=text) for name, text in materials.items()])


def publish(context, value):
    name, = context["writes"]
    return dict(action=context["actions"][0], outputs={name: value}, sources=list(context["materials"]))


def reviews():
    return plan("rwfunc 合并(甲, 乙) -> (答复)", ("rwfunc 初审() -> (甲)", "one"), ("rwfunc 复审() -> (乙)", "two"))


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

    def open(self, choose, **options):
        replacement = patch.object(Model, "complete", Script(choose).complete)
        replacement.start()
        self.addCleanup(replacement.stop)
        self.project = Project(self.root, **options)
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

    def test_parallel_branches_and_out_of_order_directory_join(self):
        overlap = threading.Barrier(2)
        proceeding = threading.Event()
        release = threading.Event()
        people = [dict(path="守塔人/姓名", text="秦雾"), dict(path="守塔人/听力", text="失聪")]

        def choose(instruction, context):
            if context["actions"] == ["plan"]:
                return plan("rwfunc 写开篇(人设核对, 时间线) -> (正文)",
                            ("rwfunc 核对人物(人物/) -> (人设核对)", "复核"),
                            ("rwfunc 整理人物(人物原文) -> (人物/)", "人物"),
                            ("rwfunc 整理事件(事件原文) -> (时间线)", "事件"),
                            人物原文="秦雾失聪", 事件原文="三点熄灯")
            if "reply" in context["actions"]:
                self.assertEqual(context["materials"], {"人设核对":"无误", "时间线":"03:00"})
                return publish(context, "秦雾看见灯灭了。")
            self.assertNotIn("秘密", str(context) + instruction)
            if context["goal"] == "复核":
                self.assertEqual(context["materials"], {"人物/":people})
                proceeding.set()
                return publish(context, "无误")
            overlap.wait(3)
            if context["goal"] == "事件":
                self.assertEqual(context["materials"], {"事件原文":"三点熄灯"})
                release.wait(4)
                return publish(context, "03:00")
            self.assertEqual(context["materials"], {"人物原文":"秦雾失聪"})
            return publish(context, people)

        project = self.open(choose, parallel=2)
        self.send("message", text="秘密，秦雾失聪，三点熄灯。核对后写开篇。")
        try:
            self.assertTrue(proceeding.wait(3))
            self.assertEqual(project.principal.state["mode"], "waiting")
            self.assertEqual(project.brains[3].state["mode"], "running")
        finally:
            release.set()
        snapshot = self.settled()
        reply = snapshot["conversation"][-1]
        self.assertEqual(reply["outputs"], {"正文":"秦雾看见灯灭了。"})
        self.assertEqual({source.split(":")[0] for source in reply["sources"]}, {"1","3"})
        self.assertEqual(project.principal.read(key("delegations", 1))["task"]["providers"], {"人物/":2})
        self.assertEqual(snapshot["brains"][1]["state"]["task"]["providers"], {"人物/":2})
        self.assertEqual(project.brains[1].argument(key("arguments", 1) + "/人物/"), people)
        name = project.brains[2].space.xvalue(key("results", 1) + "/人物/守塔人/姓名")
        self.assertEqual(name.body, "秦雾".encode())
        self.assertEqual(name.get_attr(1), b"[]char/utf8")
        for worker in project.workers():
            self.assertNotIn("providers", worker.state["task"])
            self.assertNotIn("providers", worker.read("/prompt" + key("goals", 1) + "/task"))
            assignment, = [event for event in worker.events if event["action"] == "assigned"]
            self.assertEqual(assignment["changes"]["mode"], "ready")
            self.assertCountEqual(assignment["keys"], worker.entries("/prompt/") + worker.entries("/arguments/"))
            self.assertIsNone(worker.space.get(key("conversation", 1)))
            self.assertEqual(project.value(project.principal, f"{worker.number}:" + ROLE), worker.read(ROLE))
            for path in ("0:" + ROLE, "2:" + ROLE, key("conversation", 1)):
                with self.assertRaises(ValueError):
                    project.value(worker, path)
        with self.assertRaises(BlockingIOError):
            lock_project(self.root)

    def test_native_text_and_event_reopen(self):
        text = "第一行\x00第二行\n秦雾 🌫"
        with patch.object(Model, "complete", Script(lambda instruction, context:
                          plan() if context["actions"] == ["plan"] else publish(context, text)).complete):
            self.project = Project(self.root)
            try:
                self.send("message", text="写作")
                self.settled()
            finally:
                self.project.close()
        project = Project(self.root)
        self.addCleanup(project.close)
        self.assertEqual(project.snapshot()["conversation"][-1]["outputs"]["答复"], text)
        answer = project.principal.record(key("results", 1) + "/答复")
        self.assertEqual(answer.body, text.encode())
        for value in (answer, project.principal.space.xvalue(key("events", 1)), project.minister.record(key("members", 0))):
            self.assertEqual(value.get_attr(1), b"[]char/utf8")

    def test_assignment_copies_only_declared_values_before_execution(self):
        project = self.open(lambda instruction, context: plan("rwfunc 交付(章节/) -> (成稿)",
                            ("rwfunc 修订(要求) -> (inplace 章节/)", "修订章节"), 要求="保留原文", 备注="仅主脑"))
        self.send("freeze")
        body = "第一行\x00第二行\n".encode()
        record = project.principal.space.allocate("/输入", len(body), {1:b"[]char/utf8", 3:b"book"},
                                                  kvspace.KVSPACE_STORAGE_HOST_MEMORY)
        record.body[:] = body
        source = key("results", 1) + "/章节/"
        self.send("message", text="写序章")
        project.principal.commit("reply", {source + "卷一/序章":record}, mode="completed", results={"章节/":source})
        self.send("message", text="保留原文。备注仅主脑。")
        self.send("step")
        self.settled()
        worker = project.brains[1]
        destination = key("arguments", 2) + "/章节/卷一/序章"
        requirement = key("arguments", 2) + "/要求"
        self.assertCountEqual(worker.entries("/arguments/"), [destination, requirement])
        self.assertEqual(worker.space.get(destination), bytes(record))
        self.assertEqual(worker.record(destination).get_attr(3), b"book")
        self.assertNotEqual(worker.record(destination).body_address, project.principal.record(source + "卷一/序章").body_address)
        self.assertEqual(worker.space.get(requirement), project.principal.space.get(requirement))
        self.assertIsNone(worker.space.get(key("arguments", 2) + "/备注"))
        self.assertIsNone(worker.space.get(source + "卷一/序章"))
        self.assertFalse(worker.entries("/turns/"))
        with patch.object(project.principal, "read", side_effect=AssertionError("上行读取")):
            context = project.prepare(worker)["context"]
        self.assertEqual(context["materials"], {"要求":"保留原文", "章节/":[dict(path="卷一/序章", text=body.decode())]})

    def test_registration_replays_each_committed_plan_once(self):
        for boundary in ("registration", "creation"):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                project = self.project = Project(root)
                try:
                    self.send("freeze")
                    self.send("message", text="内部审稿")
                    principal = project.principal
                    call = project.prepare(principal)
                    ticket = len(principal.events) + 1
                    principal.commit("inference", {key("turns", ticket) + "/context":call}, mode="running", ticket=ticket)
                    fault = (patch.object(project.minister, "register", side_effect=InterruptedError)
                             if boundary == "registration" else patch("agent_loop.Brain", side_effect=InterruptedError))
                    with fault, self.assertRaises(InterruptedError):
                        project.apply(principal, ticket, call, reviews(), None)
                    self.assertEqual(len(project.minister.events), 1 if boundary == "registration" else 2)
                    self.assertFalse(project.workers())
                finally:
                    project.close()
                project = Project(root)
                try:
                    minister = project.minister
                    self.assertTrue((root / "q3" / "space").is_file())
                    self.assertEqual([event["action"] for event in minister.events], ["appointed", "registered"])
                    self.assertEqual(minister.events[-1]["keys"], [key("members", 1), key("members", 2)])
                    self.assertEqual(minister.members.keys(), {MINISTER, 0, 1, 2})
                    self.assertEqual(minister.ancestors(MINISTER), (0,))
                    self.assertEqual([worker.state["mode"] for worker in project.workers()], ["ready","ready"])
                    self.assertFalse(project.running)
                    with self.assertRaises(ValueError):
                        minister.register(1, 1, [2])
                    with self.assertRaises(ValueError):
                        minister.register(MINISTER, 1, [3])
                finally:
                    project.close()

    def test_recursive_directory_updates_survive_restart(self):
        original = [dict(path="一卷/序章", text="旧稿")]
        updated = [dict(path="一卷/序章", text="初改")]
        final = [dict(path="一卷/序章", text="定稿")]

        def choose(instruction, context):
            mission = context["goal"]
            if context["actions"] == ["plan"]:
                if mission == "写书":
                    return plan("rwfunc 写书() -> (章节/)")
                return plan("rwfunc 交付(章节/) -> (全书/)", ("rwfunc 总编() -> (inplace 章节/)", "总编"))
            if "plan" in context["actions"]:
                self.assertEqual(context["materials"], {"章节/":original})
                if mission == "总编":
                    return subplan("rwfunc 定稿() -> (inplace 章节/)", ("rwfunc 复审() -> (inplace 章节/)", "复审"))
                if mission == "复审":
                    return subplan("rwfunc 初改(意见) -> (inplace 章节/)", ("rwfunc 初审(章节/) -> (意见)", "初审"))
                return publish(context, "修订序章")
            if mission == "复审":
                self.assertEqual(context["materials"], {"意见":"修订序章","章节/":original})
                return publish(context, updated)
            if mission == "总编":
                self.assertEqual(context["materials"], {"章节/":updated})
                return publish(context, final)
            return publish(context, original if mission == "写书" else context["materials"]["章节/"])

        with patch.object(Model, "complete", Script(choose).complete):
            self.project = Project(self.root, parallel=1)
            try:
                self.send("message", text="写书")
                self.settled()
                self.send("freeze")
                self.send("message", text="审稿")
                for number in (0,1,2):
                    self.send("step", number)
                    self.settled()
                self.assertEqual(self.project.minister.ancestors(3), (0,1,2))
            finally:
                self.project.close()
            self.project = Project(self.root, parallel=1)
            self.addCleanup(self.project.close)
            self.send("thaw")
            snapshot = self.settled()
            self.assertEqual(snapshot["conversation"][-1]["outputs"], {"全书/":final})
            self.assertEqual(snapshot["minister"]["role"], "社会关系部长")
            self.assertEqual(snapshot["minister"]["keys"], [ROLE, *(key("members", number) for number in (0,MINISTER,1,2,3))])
            minister = self.project.minister
            self.assertEqual(len(minister.events), 4)
            for worker in self.project.workers():
                record = self.project.value(self.project.principal, f"{MINISTER}:" + key("members",worker.number))
                self.assertEqual(record, dict(number=worker.number, role="工作脑", parent=worker.number-1, goal=2, workbench=1))
                self.assertLessEqual(minister.events[worker.number]["time"], worker.events[0]["time"])
                for reader, target in ((minister, worker), (worker, minister)):
                    with self.assertRaises(ValueError):
                        self.project.value(reader, f"{target.number}:" + ROLE)
            self.assertEqual([event["brain"] for event in snapshot["events"] if event["action"]=="report"], [3,2,1])
            self.assertEqual(snapshot["brains"][1]["report"]["signature"], "rwfunc 总编() -> (inplace 章节/)")
            self.assertEqual(snapshot["brains"][1]["final"]["signature"], "rwfunc 定稿() -> (inplace 章节/)")
            for worker in self.project.workers():
                self.assertEqual(worker.argument(key("arguments",2) + "/章节/"), original)
                self.assertEqual(sum(event["action"]=="assigned" for event in worker.events), 1)
            for ancestor in range(3):
                self.assertEqual(self.project.value(self.project.brains[ancestor], "3:" + ROLE),
                                 self.project.brains[3].read(ROLE))

    def test_sibling_plans_use_disjoint_names_and_permissions(self):
        overlap = threading.Barrier(2)
        def choose(instruction, context):
            mission = context["goal"]
            if context["actions"] == ["plan"]:
                return plan("rwfunc 合并(甲稿, 乙稿) -> (成稿)", ("rwfunc 撰写(甲) -> (甲稿)", "甲"),
                            ("rwfunc 撰写(乙) -> (乙稿)", "乙"), 甲="甲材料", 乙="乙材料")
            if "reply" in context["actions"]:
                return publish(context, "、".join(context["materials"].values()))
            if mission == "摘录":
                overlap.wait(3)
                return publish(context, next(iter(context["materials"].values())))
            if "plan" in context["actions"]:
                return subplan(f"rwfunc 整理(草稿) -> ({mission}稿)", (f"rwfunc 摘录({mission}) -> (草稿)", "摘录"))
            return publish(context, context["materials"]["草稿"])

        project = self.open(choose)
        self.send("message", text="甲材料和乙材料")
        snapshot = self.settled()
        self.assertEqual(snapshot["conversation"][-1]["outputs"], {"成稿":"甲材料、乙材料"})
        for leaf in [project.brains[3], project.brains[4]]:
            parent = project.parent(leaf)
            other = project.brains[3-parent.number]
            self.assertEqual(project.minister.members[leaf.number]["workbench"], 1)
            self.assertEqual(project.value(parent, f"{leaf.number}:" + ROLE), leaf.read(ROLE))
            self.assertEqual(len(leaf.entries("/arguments/")), 1)
            for reader, target in ((leaf, parent), (other, leaf), (leaf, project.brains[7-leaf.number])):
                with self.assertRaises(ValueError):
                    project.value(reader, f"{target.number}:" + ROLE)

    def test_nested_plan_cannot_expand_its_contract(self):
        attempts = [subplan("rwfunc 交付(草稿) -> (改名)", ("rwfunc 写作() -> (草稿)", "写作")),
                    subplan("rwfunc 交付(草稿) -> (交稿)", ("rwfunc 写作(秘密) -> (草稿)", "写作")),
                    plan("rwfunc 交付(草稿) -> (交稿)", ("rwfunc 写作() -> (草稿)", "写作"), 原文="写作"),
                    subplan("rwfunc 交付(草稿) -> (交稿)", ("rwfunc 写作(草稿二) -> (草稿)", "一"),
                         ("rwfunc 修订(草稿) -> (草稿二)", "二"))]
        def choose(instruction, context):
            if context["actions"] == ["plan"]:
                return plan("rwfunc 汇合(交稿) -> (答复)", ("rwfunc 编辑(原文) -> (交稿)", "写作"),
                            原文="正文", 秘密="保密")
            return candidate
        project = self.open(choose)
        for candidate in attempts:
            with self.subTest(candidate=candidate):
                self.send("message", text="正文，保密")
                snapshot = self.settled()
                self.assertEqual(snapshot["brains"][-1]["state"]["mode"], "interrupted")
                worker, = project.workers()
                self.assertFalse(worker.entries("/delegations/"))

    def test_stopping_a_parent_revokes_only_its_branch(self):
        entered = threading.Event()
        release = threading.Event()
        def choose(instruction, context):
            if context["actions"] == ["plan"]:
                return reviews()
            if context["goal"] == "one":
                return subplan("rwfunc 汇总(材料) -> (甲)", ("rwfunc 采集() -> (材料)", "采集"))
            if context["goal"] == "采集":
                entered.set()
                release.wait(4)
            return publish(context, "完成")
        project = self.open(choose)
        self.send("message", text="双路核对")
        try:
            self.assertTrue(entered.wait(3))
            self.send("stop", 1)
        finally:
            release.set()
        snapshot = self.settled()
        self.assertEqual([brain["state"]["mode"] for brain in snapshot["brains"]],
                         ["blocked", "stopped", "completed", "stopped"])
        self.assertEqual(project.brains[3].events[-1]["action"], "discarded")
        self.assertFalse(project.brains[3].entries("/results/"))

    def test_shared_worker_limit_reserves_the_final_call(self):
        def choose(instruction, context):
            if context["actions"] == ["plan"]:
                return plan("rwfunc 答复(成果) -> (答复)", ("rwfunc 处理() -> (成果)", "拆分"))
            if "plan" in context["actions"]:
                return subplan("rwfunc 汇总(下一项) -> (成果)", ("rwfunc 执行() -> (下一项)", "最后一层"))
            return publish(context, "完成")
        self.open(choose, worker_limit=2, parallel=1)
        self.send("message", text="分层汇总")
        snapshot = self.settled()
        self.assertEqual([brain["state"]["mode"] for brain in snapshot["brains"]], ["completed"] * 3)
        self.assertEqual([event["brain"] for event in snapshot["events"] if event["action"] == "plan"], [0,1])

    def test_invalid_graph_never_delivers(self):
        invalid = [
            plan("rwfunc 缺失(未知) -> (答复)"),
            plan("rwfunc 重复(甲) -> (答复)", ("rwfunc 一() -> (甲)", "一"), ("rwfunc 二() -> (甲)", "二")),
            plan("rwfunc 环(甲) -> (答复)", ("rwfunc 一(乙) -> (甲)", "一"), ("rwfunc 二(甲) -> (乙)", "二")),
            plan("rwfunc 环(甲) -> (答复)", ("rwfunc 一(答复) -> (甲)", "一")),
            plan("rwfunc 丢弃() -> (答复)", ("rwfunc 多余() -> (稿)", "一")),
            plan("rwfunc 修订() -> (inplace 章节/)"),
            plan("rwfunc 混用(甲/) -> (答复)", ("rwfunc 生成() -> (甲)", "一")),
            plan("rwfunc 提取(事实) -> (结论)", 事实="伪造"),
            dict(reviews(), dependencies=[])]
        project = self.open(lambda instruction, context: candidate)
        for candidate in invalid:
            with self.subTest(candidate=candidate):
                self.send("message", text="请求")
                snapshot = self.settled()
                self.assertEqual(snapshot["brains"][0]["state"]["mode"], "interrupted")
                self.assertEqual(project.principal.entries("/delegations/"), [])
                self.assertEqual(project.principal.entries("/arguments/"), [])
                self.assertEqual(len(snapshot["brains"]), 1)
        for signature in ("rwfunc 修改(稿) -> (稿)", "rwfunc 修改(人物/) -> (人物)", "rwfunc 读(../历史) -> (正文)",
                          "rwfunc 修改(inplace 稿) -> (结论)", "rwfunc 写作() -> ()", "rwfunc 写作() -> (目录/, 目录/)"):
            with self.assertRaises(ValueError):
                parse_signature(signature)

    def test_rejected_plan_correction_and_principal_inspection(self):
        def choose(instruction, context):
            if context["actions"] == ["plan"]:
                if "correction" not in context:
                    return plan("rwfunc 总结(缺项) -> (答复)")
                self.assertIn("缺项", context["correction"])
                self.assertEqual(context["rejected"]["final"], "rwfunc 总结(缺项) -> (答复)")
                return plan("rwfunc 总结(校对) -> (答复)", ("rwfunc 校对(原文) -> (校对)", "提取"), 原文="周五")
            if "report" in context["actions"]:
                return publish(context, "五")
            observations = context["observations"]
            if not observations:
                report, = [source for source in context["inspectable"] if ":/reports/" in source]
                return dict(action="inspect", sources=[report, f"{MINISTER}:" + key("members", 1)])
            self.assertEqual(observations[f"{MINISTER}:" + key("members", 1)]["parent"], 0)
            original = "1:" + key("arguments", 1) + "/原文"
            if original not in observations:
                self.assertIn(original, context["inspectable"])
                return dict(action="inspect", sources=[original])
            return decision("reply", observations[original], original)
        project = self.open(choose)
        self.send("message", text="活动时间为周五。")
        self.assertEqual(self.settled()["brains"][0]["state"]["mode"], "interrupted")
        self.assertTrue(project.principal.entries("/turns/")[-1].endswith("/rejected"))
        self.send("resume")
        self.assertEqual(self.settled()["conversation"][-1]["outputs"], {"答复":"周五"})

    def test_inplace_chain_and_explicit_previous_read(self):
        first = [dict(path="卷一/开篇", text="旧稿"), dict(path="卷一/结尾", text="旧结尾")]
        revision = [dict(path="卷一/开篇", text="新稿")]
        plans = iter([plan("rwfunc 撰写() -> (章节/)"),
                      plan("rwfunc 验收(章节/) -> (答复)", ("rwfunc 审阅(章节/) -> (意见)", "审阅"),
                           ("rwfunc 改写(意见) -> (inplace 章节/)", "改写")),
                      plan()])
        calls = []
        def choose(instruction, context):
            if context["actions"] == ["plan"]:
                self.assertNotIn("旧稿", str(context))
                return next(plans)
            calls.append(context["materials"])
            return publish(context, [first, "删结尾", revision, "通过", "新答复"][len(calls)-1])

        project = self.open(choose)
        for text in ("撰写章节", "审阅并改写上一轮的章节，然后验收", "换个话题"):
            self.send("message", text=text)
            self.assertEqual(self.settled()["brains"][0]["state"]["mode"], "completed")
        self.assertEqual(calls, [{}, {"章节/":first}, {"意见":"删结尾", "章节/":first}, {"章节/":revision}, {}])
        self.assertEqual(project.principal.argument(key("results", 1) + "/章节/"), first)

    def test_invalid_delivery_is_atomic(self):
        failures = iter([{"正文":"好"}, {"正文":"好","人物/":[]}, {"正文":"好","人物/":[dict(path="../越界",text="某人")]},
                         {"正文":"好","人物/":[dict(path="甲",text="人")]*2},
                         {"正文":"好","人物/":[dict(path=name,text="人") for name in ("甲","甲/乙")]},
                         {"正文":"好","人物/":[dict(path="/甲",text="人")]}, {"正文":"好","额外":"无","人物/":[]}])
        def choose(instruction, context):
            if context["actions"] == ["plan"]:
                return plan("rwfunc 试验() -> (正文, 人物/)")
            return dict(action="reply", outputs=next(failures), sources=[])
        project = self.open(choose)
        for goal in range(1,8):
            self.send("message", text="试验")
            self.assertEqual(self.settled()["brains"][0]["state"]["mode"], "interrupted")
            self.assertFalse(project.principal.entries("/results/"))
            self.assertIsNone(project.principal.space.get(key("results",goal)+"/正文"))

    def test_interrupted_worker_cannot_reply_or_unblock(self):
        project = self.open(lambda instruction, context: reviews() if context["actions"] == ["plan"]
                            else decision("reply", "forbidden"))
        self.send("message", text="review")
        snapshot = self.settled()
        self.assertEqual([brain["state"]["mode"] for brain in snapshot["brains"]], ["waiting","interrupted","interrupted"])
        self.assertFalse(project.brains[1].entries("/reports/"))
        self.assertEqual(len(snapshot["conversation"]), 1)

    def test_blocked_branch_preserves_independent_work(self):
        def choose(instruction, context):
            if context["actions"] == ["plan"]:
                return plan("rwfunc 汇合(乙, 丙) -> (报告)", ("rwfunc 采样() -> (甲)", "采样"),
                            ("rwfunc 评审(甲) -> (乙)", "评审"), ("rwfunc 分析() -> (丙)", "分析"))
            self.assertEqual(context["goal"], "分析")
            return publish(context, "完成")
        self.open(choose)
        self.send("freeze")
        self.send("message", text="review")
        self.send("step")
        self.settled()
        self.send("pause", 1)
        self.send("thaw")
        self.assertTrue(self.settled()["brains"][1]["state"]["paused"])
        self.send("stop", 1)
        snapshot = self.settled()
        self.assertEqual([brain["state"]["mode"] for brain in snapshot["brains"]], ["blocked","stopped","blocked","completed"])
        self.assertIn("乙", snapshot["conversation"][-1]["text"])
        self.assertFalse(self.project.brains[2].published)
        self.assertFalse(any(event["action"] == "assigned" for event in self.project.brains[2].events))
        self.assertFalse(self.project.principal.entries("/results/"))

    def test_pause_discards_late_plan_and_step_runs_once(self):
        release = threading.Event()
        entered = threading.Event()
        def choose(instruction, context):
            entered.set()
            release.wait(3)
            return reviews()
        self.open(choose)
        self.send("message", text="request")
        self.assertTrue(entered.wait(2))
        self.send("freeze")
        release.set()
        snapshot = self.settled()
        self.assertEqual(snapshot["events"][-1]["action"], "discarded")
        self.assertEqual(len(snapshot["brains"]), 1)
        self.send("step")
        snapshot = self.settled()
        self.assertTrue(snapshot["brains"][0]["state"]["frozen"])
        self.assertEqual(len(snapshot["brains"]), 3)
        self.assertEqual(sum(event["usage"] is not None for event in snapshot["events"]), 2)

    def test_restart_waits_for_missing_input_once(self):
        def choose(instruction, context):
            if context["actions"] == ["plan"]:
                return plan("rwfunc 交付(汇总) -> (答复)", ("rwfunc 初审() -> (甲)", "one"),
                            ("rwfunc 复审() -> (乙)", "two"), ("rwfunc 合并(甲, 乙) -> (汇总)", "合并"))
            if context["goal"] == "合并":
                self.assertEqual(context["materials"], {"甲":"one", "乙":"two"})
            return publish(context, context["goal"])
        with patch.object(Model, "complete", Script(choose).complete):
            self.project = Project(self.root)
            self.send("freeze")
            self.send("message", text="request")
            self.send("step")
            self.settled()
            self.send("step", 2)
            self.settled()
            self.assertFalse(self.project.brains[3].published)
            self.send("pause", 3)
            self.project.brains[1].commit("inference", mode="running", ticket=3)
            self.project.close()
            self.project = Project(self.root)
            self.addCleanup(self.project.close)
            self.send("thaw")
            self.assertFalse(self.project.running)
            self.assertEqual(self.project.brains[1].state["mode"], "interrupted")
            self.assertFalse(self.project.brains[3].published)
            self.send("resume", 1)
            self.settled()
            self.assertTrue(self.project.brains[3].state["paused"])
            self.assertEqual(self.project.brains[3].state["mode"], "ready")
            self.send("resume", 3)
            snapshot = self.settled()
            self.assertEqual(snapshot["conversation"][-1]["outputs"], {"答复":"request"})
            self.assertEqual([event["brain"] for event in snapshot["events"] if event["action"] == "assigned"], [1,2,3])
            self.assertEqual([event["brain"] for event in snapshot["events"] if event["action"] == "report"], [2,1,3])
            self.assertEqual(snapshot["brains"][0]["state"]["task"]["providers"], {"汇总":3})

    def test_replaced_goal_and_command_replay(self):
        def choose(instruction, context):
            if context["actions"] == ["plan"]:
                return reviews() if context["goal"] == "old" else plan()
            return publish(context, context["goal"])
        project = self.open(choose)
        self.send("freeze")
        for attempt in range(2):
            project.command("message", 0, "same", 1, text="old")
        with self.assertRaises(ValueError):
            project.command("message", 0, "stale", 1, text="ignored")
        self.send("step")
        self.settled()
        self.send("message", text="new")
        self.send("thaw")
        snapshot = self.settled()
        self.assertEqual([member["state"]["mode"] for member in snapshot["brains"]], ["completed", "stopped", "stopped"])
        self.assertEqual([item["text"] for item in snapshot["conversation"][:-1]], ["old","new"])
        self.assertEqual(snapshot["conversation"][-1]["outputs"], {"答复":"new"})

    def test_hot_prompt_path(self):
        calls = []
        def choose(instruction, context):
            if context["actions"] == ["plan"]:
                return plan()
            calls.append(instruction)
            return [decision("focus","one direction"), decision("focus","one trial"),
                    decision("summarize","result"), decision("reply","final",*context["observations"])][len(calls)-1]
        self.open(choose)
        self.send("message",text="request")
        self.assertEqual(self.settled()["conversation"][-1]["outputs"]["答复"],"final")
        self.assertTrue(calls[2].endswith("one direction\none trial"))
        self.assertTrue(calls[3].endswith("one direction"))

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
            return plan() if context["actions"] == ["plan"] else decision("reply", "answer")

        project = self.open(choose)
        self.send("message", text="first")
        self.assertTrue(started.wait(2))
        data = project.configuration.public()
        data["models"]["本地 Qwen"]["model"] = "replacement"
        project.configure(data)
        release.set()
        snapshot = self.settled()
        self.assertEqual([event["usage"]["model"] for event in snapshot["events"] if event["usage"]], ["test","test"])
        self.assertEqual([event["changes"]["model"]["model"] for event in snapshot["events"]
                          if event["action"] == "inference"], ["qwen2.5-coder:7b", "replacement"])

    def test_claude_plan_truncation_keeps_usage_without_delegating(self):
        self.project = Project(self.root)
        self.addCleanup(self.project.close)
        settings = dict(format="claude", model="test", baseUrl="https://provider.invalid/v1")
        self.project.configure(dict(models={"test":settings}, principal="test", defaultWorker="test", workbenches={}))
        with patch("model.http.client.HTTPSConnection") as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps(dict(stop_reason="max_tokens", content=[],
                                                         usage=dict(input_tokens=133, output_tokens=4096)))
            self.send("message", text="分工")
            snapshot = self.settled()
            request = json.loads(connection.return_value.request.call_args.args[2])
            self.assertEqual(request["tool_choice"], dict(type="tool", name="plan", disable_parallel_tool_use=True))
            self.assertEqual(request["tools"][0]["input_schema"]["properties"].keys(), {"workers","materials","final"})
            event = snapshot["events"][-1]
            self.assertEqual(event["action"], "interrupted")
            self.assertIn("max_tokens", event["changes"]["error"])
            self.assertEqual(event["usage"]["output"], 4096)
            self.assertEqual(len(snapshot["brains"]), 1)

    def test_mixed_protocols_and_workbench_reuse(self):
        requests = []

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers, body))
                context = json.loads(body["messages"][-1]["content"])
                if context["actions"] == ["plan"]:
                    proposal = reviews()
                else:
                    proposal = publish(context, "done" if "reply" in context["actions"] else context["goal"])
                if self.path == "/v1/messages":
                    usage = dict(input_tokens=5, cache_read_input_tokens=4, cache_creation_input_tokens=2, output_tokens=2)
                    result = dict(stop_reason="tool_use", usage=usage,
                                  content=[dict(type="tool_use", name=proposal.pop("action"), input=proposal)])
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
                self.send("message", text="review")
                snapshot = self.settled()
                self.assertEqual(snapshot["conversation"][-1]["outputs"]["答复"], "done")
                self.assertEqual([brain["workbench"] for brain in snapshot["brains"][-2:]], [1, 2])
                self.assertEqual([brain["report"]["outputs"] for brain in snapshot["brains"][-2:]], [{"甲":"one"}, {"乙":"two"}])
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
                self.assertEqual(body["tool_choice"], dict(type="any", disable_parallel_tool_use=True))
                tools = {tool["name"]: tool["input_schema"]["properties"] for tool in body["tools"]}
                self.assertEqual(set(tools["report"]), {"outputs", "sources"})
                self.assertEqual(set(tools["plan"]), {"workers", "final"})
                self.assertEqual(body["max_tokens"], 4096)
            else:
                self.assertEqual(path, "/v1/chat/completions")
                self.assertEqual(headers["Authorization"], "Bearer " + name + "-secret")
                self.assertNotIn("x-api-key", headers)
                self.assertEqual(body["messages"][0]["role"], "system")
                self.assertTrue(body["response_format"]["json_schema"]["strict"])

    @unittest.skipUnless(os.environ.get("CANOPY_OPENAI_PORT"), "Set CANOPY_OPENAI_PORT to exercise a real model")
    def test_real_openai_model(self):
        self.verify_model(dict(format="openai", model="qwen2.5-coder:7b",
                               baseUrl="http://127.0.0.1:" + os.environ["CANOPY_OPENAI_PORT"] + "/v1"))

    @unittest.skipUnless(os.environ.get("CANOPY_CLAUDE_MODEL"), "Set CANOPY_CLAUDE_MODEL to exercise a real model")
    def test_real_claude_model(self):
        self.verify_model(dict(format="claude", model=os.environ["CANOPY_CLAUDE_MODEL"],
                               baseUrl=os.environ["ANTHROPIC_BASE_URL"].rstrip("/") + "/v1",
                               apiKey=os.environ["ANTHROPIC_AUTH_TOKEN"]))

    def verify_model(self, settings):
        configuration = Configuration(dict(models={"test": settings}, principal="test", defaultWorker="test", workbenches={}))
        self.assertGreater(configuration.for_workbench(0).test()["output"], 0)
        for text, expected, parent in [
                ("一批货物颜色为蓝色，数量是 17 件。分别独立核对颜色和数量，再合并两项结果写一句验收结论。", ["蓝","17"], 0),
                ("铜钥匙刻着37，灯塔明信片没有邮戳。先分别整理两条线索，再合并成一个线索目录，各自一个子路径。", ["37","邮戳"], 0),
                ("货物颜色为蓝色，货物数量为17件。请主脑只委派一个验收主管，主管必须再派两个下级工作脑分别核对颜色和数量，然后汇总验收结论。主脑根据主管的结论写一句话。", ["蓝","17"], 1)]:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as folder:
                project = Project(Path(folder))
                try:
                    project.configuration = configuration
                    project.command("message", 0, "request", 0, text=text)
                    deadline = time.monotonic() + 600
                    while project.snapshot()["running"]:
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.2)
                    snapshot = project.snapshot()
                    self.assertEqual([brain["state"]["mode"] for brain in snapshot["brains"]], ["completed"] * (parent+3),
                                     [brain["state"].get("error") for brain in snapshot["brains"]])
                    children = snapshot["brains"][-2:]
                    self.assertEqual([child["ancestors"][-1] for child in children], [parent,parent])
                    answer = snapshot["conversation"][-1]
                    self.assertEqual({source.split(":")[0] for source in answer["sources"]}, {"1"} if parent else {"1","2"})
                    for fragment in expected:
                        self.assertIn(fragment, str(answer["outputs"]))
                    if "目录" in text:
                        name, = answer["outputs"]
                        self.assertTrue(name.endswith("/"))
                        self.assertEqual(len(answer["outputs"][name]), 2)
                    events = snapshot["events"]
                    starts = [next(event["time"] for event in events if event["action"] == "inference"
                                   and event["brain"] == child["number"]) for child in children]
                    reports = [event["time"] for event in events if event["action"] == "report" and event["brain"] > parent]
                    self.assertLess(max(starts), min(reports))
                    self.assertGreaterEqual(next(event["time"] for event in reversed(events)
                                                 if event["action"] == "inference" and event["brain"] == parent), max(reports))
                finally:
                    project.close()
