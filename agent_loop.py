import os
import threading
from concurrent.futures import ThreadPoolExecutor
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from memory import Brain, identifier, key, leaves, lock_project, parse_signature, require
from model import Configuration, MAXIMUM_WORKERS


PROMPTS = Path(__file__).parent / "prompt"
ROLE = "/prompt/instruction"
ACTIVE = {"ready", "waiting", "running", "interrupted"}


def goal_path(goal):
    return "/prompt" + key("goals", goal)


def initial(goal, limit, mode):
    return dict(goal=goal, focus=goal_path(goal), mode=mode, paused=False, ticket=None,
                remaining=limit, observations=[], task=None, error="", rejected=None)


def compile_plan(proposal, first, goal, history, text):
    require(proposal.keys() == {"action", "materials", "workers", "final"} and type(proposal["workers"]) is list
            and len(proposal["workers"]) <= MAXIMUM_WORKERS, "计划需要工作脑列表和主脑交付签名")
    require(type(proposal["materials"]) is list and len(proposal["materials"]) <= 8, "最多提取八份原文材料")
    materials = {}
    for item in proposal["materials"]:
        require(type(item) is dict and item.keys() == {"name", "text"} and identifier(item["name"])
                and item["name"] not in materials, "原文材料需要唯一的参数名")
        excerpt = item["text"]
        require(type(excerpt) is str and excerpt.strip() and excerpt in text, f'{item["name"]} 必须逐字摘录用户原文')
        materials[item["name"]] = excerpt
    roots = history | {name: key("arguments", goal) + "/" + name for name in materials}
    tasks = {}
    for number, worker in enumerate(proposal["workers"], first):
        require(type(worker) is dict and worker.keys() == {"signature", "text"} and type(worker["text"]) is str
                and worker["text"].strip(), "每个工作脑都需要签名和任务书")
        tasks[number] = parse_signature(worker["signature"])
    tasks[0] = parse_signature(proposal["final"])
    producers = {}
    for number, task in tasks.items():
        for name in task["writes"]:
            if name not in task["inplace"]:
                require(name not in producers and name not in materials, f"重复写参 {name}，修订已有值请用 inplace")
                producers[name] = number
    names = {name for task in tasks.values() for name in task["reads"] + task["writes"]} | materials.keys()
    require(len({name.rstrip("/") for name in names}) == len(names), "同名参数不能同时是文本和目录")
    dependencies = {}
    for number, task in tasks.items():
        names = task["reads"] + task["inplace"]
        task["providers"] = {}
        task["inputs"] = {name: key("arguments", goal) + "/" + name for name in names}
        for name in names:
            require(name in producers or name in roots, f"读参 {name} 没有来源。把取自 goal 的输入逐字摘录到 materials，或从签名中删除无来源读参。重新提交完整计划。")
            require(producers.get(name) != 0, f"工作脑不能依赖主脑最终产出 {name}")
            source = producers.get(name, 0)
            task["providers"][name] = source
            if not number and not source:
                task["inputs"][name] = roots[name]
        dependencies[number] = set(task["providers"].values()) - {0}
        producers.update(dict.fromkeys(task["inplace"], number))
    try:
        order = list(TopologicalSorter(dependencies).static_order())
    except CycleError as error:
        raise ValueError(f"任务存在循环依赖 {error.args[1]}") from error
    unused = set(tasks) - {0} - set().union(*dependencies.values())
    require(not unused, f"主脑交付未使用工作脑 {sorted(unused)} 的产出")
    return tasks, order, roots, {roots[name]: value for name, value in materials.items()}


def reference(brain, path):
    return f"{brain.number}:{path}"


class Project:
    def __init__(self, root, parallel=3):
        self.root = root.absolute()
        self.descriptor = lock_project(self.root)
        try:
            self.configuration = Configuration.load(self.root)
        except Exception:
            os.close(self.descriptor)
            raise
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=parallel)
        self.parallel = parallel
        self.running = set()
        self.closed = False
        self.principal = Brain(self.root, 0)
        self.principal.workbench = 0
        self.brains = {0: self.principal}
        if not self.principal.events:
            self.principal.commit("created", {ROLE: "你是本项目唯一对用户负责的主脑。"},
                                  mode="idle", goal=0, paused=False, frozen=False, remaining=0)
        for path in self.principal.entries("/delegations/"):
            self.reserve(self.principal.read(path))
        for brain in self.brains.values():
            if brain.state["mode"] == "running":
                brain.commit("interrupted", mode="interrupted", ticket=None, paused=True,
                             error="上次调用中断，用量未知。恢复后重新调用。")
        self.reconcile()
        self.schedule()

    def close(self):
        with self.lock:
            self.closed = True
        self.pool.shutdown()
        for brain in self.brains.values():
            brain.space.close()
        os.close(self.descriptor)

    def workers(self):
        return [brain for number, brain in self.brains.items()
                if number and brain.state["goal"] == self.principal.state["goal"]]

    def reserve(self, assignment):
        previous = self.brains[assignment["number"] - 1]
        brain = Brain(self.root, assignment["number"])
        brain.workbench = previous.workbench + 1 if previous.state["goal"] == assignment["goal"] else 1
        self.brains[brain.number] = brain
        if not brain.events:
            brain.commit("reserved", **initial(assignment["goal"], 6, "waiting"))

    def reconcile(self):
        principal = self.principal.state
        for brain in self.brains.values():
            if brain.state["mode"] in ACTIVE and brain.state["goal"] != principal["goal"]:
                brain.commit("cancelled", mode="stopped", ticket=None)
        if principal["mode"] not in ACTIVE or not principal["task"]:
            return
        for number in principal["order"]:
            brain = self.brains[number]
            if brain.state["mode"] != "waiting":
                continue
            assignment = self.principal.read(key("delegations", number)) if number else principal
            task = assignment["task"]
            providers = task["providers"]
            upstream = {source: self.brains[source].state["mode"] for source in providers.values() if source}
            if ACTIVE.intersection(upstream.values()):
                continue
            missing = [name for name, source in providers.items() if source and upstream[source] != "completed"]
            if missing:
                error = "上游未交付 " + "、".join(missing)
                values = {} if number else {self.next_message(): dict(role="principal", goal=principal["goal"], text=error)}
                brain.commit("blocked", values, mode="blocked", error=error)
                continue
            values = {}
            for name, source in providers.items():
                if not source and not number:
                    continue
                path = key("results", principal["goal"]) + "/" + name if source else principal["roots"][name]
                values.update(self.brains[source].copy_argument(path, task["inputs"][name]))
            if number:
                task.pop("providers")
                goal = goal_path(principal["goal"])
                values[ROLE] = self.principal.read(goal + "/program")
                values[goal + "/instruction"] = assignment["text"]
                values[goal + "/task"] = task
                brain.commit("assigned", values, mode="ready", task=task)
            else:
                brain.commit("bound", values, mode="ready")

    def next_message(self):
        return key("conversation", len(self.principal.entries("/conversation/")) + 1)

    def configure(self, data):
        with self.lock:
            configuration = self.configuration.edited(data)
            configuration.save(self.root)
            self.configuration = configuration
            return configuration.public()

    def command(self, action, number, command, revision, *, text=""):
        with self.lock:
            controls = [event for brain in self.brains.values() for event in brain.events if event["command"]]
            if any(event["command"] == command for event in controls):
                return
            require(command and revision == len(controls), "控制状态已变化，请刷新")
            brain = self.brains[number]
            state = brain.state
            if action == "message":
                require(number == 0 and text.strip() and len(text.encode()) <= 1800, "主脑需要非空消息，最多 1800 字节")
                goal = state["goal"] + 1
                values = {goal_path(goal) + "/instruction": text,
                          goal_path(goal) + "/planner": (PROMPTS / "principal.md").read_text(),
                          goal_path(goal) + "/program": (PROMPTS / "worker.md").read_text(),
                          self.next_message(): dict(role="user", text=text, goal=goal)}
                brain.commit("message", values, command=command, **initial(goal, 18, "ready"),
                             history=state.get("results", {}), results={}, order=[])
            elif action in ("freeze", "thaw"):
                require(number == 0 and state["frozen"] == (action == "thaw"), "全局状态不匹配")
                brain.commit(action, command=command, frozen=action == "freeze")
                if action == "freeze":
                    for member in self.brains.values():
                        self.revoke(member)
            else:
                require(state["mode"] in ACTIVE, "该任务已结束")
                if action == "step":
                    require(self.paused(brain) and state["mode"] in ("ready", "interrupted")
                            and number not in self.running and len(self.running) < self.parallel, "没有可用输入或上次调用尚未结束")
                    self.launch(brain, command)
                elif action == "stop":
                    require(number != 0, "主脑不能终止")
                    brain.commit("stopped", command=command, mode="stopped", ticket=None)
                else:
                    require(action in ("pause", "resume") and state["paused"] == (action == "resume"), "单脑状态不匹配")
                    mode = "ready" if state["mode"] in ("running", "interrupted") else state["mode"]
                    brain.commit(action, command=command, paused=action == "pause", ticket=None, mode=mode)
            self.reconcile()
            self.schedule()

    def revoke(self, brain):
        if brain.state["mode"] == "running":
            brain.commit("revoked", mode="ready", ticket=None)

    def paused(self, brain):
        return self.principal.state["frozen"] or brain.state["paused"]

    def schedule(self):
        if self.closed:
            return
        for brain in [*self.workers(), self.principal]:
            if brain.state["mode"] == "ready" and not brain.state["remaining"]:
                brain.commit("exhausted", mode="exhausted")
                self.reconcile()
        for brain in [self.principal, *self.workers()]:
            if len(self.running) == self.parallel:
                break
            if brain.state["mode"] == "ready" and brain.number not in self.running and not self.paused(brain):
                self.launch(brain)

    def resolve(self, brain, source):
        if source.startswith("/"):
            return brain, source
        require(brain.number == 0, "Worker cannot inspect a foreign space")
        number, path = source.split(":", 1)
        target = self.brains[int(number)]
        require(target.number != 0 and source == reference(target, path), "Invalid worker reference")
        return target, path

    def value(self, brain, source):
        target, path = self.resolve(brain, source)
        return target.expand(target.read(path))

    def prepare(self, brain):
        state = brain.state
        focus = state["focus"]
        segments = focus.split("/")
        prefixes = ["/".join(segments[:end]) for end in range(2, len(segments)+1, 2)]
        paths = [prefix + "/instruction" for prefix in prefixes]
        task = state["task"]
        goal = brain.read(paths[1])
        if not brain.number:
            paths.insert(2, goal_path(state["goal"]) + ("/program" if task else "/planner"))
        instruction = "\n".join(brain.read(path) for path in [paths[0], *paths[2:]])
        if not task:
            context = dict(goal=goal, actions=["plan"], previous=list(state["history"]))
            if state["error"] and state["rejected"]:
                context["rejected"] = brain.read(state["rejected"])
                context["correction"] = state["error"]
            return dict(paths=paths, instruction=instruction, context=context)
        observations = state["observations"][-6:]
        visible = list(task["inputs"]) + observations
        actions = ["report" if brain.number else "reply", "gap"]
        context = dict(goal=goal, signature=task["signature"], writes=task["writes"],
                       materials={name: brain.argument(path) for name, path in task["inputs"].items()},
                       observations={path: self.value(brain, path) for path in observations},
                       remaining=state["remaining"], actions=actions)
        if state["remaining"] > 1:
            if len(prefixes) < 4:
                actions.append("focus")
            if len(prefixes) > 2:
                actions.append("summarize")
            summaries = [path for path in brain.entries(key("summaries", state["goal"]) + "/") if path not in visible]
            if summaries:
                context["readable"] = summaries
                actions.append("read")
            if not brain.number and self.workers():
                inspectable = []
                for worker in self.workers():
                    report, = worker.entries("/reports/")
                    choices = worker.published if reference(worker, report) in observations else [report]
                    inspectable.extend(reference(worker, path) for path in choices if reference(worker, path) not in visible)
                context["inspectable"] = inspectable
                actions.append("inspect")
        return dict(paths=paths, instruction=instruction, context=context, visible=visible)

    def launch(self, brain, command=None):
        state = brain.state
        require(state["remaining"] > 0, "调用预算已耗尽")
        call = self.prepare(brain)
        model = self.configuration.for_workbench(brain.workbench)
        ticket = len(brain.events) + 1
        turn = key("turns", ticket)
        brain.commit("inference", {turn + "/context": call}, command=command, mode="running", model=model.identity,
                     ticket=ticket, remaining=state["remaining"] - 1, error="")
        self.running.add(brain.number)
        self.pool.submit(self.infer, brain, ticket, call, model)

    def infer(self, brain, ticket, call, model):
        usage = None
        proposal = None
        context = call["context"]
        try:
            proposal, usage = model.complete(call["instruction"], context)
            with self.lock:
                if brain.state["ticket"] == ticket:
                    self.apply(brain, ticket, call, proposal, usage)
                else:
                    brain.commit("discarded", usage=usage)
        except Exception as error:
            with self.lock:
                if brain.state["ticket"] == ticket:
                    rejected = key("turns", ticket) + "/rejected" if proposal is not None else None
                    brain.commit("interrupted", {rejected: proposal} if rejected else {}, rejected=rejected,
                                 mode="interrupted", ticket=None, paused=True,
                                 usage=usage, error=str(error)[:500])
                else:
                    brain.commit("discarded", usage=usage)
        finally:
            with self.lock:
                self.running.remove(brain.number)
                self.reconcile()
                self.schedule()

    def apply(self, brain, ticket, call, proposal, usage):
        context = call["context"]
        action = proposal["action"]
        require(action in context["actions"], "Action not allowed")
        sources = proposal.get("sources", [])
        require(type(sources) is list and len(sources) <= 8 and len(set(sources)) == len(sources), "Invalid references")
        state = brain.state
        turn = key("turns", ticket)
        values = {turn + "/action": proposal}
        changes = dict(mode="ready", ticket=None)
        if action in ("inspect", "read"):
            choices = context["inspectable"] if action == "inspect" else context["readable"]
            require(set(proposal) == {"action", "sources"} and sources and set(sources).issubset(choices), "Wrong read scope")
            for path in sources:
                self.value(brain, path)
            changes["observations"] = [path for path in state["observations"] if path not in sources] + sources
        elif action in ("focus", "summarize", "gap"):
            text = proposal["text"]
            require(set(proposal) == {"action", "text", "sources"} and type(text) is str and text.strip(), "Invalid action body")
            require(set(sources).issubset(call["visible"]), "Inspect sources before citing them")
        if action == "plan":
            tasks, order, roots, materials = compile_plan(proposal, len(self.brains), state["goal"],
                                                          state["history"], context["goal"])
            values.update(materials)
            final = tasks.pop(0)
            values[goal_path(state["goal"]) + "/task"] = final
            for number, worker in zip(tasks, proposal["workers"]):
                values[key("delegations", number)] = dict(number=number, goal=state["goal"],
                                                         text=worker["text"], task=tasks[number])
            changes.update(mode="waiting", task=final, order=order, roots=roots)
        elif action in ("reply", "report", "gap"):
            task = state["task"]
            paths = task["inputs"]
            record = dict(signature=task["signature"], goal=state["goal"])
            if action == "gap":
                record["text"] = text
                changes["mode"] = "gap"
            else:
                require(set(proposal) == {"action", "outputs", "sources"}, "请按写参提交产出")
                outputs = proposal["outputs"]
                require(type(outputs) is dict and outputs.keys() == set(task["writes"]), "实际产出必须逐一匹配声明的写参")
                allowed = call["visible"]
                require(set(sources).issubset(allowed) and (not allowed or sources), "请引用本轮的有效依据")
                record["results"] = {name: key("results", state["goal"]) + "/" + name for name in task["writes"]}
                for name, path in record["results"].items():
                    values.update(leaves(path, outputs[name]))
                changes["mode"] = "completed"
            if not brain.number:
                sources = [reference(self.brains[provider], self.brains[provider].entries("/reports/")[0])
                           if (provider := task["providers"].get(source)) else source for source in sources]
            sources = brain.source_paths(dict.fromkeys(sources))
            record["sources"] = sources
            if brain.number:
                values[key("reports", ticket)] = dict(record, action=action, inputs=brain.source_paths(paths))
            else:
                values[self.next_message()] = dict(record, role="principal")
                changes["results"] = record.get("results", {})
        elif action == "focus":
            level = "trials" if "/branches/" in state["focus"] else "branches"
            changes["focus"] = state["focus"] + key(level, ticket)
            values[changes["focus"] + "/instruction"] = text
        elif action == "summarize":
            sources = brain.source_paths(sources)
            path = key("summaries", state["goal"]) + key("turns", ticket)
            values[path] = dict(node=state["focus"], text=text, sources=sources)
            changes["focus"] = state["focus"].rsplit("/", 2)[0]
            changes["observations"] = state["observations"] + [path]
        values[turn + "/receipt"] = dict(action=action, outputs=list(values)[1:], sources=sources)
        brain.commit(action, values, usage=usage, **changes)
        if action == "plan":
            for number in tasks:
                self.reserve(values[key("delegations", number)])

    def describe(self, brain):
        state = brain.state.copy()
        if brain.number:
            assignment = self.principal.read(key("delegations", brain.number))
            mission = assignment["text"]
            state["task"] = assignment.get("task")
        else:
            mission = brain.read(goal_path(state["goal"]) + "/instruction") if state["goal"] else ""
        return dict(number=brain.number, workbench=brain.workbench, state=state, keys=list(brain.published),
                    report=next((brain.expand(brain.read(path)) for path in brain.entries("/reports/")), None),
                    mission=mission)

    def snapshot(self):
        with self.lock:
            events = sorted((event for brain in self.brains.values() for event in brain.events), key=lambda event: event["time"])
            return dict(models=[self.configuration.models[name].identity for name in self.configuration.bindings],
                        configurationPath=str(self.root / "config.json"),
                        revision=sum(bool(event["command"]) for event in events),
                        running=sorted(self.running), events=events,
                        brains=[self.describe(brain) for brain in self.brains.values()],
                        conversation=[dict(path=path, **self.principal.expand(self.principal.read(path)))
                                      for path in self.principal.entries("/conversation/")])

    def node(self, number, path):
        with self.lock:
            brain = self.brains[number]
            return dict(brain=number, path=path, value=brain.read(path), sequence=brain.published[path])
