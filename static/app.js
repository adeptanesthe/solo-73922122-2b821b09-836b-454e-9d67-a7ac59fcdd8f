(function () {
  "use strict";

  const form = document.getElementById("tally-form");
  const snapshotInput = document.getElementById("snapshot-block");
  const deadlineInput = document.getElementById("deadline-block");
  const ledgerJson = document.getElementById("ledger-json");
  const errorBox = document.getElementById("error");
  const results = document.getElementById("results");
  const totalsBox = document.getElementById("totals");
  const metaBox = document.getElementById("meta");
  const filterBox = document.getElementById("filters");
  const rowBox = document.getElementById("holder-rows");
  const detailEmpty = document.getElementById("detail-empty");
  const detailBody = document.getElementById("detail-body");

  const SAMPLE_JSON = ledgerJson.value;

  let current = null;      // last successful API payload
  let selected = null;     // selected holder address
  let filter = "all";      // all | for | against | not_counted

  const OUTCOME_ORDER = ["for", "against", "not_counted"];
  const VOTE_LABEL = { for: "赞成", against: "反对" };
  const LAST_RECEIPT_NOTE = {
    voted: "截止块前最后一条回执：投票",
    withdrawn: "截止块前最后一条回执：撤回（视为未投）",
    none: "快照块之后无投票或撤回回执",
  };

  function formatNumber(value) {
    return Number(value).toLocaleString("zh-CN");
  }

  function showError(message) {
    errorBox.textContent = message;
    errorBox.hidden = false;
  }

  function clearError() {
    errorBox.hidden = true;
    errorBox.textContent = "";
  }

  async function runTally() {
    clearError();
    let records;
    try {
      const parsed = JSON.parse(ledgerJson.value);
      records = Array.isArray(parsed) ? parsed : parsed && parsed.records;
    } catch (err) {
      showError("流水 JSON 无法解析：" + err.message);
      return;
    }
    if (!Array.isArray(records)) {
      showError("流水需要在顶层提供 records 数组");
      return;
    }

    const snapshotText = snapshotInput.value.trim();
    const deadlineText = deadlineInput.value.trim();
    if (!/^\d+$/.test(snapshotText) || !/^\d+$/.test(deadlineText)) {
      showError("快照块和截止块都需要是非负整数");
      return;
    }
    const snapshot = Number(snapshotText);
    const deadline = Number(deadlineText);

    const runBtn = document.getElementById("run-btn");
    runBtn.disabled = true;
    runBtn.textContent = "计算中…";
    try {
      const response = await fetch("/api/tally", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          records: records,
          snapshot_block: snapshot,
          deadline_block: deadline,
        }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        showError((payload && payload.error) || ("计票失败（HTTP " + response.status + "）"));
        return;
      }
      current = payload;
      if (!selected || !current.holders[selected]) {
        selected = current.addresses.length ? current.addresses[0] : null;
      }
      render();
    } catch (err) {
      showError("无法连接计票接口：" + err.message);
    } finally {
      runBtn.disabled = false;
      runBtn.textContent = "计票";
    }
  }

  function renderTotals() {
    totalsBox.innerHTML = "";
    const total = current.total_power || 0;
    const cards = OUTCOME_ORDER.map((key) => {
      const value = current.totals[key] || 0;
      const share = total ? ((value / total) * 100).toFixed(1) + "%" : "—";
      return { key, label: current.status_labels[key], value, share };
    });

    // "赞成 + 反对" is the decisive figure for a two-sided proposal.
    const forValue = current.totals.for || 0;
    const againstValue = current.totals.against || 0;
    const cast = forValue + againstValue;

    cards.forEach((card) => {
      const el = document.createElement("div");
      el.className = "total-card " + card.key;
      el.innerHTML =
        '<div class="label"></div><div class="value"></div><div class="share"></div>';
      el.querySelector(".label").textContent = card.label;
      el.querySelector(".value").textContent = formatNumber(card.value);
      el.querySelector(".share").textContent = "占快照票权 " + card.share;
      totalsBox.appendChild(el);
    });

    const forShare = cast ? ((forValue / cast) * 100).toFixed(1) + "%" : "—";
    const totalCard = document.createElement("div");
    totalCard.className = "total-card total";
    totalCard.innerHTML =
      '<div class="label"></div><div class="value"></div><div class="share"></div>';
    totalCard.querySelector(".label").textContent = "快照总票权";
    totalCard.querySelector(".value").textContent = formatNumber(total);
    totalCard.querySelector(".share").textContent =
      "有效票（赞成+反对）中赞成占 " + forShare;
    totalsBox.appendChild(totalCard);

    metaBox.textContent =
      "快照块 " + current.snapshot_block +
      " · 截止块 " + current.deadline_block +
      " · 快照中有余额的地址 " + current.addresses.length +
      " 个 · 流水 " + current.record_count +
      " 条记录 / " + current.address_count + " 个地址";
  }

  function renderFilters() {
    filterBox.innerHTML = "";
    const options = [{ key: "all", label: "全部" }].concat(
      OUTCOME_ORDER.map((key) => ({
        key,
        label: current.status_labels[key],
      }))
    );
    options.forEach((option) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = option.label;
      if (filter === option.key) btn.classList.add("active");
      btn.addEventListener("click", () => {
        filter = option.key;
        renderFilters();
        renderRows();
      });
      filterBox.appendChild(btn);
    });
  }

  function renderRows() {
    rowBox.innerHTML = "";
    const rows = current.addresses.filter((address) => {
      return filter === "all" || current.holders[address].outcome === filter;
    });
    if (!rows.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 4;
      td.className = "muted";
      td.textContent = "没有符合筛选条件的持有人。";
      tr.appendChild(td);
      rowBox.appendChild(tr);
      return;
    }
    rows.forEach((address) => {
      const item = current.holders[address];
      const tr = document.createElement("tr");
      tr.dataset.address = address;
      if (address === selected) tr.classList.add("selected");
      tr.tabIndex = 0;
      tr.setAttribute("role", "button");
      tr.setAttribute("aria-pressed", address === selected ? "true" : "false");

      const holderTd = document.createElement("td");
      holderTd.textContent = item.holder;

      const amountTd = document.createElement("td");
      amountTd.className = "num";
      amountTd.textContent = formatNumber(item.amount);

      const outcomeTd = document.createElement("td");
      const badge = document.createElement("span");
      badge.className = "badge " + item.outcome;
      badge.textContent = item.outcome_label;
      outcomeTd.appendChild(badge);

      const beneficiaryTd = document.createElement("td");
      beneficiaryTd.textContent = item.beneficiary || "—";

      tr.append(holderTd, amountTd, outcomeTd, beneficiaryTd);
      const select = () => {
        selected = address;
        renderRows();
        renderDetail();
      };
      tr.addEventListener("click", select);
      tr.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          select();
        }
      });
      rowBox.appendChild(tr);
    });
  }

  function renderDetail() {
    if (!selected || !current.holders[selected]) {
      detailEmpty.hidden = false;
      detailBody.hidden = true;
      return;
    }
    const item = current.holders[selected];
    detailEmpty.hidden = true;
    detailBody.hidden = false;
    detailBody.innerHTML = "";

    const head = document.createElement("div");
    head.className = "detail-head";
    const big = document.createElement("div");
    big.className = "big";
    big.textContent = item.holder;
    const amountLine = document.createElement("div");
    amountLine.className = "muted";
    amountLine.textContent = "快照余额 " + formatNumber(item.amount) + " 票权";
    const verdict = document.createElement("div");
    verdict.className = "verdict " + item.outcome;
    verdict.textContent = item.beneficiary
      ? item.outcome_label + " · 归属 " + item.beneficiary
      : item.outcome_label + " · " + item.reason_label;
    head.append(big, amountLine, verdict);
    detailBody.appendChild(head);

    const chain = document.createElement("ol");
    chain.className = "chain";
    item.path.forEach((hop) => {
      const li = document.createElement("li");
      if (hop.hop === item.path.length && item.beneficiary === hop.address) {
        li.classList.add("beneficiary");
      }
      const num = document.createElement("span");
      num.className = "hopnum";
      num.textContent = String(hop.hop);
      const addr = document.createElement("span");
      addr.className = "addr";
      addr.textContent = hop.address;

      const note = document.createElement("span");
      note.className = "note";
      note.textContent = hop.voted
        ? LAST_RECEIPT_NOTE.voted + "：" + VOTE_LABEL[hop.voted]
        : hop.withdrawn
          ? LAST_RECEIPT_NOTE.withdrawn
          : LAST_RECEIPT_NOTE.none;

      li.append(num, addr, note);

      if (hop.voted) {
        const badge = document.createElement("span");
        badge.className = "badge " + hop.voted + " vote";
        badge.textContent = VOTE_LABEL[hop.voted];
        li.appendChild(badge);
      }
      if (item.reason === "cycle" && hop.hop === item.cycle_to_hop) {
        const loop = document.createElement("span");
        loop.className = "loopmark";
        loop.textContent = "↺ 链条绕回此处";
        li.appendChild(loop);
      }
      chain.appendChild(li);
    });
    detailBody.appendChild(chain);

    if (item.reason === "cycle") {
      const warning = document.createElement("p");
      warning.className = "muted";
      warning.textContent = "委托链出现循环，票权无法归属到单一地址，记为未计入。";
      warning.style.marginTop = "16px";
      detailBody.appendChild(warning);
    }
  }

  function render() {
    if (!current) return;
    results.hidden = false;
    renderTotals();
    renderFilters();
    renderRows();
    renderDetail();
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    runTally();
  });

  document.getElementById("sample-btn").addEventListener("click", () => {
    ledgerJson.value = SAMPLE_JSON;
    const sample = JSON.parse(SAMPLE_JSON);
    const defaults = sample.defaults || {};
    snapshotInput.value = String(defaults.snapshot_block ?? 5);
    deadlineInput.value = String(defaults.deadline_block ?? 9);
    clearError();
    selected = null;
    filter = "all";
    runTally();
  });

  const fileInput = document.getElementById("ledger-file");
  document.getElementById("import-btn").addEventListener("click", () => {
    fileInput.click();
  });
  fileInput.addEventListener("change", () => {
    const file = fileInput.files && fileInput.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      ledgerJson.value = String(reader.result || "");
      let defaults = {};
      try {
        const parsed = JSON.parse(ledgerJson.value);
        defaults = (!Array.isArray(parsed) && parsed && parsed.defaults) || {};
      } catch (err) {
        showError("导入的流水 JSON 无法解析：" + err.message);
        fileInput.value = "";
        return;
      }
      if (Number.isInteger(defaults.snapshot_block)) {
        snapshotInput.value = String(defaults.snapshot_block);
      }
      if (Number.isInteger(defaults.deadline_block)) {
        deadlineInput.value = String(defaults.deadline_block);
      }
      clearError();
      selected = null;
      filter = "all";
      runTally();
    };
    reader.onerror = () => showError("无法读取文件");
    reader.readAsText(file);
    fileInput.value = "";
  });

  [snapshotInput, deadlineInput].forEach((input) => {
    input.addEventListener("change", () => runTally());
  });

  // First paint: run the built-in ledger so the page is useful immediately.
  runTally();
})();
