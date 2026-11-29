const fmt = new Intl.NumberFormat("vi-VN", {maximumFractionDigits: 2});
const signed = new Intl.NumberFormat("vi-VN", {maximumFractionDigits: 2, signDisplay: "exceptZero"});
const timestamp = new Intl.DateTimeFormat("vi-VN", {dateStyle: "short", timeStyle: "short"});

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

export function mountGripFields(form, muscleName, sideName) {
  const box = form.querySelector("[data-grip-options]");
  const fields = form.elements;
  const update = () => {
    const grip = fields.task.value === "Nắm tay";
    const side = Boolean(fields[sideName].value);
    box.hidden = !grip;
    box.disabled = !grip;
    fields.grabmyo_confirmed.disabled = !grip || !side || fields[muscleName].value !== "Cẳng tay" ||
      fields.posture.value !== "Ngồi" || fields.notch.value !== "50" ||
      Number(fields.rest.value) !== 3 || Number(fields.active.value) !== 5;
    fields.public_confirmed.disabled = !grip || !side;
    for (const name of ["grabmyo_confirmed", "public_confirmed"]) {
      if (fields[name].disabled) fields[name].checked = false;
    }
    box.querySelector("[data-force-details]").hidden = !fields.public_confirmed.checked;
    for (const name of ["public_grip_kg", "public_age", "public_sex"]) {
      fields[name].disabled = !fields.public_confirmed.checked;
      fields[name].required = fields.public_confirmed.checked;
    }
  };
  form.addEventListener("input", update);
  form.addEventListener("change", update);
  update();
}

export function gripOptions(fields) {
  const force = fields.public_confirmed.checked;
  return {
    grabmyo_confirmed: fields.grabmyo_confirmed.checked,
    public_confirmed: force,
    public_grip_kg: force ? Number(fields.public_grip_kg.value) : null,
    public_age: force ? Number(fields.public_age.value) : null,
    public_sex: force ? fields.public_sex.value : null,
  };
}

function referencePosition(value, reference) {
  if (![value, reference?.q1, reference?.q3].every(Number.isFinite)) return "";
  return value < reference.q1 ? "dưới" : value > reference.q3 ? "trên" : "trong";
}

export function measurementConclusion(summary, context, review) {
  if (summary.status && summary.status !== "completed") {
    return "Phiên đo chưa hoàn tất để đánh giá hoạt động cơ.";
  }
  if (summary.quality !== "valid" || review?.flagged) {
    return "Cần đo lại với tín hiệu đạt chất lượng để đánh giá hoạt động cơ.";
  }

  const references = summary.report?.references || [];
  const fatigue = references.find(item => item.label === "Mỏi cơ")?.spectrum
    || summary.signal_assessment?.reference?.spectrum;
  if (Number.isFinite(fatigue?.change_pct)) {
    const side = context?.bmfd_side || context?.side;
    const muscle = "Cơ nhị đầu" + (side === "left" ? " trái" : side === "right" ? " phải" : "");
    const change = fatigue.change_pct;
    if (change >= 0) {
      return `${muscle} chưa cho thấy dấu hiệu mỏi qua dịch phổ EMG trong bài giữ tĩnh.`;
    }
    const percent = fmt.format(Math.abs(change)) + "%";
    if (Number.isFinite(fatigue.reference_q1_pct) && change < fatigue.reference_q1_pct) {
      return `${muscle} có dấu hiệu mỏi trong bài giữ tĩnh, với tần số trung vị EMG giảm ${percent}.`;
    }
    return `${muscle} có tần số trung vị EMG giảm ${percent} trong bài giữ tĩnh, mức mỏi chưa rõ.`;
  }

  const strength = references.find(item => item.label === "Sức cơ");
  const strengthPosition = referencePosition(strength?.value, strength);
  if (strengthPosition) {
    return `Lực bóp tay ${fmt.format(strength.value)} kgf nằm ${strengthPosition} khoảng giữa 50% của nhóm NHANES.`;
  }

  const activity = references.find(item => item.label === "Hoạt hóa cơ");
  const activityPosition = referencePosition(activity?.ratio, activity);
  if (activityPosition) {
    return `Hoạt hóa cơ cẳng tay khi nắm nằm ${activityPosition} khoảng giữa 50% của nhóm GRABMyo.`;
  }

  const metrics = review?.metrics || summary.metrics;
  const rounds = metrics?.rounds?.length;
  const responses = metrics?.responses;
  if (!rounds || !Number.isInteger(responses)) return "";

  const source = summary.source === "simulated" ? " của phiên mô phỏng" : "";
  if (responses === 0) {
    return `Chưa ghi nhận hoạt hóa cơ duy trì vượt ngưỡng nghỉ trong ${rounds} lượt đủ dữ liệu${source}.`;
  }
  return `Ghi nhận hoạt hóa cơ khi gồng trong ${responses}/${rounds} lượt đủ dữ liệu${source}.`;
}

export function paintProgress(container, report, progress, committed) {
  container.replaceChildren();
  container.hidden = !report;
  if (!report) return;
  const references = element("div", "", "reference-cards");
  for (const block of report.references) {
    const card = element("article");
    card.append(element("h3", block.label), element("strong", block.finding), element("p", block.text));
    if (block.url && block.url.startsWith("https://")) {
      const source = element("a", block.source);
      source.href = block.url;
      source.target = "_blank";
      source.rel = "noopener noreferrer";
      card.append(source);
    }
    references.append(card);
  }
  container.append(element("h2", "So với nhóm tham chiếu"), references,
    element("h2", "So với lần đầu"));

  if (!progress) {
    const message = !report.profile ? "Cần phiên đo thật hoàn tất, đạt chất lượng và có cơ, bên đo, tư thế để dùng làm mốc."
      : committed ? "Chưa đọc được mốc đã lưu. Kiểm tra đồng bộ và thiết lập Supabase Progress."
      : "Mốc cá nhân sẽ được chốt khi phiên đồng bộ lên Supabase.";
    container.append(element("p", message, "muted"));
    return;
  }
  const baselineDate = new Date(progress.baseline_at);
  const date = Number.isFinite(baselineDate.valueOf()) ? " · " + timestamp.format(baselineDate) : "";
  const id = typeof progress.baseline_id === "string" ? " · " + progress.baseline_id.slice(0, 8) : "";
  const prefix = progress.status === "baseline" ? "Phiên này được lưu làm mốc cá nhân" : "Lần đầu cùng điều kiện đo";
  container.append(element("p", prefix + date + id, "muted"));
  if (Array.isArray(progress.different_conditions) && progress.different_conditions.length) {
    container.append(element("p", "Điều kiện khác phiên trước ở " + progress.different_conditions.join(", ") + ".", "muted"));
  }
  const metrics = [
    ["grip_kgf", "Lực bóp", "kgf"],
    ["activation_ratio", "RMS gồng/nghỉ", "lần"],
    ["hold_s", "Duy trì trên ngưỡng", "s"],
    ["spectral_change_pct", "Thay đổi phổ trong bài", "%"],
  ];
  const valueText = (value, unit) => Number.isFinite(value) ? fmt.format(value) + " " + unit : "—";
  const table = element("table", "", "progress-table");
  const header = table.createTHead().insertRow();
  for (const title of ["Chỉ số", "Lần đầu", "Phiên này", "Chênh lệch"]) header.append(element("th", title));
  const body = table.createTBody();
  for (const [key, title, unit] of metrics) {
    const then = progress.baseline_values?.[key];
    const now = progress.current_values?.[key];
    if (!Number.isFinite(then) && !Number.isFinite(now)) continue;
    const row = body.insertRow();
    let change = "Chưa đủ hai số đo";
    if (Number.isFinite(then) && Number.isFinite(now) && progress.status !== "baseline") {
      const delta = now - then;
      change = signed.format(delta) + " " + (key === "spectral_change_pct" ? "điểm %" : unit);
      if (key === "grip_kgf" && then > 0) change += " (" + signed.format(100 * delta / then) + "%)";
    } else if (progress.status === "baseline") {
      change = "Mốc";
    }
    for (const text of [title, valueText(then, unit), valueText(now, unit), change]) row.insertCell().textContent = text;
  }
  const wrap = element("div", "", "progress-table-scroll");
  wrap.append(table);
  container.append(wrap);
}
