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
    const model = member.state.mode === "running" || member.number && !active(member) ? member.state.model : snapshot.models[member.workbench]
    if (model) identity.append(element("div",(member.number ? "工作台 " + member.workbench + " · " : "") + model.name,"muted"))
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
    if (event.changes.model) content.append(element("small",event.changes.model.name + " · " + event.changes.model.model))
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
  find("model").textContent = "主脑 · " + snapshot.models[0].model
  if (!find("configuration").hidden) return showWorkers()
  find("freeze").disabled = pending
  find("freeze").textContent = frozen() ? "恢复全部" : "暂停全部"
  if (!find("outputs").hidden) return showOutputs(principal)
  const usage = snapshot.events.reduce((total,event)=>total+(event.usage ? event.usage.input+event.usage.output : 0),0)
  find("title").textContent = principal.mission || "向主脑提出第一个问题"
  find("state").textContent = frozen() ? "全局暂停" : status(principal)
  find("metrics").textContent = snapshot.running.length + " 个在途调用 · " + usage.toLocaleString() + " 已结算词元 · " + snapshot.events.length + " 条事件"
  find("follow").textContent = tracking ? "正在跟随" : "跟随最新"
  find("follow").disabled = tracking || permissions
  people()
  timeline()
  inspect().catch(error=>notice(error.message))
}
function update(value) {
  find("health").textContent = "已连接"
  find("health").className = ""
  find("send").disabled = pending || !prepared
  if (snapshot && snapshot.events.length === value.events.length && snapshot.running.join() === value.running.join()
      && JSON.stringify(snapshot.models) === JSON.stringify(value.models)) return
  const first = !snapshot
  snapshot = value
  if (tracking) selectEvent(snapshot.events.at(-1))
  if (first) showView()
  else render()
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
      find("bindings").replaceChildren()
      prepareSignature()
      find("reportScope").value="current"
      tracking=true
      prompts=false
    }
    update(value)
  } catch (error) {
    notice(error.message)
  } finally {
    pending=false
    find("send").disabled=!prepared
    find("freeze").disabled=false
  }
}
async function pollOnce() {
  const start=generation
  try {
    if (!pending) {
      const value=await request("/snapshot")
      if (start===generation) update(value)
    }
  } catch (error) {
    find("health").textContent=error.message
    find("health").className="error"
  }
}
async function poll() {
  await pollOnce()
  setTimeout(poll,1200)
}
find("freeze").onclick=()=>command(frozen()?"thaw":"freeze",0)
find("follow").onclick=()=>{tracking=true; selectEvent(snapshot.events.at(-1)); render()}
find("details").onclick=()=>{prompts=false;render()}
find("prompts").onclick=()=>{prompts=true;tracking=false;render()}
function showDelivery(parent,item,number) {
  if (item.text) parent.append(element("p",item.text))
  for (const [name,value] of Object.entries(item.outputs || {})) {
    const base = item.results[name]
    const entries = name.endsWith("/") ? value : [{path:"",text:value}]
    for (const entry of entries) {
      const line = element("div","","line resultName")
      line.append(element("strong",name + entry.path),button("查看记录 ↗",()=>details(number,base + entry.path),"plain"))
      parent.append(line,element("p",entry.text))
    }
  }
}
function availableSources(directory) {
  const choices = new Map()
  for (const path of snapshot.brains[0].keys) {
    const parts = path.match(/^\/(arguments|results)\/@int64:(\d+)\/(.+)$/)
    if (!parts) continue
    const [,kind,goal,key] = parts
    const title = "任务 " + goal + (kind === "results" ? " · 产出 · " : " · 输入 · ")
    if (!directory) choices.set(path,title+key)
    else {
      const segments = key.split("/")
      for (let depth=1;depth<segments.length;depth++) {
        const prefix = segments.slice(0,depth).join("/") + "/"
        choices.set("/" + kind + "/@int64:" + goal + "/" + prefix,title+prefix)
      }
    }
  }
  return [...choices].reverse()
}
function inputField(name,value="") {
  const text = element("textarea")
  text.rows = 2
  text.value = value
  text.placeholder = "填写" + name
  text.setAttribute("aria-label",name)
  return text
}
function binding(name,inplace,initial) {
  const group = element("div","","binding")
  group.dataset.name = name
  const directory = name.endsWith("/")
  const line = element("div","","line")
  const choice = element("select")
  choice.setAttribute("aria-label",name + " 来源")
  choice.add(new Option("手动填写",""))
  for (const [path,label] of availableSources(directory)) choice.add(new Option(label,path))
  const body = element("div")
  choice.onchange = ()=>{body.hidden=Boolean(choice.value)}
  line.append(element("strong",(inplace ? "inplace · " : "读参 · ") + name),choice)
  group.append(line,body)
  if (directory) {
    const rows = element("div")
    function add(entry={}) {
      const row = element("div","","directoryEntry")
      const path = element("input")
      path.placeholder = "相对子路径"
      path.setAttribute("aria-label",name+" 子路径")
      path.value = entry.path || ""
      const remove = button("移除",()=>row.remove(),"plain")
      remove.type = "button"
      row.append(path,inputField(name+" 内容",entry.text),remove)
      rows.append(row)
    }
    const append = button("＋ 添加子路径",()=>add(),"plain")
    append.type = "button"
    body.append(rows,append)
    for (const entry of initial || [{}]) add(entry)
    group.value = ()=>choice.value ? {source:choice.value} : [...rows.children].map(row=>({
      path:row.querySelector("input").value.trim(),text:row.querySelector("textarea").value
    }))
  } else {
    const text = inputField(name,initial)
    body.append(text)
    group.value = ()=>choice.value ? {source:choice.value} : text.value
  }
  return group
}
let prepared = false
let definitionNumber = 0
async function prepareSignature(example) {
  const order = ++definitionNumber
  prepared = false
  find("send").disabled = true
  const hint = find("signatureHint")
  const area = find("bindings")
  try {
    const task = await request("/signature",{signature:find("signature").value})
    if (order !== definitionNumber) return
    const previous = new Map([...area.children].map(row=>[row.dataset.name,row]))
    area.replaceChildren(...[...task.reads,...task.inplace].map(name=>{
      const inplace = task.inplace.includes(name)
      const existing = previous.get(name)
      if (!example && existing) {
        existing.querySelector("strong").textContent = (inplace ? "inplace · " : "读参 · ") + name
        return existing
      }
      return binding(name,inplace,example?.[name])
    }))
    hint.textContent = "写参 · " + task.writes.join("、") + "　·　目录以 / 结尾，原地读写用 inplace"
    hint.className = "muted"
    prepared = true
    find("send").disabled = pending || !snapshot
  } catch (error) {
    if (order !== definitionNumber) return
    hint.textContent = error.message
    hint.className = "danger"
  }
}
find("signature").oninput = ()=>prepareSignature()
find("example").onclick=()=>{
  find("signature").value="rwfunc 评估替换(正确性记录, 计时记录) -> (结论)"
  find("message").value="请先分别委派两个工作脑，一个核对正确性，另一个核对默认加速比。拿到两份报告后判断能否替换默认实现。要求前向和梯度均通过，相对默认配置至少加速 1.10 倍。请引用两份报告。"
  prepareSignature({正确性记录:"前向通过，梯度通过。",计时记录:"默认配置 100 微秒，候选 96 微秒，相对默认配置加速比 1.04167 倍。"})
}
find("novel").onclick=()=>{
  find("signature").value="rwfunc 续写章节(人物/, 时间线) -> (正文, 伏笔/)"
  find("message").value="直接 reply，无需委派。为小说续写一段正文。伏笔/ 必须有两条独立记录，分别是铜钥匙和灯塔/明信片，只写简短线索。"
  prepareSignature({"人物/":[{path:"秦雾",text:"女，天生失聪，在旧渡口等弟弟。"},{path:"秦川",text:"秦雾的弟弟，失踪七年。"}],时间线:"凌晨四点十七分停电。秦雾用刻着37的铜钥匙打开铁柜，发现一张灯塔明信片。"})
}
find("composer").onsubmit=event=>{
  event.preventDefault()
  if (!prepared) return
  const bindings = Object.fromEntries([...find("bindings").children].map(row=>[row.dataset.name,row.value()]))
  command("message",0,{text:find("message").value.trim(),signature:find("signature").value,bindings})
}

const protocols = {
  openai:{title:"OpenAI",address:"https://api.openai.com/v1",suffix:"/chat/completions",example:"gpt-4.1-mini"},
  claude:{title:"Claude",address:"https://api.anthropic.com/v1",suffix:"/messages",example:"claude-sonnet-4-6"}
}
let profiles = []
let routes = []
let editing
let dirty = false
let locked = false
let testSequence = 0

function saveStatus(message, failure=false) {
  find("saveResult").textContent = message
  find("saveResult").className = failure ? "danger" : ""
  find("resetModels").disabled = locked
  find("saveModels").disabled = locked || !dirty
  document.querySelector(".settings").inert = locked
}
function changed() {
  dirty = true
  saveStatus("尚未保存")
}
function showWorkers() {
  const goal = snapshot.brains[0].state.goal
  const workers = snapshot.brains.filter(brain=>brain.number && brain.state.goal === goal)
  document.querySelectorAll("#assignments small").forEach((node,index)=>{
    const worker = workers.find(brain=>brain.workbench === index+1)
    node.textContent = worker ? brainName(worker.number) : ""
  })
}
function showRoutes() {
  const labels = ["主脑","默认工作脑",...routes.slice(2).map((_,index)=>"工作台 " + (index+1))]
  find("assignments").replaceChildren(...routes.map((profile,index)=>{
    const row = element("label")
    const heading = element("span",labels[index])
    const select = element("select")
    select.setAttribute("aria-label",labels[index])
    if (index >= 2) {
      heading.append(element("small"))
      select.add(new Option("默认 · " + routes[1].name,""))
    }
    profiles.forEach((item,number)=>select.add(new Option(item.name || "未命名",number)))
    select.value = profile ? String(profiles.indexOf(profile)) : ""
    select.onchange = ()=>{
      routes[index] = select.value === "" ? null : profiles[select.value]
      changed()
      showProfiles()
      if (index === 1) showRoutes()
    }
    row.append(heading,select)
    return row
  }))
  showWorkers()
}
function showProfiles() {
  find("profiles").replaceChildren(...profiles.map(profile=>{
    const row = button("",()=>edit(profile),"row",editing === profile)
    const label = element("span")
    label.append(element("strong",profile.name || "未命名"),element("div",profile.model || "待填写标识","muted"))
    row.append(label,element("small",protocols[profile.format].title))
    return row
  }))
  const assigned = routes.includes(editing)
  find("removeModel").disabled = assigned
  find("removeModel").title = assigned ? "先将使用它的主脑或工作台切换到其他模型" : ""
}
function preview() {
  const protocol = protocols[editing.format]
  for (const format of Object.keys(protocols)) find(format).setAttribute("aria-pressed",String(format === editing.format))
  find("baseUrl").placeholder = protocol.address
  find("endpoint").textContent = "POST " + (editing.baseUrl || protocol.address).replace(/\/+$/,"") + protocol.suffix
  find("identifier").placeholder = protocol.example
  find("secret").placeholder = editing.keyFrom && !editing.clear ? "已保存，留空保留" : "无鉴权的本地服务可留空"
  find("clearSecret").parentElement.hidden = !editing.keyFrom || Boolean(editing.apiKey)
  testSequence++
  find("testResult").textContent = ""
  find("testModel").disabled = false
}
function edit(profile) {
  editing = profile
  find("profileName").value = profile.name
  find("baseUrl").value = profile.baseUrl
  find("identifier").value = profile.model
  find("secret").value = profile.apiKey || ""
  find("clearSecret").checked = Boolean(profile.clear)
  preview()
  showProfiles()
  showRoutes()
}
function settings(profile) {
  const {format,baseUrl,model,keyFrom,apiKey,clear} = profile
  const credential = apiKey ? {apiKey} : {keyFrom:clear ? "" : keyFrom}
  return {format,baseUrl,model,...credential}
}
function configuration() {
  const models = Object.fromEntries(profiles.map(profile=>[profile.name,settings(profile)]))
  if (Object.keys(models).length !== profiles.length) throw new Error("配置名称不能重复")
  const workbenches = {}
  routes.slice(2).forEach((profile,index)=>{if (profile) workbenches[index+1]=profile.name})
  return {models,principal:routes[0].name,defaultWorker:routes[1].name,workbenches}
}
async function synchronize(save) {
  locked = true
  saveStatus(save ? "保存中…" : "读取中…")
  try {
    const data = await request("/configuration",save ? configuration() : undefined)
    profiles = Object.entries(data.models).map(([name,fields])=>({name,...fields}))
    const lookup = name=>profiles.find(profile=>profile.name === name)
    routes = [lookup(data.principal),lookup(data.defaultWorker),...snapshot.models.slice(1).map((_,index)=>lookup(data.workbenches[index+1]))]
    edit(lookup(editing?.name) || routes[0])
    dirty = false
    locked = false
    saveStatus(save ? "已保存" : "")
    if (save) pollOnce()
  } catch (error) {
    locked = false
    saveStatus(error.message,true)
  }
}
for (const [field,property] of Object.entries({profileName:"name",baseUrl:"baseUrl",identifier:"model",secret:"apiKey",clearSecret:"clear"})) {
  find(field).oninput = event=>{
    if (property === "baseUrl") find("secret").value = editing.apiKey = ""
    editing[property] = property === "clear" ? event.target.checked : event.target.value.trim()
    changed()
    preview()
    if (property === "name" || property === "model") showProfiles()
    if (property === "name") showRoutes()
  }
}
for (const format of Object.keys(protocols)) {
  find(format).onclick = ()=>{
    if (editing.format === format) return
    if (editing.baseUrl === protocols[editing.format].address) editing.baseUrl = protocols[format].address
    editing.apiKey = ""
    editing.format = format
    changed()
    edit(editing)
  }
}
find("addModel").onclick = ()=>{
  const profile = {name:"新模型 " + (profiles.length+1),format:"openai",baseUrl:protocols.openai.address,model:""}
  profiles.push(profile)
  changed()
  edit(profile)
  find("profileName").focus()
  find("profileName").select()
}
find("removeModel").onclick = ()=>{
  profiles.splice(profiles.indexOf(editing),1)
  changed()
  edit(routes[0])
}
find("resetModels").onclick = ()=>synchronize(false)
find("saveModels").onclick = ()=>synchronize(true)
find("testModel").onclick = async ()=>{
  const sequence = ++testSequence
  const result = find("testResult")
  find("testModel").disabled = true
  result.className = ""
  result.textContent = "正在请求模型…"
  try {
    const usage = await request("/test-model",{name:editing.name,settings:settings(editing)})
    if (sequence === testSequence) result.textContent = "连接成功 · " + usage.milliseconds + " 毫秒"
  } catch (error) {
    if (sequence === testSequence) {
      result.className = "danger"
      result.textContent = error.message
    }
  } finally {
    if (sequence === testSequence) find("testModel").disabled = false
  }
}
function showView() {
  if (!snapshot) return
  const route = location.hash.slice(1)
  const page = pages.includes(route) ? route : "home"
  const home = page === "home"
  permissions = page === "permissions"
  if (permissions) {
    tracking = false
    prompts = false
  }
  find("outputs").hidden = !home
  find("workspace").hidden = page !== "monitor" && !permissions
  find("configuration").hidden = page !== "models"
  find(home ? "conversationControls" : "monitorControls").append(find("freeze"))
  for (const name of pages) find(name).setAttribute("aria-pressed",String(name === page))
  find("location").textContent = snapshot.configurationPath
  if (page === "models" && !dirty && !locked) synchronize(false)
  render()
}
const pages = ["home","monitor","permissions","models"]
for (const name of pages) find(name).onclick = ()=>{location.hash=name}
window.addEventListener("hashchange",showView)
window.addEventListener("beforeunload",event=>{if (dirty) event.preventDefault()})

function details(number,path) {
  tracking = false
  prompts = false
  if (path) selectEvent(snapshot.events.find(event=>event.brain === number && event.keys.includes(path)),path)
  else selectEvent(latest(number))
  location.hash = "monitor"
}
function openReport(number) {
  if (snapshot.brains[number].state.goal !== snapshot.brains[0].state.goal) {
    find("reportScope").value = "all"
    showReports()
  }
  const report = find("worker-" + number)
  report.focus({preventScroll:true})
  report.scrollIntoView({block:"nearest",behavior:"smooth"})
}
function citation(source) {
  const [address,path] = source.split(/:(?=\/)/)
  if (path?.startsWith("/reports/")) return button(brainName(Number(address)) + " 的报告 ↗",()=>openReport(Number(address)),"citation")
  const number = path ? Number(address) : 0
  const key = path || source
  const label = key.replace(/^\/(arguments|results)\/@int64:\d+\//,"")
  return button("依据 · " + label + " ↗",()=>details(number,key),"citation")
}
function showConversation() {
  const messages = find("messages")
  if (messages.dataset.count === String(snapshot.conversation.length)) return
  messages.dataset.count = snapshot.conversation.length
  messages.replaceChildren(...snapshot.conversation.map(item=>{
    const user = item.role === "user"
    const row = element("article","",user ? "question" : "answer")
    row.append(element("strong",user ? "你" : "主脑"))
    if (user && item.task) row.append(element("code",item.task.signature))
    showDelivery(row,item,0)
    if (item.sources?.length) {
      const references = element("div","","line")
      references.append(...item.sources.map(citation))
      row.append(references)
    }
    return row
  }))
  if (!snapshot.conversation.length) {
    const welcome = element("div","","empty")
    welcome.append(element("strong","想让主脑做什么？"),element("p","直接提问，或试试小说示例。历史材料需要显式绑定为读参。"))
    messages.append(welcome)
  }
  const last = messages.lastElementChild
  messages.scrollTop += last.getBoundingClientRect().top - messages.getBoundingClientRect().top - 16
}
function workerReport(worker) {
  const card = element("article")
  card.id = "worker-" + worker.number
  card.tabIndex = -1
  const heading = element("div","","line")
  heading.append(element("strong",brainName(worker.number)),element("span",status(worker),"badge"))
  if (worker.state.model) heading.append(element("small",worker.state.model.name))
  if (find("reportScope").value === "all") heading.append(element("small","目标 " + worker.state.goal))
  heading.append(button("运行详情 ↗",()=>details(worker.number),"plain"))
  card.append(heading,element("div",worker.mission,"muted"))
  if (worker.state.task) card.append(element("code",worker.state.task.signature))
  if (worker.state.error) card.append(element("p",worker.state.error,"danger"))
  if (worker.report) {
    showDelivery(card,worker.report,worker.number)
    if (worker.report.sources.length) {
      const evidence = element("details")
      evidence.open = Boolean(find(card.id)?.querySelector("details[open]"))
      evidence.append(element("summary","引用依据 · " + worker.report.sources.length))
      for (const source of worker.report.sources) {
        const content = element("div")
        const read = async ()=>{
          const {value} = await request("/node?" + new URLSearchParams({brain:worker.number,path:source}))
          content.append(element("p",typeof value === "string" ? value : value.text),button("查看记录 ↗",()=>details(worker.number,source),"plain"))
        }
        evidence.addEventListener("toggle",()=>{if (evidence.open) read().catch(error=>notice(error.message))},{once:true})
        evidence.append(content)
      }
      card.append(evidence)
    }
  }
  return card
}
function showReports() {
  const reports = find("reports")
  const all = find("reportScope").value === "all"
  const workers = snapshot.brains.slice(1).filter(worker=>all || worker.state.goal === snapshot.brains[0].state.goal)
  workers.sort((left,right)=>right.state.goal-left.state.goal)
  reports.replaceChildren(...workers.map(workerReport))
  if (!workers.length) reports.append(element("div","主脑委派任务后，工作脑的报告和引用依据会显示在这里。","empty"))
}
function showOutputs(principal) {
  find("conversationState").textContent = frozen() ? "全局暂停" : status(principal)
  find("warning").textContent = active(principal) ? "新消息将关闭旧目标的未完成委派" : ""
  const activity = find("activity")
  activity.replaceChildren()
  if (active(principal)) {
    activity.append(element("span",principal.state.error || status(principal),principal.state.error ? "danger" : "muted"))
    if (principal.state.paused) activity.append(button("恢复主脑",()=>command("resume",0)))
    activity.append(button("运行详情 ↗",()=>details(0),"plain"))
  }
  showConversation()
  showReports()
}
find("reportScope").onchange = showReports
prepareSignature()
poll()
