import http.client
import json
import os
import tempfile
import time
from contextlib import closing
from urllib.parse import urlsplit

from memory import encode, require


MAXIMUM_WORKERS = 6
ENDPOINTS = {"openai": "/chat/completions", "claude": "/messages"}


def record(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


def references(paths, minimum=0):
    if not paths:
        return dict(type="array", items=dict(type="string"))
    return dict(type="array", items=dict(type="string", enum=paths), minItems=minimum, maxItems=8)


def action_parameters(context):
    text = dict(type="string", minLength=1)
    workers = dict(type="array", items=record(signature=text, text=text), maxItems=MAXIMUM_WORKERS)
    if context["actions"] == ["plan"]:
        materials = dict(type="array", items=record(name=text, text=text), maxItems=8)
        return dict(plan=dict(materials=materials, workers=workers, final=text))
    visible = list(context["materials"]) + list(context["observations"])
    parameters = {}
    for name in context["actions"]:
        if name == "plan":
            parameters[name] = dict(workers=workers, final=text)
        elif name in ("inspect", "read"):
            choices = context["inspectable"] if name == "inspect" else context["readable"]
            parameters[name] = dict(sources=references(choices, 1))
        elif name in ("reply", "report"):
            directory = dict(type="array", items=record(path=text, text=text), minItems=1)
            outputs = record(**{item: directory if item.endswith("/") else text for item in context["writes"]})
            parameters[name] = dict(outputs=outputs, sources=references(visible, int(bool(visible))))
        else:
            parameters[name] = dict(text=text, sources=references(visible))
    return parameters


class IncompleteAction(ValueError):
    def __init__(self, reason, usage):
        super().__init__(f'模型未完整提交动作，停止原因 {reason}')
        self.usage = usage


class Model:
    def __init__(self, name, settings):
        require(type(settings) is dict and {"format", "baseUrl", "model"} <= settings.keys()
                <= {"format", "baseUrl", "model", "apiKey"}, "模型字段不完整或存在未知字段")
        self.identity = dict(name=name, format=settings["format"], model=settings["model"])
        require(all(type(value) is str and value.strip() == value and value for value in self.identity.values()),
                "请填写配置名称、接口格式和模型标识")
        require(settings["format"] in ENDPOINTS, "请选择 OpenAI 或 Claude")
        address = settings["baseUrl"]
        require(type(address) is str and address.isascii() and all(32 < ord(letter) < 127 for letter in address),
                "请填写有效的接口地址")
        self.address = urlsplit(address)
        require(self.address.hostname and self.address.username is None and not self.address.query
                and not self.address.fragment and self.address.port != 0 and
                (self.address.scheme == "https" or self.address.scheme == "http" and
                 self.address.hostname in ("127.0.0.1", "localhost", "::1")),
                "接口地址请用 HTTPS，本机回环地址可用 HTTP。地址不能包含凭据、参数或片段")
        self.secret = settings.get("apiKey", "")
        require(type(self.secret) is str and all(32 < ord(letter) < 127 for letter in self.secret), "密钥含有无效字符")
        self.settings = settings

    def complete(self, instruction, context):
        messages = [dict(role="system", content=instruction), dict(role="user", content=encode(context))]
        require(len(encode(messages).encode()) < 7200, "Context exceeds the input budget")
        parameters = action_parameters(context)
        protocol = self.identity["format"]
        headers = {"Content-Type": "application/json"}
        if protocol == "openai":
            if self.secret:
                headers["Authorization"] = "Bearer " + self.secret
            alternatives = [record(action=dict(type="string", enum=[name]), **fields) for name, fields in parameters.items()]
            schema = record(decision=alternatives[0] if len(alternatives) == 1 else dict(anyOf=alternatives))
            output = dict(type="json_schema", json_schema=dict(name="canopy_action", strict=True, schema=schema))
            request = dict(model=self.identity["model"], messages=messages, response_format=output,
                           max_tokens=2048 if "plan" in parameters else 768, temperature=0)
        else:
            headers["anthropic-version"] = "2023-06-01"
            if self.secret:
                headers["x-api-key"] = self.secret
            tools = [dict(name=name, description=f"提交 {name} 动作", input_schema=record(**fields))
                     for name, fields in parameters.items()]
            choice = dict(type="tool", name=tools[0]["name"]) if len(tools) == 1 else dict(type="any")
            request = dict(model=self.identity["model"], system=instruction, messages=messages[1:], max_tokens=4096,
                           tools=tools, tool_choice=dict(choice, disable_parallel_tool_use=True))
        connection = http.client.HTTPSConnection if self.address.scheme == "https" else http.client.HTTPConnection
        started = time.monotonic_ns()
        with closing(connection(self.address.hostname, self.address.port, timeout=240)) as client:
            client.request("POST", self.address.path.rstrip("/") + ENDPOINTS[protocol], encode(request).encode(), headers)
            response = client.getresponse()
            require(response.status == 200, f"{protocol} 请求失败，HTTP {response.status}")
            result = json.load(response)
        usage = result["usage"]
        counts = dict(self.identity, milliseconds=(time.monotonic_ns() - started) // 1000000)
        if protocol == "openai":
            choice, = result["choices"]
            counts.update(input=usage["prompt_tokens"], output=usage["completion_tokens"])
            if choice["finish_reason"] != "stop":
                raise IncompleteAction(choice["finish_reason"], counts)
            decision = json.loads(choice["message"]["content"])["decision"]
        else:
            counts.update(input=usage["input_tokens"] + usage.get("cache_read_input_tokens", 0)
                          + usage.get("cache_creation_input_tokens", 0), output=usage["output_tokens"])
            if result["stop_reason"] != "tool_use":
                raise IncompleteAction(result["stop_reason"], counts)
            action, = [entry for entry in result["content"] if entry["type"] == "tool_use"]
            require(action["name"] in parameters, "Claude 返回了未授权工具")
            decision = dict(action=action["name"], **action["input"])
        return decision, counts

    def test(self):
        context = dict(actions=["reply"], goal="回复 OK", signature="rwfunc 测试() -> (答复)", writes=["答复"],
                       materials={}, observations={})
        decision, usage = self.complete("只提交一个 reply 动作，outputs 的答复填 OK，sources 为空数组。", context)
        require(decision["action"] == "reply" and decision["outputs"]["答复"].strip() and decision["sources"] == [],
                "模型没有返回有效的 reply 动作")
        return usage


class Configuration:
    def __init__(self, data):
        require(type(data) is dict and data.keys() == {"models", "principal", "defaultWorker", "workbenches"}
                and type(data["models"]) is dict and type(data["workbenches"]) is dict, "项目模型配置结构错误")
        self.models = {name: Model(name, settings) for name, settings in data["models"].items()}
        require(data["workbenches"].keys() <= {str(slot) for slot in range(1, MAXIMUM_WORKERS + 1)}, "工作台编号超出范围")
        self.bindings = [data["principal"]] + [data["workbenches"].get(str(slot), data["defaultWorker"])
                                                for slot in range(1, MAXIMUM_WORKERS + 1)]
        require(all(type(name) is str and name in self.models for name in [data["defaultWorker"], *self.bindings]),
                "主脑和工作台必须选择已配置的模型")
        self.data = data

    @classmethod
    def load(cls, root):
        path = root / "config.json"
        require(not path.is_symlink(), "模型配置必须保存在项目目录内")
        if path.exists():
            path.chmod(0o600)
            return cls(json.loads(path.read_text(encoding="utf-8")))
        local = dict(format="openai", baseUrl="http://127.0.0.1:11434/v1", model="qwen2.5-coder:7b")
        configuration = cls(dict(models={"本地 Qwen": local}, principal="本地 Qwen", defaultWorker="本地 Qwen", workbenches={}))
        configuration.save(root)
        return configuration

    def public(self):
        models = {name: dict(format=model.identity["format"], model=model.identity["model"],
                             baseUrl=model.settings["baseUrl"], keyFrom=name if model.secret else "")
                  for name, model in self.models.items()}
        return dict(self.data, models=models)

    def resolve(self, settings):
        settings = settings.copy()
        source = settings.pop("keyFrom", "")
        if source:
            previous = self.models[source]
            require("apiKey" not in settings and previous.settings["baseUrl"] == settings["baseUrl"]
                    and previous.identity["format"] == settings["format"], "切换地址或格式后请重新输入密钥或清除旧密钥")
            settings["apiKey"] = previous.secret
        return settings

    def edited(self, data):
        return Configuration(dict(data, models={name: self.resolve(settings) for name, settings in data["models"].items()}))

    def save(self, root):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, delete=False) as temporary:
            try:
                json.dump(self.data, temporary, ensure_ascii=False, indent=2)
                temporary.write("\n")
                temporary.flush()
                os.replace(temporary.name, root / "config.json")
            except OSError:
                os.unlink(temporary.name)
                raise

    def for_workbench(self, number):
        return self.models[self.bindings[number]]
