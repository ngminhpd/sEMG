import {Scope, signals, lower} from "./scope.js";
import {mountGripFields, gripOptions, measurementConclusion, paintProgress} from "./progress.js";

const $ = id => document.getElementById(id);
const companion = document.querySelector('meta[name="emg-companion"]').content;
const apiBase = companion || location.origin;
let token = document.querySelector('meta[name="emg-token"]').content;
let pairingTimer;
const scope = {
  live: new Scope($("live-scope"), $("live-cursors"), ["voltage","filtered","rectified","rms"]),
  guide: new Scope($("guide-scope"), null, ["voltage","filtered","rectified","rms"]),
  replay: new Scope($("replay-scope"), $("replay-cursors"), ["voltage","filtered","rectified","rms"]),
  result: new Scope($("result-scope"), null, ["voltage","filtered","rectified","rms"]),
};
const defaults = () => ({raw: [], dsp: [], bias: 2.5, first: 0, phases: []});
const stageNames = {rest:"NGHỈ", active:"GỒNG", prepare:"CHUẨN BỊ"};
const names = {demo:"Demo mô phỏng", simulated:"Mô phỏng", file:"GRABMyo", replay:"GRABMyo", ads1115:"ADS1115", ads1015:"ADS1015", pi_demo:"Mô phỏng qua Pi"};
let tab = "live", control, state = {}, live = defaults(), held = false, span = 15;
let replay, playing = false, head = 0, frameAt, replayFollow = true;
let resultRecord, resultOnline = false, lastResult, signedIn = false, cachedOnline = [];
let onlineNext=null;
let busy = false, socket, reconnectTimer, noticeTimer, streamCount = 0;

const optionControls = new Map();
for (const select of document.querySelectorAll("select[data-buttons]")) {
  const group = document.createElement("span");
  group.className = "choices";
  group.setAttribute("role", "group");
  const labelledBy = select.getAttribute("aria-labelledby");
  if (labelledBy) group.setAttribute("aria-labelledby", labelledBy);
  else group.setAttribute("aria-label", select.getAttribute("aria-label") || "Lựa chọn");
  select.hidden = true;
  select.after(group);

  const visibleOptions = () => Array.from(select.options).filter(option => (
    !option.hidden && !(option.closest("optgroup")?.hidden) && !(select.required && !option.value)
  ));
  function paintOptions() {
    group.replaceChildren(...visibleOptions().map(option => {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = option.textContent;
      button.disabled = select.disabled || option.disabled || Boolean(option.closest("optgroup")?.disabled);
      button.setAttribute("aria-pressed", String(option.selected));
      button.onclick = () => {
        select.value = option.value;
        select.dispatchEvent(new Event("change", {bubbles:true}));
      };
      return button;
    }));
  }
  // Rebuild when the dataset/optgroup changes, keep focus on normal clicks.
  select.addEventListener("change", () => {
    const options = visibleOptions();
    Array.from(group.children).forEach((button, index) =>
      button.setAttribute("aria-pressed", String(Boolean(options[index]?.selected))));
  });
  new MutationObserver(paintOptions).observe(select, {subtree:true, childList:true, attributes:true,
    attributeFilter:["disabled","hidden","selected"]});
  optionControls.set(select, paintOptions);
  paintOptions();
}

for (const input of document.querySelectorAll("[data-stepper]")) {
  const group=document.createElement("span"), number=document.createElement("output");
  group.className="stepper";
  const name=input.labels?.[0]?.textContent.trim() || "giá trị";
  const minimum=Number(input.min), maximum=Number(input.max);
  const increment=Number(input.dataset.increment || input.step || 1);
  const buttons=[-1,1].map(direction=>{
    const button=document.createElement("button");
    button.type="button";
    button.textContent=direction<0 ? "−" : "+";
    button.setAttribute("aria-label",(direction<0?"Giảm ":"Tăng ")+name);
    button.onclick=()=>{
      const start=input.value==="" ? minimum : Number(input.value)+direction*increment;
      input.value=String(Math.min(maximum,Math.max(minimum,Number(start.toFixed(2)))));
      input.dispatchEvent(new Event("input",{bubbles:true}));
    };
    return button;
  });
  const show=()=>{
    number.textContent=input.value || "—";
    buttons[0].disabled=input.value!=="" && Number(input.value)<=minimum;
    buttons[1].disabled=input.value!=="" && Number(input.value)>=maximum;
  };
  group.append(buttons[0],number,buttons[1]);
  if(!input.required) {
    const clear=document.createElement("button");
    clear.type="button";
    clear.textContent="Xóa";
    clear.setAttribute("aria-label","Xóa "+name);
    clear.onclick=()=>{input.value="";input.dispatchEvent(new Event("input",{bubbles:true}));};
    group.append(clear);
  }
  input.hidden=true;
  input.after(group);
  input.addEventListener("input",show);
  input.form.addEventListener("input",show);
  show();
}

function flash(message) {
  $("notice").textContent = message;
  $("notice").hidden = !message;
  clearTimeout(noticeTimer);
  if (message) noticeTimer=setTimeout(()=>{ $("notice").hidden=true; },9000);
}

async function api(url, options={}) {
  const remoteOptions=companion ? {targetAddressSpace:"loopback",credentials:"omit",redirect:"error"} : {};
  const response = await fetch(new URL(url,apiBase), {...remoteOptions,...options, headers:{
    "X-EMG-Token":token, "X-EMG-Control":control || "", ...(options.headers || {})
  }});
  if (!response.ok) {
    const message=await response.text();
    let payload;
    try { payload=JSON.parse(message); } catch { /* text error */ }
    throw new Error(payload?.error || message.slice(0,180) || "HTTP "+response.status);
  }
  return response;
}

async function command(name, payload={}) {
  await api("/api/c/"+name, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload)});
}

function run(handler) {
  return async event => {
    event?.preventDefault();
    try { await handler(event); }
    catch (error) { flash(error.message); }
  };
}

function openTab(name) {
  tab = name;
  updatePlot();
  for (const key of ["live","replay","results"]) {
    $("page-"+key).hidden = key !== name;
    document.querySelector(`.tabs button[data-tab="${key}"]`).setAttribute("aria-selected", String(key===name));
  }
  if(name==="results") refresh(false).catch(error=>flash(error.message));
  Object.values(scope).forEach(plot=>{plot.dirty=true;});
}

document.querySelectorAll("[data-tab], [data-tab-jump]").forEach(button => {
  button.onclick=()=>openTab(button.dataset.tab ?? button.dataset.tabJump);
});

function freeze() {
  if (!held) scope.live.resetData({...live, raw:live.raw.slice(), dsp:live.dsp.slice()});
  held = true;
  updatePlot();
  $("live-mode").classList.remove("selected");
  $("hold-mode").classList.add("selected");
}

function goLive() {
  held=false;
  updatePlot();
  scope.live.resetData(live);
  $("hold-mode").classList.remove("selected");
  $("live-mode").classList.add("selected");
}

$("live-mode").onclick=goLive;
$("hold-mode").onclick=freeze;
scope.live.onInspect=freeze;
scope.replay.onInspect=()=>{ playing=false; replayFollow=false; $("play").textContent="Phát"; };
$("live-window").onchange=()=>{span=Number($("live-window").value);goLive();};

for(const kind of ["live","replay"]) {
  const plot=scope[kind], details=$(kind+"-channels"), buttons=[];
  const channels=details.querySelector("div");
  channels.className="choices channel-choices";
  for(const [key,spec] of Object.entries(signals)) {
    const button=document.createElement("button");
    button.type="button";
    button.value=key;
    button.textContent=spec.label;
    button.setAttribute("aria-pressed",String(plot.fields.has(key)));
    channels.append(button);buttons.push(button);
    button.onclick=()=>{
      const enabled=button.getAttribute("aria-pressed")==="true";
      if(enabled && plot.fields.size===1)return;
      button.setAttribute("aria-pressed",String(!enabled));
      plot.setFields(buttons.filter(b=>b.getAttribute("aria-pressed")==="true").map(b=>b.value));
    };
  }
  for(const button of document.querySelectorAll(`[data-zoom^="${kind}-"]`)) {
    button.onclick=()=>{ plot.onInspect(); plot.zoom(button.dataset.zoom.endsWith("-in") ? .65 : 1.55); };
  }
  document.querySelector(`[data-reset="${kind}"]`).onclick=()=>{
    if(kind==="live"){ freeze(); plot.setRange(...plot.bounds); }
    else { replayFollow=false; plot.setRange(...plot.bounds); }
  };
  const auto=document.querySelector(`[data-autoy="${kind}"]`);
  auto.onclick=()=>{ plot.auto=!plot.auto;auto.setAttribute("aria-pressed",String(plot.auto));plot.dirty=true; };
  const mark=document.querySelector(`[data-cursors="${kind}"]`);
  mark.onclick=()=>{
    plot.cursor=!plot.cursor;mark.setAttribute("aria-pressed",String(plot.cursor));
    if(!plot.cursor){plot.marks=[];plot.status.textContent="";plot.dirty=true;}
    else plot.onInspect();
  };
  plot.container.addEventListener("wheel",()=>{
    auto.setAttribute("aria-pressed",String(plot.auto));
  });
}

$("notch").addEventListener("change",()=>{if(state.source)onState(state);});

const guide=$("guided-dialog");
guide.addEventListener("cancel", event=>event.preventDefault());
$("pause").onclick=run(()=>command("pause"));
$("stop").onclick=run(()=>command("stop"));

function paintGuide(g, saving) {
  if (!g && !saving) { if(guide.open)guide.close();return; }
  if (!guide.open) {
    if ($("cloud-dialog").open) $("cloud-dialog").close();
    guide.showModal();
  }
  $("pause").disabled=$("stop").disabled=Boolean(saving);
  $("guide-round").textContent=g
    ? (g.round===0 ? "Lấy mức nghỉ" : `Lượt ${g.round} / ${g.rounds}`) : "";
  $("guide-stage").textContent=saving ? "ĐANG LƯU" : g.paused ? "TẠM DỪNG" : stageNames[g.stage];
  $("guide-time").textContent=saving ? "—" : String(Math.ceil(g.left)).padStart(2,"0");
  $("guide-progress").value=g ? 1-g.left/g.seconds : 1;
  $("guide-text").textContent=saving ? "Đang chốt dữ liệu và tính chỉ số."
    : g.paused ? "Thả lỏng. Nhấn Tiếp tục để chuẩn bị lại."
    : g.stage==="active" ? "Gồng theo bài đo đã chọn." : "Thả lỏng cơ, giữ yên điện cực.";
  $("guide-next").textContent=g?.next ? `Tiếp theo · ${stageNames[g.next]} · ${g.next_seconds} giây` : "";
  $("guide-issue").textContent=g?.issues?.[0] || (g?.baseline_retries && g.round===0
    ? "Đang lấy lại mức nghỉ sau gián đoạn DSP." : "");
  $("pause").textContent=g?.paused ? "Tiếp tục" : "Tạm dừng";
}

function onState(value) {
  state = value;
  const s=value.source, fresh=s.status==="running" && !s.ended && s.connected;
  if(fresh)$("link-dot").classList.add("on");else $("link-dot").classList.remove("on");
  const retrying=Boolean(s.mode) && !s.ended && !s.error && ["connecting","disconnected"].includes(s.connection);
  const sourceState=fresh ? "Đang thu" : s.status==="warming" ? "Đang ổn định"
    : retrying ? "Đang nối lại Pi" : s.status==="stalled" ? "Không có mẫu mới" : "Đã dừng";
  $("link-label").textContent=s.mode ? (names[s.mode] || s.mode)+" · "+sourceState : "Chưa kết nối nguồn";
  $("connect").textContent=s.mode && !s.ended && !["stopped","failed"].includes(s.status) ? "Ngắt" : "Kết nối";
  $("start").disabled=!control || !fresh || s.mode==="file" || Boolean(value.guided || value.saving) || s.activity?.code==="invalid";
  if (s.meta) {
    live.bias=s.meta.bias_v;
    live.physical=s.meta.physical_signal;
    const minRawGap=s.meta.acquisition_mode==="native-rdy" ? .0025 : .012;
    if(s.raw_rate>0) live.rawGap=Math.max(minRawGap,4/s.raw_rate);
    if(s.settings?.fs_hz) live.dspGap=2.1/s.settings.fs_hz;
  }
  $("sample-rate").textContent=s.raw_rate>0 ? s.raw_rate.toFixed(1)+" mẫu/s" : "—";
  const ds=s.settings;
  $("dsp-rate").textContent=ds ? Number(ds.lowcut_hz).toFixed(0)+"–"+Number(ds.highcut_hz).toFixed(0)+" Hz · "+ds.fs_hz+" SPS" : "—";
  const selectedNotch=Number($("notch").value)||null;
  const appliedNotch=ds?.notch_hz ?? null;
  $("notch-status").textContent=ds
    ? (selectedNotch!==appliedNotch ? "Đã chọn giá trị mới. Bấm Ngắt rồi Kết nối để áp dụng. "
      : "") + (appliedNotch ? "Đang lọc "+appliedNotch+" Hz." : "Đang chạy không lọc điện lưới.")
    : "Chọn tần số trước khi kết nối.";
  $("lost").textContent=s.live_missing ?? "—";
  $("latest").textContent=fresh && s.latest_raw ? s.latest_raw[3].toFixed(5)+" V" : "—";
  const adcErrors=s.adc_stats?.i2c_read_errors || 0;
  const adcMissed=s.adc_stats?.missed_conversions_estimate || 0;
  const rdyFault=s.adc_stats?.rdy_edges_above_spec;
  const edgeRate=s.adc_stats?.gpio_edge_rate_hz;
  const detail=s.error || (retrying ? (s.link_error || "Kiểm tra Pi và cửa sổ SSH cổng 8766.")
    : s.status==="stalled" ? "Đường truyền còn mở nhưng chưa nhận mẫu ADC mới."
    : s.activity?.code==="invalid" ? s.activity.reason : fresh ? "Đang nhận mẫu." : "Đợi tín hiệu ổn định.");
  const counters=[s.link_interruptions ? "Lần rớt kết nối "+s.link_interruptions : "",
    adcErrors ? "Lỗi đọc I²C "+adcErrors : "",
    rdyFault && edgeRate ? Math.round(edgeRate)+" cạnh ALRT/s tại GPIO" : adcMissed ? "Bỏ lỡ chuyển đổi ADC (ước tính) "+adcMissed : "",
    s.history_remaining ? "Đang lấy bù "+s.history_remaining+" mẫu" : "",
    s.activity?.raw_mains_ratio>.7 && s.activity?.mains_ratio<=.7 && appliedNotch
      ? "Nhiễu điện lưới đầu ADC đã giảm sau lọc" : ""];
  $("quality-label").textContent=[rdyFault && !s.error && !retrying ? "Cạnh ALRT vượt tốc độ ADC" : detail,
    ...counters.filter(Boolean)].join(" · ");
  const activity=s.activity?.code;
  const activityText={active:"RMS vượt ngưỡng mức nghỉ",rest:"RMS dưới ngưỡng mức nghỉ",invalid:"Tín hiệu đang bất ổn",needs_rest:"Chưa lấy mức nghỉ"};
  $("activity-label").textContent=fresh && s.mode!=="file" ? (activityText[activity] || "Chờ mức nghỉ") : "—";
  $("activity-label").classList.toggle("good",fresh && activity==="active");
  paintGuide(value.guided,value.saving);
  updatePlot();
  if(value.error && value.error!==onState.error) flash(value.error);
  onState.error=value.error;
  if(value.result && value.result.id!==lastResult) {
    lastResult=value.result.id;
    showResult(lastResult,false).catch(error=>flash(error.message));
  }
}

function append(packet) {
  if (packet.reset) {
    live=defaults();
    if(!held)scope.live.resetData(live);
    scope.guide.resetData(live);
  }
  if(packet.raw?.length || packet.dsp?.length) {
    scope.guide.dirty=true;
    if(!held)scope.live.dirty=true;
  }
  for(const key of ["raw","dsp"]) {
    if(packet[key]?.length) {
      for(const row of packet[key])live[key].push(row);
      const limit=live[key].at(-1)[0]-36;
      const first=lower(live[key],limit);
      if(first>1000)live[key].splice(0, first);
    }
  }
}

let plotMode = "";
function updatePlot() {
  if (!socket || socket.readyState !== WebSocket.OPEN || !control) return;
  const enabled = !document.hidden && (guide.open || (tab==="live" && !held));
  const fps = Number($("plot-speed").value);
  const signature = enabled + "/" + fps;
  if (signature===plotMode) return;
  plotMode=signature;
  socket.send(JSON.stringify({type:"plot",enabled,fps}));
}
$("plot-speed").onchange=()=>{
  const light=$("plot-speed").value==="25";
  for(const plot of Object.values(scope)){
    plot.light=light;
    plot.dirty=true;
  }
  updatePlot();
};
document.addEventListener("visibilitychange",updatePlot);

function subscribe() {
  clearTimeout(reconnectTimer);
  const address = new URL("/api/live",apiBase);
  address.protocol = address.protocol==="https:" ? "wss:" : "ws:";
  socket = new WebSocket(address, "emg."+token);
  socket.onmessage = event => {
    const packet = JSON.parse(event.data);
    if (packet.control) {
      if(companion) {
        clearTimeout(pairingTimer);
        $("pair-code").value="";
        showPair(false);
      }
      control = packet.control;
      plotMode = "";
      updatePlot();
      streamCount++;
      if (streamCount===1) refresh(false).catch(error=>flash(error.message));
    }
    if (packet.raw || packet.dsp) append(packet);
    if (packet.state) onState(packet.state);
  };
  socket.onclose = () => {
    clearTimeout(pairingTimer);
    control = undefined;
    $("start").disabled=true;
    $("link-dot").classList.remove("on");
    $("link-label").textContent="Mất kết nối web hoặc đang điều khiển từ tab khác";
    if(companion) {
      const wasPaired=$("hosted-pair").hidden;
      if(guide.open)guide.close();
      if($("cloud-dialog").open)$("cloud-dialog").close();
      showPair(true);
      pairFailure(wasPaired
        ? "Mất kết nối máy đo."
        : "Máy đo chưa nhận kết nối.");
      return;
    }
    reconnectTimer=setTimeout(subscribe,1600);
  };
}

function showPair(show) {
  $("hosted-pair").hidden=!show;
  document.querySelector("main").hidden=show;
  document.querySelector(".tabs").hidden=show;
  $("cloud-open").hidden=show;
  if(show)$("link-label").textContent="Chưa ghép máy đo";
}

function pairFailure(message) {
  token="";
  const status=$("pair-status");
  status.textContent=message;
  status.hidden=false;
  $("pair-form").querySelector("button").disabled=false;
}

$("pair-form").onsubmit=async event=>{
  event.preventDefault();
  const code=$("pair-code").value.trim();
  if(!/^[A-Za-z0-9_-]{32}$/.test(code)) {
    pairFailure("Mã kết nối không hợp lệ.");
    return;
  }
  const button=event.currentTarget.querySelector("button");
  button.disabled=true;
  $("pair-status").hidden=true;
  token=code;
  try {
    await api("/api/companion",{signal:AbortSignal.timeout(45000)});
    subscribe();
    pairingTimer=setTimeout(()=>socket.close(),6000);
  } catch(error) {
    const message=error instanceof TypeError || error.name==="TimeoutError"
      ? "Chưa truy cập được máy đo."
      : error.message;
    pairFailure(message);
  }
};

$("source-mode").onchange=()=>{
  const v=$("source-mode").value;
  $("source-help").textContent=v==="demo"?"Nguồn mô phỏng chạy trên laptop."
    :v==="file"?"Dữ liệu công khai GRABMyo. Có khoảng ngắt giữa các đoạn ghép."
    :"SSH tunnel · cổng 8766";
};
$("connect").onclick=run(async()=>{
  if(busy)return;
  busy=true;
  try {
    if ($("connect").textContent==="Ngắt") await command("disconnect");
    else {
      goLive();
      await command("connect",{mode:$("source-mode").value,notch:Number($("notch").value)||null});
    }
  } finally {busy=false;}
});
function paintMeasureReference(event) {
  const fields=$("measure-form").elements;
  const elbow=fields.task.value==="Gập khuỷu";
  const eligible=elbow && fields.muscle_choice.value==="Nhị đầu" && fields.arm_side.value &&
    Number(fields.active.value)>=10;
  $("measure-bmfd").hidden=!elbow;
  $("measure-bmfd-help").hidden=Boolean(eligible);
  fields.bmfd_confirmed.disabled=!eligible;
  if(!eligible || ["task","muscle_choice","arm_side","active"].includes(event?.target.name))
    fields.bmfd_confirmed.checked=false;
}
$("measure-form").addEventListener("change",paintMeasureReference);
$("measure-form").addEventListener("input",paintMeasureReference);
paintMeasureReference();
mountGripFields($("measure-form"),"muscle_choice","arm_side");

$("measure-form").onsubmit=run(async()=>{
  const fields=$("measure-form").elements;
  const params=Object.fromEntries(new FormData($("measure-form")));
  params.muscle=[fields.muscle_choice.value, fields.arm_side.value.toLocaleLowerCase("vi")].filter(Boolean).join(" · ");
  delete params.muscle_choice;
  delete params.arm_side;
  params.bmfd_confirmed=params.bmfd_confirmed==="on";
  Object.assign(params,gripOptions(fields));
  for(const k of ["rest","active","rounds"])params[k]=Number(params[k]);
  scope.guide.resetData(live);
  await command("start",params);
});

function dataset(record) {
  const m=record.meta;
  return {...record, physical:m.physical_signal, bias:m.bias_v ?? m.requested?.bias_v ?? 2.5,
          phases:record.summary?.phases || [],
          rawGap:Math.max(.012,4/(m.timing?.mean_hz || 300)),
          dspGap:2.1/(m.dsp?.fs_hz || 300)};
}

function mountReplay(record) {
  replay=record;
  playing=false;
  head=record.first;
  replayFollow=true;
  scope.replay.resetData(record);
  scope.replay.bounds=[record.first,Math.max(record.first+.04,record.last)];
  scope.replay.setRange(...scope.replay.bounds);
  $("replay-empty").hidden=true;
  $("replay-content").hidden=false;
  $("play").textContent="Phát";
  $("replay-note").textContent=record.meta.physical_signal
    ? (record.meta.replay_info ? "GRABMyo · Tín hiệu cẳng tay công khai · PhysioNet v1.1.0 · Các đoạn có khoảng ngắt"
       : record.meta.dataset || "Tín hiệu EMG công khai")
    : "Bản ghi · "+(names[record.summary?.source || record.meta.source] || "File trên máy")+" · Điện áp tại đầu ADC";
  $("phase-jumps").replaceChildren();
  for(const phase of record.phases.filter(p=>p.complete)) {
    const b=document.createElement("button");
    b.textContent=(phase.kind==="active"?"Gồng "+phase.round:"Nghỉ")+" · "+(phase.start-record.first).toFixed(1)+" s";
    b.onclick=()=>{head=phase.start;replayFollow=true;updatePlayhead();};
    $("phase-jumps").append(b);
  }
  updatePlayhead();
  openTab("replay");
}

function updatePlayhead() {
  if(!replay)return;
  replay.head=head;
  const duration=replay.last-replay.first;
  $("seek").valueAsNumber=duration>0 ? (head-replay.first)/duration*1000 : 0;
  $("play-time").textContent=(head-replay.first).toFixed(2)+" / "+duration.toFixed(2)+" s";
  const plot=scope.replay;
  if (replayFollow && (head>plot.range[1] || head<plot.range[0])) {
    const width=plot.range[1]-plot.range[0];
    const from=Math.max(replay.first,Math.min(replay.last-width,head-width*.2));
    plot.setRange(from,from+width);
  }
  plot.dirty=true;
}

$("play").onclick=()=>{
  if (!replay)return;
  playing=!playing;replayFollow=true;
  if(playing && head>=replay.last)head=replay.first;
  $("play").textContent=playing ? "Tạm dừng" : "Phát";
};
$("seek").oninput=()=>{
  head=replay.first+(replay.last-replay.first)*Number($("seek").value)/1000;
  replayFollow=true;updatePlayhead();
};
$("public-file").onclick=run(async()=>{
  const res=await api("/api/public-replay");
  mountReplay(dataset(await res.json()));
});
$("import-file").onclick=()=>$("input-file").click();
$("input-file").onchange=run(async()=>{
  const file=$("input-file").files[0];
  $("input-file").value="";
  if(!file)return;
  if(file.size>39*1024*1024)throw new Error("ZIP tối đa 39 MiB.");
  const res=await api("/api/import",{method:"POST",body:file,headers:{"Content-Type":"application/zip"}});
  const record=dataset(await res.json());
  if(record.summary)displayResult(record,null);
  else mountReplay(record);
});

function saveFile(blob,name) {
  const href=URL.createObjectURL(blob), link=document.createElement("a");
  link.href=href;link.download=name;link.click();
  setTimeout(()=>URL.revokeObjectURL(href),1000);
}
$("export-section").onclick=run(()=>{
  const [a,b]=scope.replay.marks;
  if(!a || !b)throw new Error("Đặt đủ hai cursor A/B.");
  const lo=Math.min(a.t,b.t), hi=Math.max(a.t,b.t);
  const rows=replay.dsp.slice(lower(replay.dsp,lo),lower(replay.dsp,hi+1e-9));
  const csv=["t_s,filtered_v,rms_v,segment,valid",...rows.map(row=>row.join(","))].join("\n");
  saveFile(new Blob([csv],{type:"text/csv"}),"emg-doan-ab.csv");
});


async function getRecord(id, online) {
  return dataset(await (await api("/api/record/"+id+(online?"?online=1":""))).json());
}

async function showResult(id, online) {
  displayResult(await getRecord(id,online),online);
}

function paintADCReview(adc) {
  $("adc-panel").hidden=!adc;
  $("adc-gaps").hidden=!adc?.gaps?.length;
  $("adc-review").replaceChildren();
  $("adc-gaps").replaceChildren();
  if(!adc)return;
  const fmt=new Intl.NumberFormat("vi-VN",{maximumFractionDigits:2});
  const show=(value,unit="")=>value==null ? "—" : fmt.format(value)+(unit?" "+unit:"");
  const rows=[
    ["ADC",show(adc.bits,"bit")],["Tốc độ cấu hình",show(adc.rate_setting,"mẫu/s")],
    ["Tốc độ ghi thực",show(adc.rate_hz,"mẫu/s")],["Giây thấp nhất",show(adc.minimum_full_second,"mẫu")],
    ["Giây trên 3.000 mẫu",adc.full_seconds ? adc.full_seconds_above_3000+"/"+adc.full_seconds : "—"],
    ["Khoảng giữa hai mẫu lớn nhất",show(adc.maximum_interval_ms,"ms")],
    ["Điện áp min – max",show(adc.voltage_min)+" – "+show(adc.voltage_max,"V")],
    ["Trung vị / bias đặt",show(adc.voltage_median,"V")+" / "+show(adc.bias_v,"V")],
    ["Gần giới hạn nguồn",show(adc.near_rail,"mẫu")],["Chạm dải mã ADC",show(adc.saturated,"mẫu")],
    ["Chuyển đổi bỏ lỡ (ước tính)",show(adc.missed)],["Lỗi I²C",show(adc.i2c_errors)],
    ["Khoảng ngắt DSP theo thời gian mẫu",show(adc.gap_count)]
  ];
  if(adc.gpio_edge_rate_hz!=null)rows.push(["Cạnh ALRT tại GPIO · trung bình phiên Pi",
    show(adc.gpio_edge_rate_hz,"cạnh/s")+(adc.rdy_edges_above_spec?" · vượt giới hạn":"")]);
  for(const [label,value] of rows) {
    const title=document.createElement("dt"), text=document.createElement("dd");
    title.textContent=label;
    text.textContent=value;
    $("adc-review").append(title,text);
  }
  for(const gap of adc.gaps) {
    const item=document.createElement("li");
    item.textContent="Sau giây "+show(gap.at_s)+" · cách mẫu kế tiếp "+show(gap.interval_ms,"ms");
    $("adc-gaps").append(item);
  }
}

const numberVI=new Intl.NumberFormat("vi-VN",{maximumFractionDigits:1});
const signedVI=new Intl.NumberFormat("vi-VN",{maximumFractionDigits:1,signDisplay:"always"});
const measureVI=(value,unit)=>Number.isFinite(value) ? numberVI.format(value)+" "+unit : "—";
const deltaVI=(value,unit)=>Number.isFinite(value) ? signedVI.format(value)+" "+unit : "—";

function phaseName(phase) {
  if(phase.kind==="active")return "Gồng "+phase.round;
  if(phase.kind==="prepare")return "Chuẩn bị";
  if(phase.discard_reason)return "Nghỉ (bỏ)";
  return phase.round ? "Nghỉ sau "+phase.round : "Nghỉ";
}

function paintReference(group) {
  const r=resultRecord;
  if(!r)return;
  const options=r.reference_options || {};
  const eligible=r.summary.quality==="valid" && !r.review?.flagged &&
    ["ads1015","ads1115"].includes(r.summary.source) && !r.meta.synthetic_fixture;
  const selected=options[group], clinical=group==="clinical";
  document.querySelectorAll("[data-reference]").forEach(button=>
    button.setAttribute("aria-pressed",String(button.dataset.reference===group)));
  const message=!eligible ? "Dùng phiên đo thật đạt chất lượng để đối chiếu."
    : selected?.text || "Cần bộ dữ liệu cùng nhóm bệnh, cơ và bài đo.";
  $("reference-message").textContent=message;
  if(eligible && clinical && selected) {
    $("reference-message").textContent+=" Cần bộ dữ liệu cùng giao thức để so định lượng với phiên này.";
  }
  const source=$("reference-source");
  source.hidden=!(eligible && selected?.url);
  if(!source.hidden){
    source.href=selected.url;
    source.textContent=selected.source;
  } else {
    source.removeAttribute("href");
    source.textContent="";
  }
  $("reference-open").hidden=!(eligible && !clinical);
}

document.querySelectorAll("[data-reference]").forEach(button=>
  button.onclick=()=>paintReference(button.dataset.reference));
$("reference-open").onclick=()=>{
  const details=$("ai-panel"), form=$("ai-form");
  const region=resultRecord?.reference_options?.region;
  if(region) {
    form.elements.region.value=region;
    form.elements.region.dispatchEvent(new Event("change",{bubbles:true}));
  }
  const muscle=resultRecord?.meta?.context?.muscle || "";
  const side=muscle.includes("trái") ? "left" : muscle.includes("phải") ? "right" : "";
  if(side) {
    form.elements.side.value=side;
    form.elements.side.dispatchEvent(new Event("change",{bubbles:true}));
  }
  details.open=true;
  details.scrollIntoView({block:"start"});
};

function renderResultPhase(index) {
  const record=resultRecord, r=record.summary, review=record.review, adc=record.adc_review;
  const entries=review?.phases || [];
  const phase=index==null ? null : r.phases[index];
  const detail=phase ? entries.find(item=>item.index===index) : null;
  const selected=detail ? [detail] : phase ? [] : entries.filter(item=>!item.discarded);
  const peaks=selected.filter(item=>item.contraction);
  const greatest=peaks.reduce((top,item)=>!top || item.contraction.peak_mv>top.contraction.peak_mv ? item : top,null);
  const high=greatest?.contraction;
  const observed=selected.reduce((top,item)=>item.observed_peak_mv!=null &&
    (top==null || item.observed_peak_mv>top) ? item.observed_peak_mv : top,null);
  const mains=selected.reduce((top,item)=>item.mains_pct!=null &&
    (top==null || item.mains_pct>top) ? item.mains_pct : top,null);
  const limit=review?.mains_limit_pct ?? 70, m=review?.metrics || r.metrics || {};
  const passed=r.quality==="valid" && !review?.flagged;
  let stats, statement, explanation="";
  if(mains!=null && mains>limit && !high) {
    stats=[["ADC",measureVI(adc?.rate_hz,"mẫu/s")],["Nhiễu 50/60 Hz",measureVI(mains,"%")],
      ["Ngưỡng nhiễu",measureVI(limit,"%")],["Mức vượt",deltaVI(mains-limit,"điểm %")]];
    statement="Nhiễu điện lưới vượt ngưỡng "+measureVI(mains-limit,"điểm phần trăm")+".";
    explanation=m.threshold_mv==null ? "Chưa có mức nghỉ đạt để tính ngưỡng co cơ."
      : "Đoạn này cần được kiểm tra trước khi đánh giá vượt ngưỡng co cơ.";
    if(observed!=null)explanation+=" Đỉnh RMS quan sát "+measureVI(observed,"mV")+".";
  } else if(high) {
    stats=[["RMS nghỉ",measureVI(m.rest_mv,"mV")],["Ngưỡng lượt "+greatest.round,measureVI(high.threshold_mv,"mV")],
      ["RMS đỉnh lượt "+greatest.round,measureVI(high.peak_mv,"mV")],
      ["Chênh ngưỡng",deltaVI(high.difference_mv,"mV")+" ("+deltaVI(high.difference_pct,"%")+")"]];
    if(phase) {
      statement=high.response ? "Gồng "+greatest.round+" đạt điều kiện phát hiện co cơ."
        : high.difference_mv>0 ? "RMS có lúc vượt ngưỡng, thời gian duy trì chưa đủ."
        : "RMS của lượt này chưa vượt ngưỡng.";
    } else {
      statement=review?.assessment || r.assessment;
    }
    explanation="Đỉnh lượt "+greatest.round+" chênh "+deltaVI(high.difference_mv,"mV")+" so với ngưỡng nghỉ.";
  } else {
    stats=[["Tốc độ thu",measureVI(adc?.rate_hz,"mẫu/s")],["Trung vị ADC",measureVI(adc?.voltage_median,"V")],
      ["RMS đỉnh quan sát",measureVI(observed,"mV")],["Nhiễu 50/60 Hz",measureVI(mains,"%")]];
    statement=phase && detail?.issues?.length ? detail.issues[0]+"."
      : phase ? "Chỉ số quan sát trong đoạn "+phaseName(phase).toLocaleLowerCase("vi")+"."
      : review?.assessment || r.assessment || "Phiên chưa có đủ mẫu hợp lệ.";
    if(!passed || detail?.issues?.length)explanation=m.threshold_mv==null
      ? "Chưa có mức nghỉ đạt để tính mức vượt ngưỡng co cơ."
      : "Chất lượng đoạn này chưa đủ để kết luận vượt ngưỡng.";
  }
  $("metrics").replaceChildren(...stats.map(([name,value])=>{
    const cell=document.createElement("div"), label=document.createElement("small"), number=document.createElement("strong");
    label.textContent=name;number.textContent=value;cell.append(label,number);return cell;
  }));
  $("assessment").textContent=statement;
  $("assessment").className=high && passed ? "good" : !passed || mains>limit ? "warn" : "";
  $("assessment-detail").textContent=explanation;
  const fullIssues=phase ? (detail?.issues || []) : (r.issues || []);
  $("issues").replaceChildren(...fullIssues.map(issue=>{
    const li=document.createElement("li");li.textContent=issue;return li;
  }));
  $("issues").hidden=!fullIssues.length;
  const phaseIssues=phase ? [] : entries.filter(item=>item.issues.length);
  $("phase-issues").replaceChildren(...phaseIssues.map(item=>{
    const li=document.createElement("li"), original=r.phases[item.index] || item;
    li.textContent=phaseName(original)+" · "+item.start.toFixed(1)+"–"+item.end.toFixed(1)+" s · "+item.issues.join(". ");
    return li;
  }));
  $("phase-issues").hidden=!phaseIssues.length;

  const rounds=selected.filter(item=>item.kind==="active");
  $("round-table").tBodies[0].replaceChildren(...rounds.map(item=>{
    const tr=document.createElement("tr"), result=item.contraction;
    if(!result)tr.className="warn";
    for(const value of [item.round,
      measureVI(result?.peak_mv ?? item.observed_peak_mv,"mV")+(item.observed_peak_mv!=null&&!result?" · quan sát":""),
      measureVI(result?.threshold_mv,"mV"),deltaVI(result?.difference_mv,"mV"),
      result ? measureVI(result.hold_s,"s") : "Cần xem lại"])tr.insertCell().textContent=value;
    return tr;
  }));
  $("round-table").hidden=!rounds.length;
  const rangeStart=phase?.start ?? r.start, rangeEnd=phase?.end ?? r.end;
  const plot=scope.result;
  plot.data.thresholds=peaks.map(item=>({...item.contraction,
    start:r.phases[item.index].start,end:r.phases[item.index].end}));
  plot.data.labelPeaks=Boolean(phase && detail?.contraction);
  plot.setRange(rangeStart,Math.max(rangeStart+.04,rangeEnd));
  plot.dirty=true;
}

function paintSessionAssessment(record) {
  const report=record.session_assessment;
  $("session-assessment").hidden=!report;
  if(!report)return;
  $("session-headline").textContent=measurementConclusion(record.summary,record.meta.context,record.review) || report.headline;
  $("session-headline").className=report.warning?"warn":"good";
  $("session-findings").replaceChildren(...report.findings.map(finding=>{
    const group=document.createElement("div"), name=document.createElement("dt"), text=document.createElement("dd");
    name.textContent=finding.label;
    text.textContent=finding.text;
    if(finding.warning)text.className="warn";
    group.append(name,text);
    return group;
  }));
  const reference=report.reference;
  $("session-reference").hidden=!reference;
  $("session-reference").textContent=reference ? reference.text : "";
  const source=$("session-reference-source");
  source.hidden=!reference;
  if(reference) {
    source.href=reference.url;
    source.textContent=reference.source;
  } else {
    source.removeAttribute("href");
    source.textContent="";
  }
}

function displayResult(record, online) {
  resultRecord=record;
  resultOnline=online;
  paintSessionAssessment(record);
  paintProgress($("study-progress"),record.summary.report,
    record.progress_report || record.summary.progress_report,record.progress_committed);
  const r=record.summary, review=record.review;
  const passed=r.quality==="valid" && !review?.flagged;
  $("result-title").textContent=passed ? "Tín hiệu đạt" : review?.partial || r.partial
    ? "Có lượt cần xem lại" : r.status==="completed" ? "Cần đo lại" : "Phiên chưa hoàn tất";
  $("result-title").className=passed?"good":"warn";
  const dsp=record.meta.dsp;
  $("result-id").textContent=r.id.slice(0,10)+" · "+(names[r.source]||r.source)+
    (dsp ? " · "+numberVI.format(dsp.lowcut_hz)+"–"+numberVI.format(dsp.highcut_hz)+" Hz" : "");
  $("suggestion").textContent=review?.guidance || "";
  $("rail-detail").textContent=review?.rail_text || "";
  $("rail-detail").hidden=!review?.rail_text;
  const included=new Set((review?.metrics?.rounds || r.metrics?.rounds || []).map(row=>row.round));
  $("retry-one").hidden=!(included.size && r.phases.some(p=>p.kind==="active" && !included.has(p.round)));
  $("result-download").hidden=online===null;
  paintADCReview(record.adc_review);
  scope.result.resetData({...record});
  const nav=$("result-phases");
  nav.replaceChildren(...[null,...r.phases.map((_,index)=>index)].map(index=>{
    const button=document.createElement("button");
    button.type="button";
    button.textContent=index==null ? "Tất cả" : phaseName(r.phases[index]);
    button.setAttribute("aria-pressed",String(index==null));
    button.onclick=()=>{
      for(const item of nav.children)item.setAttribute("aria-pressed",String(item===button));
      renderResultPhase(index);
    };
    return button;
  }));
  renderResultPhase(null);
  showAIRecord();
  paintReference("healthy");
  $("result-detail").hidden=false;
  openTab("results");
}

$("retry-one").onclick=()=>{
  $("measure-form").elements.rounds.value=1;
  $("measure-form").dispatchEvent(new Event("input"));
  openTab("live");
  flash("Bắt đầu phép đo để lấy lại mức nghỉ và ghi một lượt gồng mới.");
};

let aiPoll, aiPending=false;

function showAIRecord() {
  $("ai-no-record").hidden=true;
  $("ai-form").hidden=false;
  const form=$("ai-form");
  form.elements.force.value="";
  for(const key of ["public_hold_s","public_grip_kg"])form.elements[key].value="";
  form.elements.confirmed.checked=false;
  form.elements.public_confirmed.checked=false;
  form.elements.fatigue_confirmed.checked=false;
  $("ai-feedback").textContent="";
  $("ai-report").hidden=true;
}

function paintAIStatus(state) {
  const useModel=$("ai-form").elements.use_model;
  useModel.disabled=!state.ready;
  if(!state.ready)useModel.checked=false;
  $("ai-install").hidden=state.ready || state.installing || !state.supported;
  $("ai-progress").hidden=!state.installing;
  $("ai-progress").value=state.total ? 100*state.done/state.total : 0;
  $("ai-status").textContent=state.ready ? "Qwen3 1.7B · Sẵn sàng chạy offline"
    : state.installing ? state.stage+(state.total ? " · "+Math.floor(100*state.done/state.total)+"%" : "")
    : state.error || (state.supported ? "Tải model một lần để dùng offline trên laptop."
      : "AI local hỗ trợ Windows và Linux x64.");
  clearTimeout(aiPoll);
  if(state.installing && $("ai-engine-panel").open) aiPoll=setTimeout(refreshAIStatus,1100);
}

async function refreshAIStatus() {
  try {
    paintAIStatus(await (await api("/api/ai")).json());
  } catch(error) {
    $("ai-status").textContent=error.message;
  }
}

$("ai-engine-panel").ontoggle=()=>{if($("ai-engine-panel").open)refreshAIStatus();};
$("ai-install").onclick=run(async()=>{
  $("ai-install").disabled=true;
  try {
    paintAIStatus(await (await api("/api/ai/install",{method:"POST"})).json());
  } finally {
    $("ai-install").disabled=false;
  }
});

function paintPublicFields() {
  const form=$("ai-form"), mode=form.elements.region.value;
  const showGrip=mode==="grip", showHold=mode==="shoulder" || mode==="elbow";
  $("ai-public-fields").hidden=!(showGrip || showHold);
  $("ai-nhanes-fields").hidden=!showGrip;
  $("fatigue-fields").hidden=mode!=="elbow";
  form.elements.fatigue_confirmed.disabled=mode!=="elbow";
  form.elements.fatigue_confirmed.checked=false;
  $("ai-swifties-fields").hidden=!showHold;
  for(const key of ["public_age","public_sex","public_grip_kg"])form.elements[key].disabled=!showGrip;
  for(const key of ["public_task","public_hold_s"])form.elements[key].disabled=!showHold;
  $("ai-shoulder-options").hidden=$("ai-shoulder-options").disabled=mode!=="shoulder";
  $("ai-elbow-options").hidden=$("ai-elbow-options").disabled=mode!=="elbow";
  form.elements.public_task.value="";
  optionControls.get(form.elements.public_task)?.();
  form.elements.public_confirmed.checked=false;
}
$("ai-form").elements.region.onchange=paintPublicFields;
$("ai-form").elements.side.onchange=()=>{$("ai-form").elements.public_confirmed.checked=false;};

function requestAI(action) {
  const payload=Object.fromEntries(new FormData($("ai-form")));
  payload.id=resultRecord.summary.id;
  payload.confirmed=payload.confirmed==="on";
  payload.public_confirmed=payload.public_confirmed==="on";
  payload.fatigue_confirmed=payload.fatigue_confirmed==="on";
  payload.use_model=payload.use_model==="on";
  for(const key of ["force","public_hold_s","public_grip_kg","public_age"]) {
    payload[key]=payload[key] ? Number(payload[key]) : null;
  }
  return api("/api/ai/"+action,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
}

$("ai-baseline").onclick=run(async()=>{
  const form=$("ai-form");
  if(!form.elements.region.value || !form.elements.side.value) {
    flash("Chọn bài và bên tham chiếu.");return;
  }
  if(!form.reportValidity())return;
  await requestAI("baseline");
  $("ai-feedback").textContent="Đã lưu phiên mốc trên laptop. Lần sau chọn lại cùng mã, bên đo và thiết lập.";
});
$("ai-track").onclick=run(async()=>{
  const form=$("ai-form");
  if(!form.elements.region.value || !form.elements.side.value) {
    flash("Chọn bài và bên tham chiếu.");return;
  }
  if(!form.reportValidity())return;
  const result=await (await requestAI("track")).json();
  $("ai-feedback").textContent="Đã lưu vào theo dõi · "+result.sessions+" phiên.";
});
$("ai-form").oninput=()=>{$("ai-report").hidden=true;};
$("ai-form").noValidate=true;
$("ai-form").onsubmit=run(async()=>{
  const form=$("ai-form");
  if(!form.elements.region.value || !form.elements.side.value)throw new Error("Chọn bài và bên tham chiếu.");
  if(aiPending)return;
  const current=resultRecord;
  aiPending=true;
  $("ai-generate").disabled=true;
  $("ai-report").hidden=true;
  $("ai-feedback").textContent="Đang tạo phiếu trên laptop…";
  try {
    const report=await (await requestAI("report")).json();
    if(current!==resultRecord)return;
    const heading=document.createElement("h2");
    heading.textContent=report.title;
    const sections=report.sections.map(section=>{
      const block=document.createElement("section");
      const label=document.createElement("strong"), text=document.createElement("p");
      label.textContent=section.label;
      text.textContent=section.text;
      block.append(label,text);
      if(section.url && section.source) {
        const source=document.createElement("a");
        source.href=section.url;
        source.target="_blank";
        source.rel="noopener";
        source.textContent=section.source;
        block.append(source);
      }
      return block;
    });
    $("ai-report").replaceChildren(heading,...sections);
    $("ai-report").hidden=false;
    $("ai-feedback").textContent="";
  } catch(error) {
    if(current===resultRecord)$("ai-feedback").textContent=error.message;
  } finally {
    aiPending=false;
    $("ai-generate").disabled=false;
  }
});

let swifties;
const swiftiesNumber=new Intl.NumberFormat("vi-VN",{maximumFractionDigits:1});
function chooseSwiftiesTask() {
  const task=$("swifties-task").value;
  const reference=swifties[task];
  $("swifties-value").textContent="";
  $("swifties-match").checked=false;
  $("swifties-wave").hidden=!reference.sample;
  const joint=task.includes("Sh") ? "Vai" : "Khuỷu";
  $("swifties-protocol").textContent=task.startsWith("St")
    ? joint+" giữ ở 90°, lòng bàn tay ngửa. MVC là mức lực co tối đa tự nguyện đã đo."
    : joint+" gập/duỗi 0–90° theo nhịp 50 nhịp/phút, luân phiên hai đầu biên độ.";
}
$("swifties-panel").ontoggle=run(async()=>{
  if (!$("swifties-panel").open || swifties) return;
  swifties=await (await api("/api/swifties")).json();
  $("swifties-task").replaceChildren(...Object.entries(swifties).map(([key,value])=>new Option(value.label,key)));
  $("swifties-compare").disabled=false;
  chooseSwiftiesTask();
});
$("swifties-task").onchange=chooseSwiftiesTask;
$("swifties-time").oninput=()=>{$("swifties-value").textContent="";};
$("swifties-form").onsubmit=run(()=>{
  const values=swifties[$("swifties-task").value].seconds;
  const t=$("swifties-time").valueAsNumber;
  const median=(values[(values.length-1)>>1]+values[values.length>>1])/2;
  const count=values.filter(seconds=>seconds <= t).length;
  const fmt=swiftiesNumber.format;
  $("swifties-value").textContent=
    "Kết quả "+fmt(t)+" s · Trung vị SWIFTIES "+fmt(median)+" s · Khoảng quan sát "+fmt(values[0])+
    "–"+fmt(values.at(-1))+" s. Trong bộ này, "+count+"/"+values.length+" người đạt thời gian bằng hoặc ngắn hơn.";
});
$("swifties-wave").onclick=run(async()=>{
  const res=await api("/api/swifties/"+encodeURIComponent($("swifties-task").value));
  mountReplay(dataset(await res.json()));
});
$("result-replay").onclick=()=>{if(resultRecord)mountReplay(resultRecord);};
async function download(id,online){
  const file=await (await api("/api/download/"+id+(online?"?online=1":""))).blob();
  saveFile(file,"EMG-"+id+".zip");
}
$("result-download").onclick=run(()=>download(resultRecord.summary.id,resultOnline));

function paintAuth() {
  $("cloud-open").textContent=signedIn?"Tài khoản":"Đăng nhập";
  $("cloud-state").textContent=signedIn?"Đã kết nối Supabase":"";
  $("retry-sync").hidden=!signedIn;
  $("cloud-fields").hidden=$("login").hidden=signedIn;
  $("logout").hidden=!signedIn;
}

async function refresh(online, offset=0) {
  if(!control)return;
  const records=await (await api("/api/sessions"+(online?"?online=1&offset="+offset:""))).json();
  signedIn=records.signed_in;
  if(online || !signedIn) {
    cachedOnline=offset && signedIn
      ? [...new Map([...cachedOnline,...records.online].map(record=>[record.id,record])).values()]
      : records.online;
    onlineNext=records.online_next;
    $("history-more").hidden=onlineNext==null;
  }
  paintAuth();
  const sessions=[...records.local,...cachedOnline.filter(r=>!records.local.some(l=>l.id===r.id))];
  const opened=resultRecord;
  if(opened?.summary?.report?.profile && !opened.progress_committed && !opened.progressLoading &&
      records.local.some(item=>item.id===opened.summary.id && item.sync.state==="committed")) {
    opened.progressLoading=true;
    try {
      const latest=await getRecord(opened.summary.id,false);
      if(resultRecord===opened) {
        opened.progress_committed=latest.progress_committed;
        opened.progress_report=latest.progress_report;
        paintProgress($("study-progress"),opened.summary.report,opened.progress_report,opened.progress_committed);
      }
    } finally {
      opened.progressLoading=false;
    }
  }
  const signature=JSON.stringify(sessions);
  if(signature===refresh.rendered)return;
  const fragment=document.createDocumentFragment();
  for(const item of sessions) {
    const tr=document.createElement("tr");
    const remote=!item.sync;
    const sync=item.sync;
    const duration=Number.isFinite(item.duration) ? item.duration.toFixed(2)+" s" : "—";
    const label={committed:"Đã lưu online", pending:signedIn?"Chờ tải":"Chờ đăng nhập",
      uploading:"Đang tải/kiểm tra "+sync?.done+"/6", retry:"Chờ gửi lại"};
    for(const value of [new Date(item.created_at).toLocaleString("vi-VN"),
      names[item.source]||item.source,duration,item.quality==="valid"?"Đạt":item.status==="completed" || item.partial ? "Có cảnh báo" : "Chưa hoàn tất",
      remote?"Đã lưu online":label[sync.state]||sync.state])tr.insertCell().textContent=value;
    if(sync?.error)tr.cells[4].title=sync.error;
    const action=tr.insertCell(), open=document.createElement("button");
    open.textContent="Mở kết quả";open.onclick=run(()=>showResult(item.id,remote));action.append(open);
    fragment.append(tr);
  }
  if(!fragment.childNodes.length) {
    const tr=document.createElement("tr");const td=tr.insertCell();td.colSpan=6;td.textContent="Chưa có phiên đo.";fragment.append(tr);
  }
  $("session-rows").replaceChildren(fragment);
  refresh.rendered=signature;
}
$("refresh-list").onclick=run(()=>refresh(true));
$("history-more").onclick=run(async()=>{
  $("history-more").disabled=true;
  try {if(onlineNext!=null)await refresh(true,onlineNext);}
  finally {$("history-more").disabled=false;}
});
$("retry-sync").onclick=run(async()=>{await command("retry");await refresh(false);});
$("cloud-open").onclick=()=>{$("login-status").textContent="";$("cloud-dialog").showModal();};
$("cloud-close").onclick=()=>$("cloud-dialog").close();
$("cloud-form").onsubmit=async event=>{
  event.preventDefault();
  const form=$("cloud-form"), payload=Object.fromEntries(new FormData(form));
  $("login").disabled=true;
  $("login-status").textContent="Đang đăng nhập…";
  try {
    await command("login",payload);
    $("cloud-dialog").close();
    await refresh(true);
  } catch(error) { $("login-status").textContent=error.message;flash(error.message); }
  finally {form.reset();$("login").disabled=false;}
};
$("logout").onclick=run(async()=>{await command("logout");$("cloud-dialog").close();await refresh(false);});
setInterval(()=>{if(tab==="results" && control)refresh(false).catch(()=>{});},2000);

function animate(time) {
  requestAnimationFrame(animate);
  const delta=Math.min(.2,(time-(frameAt ?? time))/1000);
  frameAt=time;
  const latest=live.raw.at(-1)?.[0] ?? 0, end=live.dsp.at(-1)?.[0] ?? latest;
  if (!held && scope.live.data!==live)scope.live.resetData(live);
  if (scope.guide.data!==live)scope.guide.resetData(live);
  if(guide.open) {
    scope.guide.setRange(Math.max(0,end-5),Math.max(5,end));
    scope.guide.draw();
  } else if(tab==="live") {
    if(!held) {
      scope.live.bounds=[live.raw[0]?.[0] ?? 0,Math.max(.04,latest)];
      scope.live.setRange(Math.max(0,latest-span),Math.max(span,latest));
      if(latest<span && latest!==animate.latest)scope.live.dirty=true;
    }
    scope.live.draw();
  } else if(tab==="replay" && replay) {
    if(playing) {
      head=Math.min(replay.last,head+delta*Number($("speed").value));
      if(head>=replay.last){playing=false;$("play").textContent="Phát";}
      updatePlayhead();
    }
    scope.replay.draw();
  } else if(tab==="results") scope.result.draw();
  animate.latest=latest;
}

if(companion)showPair(true);
else subscribe();
requestAnimationFrame(animate);
