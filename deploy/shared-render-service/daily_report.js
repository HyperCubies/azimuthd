"use strict";

const fs = require("fs");
const path = require("path");

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function imageDataUri(imagePath, mime) {
  return `data:${mime};base64,${fs.readFileSync(imagePath).toString("base64")}`;
}

function chartHtml(chart) {
  const series = new Map(chart.series.map((item) => [item.key, item]));
  const legend = chart.series.map((item) =>
    `<span class="legend-item"><i style="--series-color:${item.color}"></i>${escapeHtml(item.label)}</span>`
  ).join("");
  const scale = Number(chart.scale_max);
  const rows = chart.rows.map((row) => {
    const values = row.values.map((value) => {
      const item = series.get(value.series);
      if (value.value === null) {
        return `<div class="bar-value missing"><div class="bar-label"><span>${escapeHtml(item.label)}</span><strong>未知</strong></div><div class="missing-reason">${escapeHtml(value.missing_reason)}</div></div>`;
      }
      const numeric = Number(value.value);
      const percentage = scale > 0 ? Math.max(0, Math.min(100, numeric / scale * 100)) : 0;
      return `<div class="bar-value" data-series="${escapeHtml(value.series)}" data-value="${escapeHtml(value.value)}">
        <div class="bar-label"><span>${escapeHtml(item.label)}</span><strong>${escapeHtml(value.display)} ${escapeHtml(chart.unit)}</strong></div>
        <div class="bar-track"><i style="--series-color:${item.color};width:${percentage}%"></i></div>
      </div>`;
    }).join("");
    const details = row.details.length
      ? `<div class="row-details">${row.details.map((item) => `<span><b>${escapeHtml(item.label)}</b>${escapeHtml(item.value)}</span>`).join("")}</div>`
      : "";
    return `<section class="chart-row" data-row="${row.index}"><div class="row-title"><span>${String(row.index).padStart(2, "0")}</span>${escapeHtml(row.label)}</div>${values}${details}</section>`;
  }).join("");
  return `<section class="bar-chart" data-chart="${escapeHtml(chart.id)}">
    <div class="chart-head">
      <h2>${escapeHtml(chart.title)}</h2>
      ${chart.description ? `<p>${escapeHtml(chart.description)}</p>` : ""}
      <div class="scale">统一尺度：0–${escapeHtml(chart.scale_display)} ${escapeHtml(chart.unit)}</div>
      <div class="legend">${legend}</div>
    </div>
    <div class="chart-rows">${rows}</div>
  </section>`;
}

function buildHtml(input) {
  const metadata = input.metadata.map((item) => `<span><b>${escapeHtml(item.label)}</b>${escapeHtml(item.value)}</span>`).join("");
  return `<!doctype html><html><head><meta charset="utf-8"><style>
    @font-face { font-family: ReportSans; src: url('file:///usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'); }
    @font-face { font-family: ReportSans; src: url('file:///usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc'); font-weight: 700; }
    * { box-sizing: border-box; }
    html, body { margin: 0; background: #e8efef; color: #173848; }
    body { font-family: ReportSans, "Noto Sans CJK SC", "DejaVu Sans", sans-serif; font-size: 25px; line-height: 1.62; }
    #source { width: ${input.width - 104}px; }
    #pages { width: ${input.width}px; }
    .page { position: relative; width: ${input.width}px; height: ${input.max_height}px; overflow: hidden; padding: 48px 52px 38px; background: #fbfaf6; display: flex; flex-direction: column; }
    .page::before { content: ""; position: absolute; inset: 0; pointer-events: none; background: linear-gradient(28deg, transparent 0 65%, rgba(80,145,151,.10) 65% 75%, transparent 75%), linear-gradient(150deg, rgba(82,137,168,.09) 0 15%, transparent 15%); }
    .page + .page { margin-top: 16px; }
    .page-head, .content, .page-foot { position: relative; z-index: 1; }
    .page-head { flex: 0 0 auto; border-bottom: 1px solid #b8cfcc; padding-bottom: 14px; margin-bottom: 22px; }
    .running-title { color: #39788a; font-size: 22px; letter-spacing: .02em; }
    .metadata { display: flex; flex-wrap: wrap; gap: 8px 24px; color: #597887; font-size: 19px; margin-top: 4px; }
    .metadata span { display: inline-flex; gap: 7px; }
    .metadata b { color: #2d6574; font-weight: 500; }
    .content { flex: 1 1 auto; min-height: 0; display: flow-root; }
    .page-foot { flex: 0 0 42px; padding-top: 12px; color: #66808b; font-size: 18px; }
    h1, h2, h3, h4, h5, h6 { color: #16485c; line-height: 1.34; margin: 16px 0 14px; break-after: avoid; }
    h1 { font-size: 42px; } h2 { font-size: 31px; border-left: 5px solid #69a79b; padding-left: 14px; } h3 { font-size: 28px; }
    p, pre, table, ul, ol, blockquote, figure { margin: 0 0 18px; }
    p, li, td, th { overflow-wrap: anywhere; }
    ul, ol { padding-left: 38px; }
    blockquote { margin-left: 0; padding: 8px 0 8px 20px; border-left: 4px solid #8dbab1; color: #446675; }
    pre { white-space: pre-wrap; overflow-wrap: anywhere; background: #edf3f2; border-left: 4px solid #75a8a0; padding: 17px 19px; font-size: 22px; line-height: 1.52; }
    code { font-family: "Noto Sans Mono CJK SC", "DejaVu Sans Mono", monospace; }
    table { width: 100%; border-collapse: collapse; table-layout: fixed; font-size: 21px; }
    th, td { border: 1px solid #afc9c6; padding: 9px 11px; text-align: left; vertical-align: top; }
    th { background: #e5efed; color: #215a69; }
    hr { border: 0; border-top: 1px solid #bed1ce; margin: 22px 0; }
    a { color: #26748b; text-decoration: none; }
    .cell-block { padding: 10px 0; border-bottom: 1px solid #cbdad8; }
    .cell-block::before { content: attr(data-label); display: block; color: #277082; font-size: 19px; font-weight: 700; }
    .resource-figure { break-inside: avoid; border: 1px solid #c5d7d4; background: rgba(255,255,255,.65); padding: 14px; }
    .resource-figure img { display: block; max-width: 100%; max-height: 1250px; margin: auto; object-fit: contain; }
    .resource-figure figcaption { color: #607985; font-size: 19px; margin-top: 9px; }
    .bar-chart { margin: 8px 0 22px; }
    .chart-head { border-top: 2px solid #8fbab3; padding-top: 20px; margin-bottom: 8px; }
    .chart-head h2 { margin-top: 0; }
    .chart-head p, .scale { color: #5c7b88; font-size: 20px; margin: 0 0 8px; }
    .legend { display: flex; flex-wrap: wrap; gap: 8px 18px; color: #426c7a; font-size: 19px; margin: 10px 0 12px; }
    .legend-item { display: inline-flex; align-items: center; gap: 7px; }
    .legend-item i { width: 15px; height: 15px; border-radius: 50%; background: var(--series-color); }
    .continued-mark { color: #67818b; font-size: 18px; margin-left: 10px; font-weight: 400; }
    .chart-row { break-inside: avoid; border-bottom: 1px solid #ccdad7; padding: 15px 0 17px; }
    .row-title { display: flex; gap: 17px; align-items: baseline; color: #183d4c; font-size: 27px; font-weight: 700; }
    .row-title span { color: #527987; min-width: 36px; font-size: 21px; }
    .bar-value { margin-top: 8px; }
    .bar-label { display: flex; justify-content: space-between; gap: 20px; color: #44707d; font-size: 19px; }
    .bar-label strong { color: #173c4d; font-size: 21px; font-weight: 500; text-align: right; }
    .bar-track { height: 17px; margin-top: 4px; background: #e8eeec; border-radius: 2px; overflow: hidden; }
    .bar-track i { display: block; height: 100%; background: var(--series-color); }
    .missing { border-left: 3px solid #c7b07c; padding-left: 12px; }
    .missing-reason { color: #7a6a47; font-size: 18px; }
    .row-details { display: flex; flex-wrap: wrap; gap: 3px 22px; color: #5b7884; font-size: 18px; margin-top: 7px; }
    .row-details span { display: inline-flex; gap: 6px; }
    .row-details b { font-weight: 500; color: #397080; }
  </style></head><body>
    <header id="header-template"><div class="running-title">${escapeHtml(input.title)}</div>${metadata ? `<div class="metadata">${metadata}</div>` : ""}</header>
    <div id="source">${input.html}</div><div id="pages"></div>
  </body></html>`;
}

function paginationScript({ maxPages, maxHeight, minHeight }) {
  const source = document.querySelector("#source");
  const headerTemplate = document.querySelector("#header-template");
  const root = document.querySelector("#pages");
  const canonicalText = (value) => value.replace(/\s+/gu, " ").trim();
  const original = canonicalText(source.textContent);
  const placedText = [];
  let current;

  function fresh() {
    if (root.children.length >= maxPages) throw new Error("daily_report_page_limit");
    const page = document.createElement("article");
    page.className = "page";
    page.style.height = `${maxHeight}px`;
    const head = headerTemplate.cloneNode(true);
    head.removeAttribute("id");
    head.className = "page-head";
    const main = document.createElement("main");
    main.className = "content";
    const foot = document.createElement("footer");
    foot.className = "page-foot";
    page.append(head, main, foot);
    root.append(page);
    current = main;
    return main;
  }

  function fits(node) {
    current.append(node);
    const ok = current.scrollHeight <= current.clientHeight + 0.5 && node.getBoundingClientRect().bottom <= current.getBoundingClientRect().bottom + 0.5;
    node.remove();
    return ok;
  }

  function slice(node, start, end) {
    const clone = node.cloneNode(false);
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    let textNode;
    let position = 0;
    let first;
    let last;
    while ((textNode = walker.nextNode())) {
      const next = position + textNode.length;
      if (!first && start <= next) first = [textNode, Math.max(0, start - position)];
      if (end <= next) { last = [textNode, Math.max(0, end - position)]; break; }
      position = next;
    }
    if (first && node.tagName === "OL") {
      const itemIndex = [...node.children].findIndex((child) => child.contains(first[0]));
      if (itemIndex >= 0) clone.start = (Number(node.getAttribute("start")) || 1) + itemIndex;
    }
    if (first && last) {
      const range = document.createRange();
      range.setStart(...first);
      range.setEnd(...last);
      clone.append(range.cloneContents());
    }
    return clone;
  }

  function placeTable(table) {
    const head = table.querySelector("thead");
    let active;
    function newTable(repeat) {
      active = table.cloneNode(false);
      if (repeat && head) {
        const clonedHead = head.cloneNode(true);
        clonedHead.dataset.repeated = "true";
        active.append(clonedHead);
      }
      current.append(active);
    }
    newTable(false);
    for (const child of [...table.childNodes]) {
      const rows = child.nodeType === 1 && ["THEAD", "TBODY", "TFOOT"].includes(child.tagName) ? [...child.childNodes] : [child];
      for (const row of rows) {
        const container = child.nodeType === 1 && ["THEAD", "TBODY", "TFOOT"].includes(child.tagName) ? child.cloneNode(false) : null;
        const piece = container || row.cloneNode(false);
        if (container) piece.append(row.cloneNode(true)); else piece.textContent = row.textContent;
        active.append(piece);
        if (current.scrollHeight <= current.clientHeight + 0.5) { placedText.push(row.textContent); continue; }
        piece.remove();
        const prior = current;
        const priorTable = active;
        if (!active.childNodes.length) active.remove();
        fresh();
        newTable(true);
        active.append(piece);
        if (current.scrollHeight <= current.clientHeight + 0.5) { placedText.push(row.textContent); continue; }
        piece.remove();
        current.parentElement.remove();
        current = prior;
        active = priorTable;
        const blocks = document.createElement("div");
        let cellIndex = 0;
        for (const cell of [...row.childNodes]) {
          const block = document.createElement("div");
          if (cell.nodeType === 1) {
            block.className = "cell-block";
            block.dataset.label = head?.querySelectorAll("th")[cellIndex]?.textContent || `列 ${cellIndex + 1}`;
            cellIndex += 1;
          }
          block.append(...[...cell.childNodes].map((node) => node.cloneNode(true)));
          if (cell.nodeType === 3) block.textContent = cell.textContent;
          blocks.append(block);
        }
        place(blocks);
        newTable(true);
      }
    }
    if (active && [...active.childNodes].every((node) => node.nodeType === 3 ? !node.textContent.trim() : node.dataset.repeated === "true")) active.remove();
  }

  function placeChart(chart) {
    const head = chart.querySelector(".chart-head");
    const rows = [...chart.querySelectorAll(":scope > .chart-rows > .chart-row")];
    placedText.push(head.textContent);
    let activeRows;
    function newChart(repeat) {
      const shell = chart.cloneNode(false);
      const clonedHead = head.cloneNode(true);
      if (repeat) {
        const mark = document.createElement("span");
        mark.className = "continued-mark";
        mark.textContent = "续";
        clonedHead.querySelector("h2")?.append(mark);
        clonedHead.dataset.repeated = "true";
      }
      activeRows = document.createElement("div");
      activeRows.className = "chart-rows";
      shell.append(clonedHead, activeRows);
      current.append(shell);
      return shell;
    }
    let shell = newChart(false);
    if (rows.length && !fitsTogether(shell, rows[0]) && current.childNodes.length > 1) {
      shell.remove();
      fresh();
      shell = newChart(false);
    }
    for (const row of rows) {
      const clone = row.cloneNode(true);
      activeRows.append(clone);
      if (current.scrollHeight <= current.clientHeight + 0.5) { placedText.push(row.textContent); continue; }
      clone.remove();
      if (!activeRows.children.length) shell.remove();
      fresh();
      shell = newChart(true);
      activeRows.append(clone);
      if (current.scrollHeight > current.clientHeight + 0.5) throw new Error("daily_report_chart_row_cannot_fit");
      placedText.push(row.textContent);
    }
  }

  function fitsTogether(existing, next) {
    const clone = next.cloneNode(true);
    existing.querySelector(".chart-rows")?.append(clone);
    const ok = current.scrollHeight <= current.clientHeight + 0.5;
    clone.remove();
    return ok;
  }

  function place(node) {
    if (node.nodeType === Node.TEXT_NODE) {
      const span = document.createElement("span");
      span.textContent = node.textContent;
      node = span;
    }
    if (node.classList?.contains("bar-chart")) { placeChart(node); return; }
    if (fits(node)) { current.append(node); placedText.push(node.textContent); return; }
    if (node.tagName === "TABLE") { placeTable(node); return; }
    if (current.childNodes.length) {
      const prior = current;
      fresh();
      if (fits(node)) { current.append(node); placedText.push(node.textContent); return; }
      current.parentElement.remove();
      current = prior;
    }
    if (node.matches?.(".resource-figure")) throw new Error("daily_report_image_cannot_fit");
    const text = node.textContent;
    const offsets = [0];
    for (const { segment } of new Intl.Segmenter("zh", { granularity: "grapheme" }).segment(text)) offsets.push(offsets.at(-1) + segment.length);
    let at = 0;
    while (at < offsets.length - 1) {
      let low = at + 1;
      let high = offsets.length - 1;
      let best = at;
      while (low <= high) {
        const middle = (low + high) >> 1;
        if (fits(slice(node, offsets[at], offsets[middle]))) { best = middle; low = middle + 1; } else high = middle - 1;
      }
      if (best === at) {
        if (current.childNodes.length) { fresh(); continue; }
        throw new Error("daily_report_block_cannot_fit");
      }
      if (node.tagName === "PRE" && best < offsets.length - 1) {
        const newline = text.lastIndexOf("\n", offsets[best] - 1);
        const boundary = offsets.indexOf(newline + 1);
        if (newline >= offsets[at] && boundary > at) best = boundary;
      } else if (best < offsets.length - 1) {
        const prefix = text.slice(offsets[at], offsets[best]);
        const gap = Math.max(prefix.lastIndexOf(" "), prefix.lastIndexOf("\n"));
        const boundary = offsets.indexOf(offsets[at] + gap + 1);
        if (gap > 0 && prefix.length - gap < 100 && boundary > at) best = boundary;
      }
      const piece = slice(node, offsets[at], offsets[best]);
      current.append(piece);
      placedText.push(piece.textContent);
      at = best;
      if (at < offsets.length - 1) fresh();
    }
    if (!text && !fits(node)) throw new Error("daily_report_block_cannot_fit");
  }

  fresh();
  const nodes = [...source.childNodes];
  for (let index = 0; index < nodes.length; index += 1) {
    const node = nodes[index];
    if (node.nodeType === Node.TEXT_NODE && !node.textContent.trim()) {
      placedText.push(node.textContent);
      continue;
    }
    const isHeading = node.nodeType === 1 && /^H[1-6]$/.test(node.tagName);
    const nextContent = nodes.slice(index + 1).find((candidate) => candidate.nodeType === 1 || candidate.textContent.trim());
    if (isHeading && nextContent && current.childNodes.length) {
      const wrapper = document.createElement("div");
      wrapper.append(node.cloneNode(true), nextContent.cloneNode(true));
      if (!fits(wrapper)) fresh();
    }
    place(node.cloneNode(true));
  }
  if (canonicalText(placedText.join("")) !== original) throw new Error("daily_report_text_coverage_mismatch");
  if (!current.textContent.trim() && root.children.length > 1) current.parentElement.remove();

  const pages = [...root.children];
  for (let index = 0; index < pages.length; index += 1) {
    const page = pages[index];
    const main = page.querySelector(".content");
    const last = main.lastElementChild;
    const used = last ? last.getBoundingClientRect().bottom - main.getBoundingClientRect().top : 0;
    const chrome = page.getBoundingClientRect().height - main.getBoundingClientRect().height;
    page.style.height = `${Math.min(maxHeight, Math.max(minHeight, Math.ceil(chrome + used + 2)))}px`;
    page.querySelector(".page-foot").textContent = `${index + 1} / ${pages.length}`;
  }
  for (const page of pages) {
    const main = page.querySelector(".content");
    if (main.scrollHeight > main.clientHeight + 1) throw new Error("daily_report_vertical_overflow");
    if (/^H[1-6]$/.test(main.lastElementChild?.tagName || "")) throw new Error("daily_report_orphan_heading");
    for (const element of main.querySelectorAll("*")) {
      if (element.getBoundingClientRect().right > main.getBoundingClientRect().right + 1) throw new Error("daily_report_horizontal_overflow");
    }
  }
  source.remove();
  headerTemplate.remove();
  return { text_preserved: true, characters: original.length, page_count: pages.length, overflow_checked: true, orphan_headings_checked: true };
}

async function renderDailyReport(browser, input, outputDir, maxPages) {
  const context = await browser.newContext({ viewport: { width: input.width, height: input.max_height }, deviceScaleFactor: 1 });
  try {
    const page = await context.newPage();
    await page.setContent(buildHtml(input), { waitUntil: "load" });
    await page.evaluate(({ charts, resources }) => {
      const chartMap = new Map(charts.map((chart) => [chart.id, chart.html]));
      for (const slot of document.querySelectorAll(".chart-slot")) {
        const wrapper = document.createElement("div");
        wrapper.innerHTML = chartMap.get(slot.dataset.chartRef);
        const chart = wrapper.firstElementChild;
        const parent = slot.parentElement;
        if (parent?.tagName === "P" && parent.textContent.trim() === slot.textContent.trim() && parent.children.length === 1) parent.replaceWith(chart);
        else slot.replaceWith(chart);
      }
      const resourceMap = new Map(resources.map((item) => [item.ref, item]));
      for (const slot of document.querySelectorAll(".resource-slot")) {
        const item = resourceMap.get(slot.dataset.resourceRef);
        const figure = document.createElement("figure");
        figure.className = "resource-figure";
        const image = document.createElement("img");
        image.src = item.data;
        image.alt = slot.dataset.alt;
        figure.append(image);
        if (slot.dataset.alt) {
          const caption = document.createElement("figcaption");
          caption.textContent = slot.dataset.alt;
          figure.append(caption);
        }
        const parent = slot.parentElement;
        if (parent?.tagName === "P" && !parent.textContent.trim() && parent.children.length === 1) parent.replaceWith(figure);
        else slot.replaceWith(figure);
      }
    }, {
      charts: input.charts.map((chart) => ({ id: chart.id, html: chartHtml(chart) })),
      resources: input.resources.map((item) => ({ ...item, data: imageDataUri(item.path, item.mime) })),
    });
    await page.evaluate(async () => {
      await document.fonts.ready;
      await Promise.all([...document.images].map((image) => image.complete ? Promise.resolve() : new Promise((resolve, reject) => {
        image.addEventListener("load", resolve, { once: true });
        image.addEventListener("error", reject, { once: true });
      })));
    });
    const evidence = await page.evaluate(paginationScript, {
      maxPages,
      maxHeight: input.max_height,
      minHeight: input.min_height,
    });
    const pages = [];
    for (let index = 0; index < evidence.page_count; index += 1) {
      const name = `page-${String(index + 1).padStart(3, "0")}.png`;
      const locator = page.locator(".page").nth(index);
      await locator.screenshot({ path: path.join(outputDir, name), type: "png" });
      const box = await locator.boundingBox();
      pages.push({ name, width: Math.round(box.width), height: Math.round(box.height) });
    }
    return { pages, evidence };
  } finally {
    await context.close();
  }
}

module.exports = { buildHtml, chartHtml, paginationScript, renderDailyReport };
