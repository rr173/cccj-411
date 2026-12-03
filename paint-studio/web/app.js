// PaintLab 极简查看器：全部状态来自 HTTP API，画面用导出 PNG（整数舍入）。
const $ = (id) => document.getElementById(id);

async function api(method, path, body) {
  const opts = { method, headers: { "Content-Type": "application/json" } };
  if (body !== undefined) opts.body = JSON.stringify(body);
  const resp = await fetch(path, opts);
  const text = await resp.text();
  let data;
  try { data = JSON.parse(text); } catch { data = text; }
  if (!resp.ok) throw new Error(`${method} ${path} -> ${resp.status}: ${typeof data === "string" ? data : JSON.stringify(data)}`);
  return data;
}

function log(msg, kind = "info") {
  const box = $("log");
  const line = document.createElement("div");
  line.className = `log-line ${kind}`;
  const t = new Date().toLocaleTimeString();
  line.textContent = `[${t}] ${msg}`;
  box.prepend(line);
}

function pngUrl(bx, by, which = "live") {
  return `/api/export/blocks/${bx}/${by}.png?which=${which}&matte=white&t=${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
}

async function refresh() {
  const canvas = await api("GET", "/api/canvas");
  const views = await api("GET", "/api/blocks");
  renderBlocks(canvas, views.blocks);
  renderLayers(canvas);
  renderBurns(canvas.burns);
  await renderProofs();
}

function renderBlocks(canvas, blocks) {
  const wrap = $("blocks");
  wrap.style.gridTemplateColumns = `repeat(${canvas.canvas.width / canvas.canvas.block_size}, minmax(220px, 1fr))`;
  wrap.innerHTML = "";
  for (const b of blocks) {
    const card = document.createElement("div");
    card.className = "block-card";
    let badge;
    if (b.burn_pending) badge = `<span class="badge pending">烧录待定 ${b.pending?.burn_id || ""}</span>`;
    else if (b.confirmed_base?.burn_id) badge = `<span class="badge confirmed">已烧录 ${b.confirmed_base.burn_id}</span>`;
    else badge = `<span class="badge">未烧录</span>`;
    card.innerHTML = `
      <div class="block-head"><b>块 (${b.block.bx}, ${b.block.by})</b> ${badge}</div>
      <div class="img-wrap"><img src="${pngUrl(b.block.bx, b.block.by)}" alt="block ${b.block.key}" /></div>
      <details><summary>查询视图（层顺序）</summary><pre>${JSON.stringify(b.layers.map(l => ({
        kind: l.kind, id: l.stroke_id || l.burn_id, visible: l.visible, tag: l.pending_relation || "",
      })), null, 1)}</pre></details>`;
    wrap.appendChild(card);
  }
}

function renderLayers(canvas) {
  const wrap = $("layers");
  wrap.innerHTML = "";
  const order = canvas.z_order;
  order.forEach((sid, idx) => {
    const s = canvas.strokes.find(x => x.id === sid);
    if (!s) return;
    const row = document.createElement("div");
    row.className = "layer-row" + (s.visible ? "" : " hidden-layer");
    const swatch = `rgb(${s.color[0]},${s.color[1]},${s.color[2]})`;
    row.innerHTML = `
      <span class="idx">${idx}</span>
      <span class="swatch" style="background:${swatch};opacity:${s.opacity / 255}"></span>
      <span class="sid">${s.id}</span>
      <span class="meta">α=${s.opacity} · rects=${s.rects.length} · seq=${s.seq} · ${s.visible ? "可见" : "已隐藏"}</span>
      <span class="spacer"></span>
      <button data-act="up" ${idx === 0 ? "disabled" : ""}>上移</button>
      <button data-act="down" ${idx === order.length - 1 ? "disabled" : ""}>下移</button>
      <button data-act="vis">${s.visible ? "隐藏" : "显示"}</button>
    `;
    row.querySelector('[data-act="up"]').onclick = async () => {
      await api("POST", `/api/strokes/${encodeURIComponent(sid)}/move`, { index: idx - 1 });
      log(`重排 ${sid} → 下标 ${idx - 1}`); refresh();
    };
    row.querySelector('[data-act="down"]').onclick = async () => {
      await api("POST", `/api/strokes/${encodeURIComponent(sid)}/move`, { index: idx + 1 });
      log(`重排 ${sid} → 下标 ${idx + 1}`); refresh();
    };
    row.querySelector('[data-act="vis"]').onclick = async () => {
      await api("POST", `/api/strokes/${encodeURIComponent(sid)}/visibility`, { visible: !s.visible });
      log(`${s.visible ? "隐藏" : "显示"}笔迹 ${sid}`); refresh();
    };
    wrap.appendChild(row);
  });
  if (!order.length) wrap.innerHTML = '<p class="muted">还没有笔迹，点击上方按钮录入。</p>';
}

function renderBurns(burns) {
  const wrap = $("burns");
  if (!burns.length) { wrap.innerHTML = '<p class="muted">尚无烧录。</p>'; return; }
  wrap.innerHTML = burns.map(b => `
    <div class="burn-row status-${b.status}">
      <code>${b.burn_id}</code> 块 <code>${b.block_key}</code>
      <span class="badge ${b.status}">${b.status}</span>
      参与笔迹：${(b.included || []).join(", ") || "—"}
      ${b.receipt ? `回执 <code>${b.receipt.record_id}</code>` : ""}
      ${b.transport_note ? `<div class="note">传输：${b.transport_note}</div>` : ""}
      ${b.error ? `<div class="note err">错误：${b.error}</div>` : ""}
    </div>`).join("");
}

async function guard(fn, label) {
  try { await fn(); }
  catch (e) { log(e.message, "err"); }
}

// --------------------------------------------------------------------------- //
// 区域校样面板
// --------------------------------------------------------------------------- //

function proofImgUrl(pid, b) {
  return `/api/proofs/${encodeURIComponent(pid)}/blocks/${b.bx}/${b.by}.png?matte=white&t=${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
}

async function renderProofs() {
  const wrap = $("proofs");
  if (!wrap) return;
  let list;
  try {
    list = await api("GET", "/api/proofs");
  } catch (e) {
    wrap.innerHTML = `<p class="muted">校样列表加载失败：${e.message}</p>`;
    return;
  }
  if (!list.proofs.length) {
    wrap.innerHTML = '<p class="muted">还没有校样。点击上方按钮为选中的块创建区域校样。</p>';
    return;
  }
  const details = await Promise.all(
    list.proofs.map(p => api("GET", `/api/proofs/${encodeURIComponent(p.proof_id)}`).catch(() => null))
  );
  wrap.innerHTML = "";
  for (const p of details) {
    if (!p) continue;
    const card = document.createElement("div");
    card.className = `proof-card status-${p.status}`;
    const head = document.createElement("div");
    head.className = "proof-head";
    head.innerHTML = `<code>${p.proof_id}</code>
      <span class="badge ${p.status}">${p.status}</span>
      <span class="muted">${p.created_at || ""}</span>
      ${p.merged_at ? `<span class="muted">合入于 ${p.merged_at}</span>` : ""}
      ${p.invalid_reason ? `<span class="note err">${p.invalid_reason}</span>` : ""}`;
    card.appendChild(head);

    const blocksWrap = document.createElement("div");
    blocksWrap.className = "proof-blocks";
    for (const b of p.blocks) {
      const bc = document.createElement("div");
      bc.className = "proof-block";
      const layerMap = Object.fromEntries(b.layers.map(l => [l.stroke_id, l]));
      const rows = b.order.map((sid, idx) => {
        const l = layerMap[sid] || { visible: true, opacity: 255 };
        return `
          <div class="proof-layer" data-sid="${sid}">
            <input type="checkbox" title="校样内可见性" ${l.visible ? "checked" : ""} data-act="vis" />
            <span class="sid">${sid}</span>
            <input type="number" min="0" max="255" value="${l.opacity}" data-act="op" title="不透明度 0–255" />
            <button data-act="up" ${idx === 0 || p.status !== "open" ? "disabled" : ""}>↑</button>
            <button data-act="down" ${idx === b.order.length - 1 || p.status !== "open" ? "disabled" : ""}>↓</button>
          </div>`;
      }).join("");
      bc.innerHTML = `
        <div class="pb-head"><span>块 (${b.bx}, ${b.by}) <code>${b.key}</code></span>
          <span>底图回执：${b.base_burn_id || "无（透明）"}</span></div>
        <img src="${proofImgUrl(p.proof_id, b)}" alt="proof ${b.key}" />
        <div class="proof-layers">${rows}</div>`;

      if (p.status === "open") {
        bc.querySelectorAll(".proof-layer").forEach(row => {
          const sid = row.dataset.sid;
          const vis = row.querySelector('[data-act="vis"]');
          const op = row.querySelector('[data-act="op"]');
          vis.onchange = () => guard(async () => {
            await api("POST",
              `/api/proofs/${encodeURIComponent(p.proof_id)}/blocks/${b.bx}/${b.by}/strokes/${encodeURIComponent(sid)}/visibility`,
              { visible: vis.checked });
            log(`校样 ${p.proof_id} @${b.key}：${sid} ${vis.checked ? "显示" : "隐藏"}`, "ok");
            await renderProofs();
          });
          op.onchange = () => guard(async () => {
            const v = parseInt(op.value, 10);
            if (!Number.isInteger(v) || v < 0 || v > 255) { log("不透明度必须是 0–255 整数", "err"); return; }
            await api("POST",
              `/api/proofs/${encodeURIComponent(p.proof_id)}/blocks/${b.bx}/${b.by}/strokes/${encodeURIComponent(sid)}/opacity`,
              { opacity: v });
            log(`校样 ${p.proof_id} @${b.key}：${sid} 不透明度 → ${v}`, "ok");
            await renderProofs();
          });
          row.querySelector('[data-act="up"]').onclick = () => guard(async () => {
            await api("POST",
              `/api/proofs/${encodeURIComponent(p.proof_id)}/blocks/${b.bx}/${b.by}/strokes/${encodeURIComponent(sid)}/move`,
              { index: b.order.indexOf(sid) - 1 });
            await renderProofs();
          });
          row.querySelector('[data-act="down"]').onclick = () => guard(async () => {
            await api("POST",
              `/api/proofs/${encodeURIComponent(p.proof_id)}/blocks/${b.bx}/${b.by}/strokes/${encodeURIComponent(sid)}/move`,
              { index: b.order.indexOf(sid) + 1 });
            await renderProofs();
          });
        });
      }
      blocksWrap.appendChild(bc);
    }
    card.appendChild(blocksWrap);

    const conflicts = document.createElement("div");
    conflicts.className = "proof-conflicts";
    conflicts.style.display = "none";
    card.appendChild(conflicts);

    if (p.status === "open") {
      const actions = document.createElement("div");
      actions.className = "proof-actions";
      const mergeBtn = document.createElement("button");
      mergeBtn.className = "primary";
      mergeBtn.textContent = `合入整份校样 ${p.proof_id}`;
      const discardBtn = document.createElement("button");
      discardBtn.textContent = "丢弃校样";
      mergeBtn.onclick = async () => {
        mergeBtn.disabled = true;
        try {
          const resp = await fetch(`/api/proofs/${encodeURIComponent(p.proof_id)}/merge`, {
            method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
          });
          const data = await resp.json();
          if (!resp.ok) {
            conflicts.style.display = "block";
            conflicts.textContent = (data.conflicts || []).map(c =>
              `块 ${c.block_key}：\n - ${(c.reasons || []).join("\n - ")}`).join("\n\n")
              || data.error || `合入失败 ${resp.status}`;
            log(`校样 ${p.proof_id} 合入冲突（整份未写入）：${data.error || resp.status}`, "err");
            mergeBtn.disabled = false;
            await refresh();
            return;
          }
          conflicts.style.display = "none";
          log(`校样 ${p.proof_id} 已合入：${Object.keys(data.applied || {}).join(", ")}`, "ok");
          await refresh();
        } catch (e) {
          log("合入请求失败：" + e.message, "err");
          mergeBtn.disabled = false;
        }
      };
      discardBtn.onclick = () => guard(async () => {
        await api("POST", `/api/proofs/${encodeURIComponent(p.proof_id)}/discard`, {});
        log(`校样 ${p.proof_id} 已丢弃`, "info");
        await refresh();
      });
      actions.append(mergeBtn, discardBtn);
      card.appendChild(actions);
    }
    wrap.appendChild(card);
  }
}

$("btn-proof-all").onclick = () => guard(async () => {
  const canvas = await api("GET", "/api/canvas");
  const { width, height, block_size: bs } = canvas.canvas;
  const cols = Math.ceil(width / bs), rows = Math.ceil(height / bs);
  const blocks = [];
  for (let by = 0; by < rows; by++) for (let bx = 0; bx < cols; bx++) blocks.push([bx, by]);
  const p = await api("POST", "/api/proofs", { blocks });
  log(`已为全部 ${blocks.length} 个块创建校样 ${p.proof_id}（选中块有待定烧录时会被拒绝）`, "ok");
  await refresh();
}, "proof-all");

$("btn-proof-seed").onclick = () => guard(async () => {
  await api("PUT", "/api/canvas", { width: 16, height: 8, block_size: 8 });
  await api("POST", "/api/strokes", { id: "red", rects: [[2, 2, 14, 6]], color: [214, 39, 40], opacity: 128 });
  await api("POST", "/api/strokes", { id: "blue", rects: [[1, 3, 7, 5]], color: [37, 99, 235], opacity: 160 });
  await api("POST", "/api/strokes", { id: "green", rects: [[9, 2, 15, 6]], color: [40, 160, 60], opacity: 200 });
  const p = await api("POST", "/api/proofs", { blocks: [[0, 0], [1, 0]] });
  log(`演示场景已录入并创建校样 ${p.proof_id}：可在左块调红 α/顺序、右块隐藏红，再点“合入整份校样”`, "ok");
  await refresh();
}, "proof-seed");

$("btn-init").onclick = () => guard(async () => {
  await api("PUT", "/api/canvas", { width: 16, height: 8, block_size: 8 });
  log("已初始化 16×8 画布，块大小 8（旧状态被重置）", "ok");
  await refresh();
}, "init");

$("btn-red").onclick = () => guard(async () => {
  await api("POST", "/api/strokes", {
    id: "red", rects: [[2, 2, 14, 6]], color: [214, 39, 40], opacity: 128,
  });
  log("录入红笔 red：Rect(2,2,14,6) α=128，横跨左右两块", "ok");
  await refresh();
}, "red");

$("btn-blue").onclick = () => guard(async () => {
  await api("POST", "/api/strokes", {
    id: "blue", rects: [[1, 3, 7, 5]], color: [37, 99, 235], opacity: 160,
  });
  log("录入蓝笔 blue：Rect(1,3,7,5) α=160，仅左块，顺序追加", "ok");
  await refresh();
}, "blue");

async function burn(fault, label) {
  await guard(async () => {
    const body = fault ? { fault } : {};
    const r = await api("POST", "/api/blocks/0/0/burn", body);
    log(`${label}：burn=${r.attempt.burn_id} outcome=${r.attempt.outcome} status=${r.attempt.status}`,
      r.attempt.status === "pending" ? "warn" : "ok");
    if (r.attempt.note) log("  " + r.attempt.note, "warn");
    await refresh();
  }, label);
}
$("btn-burn-ok").onclick = () => burn(null, "烧录左块（直达）");
$("btn-burn-loss").onclick = () => burn("drop_success", "烧录左块（丢成功回执）");
$("btn-burn-fail").onclick = () => burn("drop_failure", "烧录左块（设备失败+丢包）");

$("btn-recover").onclick = () => guard(async () => {
  const r = await api("POST", "/api/recover", {});
  for (const it of r.items) log(`对账 ${it.burn_id} @ ${it.block_key}: ${it.outcome}${it.error ? " / " + it.error : ""}`,
    it.outcome === "failed_terminal" ? "err" : "ok");
  if (!r.items.length) log("没有待定烧录需要对账", "info");
  await refresh();
}, "recover");

$("btn-hide-red").onclick = () => guard(async () => {
  const canvas = await api("GET", "/api/canvas");
  const red = canvas.strokes.find(s => s.id === "red");
  if (!red) { log("还没有 red 笔迹", "err"); return; }
  await api("POST", "/api/strokes/red/visibility", { visible: !red.visible });
  log(`红笔迹已${red.visible ? "隐藏" : "显示"}（注意：已在某块冻结的贡献不受影响）`, "ok");
  await refresh();
}, "hide");

refresh().catch(e => log("加载失败：" + e.message, "err"));
