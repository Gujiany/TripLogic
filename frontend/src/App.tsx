import { useEffect, useState } from "react";
import type { FormEvent } from "react";

const tripStorageKey = "triplogic.activeTrip";
const userId = import.meta.env.VITE_TRIPLOGIC_USER_ID ?? "triplogic-local";

type Question = {
  id: string;
  prompt: string;
  optional: boolean;
  options: { id: string; label: string; requires_amount: boolean }[];
};

type WorkSlot = { start: string; end: string };
type TripRequest = {
  origin: string | null;
  return_to: string | null;
  destination: string | null;
  work_address: string | null;
  earliest_departure: string | null;
  latest_return: string | null;
  work_slots: WorkSlot[] | null;
  budget_cents: number | null;
  budget_hard: boolean | null;
  reimbursement_cap_cents: number | null;
  trip_overrides: { ranking?: string; stay?: string };
  buffers: Record<string, number>;
};

type TripView = {
  trip_id: string;
  status: "created" | "running" | "needs_input" | "needs_review" | "ready" | "failed";
  request: TripRequest;
  missing: string[];
  questions: Question[];
  clarifications: string[];
  latest_result: { explanation: string | null } | null;
  current_version: TripVersion | null;
};

type TripVersion = {
  version_id: string;
  selected_plan_id: string;
  confirmed: boolean;
  snapshot: {
    data_kind: string;
    source: string;
    queried_at: string;
    transport: { id: string; number: string | null; from: string; from_location?: string; to: string; depart: string;
      arrive: string; class?: string; seat_class?: string; price_cents: number | null; inventory: string }[];
    hotels: { id: string; name: string | null; address: string; checkin: string; checkout: string;
      reference_price_cents: number | null }[];
  };
  result: { explanation: string | null; plans: {
    id: string; transport_ids: string[]; hotel_id: string | null;
    known_subtotal_cents: number; total_cents: number | null; door_minutes: number;
    arrival_margin_minutes: number | null; punctuality_pct: number | null; warnings: string[]; unknown_costs: string[];
  }[] };
};

type BookingOptions = {
  items: { candidate_id: string; label: string; status: string;
    booking_url: string | null; booking_kind: string }[];
};

const checkLabels: Record<string, string> = {
  verified: "本次复查已匹配", unverified: "尚有信息待核实", changed: "候选已变化", unavailable: "候选当前不可用",
};
const costLabels: Record<string, string> = {
  ground_transport_cost_unknown: "市内接驳费用", transport_fare_or_tax_unknown: "交通票价或税费",
  hotel_final_price_unknown: "酒店最终价", hotel_nightly_price_unknown: "酒店逐晚价格", hotel_tax_unknown: "酒店税费",
};

const yuan = (cents: number) => `¥${(cents / 100).toFixed(2)}`;

const locationFields = {
  origin: "出发地点",
  return_to: "返回地点",
  destination: "目的城市",
  work_address: "工作地点",
} as const;

const timeFields = {
  earliest_departure: "最早可出发时间",
  latest_return: "最晚返回时间",
} as const;

const priorities: Record<string, string> = {
  comfort: "尽量舒适", time: "门到门更快", reliability: "到会更稳妥",
  cost: "尽量省钱", commute: "通勤更短", any: "不限",
};
const stays: Record<string, string> = {
  same_day: "当天往返", overnight_allowed: "可以提前一晚", any: "由方案决定",
};

async function api(path: string, body?: object) {
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: body
      ? { "X-User-ID": userId, "Content-Type": "application/json" }
      : { "X-User-ID": userId },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) {
    const result = await response.json();
    throw new Error(result.error?.message ?? "请求失败，请重试。");
  }
  return response;
}

async function loadTrip(id: string): Promise<TripView> {
  return (await api(`/trips/${encodeURIComponent(id)}`)).json();
}

async function sendCommand(tripId: string, body: object) {
  const response = await api(`/trips/${encodeURIComponent(tripId)}/commands`, {
    command_id: crypto.randomUUID(),
    ...body,
  });
  const events = (await response.text()).split(/\r?\n/)
    .filter((line) => line.startsWith("data: "))
    .map((line) => JSON.parse(line.slice(6)));
  const failure = events.find((event) => event.event_type === "error");
  if (failure || !events.some((event) => event.event_type === "done")) {
    throw new Error(failure?.payload?.message ?? "连接中断，请刷新行程状态。");
  }
  return loadTrip(tripId);
}

function toCents(value: string) {
  const cents = Math.round(Number(value) * 100);
  if (!value || !Number.isSafeInteger(cents) || cents < 0) throw new Error("请输入有效金额。");
  return cents;
}

function beijingTime(value: string) {
  return `${value}:00+08:00`;
}

function ReviewForm({ trip, busy, onSubmit }: {
  trip: TripView;
  busy: boolean;
  onSubmit: (body: object) => Promise<void>;
}) {
  const [selections, setSelections] = useState<Record<string, string>>({});
  const [error, setError] = useState("");
  const missing = new Set(trip.missing);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    const form = new FormData(event.currentTarget);
    const value = (key: string) => String(form.get(key) ?? "").trim();
    const answers: Record<string, { option_id: string; amount_cents?: number }> = {};
    const patch: Partial<TripRequest> = {};
    try {
      for (const question of trip.questions) {
        const option = question.options.find((item) => item.id === selections[question.id]);
        if (!option) continue;
        answers[question.id] = { option_id: option.id };
        if (option.requires_amount) answers[question.id].amount_cents = toCents(value(`${question.id}-amount`));
      }
      for (const key of Object.keys(locationFields) as (keyof typeof locationFields)[]) {
        if (missing.has(key)) patch[key] = value(key);
      }
      for (const key of Object.keys(timeFields) as (keyof typeof timeFields)[]) {
        if (missing.has(key)) patch[key] = beijingTime(value(key));
      }
      if (missing.has("work_slots")) {
        patch.work_slots = [{ start: beijingTime(value("work_start")), end: beijingTime(value("work_end")) }];
      }
      if (missing.has("budget_cents") || missing.has("budget_hard")) {
        const budgetMode = value("budget_mode");
        patch.budget_cents = budgetMode === "unlimited" ? null : toCents(value("budget_amount"));
        patch.budget_hard = budgetMode === "hard";
      }
      await onSubmit({ type: "accept_input", request_patch: patch, answers });
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "提交失败。");
    }
  }

  const [budgetMode, setBudgetMode] = useState(trip.request.budget_cents === null ? "" :
    trip.request.budget_hard === null ? "" : trip.request.budget_hard ? "hard" : "target");

  return <form onSubmit={submit}>
    <h2>确认本次行程</h2>
    <dl className="details">
      {Object.entries(locationFields).map(([key, label]) => {
        const text = trip.request[key as keyof typeof locationFields];
        return text && <div key={key}><dt>{label}</dt><dd>{text}</dd></div>;
      })}
      {Object.entries(timeFields).map(([key, label]) => {
        const time = trip.request[key as keyof typeof timeFields];
        return time && <div key={key}><dt>{label}（北京时间）</dt><dd>{time.slice(0, 16).replace("T", " ")}</dd></div>;
      })}
      {trip.request.work_slots?.map((slot) => <div key={slot.start}>
        <dt>工作时段（北京时间）</dt><dd>{slot.start.slice(0, 16).replace("T", " ")} 至 {slot.end.slice(11, 16)}</dd>
      </div>)}
      {trip.request.budget_cents !== null && <div><dt>本次预算</dt><dd>¥{(trip.request.budget_cents / 100).toFixed(2)}</dd></div>}
      {trip.request.reimbursement_cap_cents !== null && <div><dt>报销上限</dt><dd>¥{(trip.request.reimbursement_cap_cents / 100).toFixed(2)}</dd></div>}
      {trip.request.trip_overrides.ranking && <div><dt>本次取舍</dt><dd>{priorities[trip.request.trip_overrides.ranking]}</dd></div>}
      {trip.request.trip_overrides.stay && <div><dt>往返安排</dt><dd>{stays[trip.request.trip_overrides.stay]}</dd></div>}
    </dl>
    {trip.clarifications.length > 0 && <ul>{trip.clarifications.map((text, index) => <li key={index}>{text}</li>)}</ul>}
    {trip.questions.map((question) => <fieldset className="question" key={question.id}>
      <legend>{question.prompt}{question.optional && <small>可跳过</small>}</legend>
      {question.options.map((option) => <label className="choice" key={option.id}>
        <input type="radio" name={question.id} value={option.id} required={!question.optional}
          checked={selections[question.id] === option.id}
          onChange={() => setSelections({ ...selections, [question.id]: option.id })} />
        {option.label}
      </label>)}
      {question.optional && selections[question.id] && <button type="button" className="link"
        onClick={() => setSelections({ ...selections, [question.id]: "" })}>跳过此题</button>}
      {question.options.some((option) => option.requires_amount && option.id === selections[question.id]) &&
        <label className="field">报销上限（元）<input name={`${question.id}-amount`} type="number" min="0" step="0.01" required /></label>}
    </fieldset>)}
    <div className="fields">
      {Object.entries(locationFields).filter(([key]) => missing.has(key)).map(([key, label]) =>
        <label className="field" key={key}>{label}<input name={key} required /></label>)}
      {Object.entries(timeFields).filter(([key]) => missing.has(key)).map(([key, label]) =>
        <label className="field" key={key}>{label}（北京时间）<input name={key} type="datetime-local" required /></label>)}
      {missing.has("work_slots") && <>
        <label className="field">工作开始（北京时间）<input name="work_start" type="datetime-local" required /></label>
        <label className="field">工作结束（北京时间）<input name="work_end" type="datetime-local" required /></label>
      </>}
      {(missing.has("budget_cents") || missing.has("budget_hard")) && <>
        <label className="field">本次预算方式
          <select name="budget_mode" value={budgetMode} onChange={(event) => setBudgetMode(event.target.value)} required>
            <option value="" disabled>请选择</option><option value="target">参考预算</option>
            <option value="hard">硬上限</option><option value="unlimited">本次不设金额上限</option>
          </select>
        </label>
        {budgetMode && budgetMode !== "unlimited" && <label className="field">预算金额（元）
          <input name="budget_amount" type="number" min="0" step="0.01" defaultValue={
            trip.request.budget_cents === null ? "" : trip.request.budget_cents / 100} required />
        </label>}
      </>}
    </div>
    <p className="muted">缓冲时间（分钟）　到会 {trip.request.buffers.work} · 高铁进站 {trip.request.buffers.rail_entry} · 机场值机 {trip.request.buffers.air_entry}</p>
    {error && <p className="error" role="alert">{error}</p>}
    <button className="primary" disabled={busy}>{busy ? "提交中…" : "确认并继续"}</button>
  </form>;
}

export default function App() {
  const [tripId, setTripId] = useState(() => localStorage.getItem(tripStorageKey) ?? "");
  const [trip, setTrip] = useState<TripView | null>(null);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(Boolean(tripId));
  const [error, setError] = useState("");
  const [modification, setModification] = useState("");
  const [booking, setBooking] = useState<BookingOptions | null>(null);

  function showError(failure: unknown) {
    setError(failure instanceof Error ? failure.message : "无法读取行程。");
  }

  async function refresh(id: string) {
    setError("");
    setBooking(null);
    setBusy(true);
    try { setTrip(await loadTrip(id)); }
    catch (failure) { showError(failure); }
    finally { setBusy(false); }
  }

  useEffect(() => {
    const stored = localStorage.getItem(tripStorageKey);
    if (stored) void refresh(stored);
  }, []);

  async function start(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const created: TripView = trip ?? await (await api("/trips", {})).json();
      localStorage.setItem(tripStorageKey, created.trip_id);
      setTripId(created.trip_id);
      setTrip(created);
      setTrip(await sendCommand(created.trip_id, { type: "message", message: message.trim() }));
    } catch (failure) { showError(failure); }
    finally { setBusy(false); }
  }

  function newTrip() {
    localStorage.removeItem(tripStorageKey);
    setTripId("");
    setTrip(null);
    setMessage("");
    setError("");
    setBooking(null);
    setModification("");
  }

  async function versionCommand(type: "modify" | "confirm", planId?: string) {
    if (!trip?.current_version) return;
    setBusy(true);
    setBooking(null);
    setError("");
    try {
      setTrip(await sendCommand(trip.trip_id, {
        type, expected_version_id: trip.current_version.version_id,
        ...(type === "confirm" ? { plan_id: planId } : { message: modification.trim() }),
      }));
      if (type === "modify") setModification("");
    } catch (failure) { showError(failure); }
    finally { setBusy(false); }
  }

  async function checkBooking() {
    if (!trip?.current_version) return;
    setBusy(true);
    setBooking(null);
    setError("");
    try {
      const response = await api(`/trips/${encodeURIComponent(trip.trip_id)}/booking-options`, {
        expected_version_id: trip.current_version.version_id,
      });
      setBooking(await response.json());
    } catch (failure) { showError(failure); }
    finally { setBusy(false); }
  }

  const reviewing = trip?.status === "needs_input" || trip?.status === "needs_review";
  const version = trip?.current_version;
  return <main>
    <header><strong>TripLogic</strong>{tripId && <button className="link" type="button" disabled={busy} onClick={newTrip}>新建行程</button>}</header>
    <section className="panel">
      <h1>本次差旅</h1>
      {(!tripId || trip?.status === "created") && <form onSubmit={start}>
        <label className="field" htmlFor="request">这趟出差怎么安排？</label>
        <textarea id="request" value={message} onChange={(event) => setMessage(event.target.value)}
          placeholder="例如：周五去杭州开会，公司报销。" required />
        <button className="primary" disabled={busy || !message.trim()}>{busy ? "整理中…" : "整理需求"}</button>
      </form>}
      {reviewing && <ReviewForm key={JSON.stringify([trip.trip_id, trip.questions, trip.missing])} trip={trip} busy={busy}
        onSubmit={async (body) => {
          setBusy(true);
          try { setTrip(await sendCommand(trip.trip_id, body)); }
          finally { setBusy(false); }
        }} />}
      {!reviewing && version && <section className="plans" aria-label="行程方案">
        <p>{version.result.explanation}</p>
        <p className="muted">{version.snapshot.data_kind === "live"
          ? `交通时刻和票价来自飞常准，驾车接驳耗时由高德估算${version.snapshot.hotels.length ? "，酒店参考价来自飞猪" : ""}。`
          : `来源 ${version.snapshot.source}`} 查询于 {version.snapshot.queried_at.slice(0, 16).replace("T", " ")}（北京时间）</p>
        {version.result.plans.map((plan, index) => {
          const hotel = version.snapshot.hotels.find((item) => item.id === plan.hotel_id);
          const chosen = version.confirmed && version.selected_plan_id === plan.id;
          const unknownCosts = [...new Set(plan.unknown_costs.map((key) => costLabels[key]).filter(Boolean))];
          return <article className="question" key={plan.id}>
            <h2>方案 {index + 1} {chosen && <small>已采用</small>}</h2>
            <p>{plan.total_cents === null ? `已知小计 ${yuan(plan.known_subtotal_cents)}，完整费用待核实` :
              `估算总费用 ${yuan(plan.total_cents)}`} · 门到门用时 {plan.door_minutes} 分钟</p>
            {plan.arrival_margin_minutes != null && <p>满足到会缓冲后剩余 {plan.arrival_margin_minutes} 分钟</p>}
            {plan.punctuality_pct != null && <p>供应商公布的去返程较低到达准点率 {plan.punctuality_pct}%</p>}
            <ul>{plan.transport_ids.map((id) => {
              const ticket = version.snapshot.transport.find((item) => item.id === id);
              return ticket && <li key={id}>{ticket.number} {ticket.from_location ?? ticket.from} → {ticket.to} · {ticket.seat_class ?? ticket.class}
                {` · ${ticket.depart.slice(5, 16).replace("T", " ")} – ${ticket.arrive.slice(5, 16).replace("T", " ")}`}
                {ticket.price_cents !== null && ` · 已知费用 ${yuan(ticket.price_cents)}`}
                {version.snapshot.data_kind === "live" && ` · ${ticket.inventory === "reported" ? "供应商报告有余位" : "库存待核实"}`}</li>;
            })}</ul>
            {hotel && <p>{hotel.name ?? "住宿候选"} · {hotel.address} · {hotel.checkin} 入住，{hotel.checkout} 离店
              {hotel.reference_price_cents !== null && ` · 参考价 ${yuan(hotel.reference_price_cents)}`} </p>}
            {unknownCosts.length > 0 && <p>费用待核实：{unknownCosts.join("、")}</p>}
            {plan.warnings.length > 0 && <ul>{plan.warnings.map((warning) => <li key={warning}>{warning}</li>)}</ul>}
            {!chosen && <button type="button" disabled={busy} onClick={() => void versionCommand("confirm", plan.id)}>确认采用方案</button>}
          </article>;
        })}
        {version.confirmed && version.snapshot.data_kind === "live" &&
          <button className="link" type="button" disabled={busy} onClick={() => void checkBooking()}>复查并查看预订入口</button>}
        {booking && <ul>{booking.items.map((item) => <li key={item.candidate_id}>
          {item.label} · {checkLabels[item.status] ?? item.status}
          {item.booking_url && <a href={item.booking_url} target="_blank" rel="noopener noreferrer">
            {item.booking_kind === "candidate" ? " 候选深链" : " 普通入口，需重新搜索"}
          </a>}
          {!item.booking_url && " · 暂无入口"}
        </li>)}</ul>}
        <form onSubmit={(event) => { event.preventDefault(); void versionCommand("modify"); }}>
          <label className="field">修改行程
            <input value={modification} onChange={(event) => setModification(event.target.value)}
              placeholder="例如：酒店上限降到 450，车票别动" required />
          </label>
          <button type="submit" disabled={busy || !modification.trim()}>提交修改</button>
        </form>
      </section>}
      {trip?.status === "running" && <p>行程正在处理中。</p>}
      {trip?.status === "failed" && <p role="status">{trip.latest_result?.explanation ?? "本次未生成可用方案。"}
        {version && " 已保留原方案及确认状态。"}</p>}
      {!trip && busy && tripId && <p role="status">正在恢复行程…</p>}
      {error && <p className="error" role="alert">{error}</p>}
      {tripId && <button className="link refresh" disabled={busy} type="button" onClick={() => void refresh(tripId)}>刷新状态</button>}
    </section>
  </main>;
}
