import "./base.css";
import "./portal.css";
import "../emg_pi_laptop/emgweb/static/progress.css";
import {measurementConclusion, paintProgress} from "../emg_pi_laptop/emgweb/static/progress.js";
import {zipSync} from "fflate";
import {cloud,listRecords,openRecord,exportFiles,HISTORY_PAGE_SIZE} from "./records";
import {Scope} from "./scope";
import {monitorRemote,stopRemote,releaseRemote,drawRemote} from "./remote";

const $ = id=>document.getElementById(id);
const scope = new Scope($("scope"),$("scope-status"),["voltage","filtered","rectified","rms"]);
const sources = {ads1015:"ADS1015",ads1115:"ADS1115",simulated:"Mô phỏng"};
const format=new Intl.NumberFormat("vi-VN",{maximumFractionDigits:2});
const signed=new Intl.NumberFormat("vi-VN",{maximumFractionDigits:2,signDisplay:"exceptZero"});
const num=(value,unit)=>Number.isFinite(value) ? format.format(value)+" "+unit : "—";
let owner=null, current=null, pending=null, playing=false, head=0, previousTime=0;
let archiveRows=[], archiveOffset=0;

function notice(message="") {
  $("notice").textContent=message;
  $("notice").hidden=!message;
}

function page(id) {
  for(const screen of ["login-panel","archive","record"])$(screen).hidden=screen!==id;
  $("logout").hidden=!owner;
  window.scrollTo(0,0);
}

function resetPlay() {
  playing=false;
  $("play").textContent="Phát";
}

function clearRecord() {
  resetPlay();
  current=null;
  scope.resetData({raw:[],dsp:[],phases:[],first:0,bias:2.5});
  for(const target of ["metrics","rounds","issues","phases"])$(target).replaceChildren();
  for(const target of ["session-headline","measure-context","position"])$(target).textContent="";
}

function signedOut() {
  pending?.abort();
  stopRemote();
  owner=null;
  clearRecord();
  $("records").replaceChildren();
  archiveRows=[];
  archiveOffset=0;
  $("history-more").hidden=true;
  page("login-panel");
}

function tableRow(values) {
  const row=document.createElement("tr");
  for(const value of values)row.insertCell().textContent=value;
  return row;
}

function phaseName(phase) {
  if(phase.kind==="active")return "Gồng "+phase.round;
  if(phase.kind==="prepare")return "Chuẩn bị";
  return phase.discard_reason ? "Nghỉ (bỏ)" : "Nghỉ";
}

function selectRecord(record) {
  current=record;
  resetPlay();
  const s=record.summary, context=record.meta.context || {};
  const good=s.quality==="valid", metrics=s.metrics || {}, rounds=metrics.rounds || [];
  paintProgress($("study-progress"),s.report,record.progress_report,true);
  const {activation, reference}=s.signal_assessment || {};
  $("session-headline").className=(activation?.warning ?? !good) ? "warn" : "good";
  $("session-headline").textContent=measurementConclusion(s,context) || activation?.label || s.assessment || "Tín hiệu đạt.";
  $("session-activation").hidden=!activation?.text;
  $("session-activation").textContent=activation?.text || "";
  const fatigue=$("session-reference");
  fatigue.replaceChildren();
  fatigue.hidden=!reference?.text;
  if(reference?.text) {
    const link=document.createElement("a");
    link.href="https://doi.org/10.17632/5mhj643jtf.1";
    link.target="_blank";
    link.rel="noopener noreferrer";
    link.textContent="BMFD";
    fatigue.append(reference.text+" ",link);
  }
  const adc=$("adc-finding");
  adc.hidden=!(record.raw.length && ["ads1015","ads1115"].includes(s.source));
  adc.textContent="";
  if(!adc.hidden) {
    let low=Infinity, high=-Infinity;
    for (const row of record.raw) {
      low=Math.min(low,row[2]);
      high=Math.max(high,row[2]);
    }
    const span=record.raw.at(-1)[0]-record.raw[0][0];
    const rate=span>0 ? " · "+num((record.raw.length-1)/span,"mẫu/s") : "";
    adc.textContent="ADC · "+num(low,"V")+" đến "+num(high,"V")+rate;
  }
  $("measure-context").textContent=[sources[s.source] || s.source,context.task,context.muscle,context.posture,
    record.meta.dsp?.notch_hz ? "Notch "+record.meta.dsp.notch_hz+" Hz" : ""].filter(Boolean).join(" · ");
  $("issues").replaceChildren(...(s.issues || []).map(issue=>{
    const item=document.createElement("li");item.textContent=issue;return item;
  }));
  $("issues").hidden=!$("issues").children.length;
  const findings=[
    ["RMS nghỉ",num(metrics.rest_mv,"mV")],
    ["RMS gồng",num(metrics.active_mv,"mV")],
    ["Tỷ lệ gồng/nghỉ",num(metrics.ratio,"lần")],
    ["Lượt vượt ngưỡng",Number.isFinite(metrics.responses) ? metrics.responses+"/"+rounds.length : "—"],
  ];
  $("metrics").replaceChildren(...findings.map(([label,value])=>{
    const cell=document.createElement("div"), title=document.createElement("small"), number=document.createElement("strong");
    title.textContent=label;number.textContent=value;cell.append(title,number);return cell;
  }));
  $("rounds").replaceChildren(...rounds.map(round=>{
    const threshold=round.threshold_mv ?? metrics.threshold_mv;
    const difference=round.peak_mv-threshold;
    return tableRow([round.round,num(round.peak_mv,"mV"),num(threshold,"mV"),
      Number.isFinite(difference) ? signed.format(difference)+" mV" : "—",num(round.hold_s,"s")]);
  }));
  $("round-table").hidden=!rounds.length;
  record.thresholds=rounds.flatMap(round=>{
    const phase=record.phases.find(p=>p.kind==="active" && p.round===round.round);
    const threshold=round.threshold_mv ?? metrics.threshold_mv;
    return phase && [round.peak_mv,threshold,round.peak_t].every(Number.isFinite)
      ? [{...round,threshold_mv:threshold,start:phase.start,end:phase.end}] : [];
  });
  $("phases").replaceChildren(...record.phases.filter(p=>p.end>p.start).map(phase=>{
    const button=document.createElement("button");
    button.type="button";
    button.textContent=phaseName(phase);
    button.onclick=()=>{
      resetPlay();
      scope.setRange(phase.start,phase.end);
      seek(phase.start);
    };
    return button;
  }));
  scope.resetData(record);
  scope.bounds=[record.first,Math.max(record.first+.04,record.last)];
  scope.setRange(...scope.bounds);
  $("timeline").max=String(record.last-record.first);
  $("timeline").disabled=record.last<=record.first;
  $("play").disabled=record.last<=record.first;
  seek(record.first);
  page("record");
}

function seek(time) {
  head=Math.max(current.first,Math.min(current.last,time));
  scope.data.head=head;
  scope.dirty=true;
  $("timeline").value=String(head-current.first);
  $("position").textContent=num(head-current.first,"s")+" / "+num(current.last-current.first,"s");
}

async function runRequest(action) {
  pending?.abort();
  const request=new AbortController();
  pending=request;
  notice();
  try {
    await action(request.signal);
  } catch(error) {
    if(!request.signal.aborted)notice(error.message || "Không kết nối được Supabase.");
  } finally {
    if(pending===request)pending=null;
  }
}

async function refresh(append=false) {
  await runRequest(async signal=>{
    const expectedOwner=owner;
    const batch=await listRecords(expectedOwner,signal,{offset:append?archiveOffset:0});
    if(signal.aborted || owner!==expectedOwner)return;
    archiveOffset=(append?archiveOffset:0)+batch.length;
    archiveRows=append ? [...new Map([...archiveRows,...batch].map(item=>[item.id,item])).values()] : batch;
    $("history-more").hidden=batch.length<HISTORY_PAGE_SIZE;
    const rows=archiveRows.map(item=>{
      const s=item.summary;
      const row=tableRow([new Date(s.created_at).toLocaleString("vi-VN"),sources[s.source] || s.source,
        num(s.duration,"s"),s.quality==="valid" ? "Đạt" : "Cần xem lại"]);
      const button=document.createElement("button");
      button.type="button";button.textContent="Mở kết quả";
      button.onclick=()=>runRequest(async innerSignal=>{
        const record=await openRecord(expectedOwner,item,innerSignal);
        if(!innerSignal.aborted && owner===expectedOwner)selectRecord(record);
      });
      row.insertCell().append(button);
      return row;
    });
    if(!rows.length) {
      const row=tableRow(["Chưa có phiên đã đồng bộ."]);
      row.cells[0].colSpan=5;
      rows.push(row);
    }
    $("records").replaceChildren(...rows);
  });
}

function signedIn(user) {
  if(owner===user.id)return;
  owner=user.id;
  page("archive");
  refresh();
  monitorRemote(owner,recording=>runRequest(async signal=>{
    const expected=owner;
    const rows=await listRecords(expected,signal,{id:recording});
    const selected=rows.find(row=>row.id===recording);
    if(!selected)throw new Error("Đã lưu phiên. Bấm Làm mới để mở kết quả.");
    const record=await openRecord(expected,selected,signal);
    if(!signal.aborted && owner===expected)selectRecord(record);
  }));
}

$("login").onsubmit=async event=>{
  event.preventDefault();
  const form=event.currentTarget;
  const submit=form.querySelector("button");
  submit.disabled=true;
  notice();
  try {
    const {data,error}=await cloud.auth.signInWithPassword({
      email:form.elements.email.value.trim(), password:form.elements.password.value,
    });
    if(error)throw error;
    signedIn(data.user);
  } catch(error) {
    notice(error.message || "Đăng nhập Supabase thất bại.");
  } finally {
    form.elements.password.value="";
    submit.disabled=false;
  }
};

$("signup").onclick=async()=>{
  const form=$("login");
  if(!form.reportValidity())return;
  if(form.elements.password.value.length<8) {
    notice("Dùng mật khẩu từ 8 ký tự.");
    return;
  }
  const button=$("signup");
  button.disabled=true;
  notice();
  try {
    const {data,error}=await cloud.auth.signUp({
      email:form.elements.email.value.trim(),password:form.elements.password.value,
      options:{emailRedirectTo:new URL(import.meta.env.BASE_URL,location.origin).href},
    });
    if(error)throw error;
    if(data.session) signedIn(data.user);
    else notice("Mở email xác nhận tài khoản rồi quay lại EMG để đăng nhập.");
  } catch(error) {
    if(/error sending confirmation email/i.test(error.message || "")) {
      notice("Máy chủ chưa gửi được email xác nhận. Quản trị viên có thể xem lỗi gửi trong Supabase Auth Logs.");
    } else if(error.status===429) {
      notice("Đã chạm giới hạn gửi email. Chờ trước khi thử lại.");
    } else {
      notice(error.message || "Tạo tài khoản thất bại.");
    }
  } finally {
    form.elements.password.value="";
    button.disabled=false;
  }
};

$("logout").onclick=async()=>{
  const submit=$("login").querySelector("button");
  submit.disabled=true;
  await releaseRemote().catch(()=>{});
  signedOut();
  notice();
  try {
    const {error}=await cloud.auth.signOut({scope:"local"});
    if(error)notice(error.message);
  } finally {
    submit.disabled=false;
  }
};

cloud.auth.onAuthStateChange((event,session)=>{
  if(event==="SIGNED_OUT")signedOut();
  if((event==="SIGNED_IN" || event==="INITIAL_SESSION") && session?.user)
    setTimeout(()=>signedIn(session.user),0);
});
$("refresh").onclick=()=>refresh();
$("history-more").onclick=async()=>{
  $("history-more").disabled=true;
  try {await refresh(true);}
  finally {$("history-more").disabled=false;}
};
$("back").onclick=()=>{
  clearRecord();
  page("archive");
  refresh();
};
$("play").onclick=()=>{
  if(playing) {resetPlay();return;}
  if(head>=current.last)seek(current.first);
  playing=true;
  previousTime=performance.now();
  $("play").textContent="Tạm dừng";
};
$("timeline").oninput=()=>{
  resetPlay();
  seek(current.first+Number($("timeline").value));
};
$("zoom-in").onclick=()=>scope.zoom(.8);
$("zoom-out").onclick=()=>scope.zoom(1.25);
$("whole").onclick=()=>scope.setRange(...scope.bounds);
$("cursors").onclick=()=>{
  scope.cursor=!scope.cursor;
  $("cursors").setAttribute("aria-pressed",String(scope.cursor));
};
$("download").onclick=async()=>{
  try {
    const data=zipSync(await exportFiles(current),{level:0});
    const url=URL.createObjectURL(new Blob([data],{type:"application/zip"}));
    const link=document.createElement("a");
    link.href=url;
    link.download="EMG-"+current.id+".zip";
    link.click();
    setTimeout(()=>URL.revokeObjectURL(url),30000);
  } catch(error) {
    notice(error.message);
  }
};
scope.onInspect=resetPlay;

function animate(time) {
  if(playing && current) {
    seek(head+Math.min(.2,(time-previousTime)/1000));
    previousTime=time;
    if(head>=current.last)resetPlay();
    const span=scope.range[1]-scope.range[0];
    if(head>scope.range[1])scope.pan(head-scope.range[0]-Math.min(span*.2,1));
  }
  scope.draw();
  drawRemote(time);
  requestAnimationFrame(animate);
}
requestAnimationFrame(animate);
