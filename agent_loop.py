import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from memory import Brain, key, leaves, lock_project, parse_signature, require, task_signature
from model import Configuration, MAXIMUM_WORKERS


PROMPTS = Path(__file__).parent / "prompt"
ROLE = "/prompt/instruction"
ACTIVE = {"ready", "waiting", "running", "interrupted"}


def goal_path(goal):
    return "/prompt" + key("goals", goal)


def initial(goal, limit, task):
    return dict(goal=goal, focus=goal_path(goal), mode="ready", paused=False, ticket=None,
                remaining=limit, observations=[], task=task, error="")


def bind(brain, goal, task, bindings):
    names = task["reads"] + task["inplace"]
    require(type(bindings) is dict and bindings.keys() == set(names), "请逐一绑定读参和 inplace 写参的初值")
    inputs = {}
    values = {}
    for name in names:
        value = bindings[name]
        path = key("arguments", goal) + "/" + name
        if type(value) is dict:
            require(value.keys() == {"source"} and type(value["source"]) is str, "请指定参数来源")
            path = value["source"]
            require(path.startswith(("/arguments/@int64:", "/results/@int64:")) and path.rstrip("/").count("/") >= 3
                    and path.endswith("/") == name.endswith("/"), "仅能绑定本项目同类的已有输入或产出")
            brain.argument(path)
        else:
            values.update(leaves(path, value))
        require(all(path != other and not (path.endswith("/") and other.startswith(path))
                    and not (other.endswith("/") and path.startswith(other)) for other in inputs.values()),
                "同一输入只能绑定一次，目录与子路径不能重叠")
        inputs[name] = path
    bound = dict(task, inputs=inputs)
    values[goal_path(goal) + "/task"] = bound
    return bound, values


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
            self.deliver(self.principal.read(path))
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

    def deliver(self, assignment):
        previous = self.brains[assignment["number"] - 1]
        brain = Brain(self.root, assignment["number"])
        brain.workbench = previous.workbench + 1 if previous.state["goal"] == assignment["goal"] else 1
        self.brains[brain.number] = brain
        if brain.events:
            return
        goal = assignment["goal"]
        bindings = {name: self.principal.argument(path) for name, path in assignment["inputs"].items()}
        task, values = bind(brain, goal, assignment["task"], bindings)
        values[ROLE] = (PROMPTS / "worker.md").read_text()
        values[goal_path(goal) + "/instruction"] = assignment["text"]
        brain.commit("assigned", values, **initial(goal, assignment["limit"], task))

    def unread(self):
        seen = self.principal.state.get("observations", [])
        return [reference(brain, path) for brain in self.workers()
                for path in brain.entries("/reports/") if reference(brain, path) not in seen]

    def reconcile(self):
        principal = self.principal.state
        for brain in list(self.brains.values())[1:]:
            if brain.state["mode"] in ACTIVE and (brain.state["goal"] != principal["goal"] or principal["mode"] not in ACTIVE):
                brain.commit("cancelled", mode="stopped", ticket=None)
        if principal["mode"] == "waiting" and (self.unread() or not any(
                brain.state["mode"] in ACTIVE for brain in self.workers())):
            self.principal.commit("notified", mode="ready")

    def configure(self, data):
        with self.lock:
            configuration = self.configuration.edited(data)
            configuration.save(self.root)
            self.configuration = configuration
            return configuration.public()

    def command(self, action, number, command, revision, *, text="", signature="", bindings=None):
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
                task, values = bind(brain, goal, parse_signature(signature), bindings)
                values[goal_path(goal) + "/instruction"] = text
                values[goal_path(goal) + "/program"] = (PROMPTS / "principal.md").read_text()
                values[key("conversation", len(brain.entries("/conversation/")) + 1)] = dict(
                    role="user", text=text, task=task, goal=goal)
                brain.commit("message", values, command=command, **initial(goal, 18, task))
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
                    brain.commit(action, command=command, paused=action == "pause", ticket=None, mode=mode, error="")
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
        if not brain.number:
            paths.insert(2, goal_path(state["goal"]) + "/program")
        instruction = "\n".join(brain.read(path) for path in [paths[0], *paths[2:]])
        task = state["task"]
        materials = task["inputs"]
        observations = state["observations"]
        visible = list(materials) + observations[-6:]
        context = dict(goal=brain.read(paths[1]), signature=task["signature"], writes=task["writes"],
                       materials={name: brain.argument(path) for name, path in materials.items()},
                       observations={path: self.value(brain, path) for path in observations[-6:]},
                       remaining=state["remaining"])
        actions = []
        if brain.number:
            actions.extend(["report", "gap"])
        else:
            workers = self.workers()
            unread = self.unread()
            active = any(worker.state["mode"] in ACTIVE for worker in workers)
            context["workers"] = {str(worker.number): dict(task=worker.read(goal_path(state["goal"]) + "/instruction"),
                                                          status=worker.state["mode"]) for worker in workers}
            context["unread"] = unread
            if not active and not unread:
                context["evidence"] = [path for path in visible if ":/reports/" in path] or visible
                actions.extend(["reply", "gap"])
            if active and not unread:
                actions.append("wait")
            if len(workers) < MAXIMUM_WORKERS and state["remaining"] > 3 and not unread and not active and not any(
                    self.principal.read(key("delegations", member.number))["focus"] == focus for member in workers):
                context["slots"] = MAXIMUM_WORKERS - len(workers)
                actions.append("delegate")
            inspectable = [reference(worker, path) for worker in workers for path in worker.published
                           if reference(worker, path) not in visible]
            if unread:
                actions.append("inspect")
            elif inspectable and state["remaining"] > 1:
                context["inspectable"] = inspectable
                actions.append("inspect")
        if state["remaining"] > 1 and not context.get("unread"):
            if len(prefixes) < 4:
                actions.append("focus")
            if len(prefixes) > 2:
                actions.append("summarize")
            summaries = [path for path in brain.entries(key("summaries", state["goal"]) + "/") if path not in visible]
            if summaries:
                context["readable"] = summaries
                actions.append("read")
        context["actions"] = actions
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
                    brain.commit("interrupted", mode="interrupted", ticket=None, paused=True,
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
        if action == "inspect" and context["unread"]:
            require(set(proposal) == {"action"}, "Notification batch expected")
            sources = context["unread"]
            changes["observations"] = state["observations"] + sources
        elif action in ("inspect", "read"):
            choices = context["inspectable"] if action == "inspect" else context["readable"]
            require(set(proposal) == {"action", "sources"} and sources and set(sources).issubset(choices), "Wrong read scope")
            for path in sources:
                self.value(brain, path)
            changes["observations"] = [path for path in state["observations"] if path not in sources] + sources
        elif action in ("focus", "summarize", "gap"):
            text = proposal["text"]
            require(set(proposal) == {"action", "text", "sources"} and type(text) is str and text.strip(), "Invalid action body")
            require(set(sources).issubset(call["visible"]), "Inspect sources before citing them")
        if action == "delegate":
            tasks = proposal["assignments"]
            require(set(proposal) == {"action", "assignments"} and type(tasks) is list and
                    0 < len(tasks) <= context["slots"], "Invalid batch")
            assigned = {entry["task"].strip() for entry in context["workers"].values()}
            for number, task in enumerate(tasks, len(self.brains)):
                require(set(task) == {"name", "text", "sources", "writes"} and type(task["text"]) is str and task["text"].strip()
                        and task["text"].strip() not in assigned, "Each assignment needs a distinct mission")
                assigned.add(task["text"].strip())
                available = state["task"]["inputs"]
                require(type(task["sources"]) is list and set(task["sources"]).issubset(available),
                        "Only explicitly shared materials can be delegated")
                require(type(task["writes"]) is list, "工作脑需要声明写参")
                signature = task_signature(task["name"], task["sources"], task["writes"], [])
                inputs = {name: available[name] for name in task["sources"]}
                values[key("delegations", number)] = dict(number=number, goal=state["goal"], focus=state["focus"],
                                                         limit=6, text=task["text"], task=signature, inputs=inputs)
            changes["mode"] = "waiting"
        elif action == "wait":
            require(set(proposal) == {"action"}, "Only wait expected")
            changes["mode"] = "waiting"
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
                allowed = context["evidence"] if action == "reply" else call["visible"]
                require(set(sources).issubset(allowed) and (not allowed or sources), "请引用本轮的有效依据")
                record["results"] = {name: key("results", state["goal"]) + "/" + name for name in task["writes"]}
                for name, path in record["results"].items():
                    values.update(leaves(path, outputs[name]))
                changes["mode"] = "completed"
            sources = brain.source_paths(sources)
            record["sources"] = sources
            if brain.number:
                values[key("reports", ticket)] = dict(record, action=action, inputs=brain.source_paths(paths))
            else:
                values[key("conversation", len(brain.entries("/conversation/")) + 1)] = dict(record, role="principal")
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
        if action == "delegate":
            for path in values[turn + "/receipt"]["outputs"]:
                self.deliver(values[path])

    def snapshot(self):
        with self.lock:
            events = sorted((event for brain in self.brains.values() for event in brain.events), key=lambda event: event["time"])
            return dict(models=[self.configuration.models[name].identity for name in self.configuration.bindings],
                        configurationPath=str(self.root / "config.json"),
                        revision=sum(bool(event["command"]) for event in events),
                        running=sorted(self.running), events=events,
                        brains=[dict(number=brain.number, workbench=brain.workbench, state=brain.state.copy(), keys=list(brain.published),
                                     report=next((brain.expand(brain.read(path)) for path in brain.entries("/reports/")), None),
                                     mission=brain.read(goal_path(brain.state["goal"]) + "/instruction") if brain.state["goal"] else "")
                                for brain in self.brains.values()],
                        conversation=[dict(path=path, **self.principal.expand(self.principal.read(path)))
                                      for path in self.principal.entries("/conversation/")])

    def node(self, number, path):
        with self.lock:
            brain = self.brains[number]
            return dict(brain=number, path=path, value=brain.read(path), sequence=brain.published[path])
