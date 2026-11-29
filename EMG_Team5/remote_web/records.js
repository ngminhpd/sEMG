import {createClient} from "@supabase/supabase-js";
import config from "./supabase.json";

const MAX_FILE_BYTES = 32 * 1024 * 1024;
const NAMES = ["metadata.json", "summary.json", "raw.csv.gz", "dsp.csv.gz", "events.jsonl"];
const HASH = /^[0-9a-f]{64}$/;

export const cloud = createClient(config.url, config.publishable_key, {
  auth: {persistSession:false, autoRefreshToken:true, detectSessionInUrl:true},
  global: {fetch:(input, options)=>fetch(input,{...options,cache:"no-store"})},
});

export const HISTORY_PAGE_SIZE = 100;

export async function listRecords(owner, signal, {id, offset=0}={}) {
  const query = cloud.from("emg_sessions")
    .select("id,summary,manifest_sha256")
    .eq("owner_id",owner).eq("commit_state","committed")
    .order("created_at",{ascending:false}).order("id",{ascending:false});
  const {data,error}=await (id ? query.eq("id",id).limit(1) : query.range(offset,offset+HISTORY_PAGE_SIZE-1)).abortSignal(signal);
  if(error)throw new Error(error.message);
  return data;
}

async function download(folder,name,signal) {
  const {data,error} = await cloud.storage.from("emg-recordings")
    .download(folder+"/"+name, {}, {signal,cache:"no-store"});
  if(error)throw new Error("Không đọc được "+name+". "+error.message);
  if(data.size>MAX_FILE_BYTES)throw new Error("Tệp vượt quá giới hạn "+name+".");
  return new Uint8Array(await data.arrayBuffer());
}

async function sha256(data) {
  const bytes = new Uint8Array(await crypto.subtle.digest("SHA-256",data));
  return Array.from(bytes,byte=>byte.toString(16).padStart(2,"0")).join("");
}

function json(bytes) {
  return JSON.parse(new TextDecoder().decode(bytes));
}

async function decompress(bytes) {
  const input = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip")).getReader();
  const output = new TextDecoder();
  let size=0, csv="";
  for (;;) {
    const {done,value}=await input.read();
    if(done)return csv+output.decode();
    size+=value.length;
    if(size>MAX_FILE_BYTES) {
      await input.cancel();
      throw new Error("Tệp tín hiệu vượt giới hạn mở trong trình duyệt.");
    }
    csv+=output.decode(value,{stream:true});
  }
}

function parseTrace(csv,columns,timeScale=1) {
  const lines=csv.trimEnd().split(/\r?\n/);
  const headers=lines.shift().split(",");
  const indices=columns.map(key=>headers.indexOf(key));
  if(indices.includes(-1))throw new Error("Thiếu cột dữ liệu tín hiệu.");
  let previous=-Infinity;
  return lines.map(line=>{
    const fields=line.split(",");
    const row=indices.map(index=>fields[index]?.trim() ? Number(fields[index]) : null);
    row[0]=row[0]===null ? NaN : row[0]/timeScale;
    if(row.some((v,i)=>(v===null ? columns[i]!=="raw_adc" : !Number.isFinite(v))) || row[0]<=previous)
      throw new Error("Dữ liệu mẫu hoặc thời gian tín hiệu không hợp lệ.");
    previous=row[0];
    return row;
  });
}

export async function openRecord(owner, row, signal) {
  // The database uses UUIDs; the acquisition archive uses the same ID without hyphens.
  const id=row.id.replaceAll("-","");
  if(!/^[0-9a-f]{32}$/.test(id) || !HASH.test(row.manifest_sha256))
    throw new Error("Mã bản ghi không hợp lệ.");
  const folder=owner+"/"+id;
  const manifestBytes=await download(folder,"manifest.json",signal);
  if(await sha256(manifestBytes)!==row.manifest_sha256)
    throw new Error("Kiểm tra SHA-256 của manifest thất bại.");
  const manifest=json(manifestBytes);
  if(manifest.format_version!==1 || manifest.id!==id ||
    !manifest.files || Object.keys(manifest.files).length!==NAMES.length)
    throw new Error("Manifest bản ghi không hợp lệ.");
  for(const name of NAMES) {
    const entry=manifest.files[name];
    if(!Number.isInteger(entry?.size) || entry.size<0 || entry.size>MAX_FILE_BYTES || !HASH.test(entry.sha256))
      throw new Error("Thông tin tệp không hợp lệ. "+name);
  }

  const files=Object.fromEntries(await Promise.all(NAMES.map(async name=>{
    const bytes=await download(folder,name,signal);
    const expected=manifest.files[name];
    if(bytes.length!==expected.size || await sha256(bytes)!==expected.sha256)
      throw new Error("Kiểm tra SHA-256 thất bại. "+name);
    return [name,bytes];
  })));
  files["manifest.json"]=manifestBytes;
  const meta=json(files["metadata.json"]), summary=json(files["summary.json"]);
  if(summary.id!==id || meta.measurement_id!==id)
    throw new Error("Mã phiên trong bản ghi không khớp.");
  const [rawText,dspText]=await Promise.all([decompress(files["raw.csv.gz"]),decompress(files["dsp.csv.gz"])]);
  const raw=parseTrace(rawText,["t_us","raw_adc","input_v","seq"],1e6);
  const dsp=parseTrace(dspText,["t_s","filtered_v","rms_v","segment","valid"]);
  const starts=[raw[0]?.[0],dsp[0]?.[0]].filter(Number.isFinite);
  const ends=[raw.at(-1)?.[0],dsp.at(-1)?.[0]].filter(Number.isFinite);
  const first=starts.length ? Math.min(...starts) : 0;
  const last=ends.length ? Math.max(...ends) : first;
  return {id, meta, summary, files, raw, dsp, first, last, phases:summary.phases || [],
    progress_report:row.summary?.progress_report || summary.progress_report,
    bias:meta.bias_v ?? 2.5, rawGap:Math.max(.012,4/(meta.timing?.mean_hz || 300)),
    dspGap:2.1/(meta.dsp?.fs_hz || 300)};
}

export async function exportFiles(record) {
  if(!record.progress_report)return record.files;
  const encoder=new TextEncoder();
  const manifest=json(record.files["manifest.json"]);
  const summary=encoder.encode(JSON.stringify({...record.summary,progress_report:record.progress_report}));
  manifest.files["summary.json"]={size:summary.length,sha256:await sha256(summary)};
  return {...record.files,"summary.json":summary,"manifest.json":encoder.encode(JSON.stringify(manifest))};
}
