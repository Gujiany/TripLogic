// Fixed 2026-12-18 demonstration. All times are Beijing minutes after midnight.
// Ticket prices in yuan. No ground fare or policy is available in this example.
const demo = (() => {
  const clock = m => String(Math.floor(m / 60)).padStart(2,"0") + ":" + String(m % 60).padStart(2,"0");
  const duration = m => m < 60 ? m + " 分钟" :
    Math.floor(m/60) + " 小时" + (m%60 ? " " + m%60 + " 分钟" : "");
  const minute = s => Number(s.split(":")[0])*60 + Number(s.split(":")[1]);
  const cases = [
    { title:"尽早返回", out:["G1315","08:34","09:45","商务座",327], back:["G204","14:22","15:09","一等座",129] },
    { title:"节省费用", out:["模拟 B1","08:00","09:12","二等座",136], back:["模拟 B2","14:55","15:49","二等座",132] },
    { title:"时间宽松", out:["模拟 C1","07:26","08:47","一等座",201], back:["模拟 C2","15:20","16:10","一等座",197] }
  ].map(({title,out,back},id) => ({
    id,title,out,back,price:out[4]+back[4],
    depart:minute(out[1])-45-31, arrive:minute(out[2])+15+29,
    leave:minute(back[1])-45-37, home:minute(back[2])+15+32
  }));
  const defaults = () => ({start:660,end:780,by: null,free:0,mode:"explore",amount:null,goal:"early",campus:false});
  const example = "12 月 18 日从上海财大去杭州西湖大学开会，11:00 到 13:00，希望当天 14:00 前回到学校。";
  const modes = {explore:"先看价格",target:"参考预算",hard:"硬上限",open:"不设上限"};
  const budget = r => modes[r.mode] + (r.amount == null ? "" : " ¥" + r.amount);
  function parse(text) {
    const patch = {};
    const s = text.replace(/\s/g,"").replaceAll("：",":")
      .replace(/(十[一二]?|[一二两三四五六七八九])(?=点)/g,(_,n)=>
        String(n.startsWith("十") ? 10+"一二".indexOf(n[1])+1 : "零一二三四五六七八九".indexOf(n.replace("两","二"))));
    function time(raw) {
      const [,period,h,m] = raw.match(/(上午|下午|中午|晚上)?(\d{1,2})(?::|点)(\d{1,2}|半)?/);
      return (+h + (["下午","晚上"].includes(period) && +h < 12 ? 12 : 0))*60 + (m === "半" ? 30 : Number(m||0));
    }
    const stamp = /(?:上午|下午|中午|晚上)?(?:[01]?\d|2[0-3])(?::[0-5]\d|点(?:半|[0-5]?\d分?)?)/.source;
    const range = s.match(new RegExp("("+stamp+")(?:到|至|[-~–—]|开始[，,]?)("+stamp+")"));
    if(range) {
      patch.start=time(range[1]); patch.end=time(range[2]);
      if(patch.start>=600 && patch.end<360 && !/上午|^0/.test(range[2])) patch.end+=720;
    }
    const rest = range ? s.replace(range[0],"") : s;
    const deadline = rest.match(new RegExp("("+stamp+")(?:之?前|以前|左右)?(?:能|要|必须)?(?:回|返|到家|抵达)")) ||
      rest.match(new RegExp("(?:最晚|返回时间|返回改到|改到|推迟到|放宽到|回程改成|接受)("+stamp+")"));
    if(deadline) patch.by=time(deadline[1]);
    if(/不限时间|不限制返回|不限制时间|取消返[回程]限制|返回时间不限|当天回来就行/.test(s)) patch.by=null;
    if(/云栖/.test(s)) patch.campus=true;
    const money = s.match(/(?:预算|上限|不超过|最多|控制在|不高于|不超)(?:在|为|是|改成|改到|改为|大约|约|最多|不超过|不超|[¥￥])*(\d+(?:\.\d{1,2})?)(?![\d:点月日])/)
      || s.match(/(\d+(?:\.\d{1,2})?)元(?:左右|以内|以下|上下)/);
    if(money) {
      patch.amount=Number(money[1]);
      patch.mode=/硬上限|最多|上限|不超过|不超|以内|以下|不高于/.test(s) ? "hard" : "target";
    }
    if(/先看价|先看票价|预算不确定|不知道预算|取消预算/.test(s)) Object.assign(patch,{mode:"explore",amount:null});
    if(/不限预算|不设上限|预算不限|不限制预算/.test(s)) Object.assign(patch,{mode:"open",amount:null});
    if(/省钱|便宜|二等座|低价/.test(s)) patch.goal="cost";
    if(/宽松|稳妥|从容|余量/.test(s)) patch.goal="room";
    if(/尽早|早点回/.test(s)) patch.goal="early";
    const free=s.match(/(?:留出?|会后|空出)(\d+)分/);
    if(/不用留|不留时间|散会就走|会后直接走/.test(s)) patch.free=0;
    else if(free) patch.free=Number(free[1]);
    else if(/半小时/.test(s)) patch.free=30;
    else if(/吃饭|午饭|午餐|一小时|1小时/.test(s)) patch.free=60;
    return patch;
  }
  function search(r) {
    const schedule = cases.filter(c => c.arrive+30 <= r.start && c.leave-r.end >= r.free);
    const prices = schedule.filter(c => r.mode !== "hard" || c.price <= r.amount);
    const ontime = prices.filter(c => r.by == null || c.home <= r.by);
    const score = c => r.goal==="cost" ? c.price : r.goal==="room" ? -c.leave : c.home;
    const ranked = [...(ontime.length ? ontime : prices)].sort((a,b) =>
      (r.mode==="target" ? Math.max(a.price-r.amount,0)-Math.max(b.price-r.amount,0) : 0) || score(a)-score(b));
    return {schedule,prices,ontime,ranked};
  }
  return {clock,duration,minute,defaults,example,modes,budget,parse,search,cases};
})();
