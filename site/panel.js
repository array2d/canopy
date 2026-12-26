const find = name => document.getElementById(name)
const labels = {
  created:"创建主脑", message:"收到用户消息", assigned:"收到委派", inference:"调用模型", delegate:"委派工作脑",
  wait:"等待报告", notified:"收到工作脑通知", inspect:"只读查阅", read:"读取本脑记录", report:"发布报告",
  gap:"材料不足", reply:"回复用户", focus:"展开探索", summarize:"归纳发现",
  paused:"已暂停", pause:"暂停", resume:"恢复", freeze:"暂停全部", thaw:"恢复全部", stopped:"已终止",
  cancelled:"已关闭", discarded:"丢弃迟到结果", revoked:"撤销提交", interrupted:"调用中断", exhausted:"预算用尽",
  idle:"待命", ready:"就绪", waiting:"等待报告", running:"推理中", completed:"已完成"
}
const brainName = number => number ? "工作脑 " + number : "主脑"
const element = (tag, text = "", style = "") => {
  const node = document.createElement(tag)
  node.textContent = text
  node.className = style
  return node
}
function button(text, handler, style = "", pressed) {
  const node = element("button", text, style)
  node.onclick = handler
  if (pressed !== undefined) node.setAttribute("aria-pressed", String(pressed))
  return node
}
function notice(message = "") {
  find("notice").hidden = !message
  find("notice").textContent = message
}
async function request(path, body) {
  const response = await fetch(path, body && {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)})
  const value = await response.json()
  if (!response.ok) throw new Error(value.error)
  return value
}
let snapshot
let selected
let tracking = true
let permissions = false
let prompts = false
let target = 0
let loading = 0
let pending = false
let generation = 0
const active = brain => ["ready","running","waiting","interrupted"].includes(brain.state.mode)
const frozen = () => snapshot.brains[0].state.frozen
const status = brain => active(brain) && (frozen() || brain.state.paused) ? labels.paused : labels[brain.state.mode]
const current = () => snapshot.brains[selected.brain]
const latest = number => snapshot.events.findLast(event => event.brain === number)
const eventPath = event => "/events/@int64:" + event.sequence
const eventNode = event => event.keys.find(path => /^\/(reports|conversation|delegations|summaries)\//.test(path)) || event.keys[0] || eventPath(event)
function selectEvent(event, path = eventNode(event)) {
  selected = {brain:event.brain, event, path}
  target = event.brain ? 0 : snapshot.brains.length - 1
}
function choose(event, path) {
  tracking = false
  prompts = false
  selectEvent(event, path)
  render()
}
function jump(number, path) {
  const event = snapshot.events.find(item => item.brain === number && item.keys.includes(path))
  if (event) choose(event, path)
}
function link(number, path, caption) {
  return button(caption || path, () => jump(number,path), "link", selected.brain === number && selected.path === path)
}
function referenceLink(number, source) {
  const qualified = source.match(/^(\d+):(\/.*)$/)
  const owner = qualified ? Number(qualified[1]) : number
  const path = qualified ? qualified[2] : source
  return link(owner, path, brainName(owner) + " · " + path + " ↗")
}
function directory(brain) {
  const tree = find("tree")
  const expanded = new Set([...tree.querySelectorAll("details[open]")].map(node => node.dataset.path))
  tree.replaceChildren()
  const folders = new Map([["",tree]])
  for (const path of brain.keys) {
    const segments = path.slice(1).split("/")
    const name = segments.pop()
    let prefix = ""
    for (const part of segments) {
      const parent = folders.get(prefix)
      prefix += "/" + part
      if (!folders.has(prefix)) {
        const branch = element("details")
        branch.dataset.path = prefix
        branch.open = expanded.has(prefix) || selected.path.startsWith(prefix + "/")
        branch.append(element("summary",part + "/"))
        parent.append(branch)
        folders.set(prefix,branch)
      }
    }
    folders.get(prefix).append(link(brain.number,path,name))
  }
}
function people() {
  const brain = current()
  find("total").textContent = "1 + " + (snapshot.brains.length - 1)
  find("people").replaceChildren(...snapshot.brains.map(member => {
    const row = button("", () => choose(latest(member.number)), member.number ? "row" : "row primary", member.number === brain.number)
    const identity = element("span")
    identity.append(element("strong",brainName(member.number)))
    if (member.number) identity.append(element("div",member.mission,"muted mission"))
    row.append(identity,element("small",status(member)))
    return row
  }))
  const controls = find("operations")
  controls.replaceChildren()
  controls.hidden = permissions
  find("tree").hidden = permissions
  if (permissions) return
  directory(brain)
  if (tracking) find("people").parentElement.scrollTop = 0
  if (active(brain)) {
    const paused = brain.state.paused
    controls.append(button(paused ? "恢复此脑" : "暂停此脑", () => command(paused ? "resume" : "pause",brain.number)))
    if (paused || frozen()) {
      const step = button("单步", () => command("step",brain.number))
      step.disabled = !["ready","interrupted"].includes(brain.state.mode) || snapshot.running.includes(brain.number)
      controls.append(step)
    }
    if (brain.number) controls.append(button("终止委派", () => {
      if (confirm("终止" + brainName(brain.number) + "？保留已有证据，无法恢复这次委派。")) command("stop",brain.number)
    },"danger"))
  }
  if (active(brain)) controls.append(element("small","剩余 " + brain.state.remaining + " 次调用"))
  if (brain.state.error) controls.append(element("p",brain.state.error,"danger"))
}
function timeline() {
  const stream = find("timeline")
  find("streamHeading").textContent = permissions ? "选择访问目标" : "事件时间线 · 最新在前"
  if (permissions) {
    stream.replaceChildren(...snapshot.brains.map(member => {
      const row = button(brainName(member.number) + " · KVSpace", () => {target=member.number; render()}, "row",target===member.number)
      row.append(element("span", member.number === selected.brain ? "本脑读写" : selected.brain ? "不可见" : "只读","muted"))
      return row
    }))
    return
  }
  stream.replaceChildren(...snapshot.events.slice().reverse().map(event => {
    const chosen = event.brain === selected.brain && event.sequence === selected.event.sequence
    const row = button("",() => choose(event),event.brain ? "item" : "item primary",chosen)
    const source = element("span",brainName(event.brain),"source")
    source.append(element("small",new Date(event.time/1000).toLocaleTimeString("zh-CN",{hour12:false})))
    row.append(source,element("span",labels[event.action]))
    if (event.usage) row.append(element("small"," · " + event.usage.milliseconds + " 毫秒"))
    return row
  }))
  if (tracking) stream.scrollTop = 0
  else stream.querySelector('[aria-pressed="true"]')?.scrollIntoView({block:"nearest"})
}
async function inspect() {
  const order = ++loading
  const area = find("inspector")
  const {brain,event,path} = selected
  find("prompts").hidden = permissions
  find("details").textContent = permissions ? "访问边界" : "节点详情"
  find("details").setAttribute("aria-pressed",String(!prompts))
  find("prompts").setAttribute("aria-pressed",String(prompts))
  if (permissions) {
    const access = target === brain ? "可读，本脑只能通过动作追加记录" : brain ? "拒绝读取，工作脑仅持有本地副本" : "只读，不能修改对方记录"
    area.replaceChildren(element("h3",brainName(brain) + " → " + brainName(target)),element("code",access),
      element("h3","允许的动作"),element("p",brain ? "读取本地材料、展开探索、归纳、发布报告或缺口。" : "读取本地材料、探索、委派、查阅工作脑、等待和答复用户。"),
      element("h3","用户对话"),element("p",brain ? "不可用" : "唯一入口"))
    return
  }
  const read = async address => (await request("/node?" + new URLSearchParams({brain,path:address}))).value
  const content = document.createDocumentFragment()
  const heading = element("div","","line")
  heading.append(element("strong",brainName(brain) + " · " + labels[event.action]),element("small","事件 " + event.sequence))
  content.append(heading)
  if (prompts) {
    const requestPath = event.keys.find(value=>value.endsWith("/context") || value.endsWith("/action"))
    if (requestPath) {
      const context = await read(requestPath.replace(/action$/,"context"))
      content.append(element("h3","本轮指令"),element("p",context.instruction))
      context.paths.forEach(address => content.append(link(brain,address)))
      content.append(element("h3","实际输入"),element("pre",JSON.stringify(context.context,null,2)))
    } else {
      content.append(element("p","该事件没有发起模型调用。"),link(brain,"/prompt/instruction"))
    }
  } else {
    const value = path === eventPath(event) ? event : await read(path)
    const copy = button("复制键",async () => {
      await navigator.clipboard.writeText(path)
      copy.textContent="已复制"
    })
    heading.append(copy)
    content.append(element("code",path))
    if (typeof value === "string" || value.text) content.append(element("p",value.text || value))
    else content.append(element("pre",JSON.stringify(value,null,2)))
    if (event.usage) content.append(element("small",event.usage.model + " · 输入 " + event.usage.input + " · 输出 " + event.usage.output + " 词元"))
    if (value.sources?.length) {
      content.append(element("h3","引用来源"))
      value.sources.forEach(source => content.append(referenceLink(brain,source)))
    }
    const additional = value.inputs?.filter(source=>!value.sources.includes(source))
    if (additional?.length) {
      content.append(element("h3","本轮可见材料"))
      additional.forEach(source => content.append(referenceLink(brain,source)))
    }
    if (event.keys.length) {
      content.append(element("h3","同一事件"))
      event.keys.forEach(address=>content.append(link(brain,address)))
      content.append(button(eventPath(event),()=>choose(event,eventPath(event)),"link"))
    }
  }
  if (order === loading) {
    area.replaceChildren(content)
    area.scrollTop = 0
  }
}
function render() {
  const principal = snapshot.brains[0]
  const usage = snapshot.events.reduce((total,event)=>total+(event.usage ? event.usage.input+event.usage.output : 0),0)
  find("title").textContent = principal.mission || "向主脑提出第一个问题"
  find("state").textContent = frozen() ? "全局暂停" : status(principal)
  find("metrics").textContent = snapshot.running.length + " 个在途调用 · " + usage.toLocaleString() + " 已结算词元 · " + snapshot.events.length + " 条事件"
  find("model").textContent = snapshot.model
  find("freeze").disabled = pending
  find("freeze").textContent = frozen() ? "恢复全部" : "暂停全部"
  find("follow").textContent = tracking ? "正在跟随" : "跟随最新"
  find("follow").disabled = tracking || permissions
  find("monitor").setAttribute("aria-pressed",String(!permissions))
  find("permissions").setAttribute("aria-pressed",String(permissions))
  find("warning").textContent = active(principal) ? "新消息将关闭旧目标的未完成委派" : ""
  people()
  timeline()
  inspect().catch(error=>notice(error.message))
}
function update(value) {
  find("health").textContent = "已连接"
  find("health").className = ""
  find("send").disabled = pending
  if (snapshot && snapshot.events.length === value.events.length && snapshot.running.join() === value.running.join()) return
  const changed = !snapshot || snapshot.conversation.length !== value.conversation.length
  snapshot = value
  if (tracking) selectEvent(snapshot.events.at(-1))
  if (changed) {
    const messages = find("messages")
    messages.replaceChildren(...snapshot.conversation.map(item => {
      const row = element("div","",item.role === "user" ? "" : "primary")
      const body = element("div")
      body.append(element("p",item.text))
      for (const source of item.sources || []) body.append(referenceLink(0,source))
      row.append(element("strong",item.role === "user" ? "你" : "主脑"),body)
      return row
    }))
    messages.scrollTop=messages.scrollHeight
  }
  render()
}
async function command(action,number,fields={}) {
  if (pending) return
  pending = true
  generation++
  notice()
  find("send").disabled=true
  try {
    const value=await request("/command",{action,number,revision:snapshot.revision,command:crypto.randomUUID(),...fields})
    if (action==="message") {
      find("composer").reset()
      find("sharing").open=false
      permissions=false
      tracking=true
      prompts=false
    }
    update(value)
  } catch (error) {
    notice(error.message)
  } finally {
    pending=false
    find("send").disabled=false
    find("freeze").disabled=false
  }
}
async function poll() {
  const start=generation
  try {
    if (!pending) {
      const value=await request("/snapshot")
      if (start===generation) update(value)
    }
  } catch (error) {
    find("health").textContent=error.message
    find("health").className="error"
  } finally {
    setTimeout(poll,1200)
  }
}
find("freeze").onclick=()=>command(frozen()?"thaw":"freeze",0)
find("follow").onclick=()=>{tracking=true; selectEvent(snapshot.events.at(-1)); render()}
find("details").onclick=()=>{prompts=false;render()}
find("prompts").onclick=()=>{prompts=true;tracking=false;render()}
find("monitor").onclick=()=>{permissions=false;render()}
find("permissions").onclick=()=>{permissions=true;tracking=false;prompts=false;render()}
find("example").onclick=()=>{
  find("message").value="请先分别委派两个工作脑，一个核对正确性，另一个核对默认加速比。拿到两份报告后判断能否替换默认实现。要求前向和梯度均通过，相对默认配置至少加速 1.10 倍。请引用两份报告。"
  find("materials").value="正确性记录：前向通过，梯度通过。\n计时记录：默认配置 100 微秒，候选 96 微秒，相对默认配置加速比 1.04167 倍。"
  find("sharing").open=true
}
find("composer").onsubmit=event=>{
  event.preventDefault()
  command("message",0,{text:find("message").value.trim(),materials:find("materials").value.split("\n").map(line=>line.trim()).filter(Boolean)})
}
poll()
