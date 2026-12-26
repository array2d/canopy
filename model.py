import http.client
import json
from contextlib import closing

from memory import encode, require


def record(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


def references(paths, minimum=0):
    if not paths:
        return dict(enum=[[]])
    return dict(type="array", items=dict(type="string", enum=paths), minItems=minimum, maxItems=8)


def response_schema(context):
    materials = list(context["materials"])
    visible = materials + list(context["observations"])
    alternatives = []
    for name in context["actions"]:
        action = dict(enum=[name])
        text = dict(type="string", minLength=1)
        if name == "delegate":
            task = record(text=text, sources=references(materials))
            alternatives.append(record(action=action, assignments=dict(type="array", items=task,
                                       minItems=1, maxItems=context["slots"])))
        elif name == "wait" or name == "inspect" and context["unread"]:
            alternatives.append(record(action=action))
        elif name in ("inspect", "read"):
            choices = context["inspectable"] if name == "inspect" else context["readable"]
            alternatives.append(record(action=action, sources=references(choices, 1)))
        elif name == "reply":
            alternatives.append(record(action=action, text=text,
                                       sources=references(context["evidence"], int(bool(context["evidence"])))))
        else:
            minimum = int(name in ("report", "reply") and bool(visible))
            alternatives.append(record(action=action, text=text, sources=references(visible, minimum)))
    return dict(oneOf=alternatives)


class Ollama:
    def __init__(self, name, port):
        self.name = name
        self.port = port

    def complete(self, instruction, context):
        messages = [dict(role="system", content=instruction), dict(role="user", content=encode(context))]
        request = dict(model=self.name, messages=messages, stream=False, format=response_schema(context),
                       options=dict(temperature=0, num_ctx=8192, num_predict=768, seed=137))
        require(len(encode(messages).encode()) < 7200, "Context exceeds the input budget")
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=240)) as connection:
            connection.request("POST", "/api/chat", encode(request).encode(), {"Content-Type": "application/json"})
            response = connection.getresponse()
            require(response.status == 200, f"Ollama returned {response.status}")
            result = json.load(response)
        require(result["done"] and result.get("done_reason") != "length", "Incomplete inference")
        usage = dict(model=result["model"], input=result["prompt_eval_count"], output=result["eval_count"],
                     milliseconds=result["total_duration"] // 1000000)
        return json.loads(result["message"]["content"]), usage
