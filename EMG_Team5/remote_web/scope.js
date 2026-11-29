export const signals = {
  voltage: {label: "Điện áp trước lọc", unit: "V", color: "#9bbce3", raw: true, col: 2, scale: 1},
  code: {label: "Mã ADC gốc", unit: "counts", color: "#aac795", raw: true, col: 1, scale: 1},
  bias: {label: "Trước lọc · trừ bias", unit: "mV", color: "#b2aad8", raw: true, col: 2, scale: 1000},
  filtered: {label: "EMG sau lọc", unit: "mV", color: "#79cad4", col: 1, scale: 1000},
  rectified: {label: "Chỉnh lưu", unit: "mV", color: "#c2a0db", col: 1, scale: 1000, magnitude: true},
  rms: {label: "Đường bao RMS · 100 ms", unit: "mV", color: "#dcb16a", col: 2, scale: 1000},
};

export function lower(rows, time) {
  let low = 0, high = rows.length;
  while (low < high) {
    const mid = (low + high) >> 1;
    if (rows[mid][0] < time) low = mid + 1;
    else high = mid;
  }
  return low;
}

function tickStep(span, div) {
  const n = span / div;
  const order = 10 ** Math.floor(Math.log10(n));
  return ([1, 2, 5, 10].find(v => v * order >= n) ?? 10) * order;
}

function tick(value, step) {
  return value.toFixed(Math.max(0, Math.min(8, Math.ceil(-Math.log10(step) - 1e-10))));
}


const MARK_COLORS = ["#86d9e5","#eac581"];
const PLOT_LEFT = 68, PLOT_RIGHT = 13;

export class Scope {
  constructor(container, status, fields = ["voltage", "filtered", "rms"]) {
    this.container = container;
    this.status = status;
    this.fields = new Map();
    this.auto = true;
    this.light = true;
    this.cursor = false;
    this.marks = [];
    this.fixed = new Map();
    this.data = {raw: [], dsp: [], bias: 2.5, phases: [], first: 0};
    this.range = [0, 15];
    this.bounds = [0, 30];
    this.visibleThrough = null;
    this.dirty = true;
    this.onInspect = null;
    this.observer = new ResizeObserver(() => { this.dirty = true; });
    this.observer.observe(container);
    this.setFields(fields);
  }

  setFields(names) {
    if (this.marks.some(mark=>!names.includes(mark.key))) {
      this.marks=[];
      if(this.status)this.status.textContent="";
    }
    for (const [key, canvas] of this.fields) {
      if (!names.includes(key)) { canvas.remove(); this.fields.delete(key); }
    }
    for (const key of names) {
      if (!this.fields.has(key)) {
        const cv = document.createElement("canvas");
        cv.tabIndex = 0;
        cv.setAttribute("aria-label", signals[key].label + " · " + signals[key].unit);
        this.bind(cv, key);
        this.fields.set(key, cv);
      }
      this.container.append(this.fields.get(key));
    }
    this.container.style.setProperty("--plots", names.length);
    this.dirty = true;
  }

  resetData(data) {
    this.data = data;
    this.visibleThrough = null;
    this.marks = [];
    if(this.status)this.status.textContent="";
    this.fixed.clear();
    this.dirty = true;
  }

  spec(key) {
    if (key==="voltage" && this.data.physical) {
      return {...signals.voltage,label:"EMG nguồn",unit:"mV",scale:1000,removeBias:true};
    }
    return signals[key];
  }

  value(row, key, spec = this.spec(key), allowSettling = false) {
    const value = row?.[spec.col];
    if (value == null || (!spec.raw && row[4] !== 1 && !allowSettling)) return null;
    const level = (value - (key === "bias" || spec.removeBias ? this.data.bias : 0)) * spec.scale;
    return spec.magnitude ? Math.abs(level) : level;
  }

  rows(key) {
    return signals[key].raw ? this.data.raw : this.data.dsp;
  }

  nearest(key, time) {
    const rows = this.rows(key);
    const i = lower(rows, time);
    const a = rows[i - 1], b = rows[i];
    const row = a && b ? (Math.abs(a[0] - time) < Math.abs(b[0] - time) ? a : b) : (a ?? b);
    const spec=this.spec(key);
    const distance=spec.raw ? (this.data.rawGap || .05) : (this.data.dspGap || .03);
    const value=this.value(row,key,spec);
    return value == null || Math.abs(row[0]-time)>distance ? null : {t: row[0], v: value, key};
  }

  describe() {
    if (!this.status || !this.marks.length) return;
    const [a, b] = this.marks, unit = this.spec(a.key).unit, origin = this.data.first ?? 0;
    let label = "A " + (a.t-origin).toFixed(3) + " s / " + a.v.toPrecision(5) + " " + unit;
    if (b) {
      label += "   ·   B " + (b.t-origin).toFixed(3) + " s / " + b.v.toPrecision(5) + " " + unit;
      label += "   ·   Δt " + ((b.t-a.t)*1000).toFixed(1) + " ms   ·   Δy " + (b.v-a.v).toPrecision(4) + " " + unit;
      const low = Math.min(a.t,b.t), high = Math.max(a.t,b.t);
      const dsp = this.data.dsp;
      let energy = 0, n = 0, valid = true;
      const i = lower(dsp,low), j = lower(dsp,high+1e-9);
      for (let k=i;k<j;k++) {
        if (dsp[k][4]!==1 || (k>i && dsp[k][3]!==dsp[k-1][3])) valid = false;
        energy += dsp[k][1]**2;
        n++;
      }
      if (n && valid) label += "   ·   RMS đoạn " + (1000*Math.sqrt(energy/n)).toPrecision(4) + " mV";
      else if (n) label += "   ·   RMS đoạn không hợp lệ";
    }
    this.status.textContent = label;
  }

  setRange(lo, hi) {
    if (this.range[0]===lo && this.range[1]===hi) return;
    this.range = [lo, hi];
    this.dirty = true;
  }

  pan(delta) {
    const width = this.range[1] - this.range[0];
    const low = Math.min(Math.max(this.bounds[0], this.range[0]+delta), Math.max(this.bounds[0],this.bounds[1]-width));
    this.setRange(low, low+width);
  }

  zoom(factor, at = .5) {
    const width = this.range[1] - this.range[0];
    const span = Math.min(Math.max(.04, width*factor), Math.max(.04,this.bounds[1]-this.bounds[0]));
    const low = Math.min(Math.max(this.bounds[0], this.range[0] + (width-span)*at), Math.max(this.bounds[0],this.bounds[1]-span));
    this.setRange(low,low+span);
  }

  bind(canvas, key) {
    let down = null;
    const plotWidth=()=>Math.max(1,canvas.clientWidth-PLOT_LEFT-PLOT_RIGHT);
    const fraction=e=>Math.max(0,Math.min(1,(e.clientX-canvas.getBoundingClientRect().left-canvas.clientLeft-PLOT_LEFT)/plotWidth()));
    const timeAt=e=>this.range[0]+(this.range[1]-this.range[0])*fraction(e);
    const markAt=e=>{
      const distance=8*(this.range[1]-this.range[0])/plotWidth();
      return this.marks.findIndex(m=>m.key===key && Math.abs(m.t-timeAt(e))<=distance);
    };
    const moveMark=(index, e)=>{
      const mark=this.nearest(key,timeAt(e));
      if(!mark)return;
      this.marks[index]=mark;
      this.describe();
      this.dirty=true;
    };
    canvas.addEventListener("pointerdown", e => {
      if (!this.onInspect || e.button !== 0) return;
      this.onInspect();
      const mark=this.cursor ? markAt(e) : -1;
      down={x:e.clientX, moved:false, mark, pointer:e.pointerId};
      canvas.setPointerCapture(e.pointerId);
    });
    canvas.addEventListener("pointermove", e => {
      if(!down) {
        canvas.style.cursor=this.cursor ? (markAt(e)>=0?"ew-resize":"crosshair") : "";
        return;
      }
      if(down.pointer!==e.pointerId || (!down.moved && Math.abs(e.clientX-down.x)<3))return;
      down.moved=true;
      if(down.mark>=0)moveMark(down.mark,e);
      else this.pan(-(e.clientX-down.x)*(this.range[1]-this.range[0])/plotWidth());
      down.x=e.clientX;
    });
    canvas.addEventListener("pointerup", e => {
      if (!down || down.pointer!==e.pointerId) return;
      if(this.cursor && !down.moved && down.mark<0) {
        const sample=this.nearest(key,timeAt(e));
        if(sample) {
          if(this.marks[0]?.key!==key)this.marks=[sample];
          else if(this.marks.length===1)this.marks.push(sample);
          else {
            const [a,b]=this.marks;
            this.marks[Math.abs(sample.t-a.t)<Math.abs(sample.t-b.t)?0:1]=sample;
          }
          this.describe();
          this.dirty=true;
        }
      }
      down=null;
    });
    canvas.addEventListener("pointercancel",()=>{down=null;});
    canvas.addEventListener("lostpointercapture",()=>{down=null;});
    canvas.addEventListener("wheel", e => {
      if (!this.onInspect) return;
      e.preventDefault();
      this.onInspect();
      const factor = e.deltaY>0 ? 1.25 : .8;
      if (e.shiftKey && this.fixed.has(key)) {
        let [low,high] = this.fixed.get(key);
        const center = (low+high)/2, radius = Math.max(1e-12, Math.min(1e9,(high-low)/2*factor));
        this.auto = false;
        this.fixed.set(key,[center-radius,center+radius]);
        this.dirty = true;
      } else this.zoom(factor,fraction(e));
    }, {passive:false});
    canvas.addEventListener("keydown", e => {
      if (!this.onInspect) return;
      if (["ArrowLeft","ArrowRight","+","-"].includes(e.key)) {
        e.preventDefault();
        this.onInspect();
        if (e.key==="+") this.zoom(.8);
        else if (e.key==="-") this.zoom(1.25);
        else this.pan((e.key==="ArrowLeft" ? -.15 : .15)*(this.range[1]-this.range[0]));
      }
    });
  }

  draw() {
    if (!this.dirty || !this.container.getClientRects().length) return;
    for (const [key, canvas] of this.fields) this.plot(key,canvas);
    this.dirty = false;
  }

  plot(key, canvas) {
    const width = canvas.clientWidth, height = canvas.clientHeight;
    if (width < 100 || height < 65) return;
    const dpr = Math.min(devicePixelRatio || 1,this.light ? 1 : 2);
    if (canvas.width!==Math.round(width*dpr) || canvas.height!==Math.round(height*dpr)) {
      canvas.width = Math.round(width*dpr); canvas.height = Math.round(height*dpr);
    }
    const g = canvas.getContext("2d");
    g.setTransform(dpr,0,0,dpr,0,0);
    g.clearRect(0,0,width,height);
    const l=PLOT_LEFT, r=width-PLOT_RIGHT, top=29, bottom=height-22, plotWidth=r-l, plotHeight=bottom-top;
    const [from,to] = this.range, span = to-from;
    const px = time => l+(time-from)/span*plotWidth;
    const spec=this.spec(key);
    const series = this.rows(key);
    const start = Math.max(0,lower(series,from)-1);
    const visibleEnd = this.visibleThrough === null ? series.length : lower(series,this.visibleThrough+1e-8);
    const end = Math.min(visibleEnd,lower(series,to)+1);
    const thresholds=key==="rms" ? (this.data.thresholds || []).filter(item=>item.end>=from && item.start<=to) : [];
    const positive=key==="rms" || key==="rectified";
    let low=Infinity, high=-Infinity;
    if (this.auto || !this.fixed.has(key)) {
      for (let i=start;i<end;i++) {
        const v=this.value(series[i],key,spec);
        if (v!=null) {low=Math.min(low,v); high=Math.max(high,v);}
      }
      if (!Number.isFinite(low)) [low,high] = key==="voltage" && !this.data.physical ? [2.49,2.51] : positive ? [0,1] : [-1,1];
      else {
        for(const item of thresholds)high=Math.max(high,item.threshold_mv,item.peak_mv);
        const pad=Math.max((high-low)*.085, key==="voltage" ? .00015 : key==="code" ? 1 : .02);
        low=positive ? 0 : low-pad; high+=pad;
      }
      this.fixed.set(key,[low,high]);
    } else [low,high]=this.fixed.get(key);
    const py = value => bottom-(value-low)/(high-low)*plotHeight;
    g.font = "12px ui-monospace, Consolas, monospace";
    g.textBaseline = "middle";
    g.strokeStyle="#29303a";
    g.fillStyle="#a3afbe";
    g.lineWidth=1;
    g.beginPath();
    g.textAlign="right";
    const yStep=tickStep(high-low,Math.max(2,Math.floor(plotHeight/34)));
    for(let n=Math.ceil(low/yStep-1e-9);n*yStep<=high+1e-9;n++) {
      const v=n*yStep,y=py(v);
      g.moveTo(l,Math.round(y)+.5);g.lineTo(r,Math.round(y)+.5);
      g.fillText(tick(v,yStep),l-7,y);
    }
    g.textAlign="center";
    const origin=this.data.first ?? 0;
    const xStep=tickStep(span,Math.max(2,Math.floor(plotWidth/88)));
    for(let n=Math.ceil((from-origin)/xStep-1e-9);origin+n*xStep<=to+1e-9;n++) {
      const x=px(origin+n*xStep);
      g.moveTo(Math.round(x)+.5,top);g.lineTo(Math.round(x)+.5,bottom);
      g.fillText(tick(n*xStep,xStep),x,bottom+12);
    }
    g.stroke();
    g.save();
    g.beginPath();g.rect(l,top,plotWidth,plotHeight);g.clip();
    for(const phase of this.data.phases ?? []) {
      if(phase.end<from || phase.start>to) continue;
      g.fillStyle=phase.kind==="active" ? "#b08c4b20" : "#7488a211";
      g.fillRect(px(phase.start),top,px(phase.end)-px(phase.start),plotHeight);
      if(px(phase.end)-px(phase.start)>47) {
        g.fillStyle="#b0b9c5";
        g.fillText(phase.kind==="active" ? "Gồng "+phase.round : phase.discard_reason ? "Nghỉ (bỏ)" : "Nghỉ",px((phase.start+phase.end)/2),top+9);
      }
    }
    const gapLimit = spec.raw ? (this.data.rawGap || .05) : (this.data.dspGap || .03);
    const validPath = new Path2D(), warmingPath = new Path2D();
    const rmsWindow = (this.data.meta?.dsp?.rms_ms || 100)/1000;
    let segmentStart = series[start]?.[0] ?? 0;
    if (key === "rms" && start > 0 && series[start]?.[4] !== 1) {
      let i = start;
      while (i > 0 && series[i-1][3] === series[start][3] &&
             series[start][0]-series[i][0] < rmsWindow &&
             series[i][0]-series[i-1][0] <= gapLimit) i--;
      segmentStart = series[i][0];
    }
    let pixel=-Infinity, prev=null, pen=false, warming=false, hasWarming=false, hasGap=false;
    let first=-1, last=-1, min=-1, max=-1, lowBin=0, highBin=0;
    const drawPoint=i=>{
      const path = warming ? warmingPath : validPath;
      const row=series[i], x=px(row[0]), y=py(this.value(row,key,spec,warming));
      if(!pen){path.moveTo(x,y);pen=true;}
      else path.lineTo(x,y);
    };
    const flush=()=>{
      if(first<0)return;
      drawPoint(first);
      const a=Math.min(min,max), b=Math.max(min,max);
      if(first<a && a<last)drawPoint(a);
      if(Math.max(first,a)<b && b<last)drawPoint(b);
      if(last!==first)drawPoint(last);
      first=-1;
    };
    for(let i=start;i<end;i++) {
      const row=series[i], x=Math.floor(px(row[0]));
      // Live preview skips ADC samples to limit bandwidth. Use elapsed time for those rows.
      const sequenceGap=prev && (spec.raw
        ? !this.data.rawPreview && row[3]!==prev[3]+1
        : row[3]!==prev[3]);
      const gap=prev && (row[0]-prev[0]>gapLimit || sequenceGap);
      if (gap && !spec.raw) {
        segmentStart = row[0];
        hasGap = true;
        const x0=px(prev[0]), x1=px(row[0]);
        g.fillStyle="#b8897770";
        g.fillRect(x0,top,Math.max(2,x1-x0),plotHeight);
      }
      const preview = !spec.raw && row[4]!==1 &&
          (key!=="rms" || row[0]-segmentStart+1e-9 >= rmsWindow);
      const val=this.value(row,key,spec,preview);
      if (gap || val==null || preview!==warming) {flush();pen=false;}
      warming=preview;
      if (val!=null) {
        hasWarming ||= warming;
        if(x!==pixel){flush();pixel=x;}
        if(first<0){first=min=max=i;lowBin=highBin=val;}
        else {
          if(val<lowBin){lowBin=val;min=i;}
          if(val>highBin){highBin=val;max=i;}
        }
        last=i;
      }
      prev=row;
    }
    flush();
    g.strokeStyle=spec.color;
    g.stroke(validPath);
    if (hasWarming) {
      g.save();
      g.globalAlpha=.48;
      g.setLineDash([3,3]);
      g.stroke(warmingPath);
      g.restore();
    }
    const annot=(text,x,y,color)=>{
      g.save();
      g.font="12px ui-monospace, Consolas, monospace";
      g.textAlign="left";
      const spanWidth=g.measureText(text).width+12;
      const left=Math.max(l+2,Math.min(r-spanWidth-2,x+8)), at=Math.max(top+18,Math.min(bottom-13,y-13));
      g.fillStyle="#121c25";
      g.fillRect(left,at-9,spanWidth,18);
      g.strokeStyle=color;
      g.strokeRect(left+.5,at-8.5,spanWidth-1,17);
      g.fillStyle=color;
      g.fillText(text,left+6,at);
      g.restore();
    };
    const dot=(x,y,color)=>{
      g.fillStyle=color;
      g.beginPath();g.arc(x,y,4.5,0,2*Math.PI);g.fill();
      g.strokeStyle="#11161b";g.stroke();
    };
    for(const band of thresholds) {
      const y=py(band.threshold_mv), startX=px(band.start), endX=px(band.end);
      g.save();g.strokeStyle="#eac581";g.setLineDash([4,4]);
      g.beginPath();g.moveTo(startX,y);g.lineTo(endX,y);g.stroke();g.restore();
      if(band.peak_t>=from && band.peak_t<=to) {
        const x=px(band.peak_t), peakY=py(band.peak_mv);
        dot(x,peakY,"#eac581");
        if(this.data.labelPeaks) {
          annot(band.peak_mv.toFixed(1)+" mV",x,peakY,"#eac581");
          annot("Ngưỡng "+band.threshold_mv.toFixed(1)+" mV",startX,y,"#eac581");
        }
      }
    }
    this.marks.forEach((mark,i)=>{
      if(mark.t<from || mark.t>to)return;
      const x=px(mark.t), color=MARK_COLORS[i], label=i?"B":"A";
      g.strokeStyle=color;
      g.beginPath();g.moveTo(x,top);g.lineTo(x,bottom);g.stroke();
      g.fillStyle=color;g.fillText(label,x+8,top+11);
      if(mark.key===key) {
        const y=py(mark.v);
        dot(x,y,color);
        annot(label+" · "+(mark.t-origin).toFixed(3)+" s · "+mark.v.toPrecision(5)+" "+spec.unit,x,y,color);
      }
    });
    if(Number.isFinite(this.data.head) && this.data.head>=from && this.data.head<=to){
      const x=px(this.data.head);
      g.beginPath();g.strokeStyle="#e5e9ee";g.moveTo(x,top);g.lineTo(x,bottom);g.stroke();
    }
    g.restore();
    g.strokeStyle="#4b5663";g.strokeRect(l+.5,top+.5,plotWidth,plotHeight);
    g.font="600 13px 'Segoe UI', sans-serif";g.textAlign="left";g.fillStyle=spec.color;
    g.fillText(spec.label+" · "+spec.unit,l,13);
    g.textAlign="right";g.fillStyle="#a3afbe";
    if (hasGap || hasWarming) {
      const legend=[hasGap && "Vạch nâu · gián đoạn", hasWarming && "Nét đứt · đang ổn định"]
        .filter(Boolean).join("   ");
      g.font="11px 'Segoe UI', sans-serif";
      if (g.measureText(legend).width + g.measureText(spec.label+" · "+spec.unit).width + 70 < plotWidth)
        g.fillText(legend,r-45,13);
    }
    g.fillText("t (s)",r,13);
  }
}
