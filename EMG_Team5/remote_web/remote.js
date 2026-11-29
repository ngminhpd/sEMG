import {cloud} from "./records";
import {Scope,lower} from "./scope";
import {mountGripFields,gripOptions} from "../emg_pi_laptop/emgweb/static/progress.js";

const $=id=>document.getElementById(id);
const statusLabel=$("station-status");
const waveforms=["voltage","filtered","rectified","rms"];
const live=new Scope($("remote-charts"),$("remote-cursor-readout"),waveforms);
const guide=new Scope($("remote-guide-scope"),null,waveforms);
const form=$("remote-options");
const dialog=$("remote-guide");
const labels={rest:"NGHỈ",active:"GỒNG",prepare:"CHUẨN BỊ"};
const PAINT_INTERVAL_MS=1000/30;
const PREVIEW_BUFFER_S=.15;
const MAX_PREVIEW_LAG_S=.32;
let owner, lease, watched, channel, timer, pollStatus, lastRenewal, sending=false, device, pending=false;
let data, held=false, subscribed=false, sourceRequested=false, lastSampleAt=null;
let latestSample=null, previewTime=null, nextPaintAt=null, previousPaintAt=null;

function status(message="") {
  $("station-notice").textContent=message;
  $("station-notice").hidden=!message;
  $("remote-guide-notice").textContent=message;
}

async function rpc(name,args) {
  const {data,error}=await cloud.rpc("emg_remote_"+name,args).abortSignal(AbortSignal.timeout(8000));
  if(error)throw new Error(error.message);
  return data;
}

function controls() {
  const guideActive=Boolean(device?.guided);
  const blocked=!lease || pending || sending;
  const source=device?.source || {};
  const stale=lastSampleAt!==null && performance.now()-lastSampleAt>2500;
  const sourceText=source.error || (!subscribed ? "Đang mở luồng trực tiếp…"
    : stale && source.connected ? "Luồng trực tiếp đang chờ mẫu mới…"
    : source.status==="running" && lastSampleAt!==null
      ? "Đang thu"+(source.raw_rate ? " · "+Number(source.raw_rate).toFixed(0)+" mẫu/s" : "")
    : source.status==="warming" ? "Đang ổn định bộ lọc…"
    : sourceRequested ? "Đang chờ mẫu đầu từ trạm…"
    : "Chọn nguồn rồi bấm Kết nối nguồn.");
  if($("remote-source").textContent!==sourceText)$("remote-source").textContent=sourceText;
  $("remote-connect").disabled=blocked || !subscribed || guideActive || Boolean(device?.saving);
  $("remote-start").disabled=blocked || guideActive || Boolean(device?.saving) ||
    !(subscribed && source.connected && source.status==="running" && lastSampleAt!==null && !stale);
  $("remote-pause").disabled=$("remote-stop").disabled=blocked;
  $("release").disabled=sending;
  $("remote-live").disabled=$("remote-hold").disabled=$("remote-cursors").disabled=lastSampleAt===null;
  $("remote-live").setAttribute("aria-pressed",String(!held));
  $("remote-hold").setAttribute("aria-pressed",String(held));
  $("remote-cursors").setAttribute("aria-pressed",String(live.cursor));
}

function reset() {
  data={raw:[],dsp:[],phases:[],first:null,bias:2.5,rawGap:.025,dspGap:.035,rawPreview:true};
  held=false;
  lastSampleAt=null;
  latestSample=previewTime=nextPaintAt=previousPaintAt=null;
  live.cursor=false;
  live.resetData(data);
  guide.resetData(data);
  live.setRange(0,15);
  guide.setRange(0,5);
  device=null;
}

function follow(plot, span, end) {
  if(end===null || plot.visibleThrough===end)return;
  const first=Math.min(data.raw[0]?.[0] ?? Infinity,data.dsp[0]?.[0] ?? Infinity);
  const right=Math.max(data.first+span,end);
  plot.bounds=[first,right];
  plot.setRange(right-span,right);
  plot.visibleThrough=end;
  plot.dirty=true;
}

function hold() {
  if(held || live.visibleThrough===null)return;
  held=true;
  const stamp=live.visibleThrough+1e-8;
  live.resetData({...data,raw:data.raw.slice(0,lower(data.raw,stamp)),dsp:data.dsp.slice(0,lower(data.dsp,stamp))});
  controls();
}

live.onInspect=hold;
$("remote-hold").onclick=hold;
$("remote-live").onclick=()=>{
  if(!held)return;
  held=false;
  live.cursor=false;
  live.resetData(data);
  previousPaintAt=nextPaintAt=null;
  previewTime=Math.max(data.first,latestSample-PREVIEW_BUFFER_S);
  controls();
};
$("remote-cursors").onclick=()=>{
  hold();
  live.cursor=!live.cursor;
  live.marks=[];
  live.status.textContent=live.cursor ? "Bấm hai điểm trên cùng một sóng, rồi kéo A hoặc B để chỉnh." : "";
  live.dirty=true;
  controls();
};

export function drawRemote(now) {
  if(!lease || $("archive").hidden)return;
  const plot=dialog.open ? guide : live;
  if(latestSample===null || (plot===live && held)) {
    plot.draw();
    return;
  }
  nextPaintAt ??= now;
  if(now<nextPaintAt)return;
  nextPaintAt+=PAINT_INTERVAL_MS*(Math.floor((now-nextPaintAt)/PAINT_INTERVAL_MS)+1);
  const elapsed=previousPaintAt===null ? 0 : (now-previousPaintAt)/1000;
  previousPaintAt=now;
  // Scroll through received samples at their recorded pace. Pause at the latest sample during a delay.
  previewTime=Math.min(latestSample,Math.max(latestSample-MAX_PREVIEW_LAG_S,previewTime+elapsed));
  follow(plot,plot===guide ? 5 : 15,previewTime);
  plot.draw();
}

function handleFrame(packet) {
  if(!packet || !packet.state)return;
  if(["raw","dsp"].some(key=>packet[key]?.at(-1)?.[0]<(data[key].at(-1)?.[0] ?? -Infinity)-1))reset();
  let advanced=false;
  for(const key of ["raw","dsp"]) {
    let cursor=data[key].at(-1)?.[0] ?? -Infinity;
    for(const row of packet[key] || []) {
      if(row[0]<=cursor)continue;
      cursor=row[0];
      data[key].push(row);
      advanced=true;
    }
    const excess=data[key].length-18000;
    if(excess>0)data[key].splice(0,excess);
  }
  if(advanced) {
    lastSampleAt=performance.now();
    latestSample=Math.max(data.raw.at(-1)?.[0] ?? -Infinity,data.dsp.at(-1)?.[0] ?? -Infinity);
    data.first ??= Math.min(data.raw[0]?.[0] ?? Infinity,data.dsp[0]?.[0] ?? Infinity);
    previewTime ??= Math.max(data.first,latestSample-PREVIEW_BUFFER_S);
  }
  device=packet.state;
  if(device.error)status(device.error);
  const stage=device.guided;
  if(stage) {
    if(!dialog.open)dialog.showModal();
    $("remote-round").textContent=stage.round ? "Lượt "+stage.round+"/"+stage.rounds : "Lấy mức nghỉ";
    $("remote-stage").textContent=stage.paused ? "TẠM DỪNG" : labels[stage.stage] || stage.stage;
    $("remote-time").textContent=String(Math.ceil(stage.left)).padStart(2,"0");
    $("remote-pause").textContent=stage.paused ? "Tiếp tục" : "Tạm dừng";
  } else if(dialog.open)dialog.close();
  controls();
}

function unsubscribe() {
  if(channel)cloud.removeChannel(channel);
  channel=null;
  lease=null;
  subscribed=false;
  sourceRequested=false;
  form.hidden=true;
  $("release").hidden=true;
  $("remote-charts").hidden=true;
  $("remote-plot-tools").hidden=true;
  if(dialog.open)dialog.close();
  reset();
  controls();
}

function subscribe(id) {
  if(lease===id)return;
  unsubscribe();
  lease=watched=id;
  lastRenewal=0;
  pending=false;
  form.hidden=false;
  $("release").hidden=false;
  $("remote-charts").hidden=false;
  $("remote-plot-tools").hidden=false;
  const joined=cloud.channel("emg-remote:"+id,{config:{private:true}});
  channel=joined;
  joined.on("broadcast",{event:"frame"}, packet=>{
    if(channel===joined)handleFrame(packet.payload);
  }).subscribe(result=>{
    if(channel!==joined)return;
    subscribed=result==="SUBSCRIBED";
    if(result==="CHANNEL_ERROR" || result==="TIMED_OUT")
      status("Chưa mở được sóng trực tiếp. Kiểm tra cấu hình Supabase Realtime.");
    controls();
  });
  controls();
}

async function send(action,options={}) {
  if(!lease || sending || pending)return;
  const activeLease=lease;
  sending=true;
  status();
  if(action==="connect") {
    reset();
    sourceRequested=true;
  }
  controls();
  try {
    await rpc("command",{lease:activeLease,action,options});
    if(lease===activeLease)pending=true;
  } catch(error) {
    if(lease===activeLease) {
      if(action==="connect")sourceRequested=false;
      status(error.message);
    }
  } finally {
    sending=false;
    if(lease===activeLease && timer!=null) {
      clearTimeout(timer);
      timer=setTimeout(pollStatus,0);
    }
    controls();
  }
}

export function monitorRemote(user,onResult) {
  stopRemote();
  owner=user;
  async function poll() {
    if(owner!==user)return;
    timer=null;
    try {
      const result=await rpc("status",{station:"emg"});
      if(owner!==user)return;
      const current=result?.lease;
      const mine=current?.active && result?.online;
      if(mine) {
        subscribe(current.id);
        if(Date.now()-lastRenewal>7000) {
          lastRenewal=Date.now();
          const renewed=await rpc("keep",{lease:current.id});
          if(owner!==user)return;
          if(!renewed)unsubscribe();
        }
        pending=current.command_id!==current.acknowledged;
        if(current.error) {
          sourceRequested=false;
          status(current.error);
        }
      } else if(lease)unsubscribe();
      $("claim").disabled=!result?.online || Boolean(result.busy) || sending;
      statusLabel.textContent=!result?.online ? "Máy đo ngoại tuyến."
        : lease ? "Bạn đang giữ lượt đo."
        : result.busy ? "Máy đang có người đo."
        : "Máy đo sẵn sàng.";
      if(watched && current?.id===watched) {
        if(current.phase==="saving")status("Đã ghi xong. Trạm đang đồng bộ bản ghi.");
        if(current.phase==="closed" && current.error)status(current.error);
        if(current.phase==="complete" && current.recording_id) {
          watched=null;
          status("Đã lưu online.");
          await onResult(current.recording_id);
        }
      }
      controls();
    } catch(error) {
      if(owner===user)status("Không đọc được trạng thái trạm. "+error.message);
    } finally {
      if(owner===user)timer=setTimeout(poll,pending ? 350 : 1200);
    }
  }
  $("claim").onclick=async()=>{
    $("claim").disabled=true;
    status();
    try {
      const id=await rpc("claim",{station:"emg"});
      if(owner===user)subscribe(id);
    } catch(error) {
      status(error.message);
    }
  };
  $("release").onclick=async()=>{
    try {
      await rpc("release",{lease});
      unsubscribe();
      status("Đã gửi yêu cầu trả lượt.");
    } catch(error) { status(error.message); }
  };
  pollStatus=poll;
  poll();
}

export function stopRemote() {
  owner=null;
  watched=null;
  clearTimeout(timer);
  timer=null;
  pollStatus=null;
  unsubscribe();
  status();
}
export async function releaseRemote() {
  if(lease)await rpc("release",{lease});
}

$("remote-connect").onclick=()=>{
  const f=form.elements;
  send("connect",{mode:f.mode.value,notch:Number(f.notch.value)||null});
};
form.oninput=()=>{
  const f=form.elements;
  const eligible=f.mode.value!=="demo" && f.task.value==="Gập khuỷu" &&
    f.muscle.value==="Nhị đầu" && f.side.value && Number(f.active.value)>=10;
  $("remote-bmfd").hidden=!eligible;
  f.bmfd_confirmed.disabled=!eligible;
  if(!eligible)f.bmfd_confirmed.checked=false;
};
mountGripFields(form,"muscle","side");
form.onsubmit=event=>{
  event.preventDefault();
  const f=form.elements;
  send("start",{task:f.task.value,muscle:[f.muscle.value,f.side.value].filter(Boolean).join(" · "),
    posture:f.posture.value,rest:Number(f.rest.value),active:Number(f.active.value),rounds:Number(f.rounds.value),
    bmfd_confirmed:f.bmfd_confirmed.checked,...gripOptions(f)});
};
dialog.oncancel=event=>event.preventDefault();
$("remote-pause").onclick=()=>send("pause");
$("remote-stop").onclick=()=>send("stop");
