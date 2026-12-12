const {clock, duration, minute, cases, defaults, example, budget, parse, search} = demo;
const icons = {
  plane:'<path d="M2 10 22 2l-8 20-3-9-9-3Zm9 3L22 2"/>',
  arrow:'<path d="M4 12h16m-6-6 6 6-6 6"/>',
  up:'<path d="M12 20V4m-6 6 6-6 6 6"/>',
  wallet:'<rect x="3" y="6" width="18" height="14" rx="3"/><path d="M4 7V5l13-3v4m4 5h-6v4h6"/>',
  plus:'<path d="M5 12h14M12 5v14"/>',
  train:'<rect x="5" y="3" width="14" height="15" rx="4"/><path d="M5 11h14M12 3v8M8 15h1m6 0h1M9 18l-3 3m9-3 3 3"/>',
  coffee:'<path d="M4 9h13v6a5 5 0 0 1-5 5H9a5 5 0 0 1-5-5Zm13 1h2a3 3 0 0 1 0 6h-2M7 3v3m4-3v3m4-3v3"/>'
};
const icon = name => '<svg aria-hidden="true" viewBox="0 0 24 24">'+icons[name]+'</svg>';
const btn = (act,label,style="") => '<button type="button" class="'+style+'" data-act="'+act+'">'+label+'</button>';
const esc = s => s.replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;").replaceAll('"',"&quot;");
const samples = [
  [ "train", "当天往返", example ],
  [ "wallet", "预算 300 元", "12 月 18 日从上海财大去西湖大学云栖校区，11:00–13:00 开会，当天返回，预算不超过 300 元。" ],
  [ "coffee", "会后留半小时", "12 月 18 日上海财大往返西湖大学，11:00–13:00 开会。会后留半小时，下午 5 点前返回。" ]
];

const log = document.querySelector("#history");
const form = document.querySelector("#composer");
const input = form.querySelector("textarea");
const send = form.querySelector("button");
const examples = document.querySelector("#examples");
const welcome = document.querySelector("#welcome");
const newChat = document.querySelector("#new");
document.querySelector(".mark").innerHTML=icon("plane");
newChat.insertAdjacentHTML("afterbegin",icon("plus"));
send.innerHTML=icon("up");
examples.innerHTML=samples.map(([symbol,name],i)=>btn("example"+i,icon(symbol)+name)).join("");

let r, selected, waiting, pending;
const actions = (...options) => '<div class="actions">'+options.join("")+'</div>';
const chip = label => btn("say",label);
const compare = () => chip("对比一下方案");
const late = c => r.by!=null && c.home>r.by;
const ordered = () => [...search(r).prices].sort((a,b)=>a.price-b.price);
const label = c => "¥"+c.price+" · "+c.title;
const meeting = () => clock(r.start)+"–"+clock(r.end);
function resize(){
  input.style.height="auto";
  input.style.height=input.scrollHeight+"px";
  send.disabled=!input.value.trim();
}
function reset(){
  clearInterval(pending);
  log.replaceChildren();
  r=defaults();
  selected=null;
  waiting="first";
  welcome.hidden=examples.hidden=false;
  document.body.classList.remove("chat");
  input.placeholder="描述行程，或从下面的例子开始…";
  input.value="";
  resize();
  input.focus({preventScroll:true});
}
function message(who,html){
  const node=document.createElement("article");
  node.className=who;
  node.setAttribute("aria-label",who==="user"?"我":"TripLogic");
  node.innerHTML=who==="user"?'<div>'+esc(html)+'</div>':
    '<span class="mark">'+icon("plane")+'</span><div class="answer">'+html+'</div>';
  log.append(node);
  return node;
}
function reveal(node){
  // Long replies open at the first unread line instead of jumping past the quote.
  const previous=node.previousElementSibling;
  const context=previous?.classList.contains("user") && !node.querySelector(".tiers") ? Math.min(previous.offsetHeight+24,76) : 0;
  log.scrollTop=Math.max(0,node.offsetTop-context-18);
}
function reply(html){
  reveal(message("agent",html));
}
function updateQuotes(){
  waiting="quotes";
  const lines=["正在比较往返车次和席别…","正在核对接驳、到会和返程时间…"];
  const node=message("agent",'<div class="working"><i></i><span>'+lines[0]+'</span></div>');
  reveal(node);
  let step=0;
  pending=setInterval(()=>{
    if(++step<lines.length){
      node.querySelector(".working span").textContent=lines[step];
      return;
    }
    clearInterval(pending);
    const nearEnd=log.scrollHeight-log.scrollTop-log.clientHeight<60;
    node.querySelector(".answer").innerHTML=quotes();
    if(nearEnd) reveal(node);
  },540);
}

function quotes(){
  const {schedule,ontime,ranked}=search(r);
  const list=ordered();
  if(!schedule.length){
    const last=cases[2];
    return '<p>三组示例都无法满足现在的时间要求。</p><p>最早能在 '+clock(last.arrive)+' 到会场，最晚要在 '+clock(last.leave)+' 离开会场。'
      +(r.start<last.arrive+30?"按提前 30 分钟到会计算，会议最早能在 "+clock(last.arrive+30)+" 开始。":
        "会议 "+clock(r.end)+" 结束，"+(r.end>last.leave?"已经赶不上返程。":"会后最多能留 "+(last.leave-r.end)+" 分钟。"))+
      '</p>'+actions(...(r.free?[chip("散会就走")]:[]),chip("调整会议时间"));
  }
  if(!list.length){
    const min=Math.min(...schedule.map(x=>x.price));
    return '<p>只算往返车票，最低也要 <strong>¥'+min+'</strong>，超过了你设的 ¥'+r.amount+
      ' 上限。市内接驳还没算进去。</p><p>你可以给我新的金额，或者先看看不设上限时有哪些价格。</p>'+
      actions(chip("先看价格"),chip("调整预算"));
  }
  const conflict=!ontime.length;
  const firstHome=Math.min(...list.map(c=>c.home));
  const lead=conflict?
    '赶不上 <strong>'+clock(r.by)+'</strong> 回校。最早预计 <strong>'+clock(firstHome)+'</strong> 到，晚 '+duration(firstHome-r.by)+'。以下是推迟返回的备选。':
    '按 '+meeting()+' 的会议安排，'+(r.free?'会后留出 '+duration(r.free)+'，':'')+
    '有 '+ontime.length+' 档票价能满足'+(r.by!=null?' '+clock(r.by)+' 前返回的要求':'当天往返的要求')+'。';
  const finance = r.mode==="hard"?"已排除车票小计超过 ¥"+r.amount+" 的组合。完整费用能否控制在上限内仍待核实。":
    r.mode==="target"?"参考预算 ¥"+r.amount+"，超过的档位也列出供你权衡。":"";
  const rows=list.map(c=>{
    const details=c.out[3]===c.back[3]?"往返"+c.out[3]:"去程"+c.out[3]+"，返程"+c.back[3];
    const extra=c.leave-r.end;
    const delta = r.mode==="target" && c.price>r.amount ? " · 超参考预算 ¥"+ +(c.price-r.amount).toFixed(2) : "";
    const recommendation = c===ranked[0] && list.length>1 && (!conflict || c.home===firstHome) ? '<em>建议</em>' : "";
    return btn("pick"+c.id,`<strong>¥${c.price}</strong>
      <span><b>${c.title}</b>${recommendation}<small>${details} · ${extra?"会后有 "+extra+" 分钟":"散会即走"}${delta}</small></span>
      <span class="arrival">${clock(c.home)} 返回${late(c)?'<small class="warning">晚 '+duration(c.home-r.by)+'</small>':""}</span>${icon("arrow")}`,"tier");
  }).join("");
  return `<p>${lead}</p>${finance?"<p>"+finance+"</p>":""}
    <div class="tiers">${rows}</div>
    <small>每人往返高铁票价，未含四段市内交通费。示例报价仅用于体验。</small>
    <p>${list.length===1?"可以选这档，也可以补充其他要求。":"想选哪一档？也可以直接告诉我想改什么。"}</p>
    ${actions(chip("调整预算"),...(!r.free?[chip("会后留半小时")]:[]),...(list.length>1?[compare()]:[]))}`;
}
function choose(c){
  selected=c;
  waiting="chosen";
  log.lastElementChild.previousElementSibling?.querySelector('.tier[data-act="pick'+c.id+'"]')?.classList.add("chosen");
  const note=late(c)?"这比你的返回期限晚 "+duration(c.home-r.by)+"，我会保留原期限，把它标为备选。":"";
  reply(`<p>选好了，<strong>${label(c)}</strong>，预计 ${clock(c.arrive)} 到会场，${clock(c.home)} 回到学校。${note}</p>
    ${actions(btn("generate","按这个方案生成行程时间线","primary"),chip("换一档"),chip("调整预算"))}`);
}
function comparison(){
  const list=ordered();
  if(list.length<2) return '<p>目前不足两组可比较的方案。</p>'+quotes();
  const row=(name,f)=>'<tr><th>'+name+'</th>'+list.map(x=>'<td class="'+(selected===x?"picked":"")+'">'+f(x)+'</td>').join("")+'</tr>';
  const rows=[["方案",x=>x.title],["票价",x=>"¥"+x.price],["出门",x=>clock(x.depart)],["到会",x=>clock(x.arrive)],["会后空档",x=>x.leave-r.end+" 分钟"],["返回",x=>clock(x.home)]];
  if(r.by!=null) rows.push(["时限",x=>late(x)?"晚 "+(x.home-r.by)+" 分钟":"满足"]);
  rows.push(["",x=>btn("pick"+x.id,"选这档","text")]);
  const base=selected||search(r).ranked[0];
  return '<p>以 <strong>'+label(base)+'</strong> 为参照，其他组合的差别主要在返回时间和会后空档。</p>'+
    '<table>'+rows.map(([name,f])=>row(name,f)).join("")+'</table><p>'+
    list.filter(x=>x!==base).map(x=>x.title+"档"+(x.price<base.price?"省":"多花")+" ¥"+Math.abs(x.price-base.price)+"，"+(x.home<base.home?"早":"晚")+" "+Math.abs(x.home-base.home)+" 分钟回来。").join(" ")+"</p>";
}
function timeline(c){
  const {out,back,depart,arrive,leave,home}=c;
  const rows=[
    [depart,depart+31,"上海财大 → 上海南站 · 驾车"],
    [depart+31,minute(out[1]),"进站预留"],
    [minute(out[1]),minute(out[2]),out[0]+"　上海南站 → 杭州西站 · "+out[3]+" ¥"+out[4]],
    [minute(out[2]),arrive-29,"出站预留"],
    [arrive-29,arrive,"杭州西站 → 云栖校区 · 驾车"],
    [arrive,arrive+30,"到会预留"],
    [r.start,r.end,"西湖大学 · 云栖校区开会"],
    [leave,leave+37,"云栖校区 → 杭州东站 · 驾车"],
    [leave+37,minute(back[1]),"进站预留"],
    [minute(back[1]),minute(back[2]),back[0]+"　杭州东站 → 上海虹桥站 · "+back[3]+" ¥"+back[4]],
    [minute(back[2]),home-32,"出站预留"],
    [home-32,home,"上海虹桥站 → 上海财大 · 驾车"]
  ];
  return '<ol class="timeline">'+rows.map(([a,b,n],index)=>
    '<li class="'+([2,6,9].includes(index)?"focus":"")+'"><time>'+clock(a)+' – '+clock(b)+'</time><span>'+n+'<small>'+duration(b-a)+'</small></span></li>').join("")+'</ol>';
}
function report(c){
  waiting="report";
  const {depart,arrive,home,out,back,leave,price}=c;
  const margin=r.start-arrive-30;
  const after=leave-r.end;
  const constraint=late(c)?'<p class="warning">这是时间备选。比原要求的 '+clock(r.by)+' 晚 '+duration(home-r.by)+'，还没有改动你的返回期限。</p>':"";
  const cost=r.amount==null?"":price>r.amount?"票价已超参考预算 ¥"+ +(price-r.amount).toFixed(2)+"。":
    "按 ¥"+r.amount+" 的"+(r.mode==="hard"?"上限":"参考预算")+"，留给四段接驳的金额为 ¥"+ +(r.amount-price).toFixed(2)+"。完整费用能否满足预算仍待核实。";
  reply(`<h2>上海 ⇄ 杭州 · 12 月 18 日</h2>
    <p>按你选的<strong>${label(c)}</strong>，${clock(depart)} 从上海财大武东路校区出门，预计 ${clock(arrive)} 到西湖大学云栖校区，${clock(home)} 返回上海财大。</p>
    ${constraint}
    <p>全天 ${duration(home-depart)}，扣除会议后往返耗时 ${duration(home-depart-r.end+r.start)}。</p>
    <div class="advice">提前 ${r.start-arrive} 分钟到会。扣除 30 分钟预留，额外余量${margin<10?"仅":"为"} ${margin} 分钟。
    ${after?"会后有 "+duration(after)+"，最晚 "+clock(leave)+" 要离开会场。":"散会后要立即出发，会议延长 1 分钟就会挤占进站预留。建议提前约好车。"}</div>
    <h3>行程时间线</h3>
    ${timeline(c)}
    <h3>费用明细</h3>
    <dl>
      <div><dt>去程 · ${out[0]} ${out[3]}</dt><dd>¥${out[4]}</dd></div>
      <div><dt>返程 · ${back[0]} ${back[3]}</dt><dd>¥${back[4]}</dd></div>
      <div><dt>上海和杭州的四段接驳</dt><dd>待核实</dd></div>
      <div><dt>已知小计</dt><dd>¥${price}</dd></div>
    </dl>
    <p>${cost}还没有核对单位差旅政策，请确认可报销的席别和市内交通标准。</p>
    <small>${c.id?"模拟车次和票价，接驳沿用历史示例估时。":"历史示例 · 飞常准班次及报价，高德驾车估时。原查询于 2026-12-12 00:22（北京时间）。"}未实时核验余票，未预订。</small>
    ${actions(...(late(c)?[chip("接受 "+clock(home)+" 返回")]:[]),compare(),chip("换一档"),chip("调整会议时间"))}`);
}
function clarify(){
  if(!r.campus){
    waiting="campus";
    reply('<p>你去的是西湖大学云栖校区吗？我需要按校区估算车站到会场的时间。</p>'+
      actions(chip("是，云栖校区"),chip("其他校区")));
    return true;
  }
  if(r.start==null){
    waiting="time";
    reply('<p>会议几点开始、几点结束？可以直接发时间段，也可以用示例时间。</p>'+
      actions(chip("11:00–13:00"),chip("11:30–13:30")));
    return true;
  }
  return false;
}
function pickFromText(text){
  const list=ordered();
  const money=text.match(/(?:¥|￥|选|要|按|看|用|^)(\d{3})(?:元|那档|这档|档|的|$)/);
  if(money) return cases.find(c=>c.price===Number(money[1]));
  const index=text.match(/第([一二三123])(?:个|档|种|套|项)/);
  if(index) return list[Number(index[1]) ? Number(index[1])-1 : "一二三".indexOf(index[1])];
  return cases.find(c=>text.includes(c.title)) || (/最便宜|省钱|最低价/.test(text)?list[0]:null);
}
function handle(text,act){
  const s=text.replace(/\s/g,"");
  const first=waiting==="first";
  if(first) r.start=r.end=null;
  if(/其他校区|云谷/.test(s)){
    r.campus=false; selected=null; waiting="campus";
    return reply('<p>目前只有云栖校区的接驳示例，其他校区还无法估时。愿意用云栖校区体验吗？</p>'+actions(chip("用云栖校区")));
  }
  if(s==="调整预算" || s==="设置预算"){
    waiting="budget";
    return reply('<p>当前是「'+budget(r)+'」。想控制在多少元？可以说“预算 350 元左右”，或“最多 300 元”。</p>'+
      actions(chip("先看价格"),chip("参考预算 350 元"),chip("上限 300 元"),chip("不设上限")));
  }
  if(s==="调整会议时间"){
    waiting="time";
    return reply("<p>告诉我新的开始和结束时间，比如 11:00–13:30。其他条件我会保留。</p>");
  }
  const patch=parse(text);
  if(waiting==="budget" && /^\d+(\.\d{1,2})?元?$/.test(s)){
    patch.mode="target"; patch.amount=parseFloat(s);
  }
  if(waiting==="campus" && /^(是|没错|对|好的?|是的)$/.test(s)) patch.campus=true;
  if(patch.start!=null && (patch.start>=patch.end || patch.end>=1440)){
    waiting="time";
    return reply("<p>请给我同一天从早到晚的会议时间，比如 11:00–13:00。</p>");
  }
  if(selected && s==="接受"+clock(selected.home)+"返回"){
    r.by=selected.home;
    return reply("<p>已把本次最晚返回时间改为 <strong>"+clock(r.by)+"</strong>。上面这份行程的班次和费用保持不变。</p>"+actions(compare(),chip("换一档")));
  }
  const generate=act==="generate" || /时间线|详细行程|具体行程|生成行程|展开行程|行程明细/.test(s);
  const chosen=act.startsWith("pick")?cases[Number(act.slice(4))]:pickFromText(s);
  if(chosen && !first && patch.amount==null && !("by" in patch || "start" in patch || "free" in patch)){
    delete patch.goal;
    if(ordered().includes(chosen)){
      selected=chosen;
      if(!clarify()) return generate?report(chosen):choose(chosen);
      return;
    }
    return reply("<p>这档已经不符合最新的时间或预算条件。</p>"+quotes());
  }
  const changed=Object.keys(patch).length>0;
  if(changed){
    Object.assign(r,patch);
    selected=null;
  }
  if(clarify()) return;
  if(/对比|比较一下|其他方案|不同方案|别的方案/.test(s)) return reply(comparison());
  if(generate && selected) return report(selected);
  if(first || changed || generate || /换一档|看价格|报价|重查|有哪些方案/.test(s)){
    selected=null;
    return updateQuotes();
  }
  reply("<p>我还没理解这条补充。这个原型可以调整预算、会议时间和返回要求。试试“会后留半小时，下午五点前回来”。</p>"+
    actions(chip("调整预算"),chip("调整会议时间"),chip("重新看价格")));
}

function submit(text,act=""){
  if(!text.trim()) return;
  clearInterval(pending);
  const progress=log.querySelector(".working");
  if(progress) progress.closest("article").remove();
  // Previous replies are immutable. Only the latest controls send a new answer.
  log.querySelectorAll("button:not(:disabled)").forEach(b=>b.disabled=true);
  welcome.hidden=examples.hidden=true;
  document.body.classList.add("chat");
  input.placeholder="补充要求，或直接回复我…";
  if(!act || act.startsWith("example")) input.value="";
  resize();
  message("user",text.trim());
  handle(text.trim(),act);
  if(matchMedia("(pointer:fine)").matches)input.focus({preventScroll:true});
}
newChat.addEventListener("click",reset);
input.addEventListener("input",resize);
input.addEventListener("keydown",e=>{
  if(e.key==="Enter" && !e.shiftKey && !e.isComposing){
    e.preventDefault();
    form.requestSubmit();
  }
});
form.addEventListener("submit",e=>{
  e.preventDefault();
  submit(input.value);
});
document.querySelector("main").addEventListener("click",e=>{
  const button=e.target.closest("[data-act]");
  if(!button || button.disabled) return;
  const act=button.dataset.act;
  let text=button.textContent;
  if(act.startsWith("example")) text=samples[Number(act.slice(-1))][2];
  if(act.startsWith("pick")) text="我选 "+label(cases[Number(act.slice(4))]);
  submit(text,act);
});
reset();
