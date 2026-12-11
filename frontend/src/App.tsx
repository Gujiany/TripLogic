import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";

const tripStorageKey = "triplogic.activeTrip";
const userId = import.meta.env.VITE_TRIPLOGIC_USER_ID ?? "triplogic-local";

type Question = {
  id: string;
  kind: "priority" | "reimbursement" | "stay" | "return_location";
  prompt: string;
  optional: boolean;
  options: { id: string; label: string; requires_amount: boolean }[];
};

type WorkSlot = { start: string; end: string };
type TimeWindowField = "earliest_departure" | "latest_return";
type PlaceField = "origin" | "work_address" | "return_to";
type MapPlace = { id: string; name: string; address: string; label: string };
type TripRequest = {
  origin: string | null;
  return_to: string | null;
  destination: string | null;
  work_address: string | null;
  map_places?: Partial<Record<PlaceField, MapPlace>>;
  earliest_departure: string | null;
  latest_return: string | null;
  work_slots: WorkSlot[] | null;
  budget_cents: number | null;
  budget_hard: boolean | null;
  reimbursement_cap_cents: number | null;
  hotel_cap_cents: number | null;
  trip_overrides: { ranking?: string | null; stay?: string | null; ground_transport?: string | null };
  buffers: Record<string, number>;
  confirmed_fields: string[];
};

type TripView = {
  trip_id: string;
  status: "created" | "running" | "needs_input" | "needs_review" | "ready" | "failed";
  request: TripRequest;
  missing: string[];
  questions: Question[];
  clarifications: string[];
  suggested_fields?: string[];
  latest_result: { explanation: string | null; alternative?: TimeAlternative | null;
    main_transport?: TransportTicket[] } | null;
  current_version: TripVersion | null;
};

type TransportTicket = {
  id: string; number: string | null; from: string; from_location?: string; to: string; depart: string; arrive: string;
  class?: string; seat_class?: string; price_cents: number | null; inventory: string; direction: "outbound" | "return";
};
type TransferEstimate = { mode?: "driving" | "transit" | null; minutes: number; cost_cents: number | null };
type ItineraryStep = {
  kind: "transfer" | "transport" | "buffer" | "work" | "stay";
  title: string; start: string; end: string; transfer_key?: string | null; transport_id?: string | null;
};

type TripVersion = {
  version_id: string;
  selected_plan_id: string;
  confirmed: boolean;
  request: TripRequest;
  snapshot: {
    data_kind: string;
    source: string;
    queried_at: string;
    transport: TransportTicket[];
    routes?: Record<string, TransferEstimate & { other_mode?: TransferEstimate | null }>;
    hotels: { id: string; name: string | null; address: string; checkin: string; checkout: string;
      reference_price_cents: number | null }[];
  };
  result: { explanation: string | null; plans: {
    id: string; transport_ids: string[]; hotel_id: string | null;
    known_subtotal_cents: number; total_cents: number | null; door_minutes: number;
    arrival_margin_minutes: number | null; punctuality_pct: number | null; warnings: string[]; unknown_costs: string[];
    transfer_keys?: string[];
    itinerary?: ItineraryStep[];
    summary?: string | null;
    arrival_home?: string;
  }[] };
};

type BookingOptions = {
  items: { candidate_id: string; label: string; status: string;
    booking_url: string | null; booking_kind: string }[];
};

type TimeAlternative = {
  comparison_only?: boolean;
  stay?: "overnight_allowed" | null;
  changes: { field: TimeWindowField; before: string; after: string }[];
  snapshot: TripVersion["snapshot"];
  plans: TripVersion["result"]["plans"];
};

type ProgressStep = { active: string; label: string };
type CommandProgress = { steps: ProgressStep[]; reasoning?: string; outcome?: string };

const checkLabels: Record<string, string> = {
  verified: "本次复查已匹配", unverified: "尚有信息待核实", changed: "候选已变化", unavailable: "候选当前不可用",
};
const progressSteps: Record<string, ProgressStep> = {
  interpreting: { active: "正在整理需求…", label: "整理需求" },
  searching_transport: { active: "正在查询去返程交通…", label: "查询去返程交通" },
  outbound_found: { active: "已查到去程，正在查返程…", label: "找到去程候选" },
  searching_hotel: { active: "正在查询酒店与接驳…", label: "查询酒店与接驳" },
  checking_schedule: { active: "正在核对接驳与到会缓冲…", label: "核对接驳与到会缓冲" },
  checking_time_alternative: { active: "正在试查放宽时间后的备选…", label: "试查时间备选" },
  checking_overnight_alternative: { active: "正在比较提前一晚和次日返程…", label: "比较过夜备选" },
  checking_booking: { active: "正在复查所选方案…", label: "复查所选方案" },
};
const commandOutcomes: Partial<Record<TripView["status"], string>> = {
  needs_input: "请补充行程信息",
  needs_review: "请核对行程信息",
  ready: "行程已更新",
  failed: "本次处理未完成",
};
const costLabels: Record<string, string> = {
  ground_transport_cost_unknown: "市内接驳费用", transport_fare_or_tax_unknown: "交通票价或税费",
  hotel_final_price_unknown: "酒店最终价", hotel_nightly_price_unknown: "酒店逐晚价格", hotel_tax_unknown: "酒店税费",
};

const yuan = (cents: number) => `¥${(cents / 100).toFixed(2)}`;

const locationFields = {
  origin: "出发地点",
  destination: "目的城市",
  work_address: "工作地点",
} as const;

const returnLocationOptions = [
  { id: "origin", label: "返回出发地" },
  { id: "other", label: "返回其他地点" },
];

const timeFields = {
  earliest_departure: "最早可离开出发地点的时间",
  latest_return: "最晚抵达返回地点的时间",
} as const;

const priorities: Record<string, string> = {
  comfort: "尽量舒适", time: "门到门更快", reliability: "到会更稳妥",
  cost: "尽量省钱", commute: "通勤更短", any: "不限",
};
const stays: Record<string, string> = {
  same_day: "当天往返", overnight_allowed: "允许过夜（可提前一晚或次日返程）", any: "由方案决定",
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

async function sendCommand(tripId: string, body: object, onProgress: (step: ProgressStep) => void,
                           onReasoning: (delta: string) => void) {
  const response = await api(`/trips/${encodeURIComponent(tripId)}/commands`, {
    command_id: crypto.randomUUID(),
    ...body,
  });
  const reader = response.body?.pipeThrough(new TextDecoderStream()).getReader();
  const disconnected = "连接中断，请刷新行程状态。";
  if (!reader) throw new Error(disconnected);
  let pending = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) throw new Error(disconnected);
      const frames = (pending + value).split(/\r?\n\r?\n/);
      pending = frames.pop() ?? "";
      for (const frame of frames) {
        const data = frame.split(/\r?\n/).filter((line) => line.startsWith("data:"))
          .map((line) => line.slice(5).replace(/^ /, "")).join("\n");
        if (!data) continue;
        const event = JSON.parse(data) as {
          event_type: string; payload?: { message?: string; stage?: string; delta?: string };
        };
        if (event.event_type === "error") throw new Error(event.payload?.message ?? disconnected);
        if (event.event_type === "done") return loadTrip(tripId);
        if (event.event_type === "reasoning" && typeof event.payload?.delta === "string") {
          onReasoning(event.payload.delta);
        }
        if (event.event_type === "progress" && event.payload?.stage) {
          const step = progressSteps[event.payload.stage];
          if (step) onProgress(step);
        }
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

function toCents(value: string) {
  const cents = Math.round(Number(value) * 100);
  if (!value || !Number.isSafeInteger(cents) || cents < 0) throw new Error("请输入有效金额。");
  return cents;
}

function beijingTime(value: string) {
  return `${value}:00+08:00`;
}

function localTime(value: string | null) {
  return value?.slice(0, 16) ?? "";
}

function TicketDetails({ ticket, live, showTime = true }: { ticket: TransportTicket; live: boolean; showTime?: boolean }) {
  return <>{ticket.number} {ticket.from_location ?? ticket.from} → {ticket.to} · {ticket.seat_class ?? ticket.class}
    {showTime && ` · ${ticket.depart.slice(5, 16).replace("T", " ")} – ${ticket.arrive.slice(5, 16).replace("T", " ")}`}
    {ticket.price_cents !== null && ` · 已知费用 ${yuan(ticket.price_cents)}`}
    {live && ` · ${ticket.inventory === "reported" ? "供应商报告有余位" : "库存待核实"}`}</>;
}

function ProvisionalItineraries({ tickets, request }: { tickets: TransportTicket[]; request: TripRequest }) {
  const outbound = tickets.filter((ticket) => ticket.direction === "outbound");
  const returning = tickets.filter((ticket) => ticket.direction === "return");
  const count = Math.min(2, outbound.length && returning.length ? Math.min(outbound.length, returning.length) : 1);
  return <section className="plans" aria-label="接驳待核实的行程">
    <h2>接驳待核实的行程</h2>
    <p><strong>班次时刻不包含接驳时间。</strong> 以下行程可能超出原出发或返回限制，出门、到会及返回时刻待核实。跨日行程还需确认住宿。</p>
    {Array.from({ length: count }, (_, index) => {
      const out = outbound[index];
      const back = returning[index];
      return <article className="question" key={`${out?.id ?? "out"}-${back?.id ?? "back"}`}>
        <h3>候选行程 {index + 1}</h3>
        <ol>
          <li>{request.origin ?? "出发地点"} → {out?.from_location ?? out?.from ?? "出发车站或机场"}。出门时间和进站接驳待核实。</li>
          <li>{out ? <TicketDetails ticket={out} live /> : "去程班次待查询。"}</li>
          <li>{out?.to ?? "到达车站或机场"} → {request.work_address ?? "会场"}。预计到会时间待核实。</li>
          {request.work_slots?.map((slot) => <li key={slot.start}>
            {localTime(slot.start).replace("T", " ")}–{localTime(slot.end).replace("T", " ")} 计划开会
          </li>)}
          <li>会后到 {back?.from_location ?? back?.from ?? "返程车站或机场"}，接驳时间待核实。</li>
          <li>{back ? <TicketDetails ticket={back} live /> : "返程班次待查询。"}</li>
          <li>{back?.to ?? "返程到站"} → {request.return_to ?? "返回地点"}。抵达时间待核实。</li>
        </ol>
      </article>;
    })}
  </section>;
}

function transferLabel(estimate: TransferEstimate) {
  const mode = estimate.mode === "transit" ? "公交／地铁" : estimate.mode === "driving" ? "驾车" : "接驳";
  return `${mode}约 ${estimate.minutes} 分钟${estimate.cost_cents === null ? "" : `，估算费用 ${yuan(estimate.cost_cents)}`}`;
}

function Itinerary({ steps, snapshot }: { steps: ItineraryStep[]; snapshot: TripVersion["snapshot"] }) {
  return <ol className="itinerary" aria-label="门到门时间线">
    {steps.map((step) => {
      const ticket = step.transport_id ? snapshot.transport.find((item) => item.id === step.transport_id) : undefined;
      const route = step.transfer_key ? snapshot.routes?.[step.transfer_key] : undefined;
      const start = step.start.slice(5, 16).replace("T", " ");
      const end = step.end.slice(0, 10) === step.start.slice(0, 10)
        ? step.end.slice(11, 16) : step.end.slice(5, 16).replace("T", " ");
      return <li key={`${step.kind}-${step.start}-${step.title}`}>
        <span className="itinerary-time">{start}–{end}</span>
        <div>{ticket ? <TicketDetails ticket={ticket} live={snapshot.data_kind === "live"} showTime={false} /> :
          <>{step.kind === "work" && "会务 · "}{step.title}</>}
          {route && <small> · {transferLabel(route)}{route.other_mode && `，可另参考${transferLabel(route.other_mode)}`}</small>}
        </div>
      </li>;
    })}
  </ol>;
}

function PlanCards({ snapshot, plans, selectedId, confirm, busy = false }: {
  snapshot: TripVersion["snapshot"];
  plans: TripVersion["result"]["plans"];
  selectedId?: string;
  confirm?: (id: string) => void;
  busy?: boolean;
}) {
  return <>
    <p className="muted">{snapshot.data_kind === "live"
      ? `交通时刻和票价来自飞常准，接驳耗时由高德估算${snapshot.hotels.length ? "，酒店参考价来自飞猪" : ""}。`
      : `来源 ${snapshot.source}`} 查询于 {localTime(snapshot.queried_at).replace("T", " ")}（北京时间）</p>
    {plans.map((plan, index) => {
      const hotel = snapshot.hotels.find((item) => item.id === plan.hotel_id);
      const chosen = selectedId === plan.id;
      const unknownCosts = [...new Set(plan.unknown_costs.map((key) => costLabels[key]).filter(Boolean))];
      const others = plans.filter((candidate) => candidate.id !== plan.id);
      const tradeoffs = [];
      if (others.length && others.every((candidate) => plan.door_minutes < candidate.door_minutes))
        tradeoffs.push("门到门用时最短");
      if (others.length && plan.total_cents !== null && others.every((candidate) =>
        candidate.total_cents !== null && plan.total_cents! < candidate.total_cents))
        tradeoffs.push("估算总费用最低");
      if (others.length && !hotel && plan.arrival_margin_minutes != null && others.every((candidate) =>
        !candidate.hotel_id && candidate.arrival_margin_minutes != null && plan.arrival_margin_minutes! > candidate.arrival_margin_minutes))
        tradeoffs.push("到会余量最多");
      return <article className="question" key={plan.id}>
        <h2>方案 {index + 1} {chosen && <small>已采用</small>}</h2>
        {tradeoffs.length > 0 && <p>{tradeoffs.join(" · ")}</p>}
        <p>{plan.total_cents === null ? `已知小计 ${yuan(plan.known_subtotal_cents)}，完整费用待核实` :
          `估算总费用 ${yuan(plan.total_cents)}`} · 门到门用时 {plan.door_minutes} 分钟</p>
        {plan.summary ? <p className="plan-summary">{plan.summary}</p> : !!plan.itinerary?.length && plan.arrival_home && <p>
          {plan.itinerary[0].start.slice(5, 16).replace("T", " ")} 出门 · 预计 {plan.arrival_home.slice(5, 16).replace("T", " ")} 抵达返回地点
        </p>}
        {plan.arrival_margin_minutes != null && !hotel && <p>满足到会缓冲后剩余 {plan.arrival_margin_minutes} 分钟</p>}
        {plan.punctuality_pct != null && <p>供应商公布的去返程较低到达准点率 {plan.punctuality_pct}%</p>}
        {plan.itinerary?.length ? <Itinerary steps={plan.itinerary} snapshot={snapshot} /> : <>
        <ul>{plan.transport_ids.map((id) => {
          const ticket = snapshot.transport.find((item) => item.id === id);
          return ticket && <li key={id}><TicketDetails ticket={ticket} live={snapshot.data_kind === "live"} /></li>;
        })}</ul>
        {!!plan.transfer_keys?.length && <ul aria-label="分段接驳">{plan.transfer_keys.map((key) => {
          const route = snapshot.routes?.[key];
          if (!route || !route.minutes) return null;
          const [start, , end] = JSON.parse(key) as [string, string, string, string];
          return <li key={key}>{start} → {end} · {transferLabel(route)}
            {route.other_mode && <small>　同段另可参考 {transferLabel(route.other_mode)}</small>}</li>;
        })}</ul>}
        </>}
        {hotel && <p>{hotel.name ?? "住宿候选"} · {hotel.address} · {hotel.checkin} 入住，{hotel.checkout} 离店
          {hotel.reference_price_cents !== null && ` · 参考价 ${yuan(hotel.reference_price_cents)}`} </p>}
        {unknownCosts.length > 0 && <p>费用待核实：{unknownCosts.join("、")}</p>}
        {plan.warnings.length > 0 && <ul>{plan.warnings.map((warning) => <li key={warning}>{warning}</li>)}</ul>}
        {!chosen && confirm && <button type="button" disabled={busy} onClick={() => confirm(plan.id)}>确认采用方案</button>}
      </article>;
    })}
  </>;
}

function PlacePicker({ tripId, field, label, value, city, selected, busy, onChange, onSelect }: {
  tripId: string; field: PlaceField; label: string; value: string; city?: string | null;
  selected?: MapPlace; busy: boolean; onChange: (value: string) => void; onSelect: (place: MapPlace) => void;
}) {
  const [results, setResults] = useState<MapPlace[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [error, setError] = useState("");

  async function search() {
    setSearching(true);
    setError("");
    setResults(null);
    try {
      const response = await api(`/trips/${encodeURIComponent(tripId)}/places`, {
        keyword: selected?.name ?? value.trim(), ...(city?.trim() ? { city: city.trim() } : {}),
      });
      setResults(await response.json());
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "地点查询失败。");
    } finally { setSearching(false); }
  }

  return <div className="field place-picker">
    <label htmlFor={`place-${field}`}>{label}</label>
    <div className="place-input">
      <input id={`place-${field}`} name={field} value={value} readOnly={searching} required onChange={(event) => {
        setResults(null);
        setError("");
        onChange(event.target.value);
      }} />
      <button type="button" disabled={busy || searching || !value.trim()} onClick={() => void search()}>
        {searching ? "查找中…" : "查地点"}
      </button>
    </div>
    {selected && <small>已选高德地点</small>}
    {error && <small role="alert">{error}</small>}
    {results?.length === 0 && <small>未查到地点，请补充城市、校区或门牌号。</small>}
    {!!results?.length && <ul className="place-options" aria-label={`${label}候选`}>
      {results.map((place) => <li key={place.id}>
        <button type="button" disabled={busy} onClick={() => { onSelect(place); setResults(null); }}>
          <strong>{place.name}</strong>{place.address && <small>{place.address}</small>}
        </button>
      </li>)}
    </ul>}
  </div>;
}

function ReviewForm({ trip, busy, editing, alternative, onCancel, onSubmit }: {
  trip: TripView;
  busy: boolean;
  editing: boolean;
  alternative?: TimeAlternative;
  onCancel: () => void;
  onSubmit: (body: object) => Promise<void>;
}) {
  const draft = { ...trip.request };
  for (const { field, after } of alternative?.changes ?? []) draft[field] = after;
  if (alternative?.stay) draft.trip_overrides = { ...draft.trip_overrides, stay: alternative.stay };
  const version = editing ? trip.current_version : null;
  const baseline = version?.request ?? trip.request;
  const questions = editing ? [] : trip.questions;
  const returnQuestion = questions.find((question) => question.kind === "return_location");
  const [returnMode, setReturnMode] = useState(() =>
    returnQuestion || !draft.return_to ? "" : draft.return_to === draft.origin ? "origin" : "other");
  const [addresses, setAddresses] = useState<Record<string, string>>({});
  const [places, setPlaces] = useState(() => draft.map_places ?? {});
  const [selections, setSelections] = useState<Record<string, string>>({});
  const [error, setError] = useState("");
  const [slots, setSlots] = useState(() => draft.work_slots?.length
    ? draft.work_slots.map(({ start, end }) => ({ start: localTime(start), end: localTime(end) }))
    : [{ start: "", end: "" }]);
  const [budgetMode, setBudgetMode] = useState(() => {
    if (draft.budget_cents === null) return draft.confirmed_fields?.includes("budget_cents") ? "unlimited" : "";
    return draft.budget_hard === null ? "" : draft.budget_hard ? "hard" : "target";
  });
  const suggestions = new Set(trip.suggested_fields);
  const hasQuestion = (kind: string) => questions.some((question) => question.kind === kind);
  const suggestedLabel = (key: string) => suggestions.has(key) && <small className="suggested-label">AI 建议</small>;

  function placeField(key: PlaceField, label: string, initial: string | null, city?: string | null) {
    return <PlacePicker key={key} tripId={trip.trip_id} field={key} label={label}
      value={addresses[key] ?? initial ?? ""} city={city} selected={places[key]} busy={busy}
      onChange={(value) => {
        setAddresses((current) => ({ ...current, [key]: value }));
        setPlaces((current) => ({ ...current, [key]: undefined }));
      }} onSelect={(place) => {
        setAddresses((current) => ({ ...current, [key]: place.label }));
        setPlaces((current) => ({ ...current, [key]: place }));
      }} />;
  }

  function changeSlot(index: number, key: keyof WorkSlot, value: string) {
    setSlots((current) => current.map((slot, i) => i === index ? { ...slot, [key]: value } : slot));
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    const form = new FormData(event.currentTarget);
    const value = (key: string) => String(form.get(key) ?? "").trim();
    const answers: Record<string, { option_id: string; amount_cents?: number }> = {};
    const patch: Partial<TripRequest> = {};
    try {
      for (const question of questions) {
        const option = question.options.find((item) => item.id === selections[question.id]);
        if (!option) continue;
        answers[question.id] = { option_id: option.id };
        if (option.requires_amount) answers[question.id].amount_cents = toCents(value(`${question.id}-amount`));
      }
      for (const key of Object.keys(locationFields) as (keyof typeof locationFields)[]) {
        const address = value(key);
        if (!address) throw new Error(`请填写${locationFields[key]}。`);
        if (address !== baseline[key]) patch[key] = address;
      }
      const returned = returnMode === "origin" ? value("origin") : value("return_to");
      if (!returned) throw new Error("请选择返回出发地，或填写其他返回地点。");
      if (returned !== baseline.return_to || returnQuestion) patch.return_to = returned;
      if (returnQuestion) answers[returnQuestion.id] = { option_id: returnMode };
      const confirmedPlaces = { ...places };
      if (returnMode === "origin") confirmedPlaces.return_to = confirmedPlaces.origin;
      const placeFields = ["origin", "work_address", "return_to"] as const;
      if (placeFields.some((key) => confirmedPlaces[key]?.id !== baseline.map_places?.[key]?.id)) {
        patch.map_places = confirmedPlaces;
      }
      for (const key of Object.keys(timeFields) as (keyof typeof timeFields)[]) {
        if (value(key) !== localTime(baseline[key])) patch[key] = beijingTime(value(key));
      }
      const originals = baseline.work_slots ?? [];
      if (slots.length !== originals.length || slots.some((slot, i) =>
        slot.start !== localTime(originals[i].start) || slot.end !== localTime(originals[i].end))) {
        patch.work_slots = slots.map(({ start, end }) => ({ start: beijingTime(start), end: beijingTime(end) }));
      }
      const budget = budgetMode === "unlimited" ? null : toCents(value("budget_amount"));
      const hard = budgetMode === "hard";
      if (budget !== baseline.budget_cents || hard !== baseline.budget_hard ||
          (budget === null && !baseline.confirmed_fields?.includes("budget_cents"))) {
        patch.budget_cents = budget;
        patch.budget_hard = hard;
      }
      for (const key of ["hotel_cap_cents", "reimbursement_cap_cents"] as const) {
        if (!form.has(key)) continue;
        const amount = value(key) ? toCents(value(key)) : null;
        if (amount !== (baseline[key] ?? null)) patch[key] = amount;
      }
      for (const key of ["ranking", "stay", "ground_transport"] as const) {
        if (!form.has(key)) continue;
        const selected = value(key) || null;
        if (selected !== (baseline.trip_overrides[key] ?? null)) {
          patch.trip_overrides = { ...patch.trip_overrides, [key]: selected };
        }
      }
      if (editing) {
        await onSubmit(version
          ? { type: "modify", expected_version_id: version.version_id, request_patch: patch }
          : { type: "generate", request_patch: patch });
      } else {
        await onSubmit({ type: "accept_input", request_patch: patch, answers,
          ...(form.has("allow_time_relaxation") ? { allow_time_relaxation: true } : {}) });
      }
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "提交失败。");
    }
  }

  return <form onSubmit={submit}>
    <h2>{alternative ? "复核备选条件" : editing ? "修改行程条件" : "确认本次行程"}</h2>
    {suggestions.size > 0 && <p className="muted">请核对标记为「AI 建议」的时间，确认后开始查询。</p>}
    {!editing && trip.clarifications.length > 0 && <ul>{trip.clarifications.map((text, index) => <li key={index}>{text}</li>)}</ul>}
    <div className="fields">
      {placeField("origin", locationFields.origin, draft.origin)}
      <label className="field">{locationFields.destination}
        <input name="destination" value={addresses.destination ?? draft.destination ?? ""} required
          onChange={(event) => {
            setAddresses({ ...addresses, destination: event.target.value });
            setPlaces((current) => ({ ...current, work_address: undefined }));
          }} />
      </label>
      {placeField("work_address", locationFields.work_address, draft.work_address, addresses.destination ?? draft.destination)}
      {(Object.keys(timeFields) as (keyof typeof timeFields)[]).map((key) =>
        <label className={suggestions.has(key) ? "field suggested-field" : "field"} key={key}>
          <span>{timeFields[key]}（北京时间） {suggestedLabel(key)}</span>
          <input name={key} type="datetime-local" defaultValue={localTime(draft[key])} required />
        </label>)}
    </div>
    <fieldset className="question">
      <legend>{returnQuestion?.prompt ?? "返程到哪里？"}</legend>
      {(returnQuestion?.options ?? returnLocationOptions).map((option) => <label className="choice" key={option.id}>
        <input type="radio" name="return-mode" value={option.id} required checked={returnMode === option.id}
          onChange={() => setReturnMode(option.id)} />
        {option.label}
      </label>)}
      {returnMode === "other" && placeField("return_to", "返回地点",
        returnQuestion || draft.return_to === draft.origin ? "" : draft.return_to)}
    </fieldset>
    {!editing && (suggestions.has("earliest_departure") || suggestions.has("latest_return")) &&
      <label className="choice">
        <input type="checkbox" name="allow_time_relaxation" />
        无可行方案时，允许试宽未改动的 AI 建议出发或返回时间（各最多 60 分钟）
      </label>}
    <fieldset className={suggestions.has("work_slots") ? "question suggested-field" : "question"}>
      <legend>工作时段（北京时间） {suggestedLabel("work_slots")}</legend>
      {slots.map((slot, index) => <div className="fields" key={index}>
        <label className="field">工作开始<input type="datetime-local" name={`work_start_${index}`}
          value={slot.start} onChange={(event) => changeSlot(index, "start", event.target.value)} required /></label>
        <label className="field">工作结束<input type="datetime-local" name={`work_end_${index}`}
          value={slot.end} onChange={(event) => changeSlot(index, "end", event.target.value)} required /></label>
        {slots.length > 1 && <button className="link" type="button" disabled={busy}
          onClick={() => setSlots(slots.filter((_, i) => index !== i))}>移除此时段</button>}
      </div>)}
      <button className="link" type="button" disabled={busy}
        onClick={() => setSlots([...slots, { start: "", end: "" }])}>添加工作时段</button>
    </fieldset>
    {questions.filter((question) => question.kind !== "return_location").map((question) => <fieldset className="question" key={question.id}>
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
      <label className="field">本次预算方式
        <select name="budget_mode" value={budgetMode} onChange={(event) => setBudgetMode(event.target.value)} required>
          <option value="" disabled>请选择</option><option value="target">参考预算</option>
          <option value="hard">硬上限</option><option value="unlimited">本次不设金额上限</option>
        </select>
      </label>
      {budgetMode && budgetMode !== "unlimited" && <label className="field">预算金额（元）
        <input name="budget_amount" type="number" min="0" step="0.01"
          defaultValue={draft.budget_cents === null ? "" : draft.budget_cents / 100} required />
      </label>}
      {!hasQuestion("priority") && <label className="field">本次取舍
        <select name="ranking" defaultValue={draft.trip_overrides.ranking ?? ""}>
          <option value="">未指定</option>
          {Object.entries(priorities).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select>
      </label>}
      {!hasQuestion("stay") && <label className="field">往返安排
        <select name="stay" defaultValue={draft.trip_overrides.stay ?? ""}>
          <option value="">未指定</option>
          {Object.entries(stays).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select>
      </label>}
      <label className="field">接驳偏好（可选）
        <select name="ground_transport" defaultValue={draft.trip_overrides.ground_transport ?? ""}>
          <option value="">按需选择</option><option value="compare">比较驾车和公交</option>
          <option value="transit">公交优先</option><option value="transit_only">只坐公交</option>
          <option value="driving_only">只驾车或打车</option>
        </select>
      </label>
      {!hasQuestion("reimbursement") && <label className="field">报销上限（元，可选）
        <input name="reimbursement_cap_cents" type="number" min="0" step="0.01"
          defaultValue={draft.reimbursement_cap_cents == null ? "" : draft.reimbursement_cap_cents / 100} />
      </label>}
      <label className="field">每晚酒店上限（元，可选）
        <input name="hotel_cap_cents" type="number" min="0" step="0.01"
          defaultValue={draft.hotel_cap_cents == null ? "" : draft.hotel_cap_cents / 100} />
      </label>
    </div>
    <p className="muted">缓冲时间（分钟）　到会 {trip.request.buffers.work} · 高铁进站 {trip.request.buffers.rail_entry} · 机场值机 {trip.request.buffers.air_entry}</p>
    {error && <p className="error" role="alert">{error}</p>}
    <div className="form-actions">
      <button className="primary" disabled={busy}>{busy ? "提交中…" : editing ? "确认并重新查询" : "确认并继续"}</button>
      {editing && <button className="link" type="button" disabled={busy} onClick={onCancel}>取消修改</button>}
    </div>
  </form>;
}

export default function App() {
  const [tripId, setTripId] = useState(() => localStorage.getItem(tripStorageKey) ?? "");
  const [trip, setTrip] = useState<TripView | null>(null);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(Boolean(tripId));
  const [progress, setProgress] = useState<CommandProgress | null>(null);
  const reasoningPanel = useRef<HTMLPreElement>(null);
  const [error, setError] = useState("");
  const [modification, setModification] = useState("");
  const [editing, setEditing] = useState<"conditions" | "alternative" | null>(null);
  const [booking, setBooking] = useState<BookingOptions | null>(null);

  function showError(failure: unknown) {
    setError(failure instanceof Error ? failure.message : "无法读取行程。");
  }

  async function runCommand(id: string, body: object) {
    let steps: ProgressStep[] = [];
    let reasoning = "";
    setProgress({ steps });
    try {
      const updated = await sendCommand(id, body, (step) => {
        if (step !== steps.at(-1)) {
          steps = [...steps, step];
          setProgress({ steps, reasoning });
        }
      }, (delta) => {
        reasoning += delta;
        setProgress({ steps, reasoning });
      });
      setTrip(updated);
      setProgress({ steps, reasoning, outcome: updated.latest_result?.alternative ? "已找到待确认的备选" :
        commandOutcomes[updated.status] ?? "请求已完成" });
    } catch (failure) {
      setProgress({ steps, reasoning, outcome: "请求中断或失败" });
      throw failure;
    }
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

  useEffect(() => {
    const panel = reasoningPanel.current;
    if (panel) panel.scrollTop = panel.scrollHeight;
  }, [progress?.reasoning]);

  async function start(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const created: TripView = trip ?? await (await api("/trips", {})).json();
      localStorage.setItem(tripStorageKey, created.trip_id);
      setTripId(created.trip_id);
      setTrip(created);
      await runCommand(created.trip_id, { type: "message", message: message.trim() });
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
    setEditing(null);
    setProgress(null);
  }

  async function versionCommand(type: "modify" | "confirm", planId?: string) {
    if (!trip?.current_version) return;
    setBusy(true);
    setBooking(null);
    setError("");
    try {
      await runCommand(trip.trip_id, {
        type, expected_version_id: trip.current_version.version_id,
        ...(type === "confirm" ? { plan_id: planId } : { message: modification.trim() }),
      });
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
  const alternative = trip?.latest_result?.alternative;
  const mainTransport = trip?.latest_result?.main_transport ?? [];
  const canEdit = trip?.status === "ready" || (trip?.status === "failed" && !!trip.latest_result);
  const showForm = reviewing || (editing && canEdit);
  const previousSteps = progress?.outcome ? progress.steps : progress?.steps.slice(0, -1);
  return <main>
    <header><strong>TripLogic</strong>{tripId && <button className="link" type="button" disabled={busy} onClick={newTrip}>新建行程</button>}</header>
    <section className="panel">
      <h1>本次差旅</h1>
      {progress && <section className={progress.outcome ? "activity" : "activity activity-running"} aria-labelledby="activity-heading">
        <h2 id="activity-heading">处理进度</h2>
        <p role="status">{progress.outcome ?? progress.steps.at(-1)?.active ?? "正在提交请求…"}</p>
        {!!previousSteps?.length && <p className="muted">{previousSteps.map((step) => step.label).join(" → ")}</p>}
        {progress.reasoning && <details className="reasoning" open>
          <summary>DeepSeek 思考内容</summary>
          <pre ref={reasoningPanel}>{progress.reasoning}</pre>
        </details>}
      </section>}
      {(!tripId || trip?.status === "created") && <form onSubmit={start}>
        <label className="field" htmlFor="request">这趟出差怎么安排？</label>
        <textarea id="request" value={message} onChange={(event) => setMessage(event.target.value)}
          placeholder="例如：周五去杭州开会，公司报销。" required />
        <button className="primary" disabled={busy || !message.trim()}>{busy ? "整理中…" : "整理需求"}</button>
      </form>}
      {trip && showForm && <ReviewForm key={JSON.stringify([trip.trip_id, editing, trip.request, trip.questions])}
        trip={trip} busy={busy} editing={!!editing && !reviewing}
        alternative={editing === "alternative" && !reviewing ? alternative ?? undefined : undefined}
        onCancel={() => setEditing(null)}
        onSubmit={async (body) => {
          setBusy(true);
          setBooking(null);
          setError("");
          try {
            await runCommand(trip.trip_id, body);
            setEditing(null);
          }
          finally { setBusy(false); }
        }} />}
      {canEdit && !showForm && <button className="link" type="button" disabled={busy}
        onClick={() => setEditing("conditions")}>返回修改条件</button>}
      {!showForm && version && <section className="plans" aria-label="行程方案">
        <p>{version.result.explanation}</p>
        <PlanCards snapshot={version.snapshot} plans={version.result.plans} busy={busy}
          selectedId={version.confirmed ? version.selected_plan_id : undefined}
          confirm={(id) => void versionCommand("confirm", id)} />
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
      {trip?.status === "running" && !progress && <p>行程正在处理中。</p>}
      {trip?.status === "failed" && !alternative && <p role="status">{trip.latest_result?.explanation ?? "本次未生成可用方案。"}
        {version && " 已保留原方案及确认状态。"}</p>}
      {!showForm && alternative && <section className="plans" aria-label="待确认的时间备选">
        <h2>{alternative.stay ? "完整过夜备选" : "完整时间备选"}</h2>
        <p>原条件下暂未找到完整行程。以下备选保留会议时间、预算及锁定项。</p>
        <ul>{alternative.changes.map(({ field, before, after }) => <li key={field}>
          {timeFields[field]} {localTime(before).replace("T", " ")} → {localTime(after).replace("T", " ")}
        </li>)}</ul>
        {alternative.stay && <p>此方案需要过夜，住宿及接驳见下方行程。</p>}
        <PlanCards snapshot={alternative.snapshot} plans={alternative.plans} />
        <button type="button" disabled={busy} onClick={() => setEditing("alternative")}>带入备选条件重新查询</button>
      </section>}
      {!showForm && !alternative && mainTransport.length > 0 && trip &&
        <ProvisionalItineraries tickets={mainTransport} request={trip.request} />}
      {!trip && busy && tripId && <p role="status">正在恢复行程…</p>}
      {error && <p className="error" role="alert">{error}</p>}
      {tripId && <button className="link refresh" disabled={busy} type="button" onClick={() => void refresh(tripId)}>刷新状态</button>}
    </section>
  </main>;
}
