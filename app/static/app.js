const form = document.querySelector("#lookup-form");
const input = document.querySelector("#word-input");
const button = document.querySelector("#search-button");
const result = document.querySelector("#result");
const statusBox = document.querySelector("#status");
const savedPanel = document.querySelector("#saved-panel");
const usageQuota = document.querySelector("#usage-quota");
const SAVED_KEY = "myenglish-dic-saved-v1";
const RECENT_KEY = "myenglish-dic-recent-v1";
let lookupRequestSequence = 0;
const escapeHTML = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
const displayIpa = (value) => value && value.trim() ? value : "unknown";
async function fetchWithTimeout(url, options = {}, timeoutMs = 12000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try { return await fetch(url, { ...options, signal: controller.signal }); }
  finally { clearTimeout(timer); }
}
const readList = (key) => { try { const value = JSON.parse(localStorage.getItem(key) || "[]"); return Array.isArray(value) ? value : []; } catch { return []; } };
let savedCache = readList(SAVED_KEY);
let savedPage = 0;
const savedWords = () => savedCache;
const isSaved = (word) => savedWords().some((item) => item.word.toLocaleLowerCase() === word.toLocaleLowerCase());


async function refreshUsage() {
  try {
    const response = await fetch("/api/usage", { cache: "no-store" });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || "額度資訊無法載入。");
    usageQuota.textContent = "今日模型額度：" + data.used.toLocaleString() +
      " / " + data.limit.toLocaleString() + "（剩餘 " +
      data.remaining.toLocaleString() + "） · 下次重置 UTC " + data.next_reset_at;
    usageQuota.title = "使用日 UTC " + data.usage_date;
  } catch {
    usageQuota.textContent = "今日模型額度暫時無法載入";
  }
}

async function savedApi(url, options = {}) {
  const response = await fetch(url, {
    ...options,
    headers: { "Content-Type": "application/json", ...options.headers },
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail || "收藏同步失敗，請稍後再試。");
  return data;
}

function setSavedWords(words) {
  savedCache = words;
  localStorage.setItem(SAVED_KEY, JSON.stringify(words));
  renderSaved();
}

async function syncSavedWords() {
  try {
    let serverWords = (await savedApi("/api/saved")).words;
    const known = new Set(serverWords.map((word) => word.toLocaleLowerCase()));
    for (const item of readList(SAVED_KEY)) {
      const word = typeof item?.word === "string" ? item.word.trim() : "";
      if (!word || known.has(word.toLocaleLowerCase())) continue;
      try {
        await savedApi("/api/saved", {
          method: "POST",
          body: JSON.stringify({ word }),
        });
        known.add(word.toLocaleLowerCase());
      } catch {
        // Ignore invalid legacy entries and continue migrating the remaining words.
      }
    }
    const latest = await savedApi("/api/saved");
    serverWords = latest.words;
    setSavedWords(latest.items || serverWords.map((word) => ({ word })));
    return true;
  } catch (error) {
    renderSaved();
    statusBox.textContent = error.message || "無法載入伺服器收藏，請重新整理再試。";
    statusBox.hidden = false;
    return false;
  }
}

function linkWords(sentence) {
  return escapeHTML(sentence).replace(/\b[A-Za-z]+(?:['’][A-Za-z]+)?\b/g, (word) => `<button class="inline-word" type="button" data-word="${escapeHTML(word)}">${word}</button>`);
}

function renderSaved() {
  const sort = document.querySelector("#saved-sort").value;
  const words = [...savedWords()].sort((a, b) => {
    if (sort === "word-asc" || sort === "word-desc") {
      const comparison = a.word.localeCompare(b.word, "en", { sensitivity: "base" });
      return sort === "word-asc" ? comparison : -comparison;
    }
    const comparison = String(a.saved_at || "").localeCompare(String(b.saved_at || ""));
    return sort === "oldest" ? comparison : -comparison;
  });
  const pageSize = 20;
  const pageCount = Math.ceil(words.length / pageSize);
  savedPage = Math.min(savedPage, Math.max(0, pageCount - 1));
  const visible = words.slice(savedPage * pageSize, (savedPage + 1) * pageSize);
  document.querySelector("#saved-count").textContent = String(words.length);
  document.querySelector("#saved-count-label").textContent = words.length ? `· ${words.length} 個` : "";
  document.querySelector("#saved-words").innerHTML = visible.length
    ? visible.map((item) => `<button class="word-chip" type="button" data-word="${escapeHTML(item.word)}">${escapeHTML(item.word)}</button>`).join("")
    : `<span class="muted">還沒有收藏單字。</span>`;
  const pagination = document.querySelector("#saved-pagination");
  pagination.hidden = pageCount <= 1;
  pagination.innerHTML = pageCount > 1
    ? `<button class="text-button" type="button" data-saved-page="${savedPage - 1}" ${savedPage === 0 ? "disabled" : ""}>上一頁</button><span aria-live="polite">第 ${savedPage + 1} / ${pageCount} 頁</span><button class="text-button" type="button" data-saved-page="${savedPage + 1}" ${savedPage >= pageCount - 1 ? "disabled" : ""}>下一頁</button>`
    : "";
}

function renderRecent() {
  const words = readList(RECENT_KEY);
  document.querySelector("#recent-words").innerHTML = words.length
    ? `<span class="recent-label">最近查詢</span>${words.map((word) => `<button class="recent-chip" type="button" data-word="${escapeHTML(word)}">${escapeHTML(word)}</button>`).join("")}`
    : "";
}

function rememberWord(word) {
  const words = [word, ...readList(RECENT_KEY).filter((item) => item.toLocaleLowerCase() !== word.toLocaleLowerCase())].slice(0, 8);
  localStorage.setItem(RECENT_KEY, JSON.stringify(words));
  renderRecent();
}

function speak(text, accent) {
  if (!("speechSynthesis" in window)) {
    statusBox.textContent = "此瀏覽器不支援語音播放。";
    statusBox.hidden = false;
    return;
  }
  window.speechSynthesis.cancel();
  const utterance = new SpeechSynthesisUtterance(text);
  utterance.lang = accent === "uk" ? "en-GB" : "en-US";
  const voices = window.speechSynthesis.getVoices();
  const voice = voices.find((item) => item.lang.toLowerCase() === utterance.lang.toLowerCase());
  if (voice) utterance.voice = voice;
  window.speechSynthesis.speak(utterance);
}

function renderEntry(data) {
  const entry = data.entry;
  const verifiedExamples = (entry.examples || []).filter((item) => item.validation?.status === "PASS");
  const examples = verifiedExamples.map((item) => `<li class="example"><div class="example-top"><span class="tense">${escapeHTML(item.tense || item.clause_analysis?.tense || "")}</span><button class="audio-button" type="button" data-speak="${escapeHTML(item.sentence)}" data-accent="us" aria-label="播放例句">▶ 播放</button></div><p>${linkWords(item.sentence)}</p><div class="translation">${escapeHTML(item.translation_zh)}</div><small class="usage">${escapeHTML(item.usage_note)}</small>${item.clause_analysis ? `<small class="usage">子句拆解：${escapeHTML(item.clause_analysis.verb_phrase || "")} · ${escapeHTML(item.clause_analysis.tense || "時態未知")} · ${escapeHTML(item.clause_analysis.voice || "語態未知")}</small>` : ""}</li>`).join("") || '<li class="example">暫無已驗證例句。</li>';
  const similar = data.similar_spelling.length
    ? `<div class="word-chips">${data.similar_spelling.map((word) => `<button class="word-chip" type="button" data-word="${escapeHTML(word)}">${escapeHTML(word)}</button>`).join("")}</div>`
    : `<p class="empty-similar">目前沒有找到拼字相近的常用單字。</p>`;
  const synonyms = entry.synonym_comparison;
  const synonymMarkup = synonyms ? `<section class="extra-section"><h3 class="section-title">同義字比較</h3>${synonyms.core_distinction_zh ? `<p class="extra-intro">${escapeHTML(synonyms.core_distinction_zh)}</p>` : ""}<div class="extra-grid">${synonyms.synonyms.map((item) => `<article class="extra-card"><button class="extra-word" type="button" data-word="${escapeHTML(item.word)}">${escapeHTML(item.word)}</button><p>${escapeHTML(item.meaning_zh)}</p><p>${item.register === "spoken" ? "日常口語" : "偏書面／正式"} · 使用頻率：${({ high: "高", medium: "中", low: "低" })[item.frequency] || "一般"}</p><p>${escapeHTML(item.distinction_zh)}</p><p class="example-sentence">${linkWords(item.example)}</p><p class="translation">${escapeHTML(item.translation_zh)}</p></article>`).join("")}</div></section>` : "";
  const family = entry.word_family?.forms;
  const familyMarkup = family ? `<section class="extra-section"><h3 class="section-title">同字根的其他詞性</h3><div class="extra-grid">${family.map((item) => `<article class="extra-card"><div class="family-heading"><button class="extra-word" type="button" data-word="${escapeHTML(item.word)}">${escapeHTML(item.word)}</button><span>${escapeHTML(item.part_of_speech)}</span></div><p>${escapeHTML(item.meaning_zh)}</p><p>${escapeHTML(item.pattern)}</p><p class="example-sentence">${linkWords(item.example)}</p><p class="translation">${escapeHTML(item.translation_zh)}</p></article>`).join("")}</div></section>` : "";
  const wordFormation = entry.word_formation;
  const typeLabels = { prefix: "前綴", root: "字根", suffix: "後綴", base: "詞幹", linking_element: "連接成分" };
  const confidenceLabels = { high: "模型自評高（未經審核）", medium: "模型自評中（未經審核）", low: "模型自評低（未經審核）", unverified: "AI 生成，尚未經人工審核" };
  const formationMarkup = wordFormation
    ? `<section class="extra-section formation-section"><h3 class="section-title">單字組成分析</h3><div class="morpheme-chain" aria-label="單字組成">${wordFormation.segments.map((item, index) => `${index ? '<span class="morpheme-plus" aria-hidden="true">+</span>' : ""}<span class="morpheme-part"><strong>${escapeHTML(item.form)}</strong><small>${escapeHTML(typeLabels[item.type] || "詞素")}</small></span>`).join("")}</div><div class="extra-grid formation-grid">${wordFormation.segments.map((item) => `<article class="extra-card"><div class="family-heading"><strong>${escapeHTML(item.form)}</strong><span>${escapeHTML(typeLabels[item.type] || "詞素")}</span></div><p>${escapeHTML(item.meaning_zh)}</p><p>${escapeHTML(item.note_zh)}</p></article>`).join("")}</div><p class="formation-copy"><strong>現代構詞：</strong>${escapeHTML(wordFormation.formation_zh)}</p><p class="formation-copy"><strong>詞源：</strong>${escapeHTML(wordFormation.etymology_zh)}</p><p class="formation-copy"><strong>記憶提示：</strong>${escapeHTML(wordFormation.mnemonic_zh)}</p><p class="formation-confidence">${escapeHTML(confidenceLabels[wordFormation.confidence] || "可信度待確認")} · ${escapeHTML(wordFormation.confidence_note_zh)}</p></section>`
    : `<section class="extra-section formation-section"><h3 class="section-title">單字組成分析</h3><p class="formation-error">目前暫時無法提供可靠的構詞拆解；單字解釋與發音不受影響。</p><button class="text-button" type="button" data-retry-word-formation="${escapeHTML(entry.word)}">稍後重試分析</button></section>`;
  const word = entry.word;
  result.innerHTML = `<article class="card"><div class="word-heading"><div><p class="part-of-speech">${escapeHTML(entry.part_of_speech)}</p><h2>${escapeHTML(word)}</h2></div><button class="save-button ${isSaved(input.value.trim()) ? "is-saved" : ""}" type="button" data-save-word="${escapeHTML(input.value.trim())}">${isSaved(input.value.trim()) ? "★ 已收藏" : "☆ 收藏"}</button></div><div class="pronunciation-row"><span>英式 ${escapeHTML(displayIpa(entry.pronunciation_uk))}<br>美式 ${escapeHTML(displayIpa(entry.pronunciation_us))}</span><div class="pronunciation-actions"><button class="audio-button" type="button" data-speak="${escapeHTML(word)}" data-accent="uk">▶ 英式</button><button class="audio-button" type="button" data-speak="${escapeHTML(word)}" data-accent="us">▶ 美式</button></div></div><p class="definition-en">${escapeHTML(entry.definition_en)}</p><p class="definition-zh">${escapeHTML(entry.definition_zh)}</p>${formationMarkup}<h3 class="section-title">生活例句 · 點字繼續查詢</h3><ol class="examples">${examples}</ol><h3 class="section-title">拼字相近的單字</h3>${similar}${familyMarkup}${synonymMarkup}</article>`;
  const senses = Array.isArray(entry.senses) ? entry.senses : [];
  if (senses.length > 1) {
    const card = result.querySelector(".card");
    [".definition-en", ".definition-zh", ".examples"].forEach((selector) => {
      const node = card.querySelector(selector);
      if (node) {
        const heading = selector === ".examples" ? node.previousElementSibling : null;
        node.remove();
        if (heading && heading.tagName === "H3") heading.remove();
      }
    });
    const section = document.createElement("section");
    section.className = "extra-section sense-list";
    const title = document.createElement("h3");
    title.className = "section-title";
    title.textContent = "詞性與義項";
    section.append(title);
    senses.forEach((sense, index) => {
      const item = document.createElement("article");
      item.className = "extra-card sense-card";
      const heading = document.createElement("h4");
      heading.textContent = (index + 1) + ". " + sense.part_of_speech;
      item.append(heading);
      const pronunciation = document.createElement("p");
      pronunciation.textContent = "英式 " + displayIpa(sense.pronunciation_uk || entry.pronunciation_uk) + "　美式 " + displayIpa(sense.pronunciation_us || entry.pronunciation_us);
      item.append(pronunciation);
      const definitionEn = document.createElement("p");
      definitionEn.textContent = sense.definition_en;
      item.append(definitionEn);
      const definitionZh = document.createElement("p");
      definitionZh.textContent = sense.definition_zh;
      item.append(definitionZh);
      const senseExamples = document.createElement("ol");
      senseExamples.className = "examples";
      const verifiedSenseExamples = (sense.examples || []).filter((example) => example.validation?.status === "PASS");
      verifiedSenseExamples.forEach((example) => {
        const li = document.createElement("li");
        li.className = "example";
        const tense = document.createElement("span");
        tense.className = "tense";
        tense.textContent = example.tense;
        const top = document.createElement("div");
        top.className = "example-top";
        top.append(tense);
        const audio = document.createElement("button");
        audio.type = "button";
        audio.className = "audio-button";
        audio.dataset.speak = example.sentence;
        audio.dataset.accent = "us";
        audio.setAttribute("aria-label", "播放例句");
        audio.textContent = "▶ 播放";
        top.append(audio);
        const sentence = document.createElement("p");
        sentence.innerHTML = linkWords(example.sentence);
        const translation = document.createElement("p");
        translation.className = "translation";
        translation.textContent = example.translation_zh;
        const note = document.createElement("small");
        note.className = "usage";
        note.textContent = example.usage_note;
        li.append(top, sentence, translation, note);
        if (example.clause_analysis) {
          const clause = document.createElement("small");
          clause.className = "usage";
          clause.textContent = "子句拆解：" + (example.clause_analysis.verb_phrase || "") +
            " · " + (example.clause_analysis.tense || "時態未知") +
            " · " + (example.clause_analysis.voice || "語態未知");
          li.append(clause);
        }
        senseExamples.append(li);
      });
      if (!verifiedSenseExamples.length) {
        const empty = document.createElement("li");
        empty.className = "example";
        empty.textContent = "暫無已驗證例句。";
        senseExamples.append(empty);
      }
      item.append(senseExamples);
      section.append(item);
    });
    const formation = card.querySelector(".formation-section");
    card.insertBefore(section, formation || card.querySelector(".section-title"));
  }
  const formation = result.querySelector(".formation-section");
  const etymologySource = entry.word_formation && entry.word_formation.etymology_source;
  if (formation && etymologySource && etymologySource.reference) {
    try {
      const sourceUrl = new URL(etymologySource.reference);
      if (sourceUrl.protocol === "https:" || sourceUrl.protocol === "http:") {
        const sourceLink = document.createElement("a");
        sourceLink.href = sourceUrl.href;
        sourceLink.target = "_blank";
        sourceLink.rel = "noopener noreferrer";
        sourceLink.textContent = "詞源參考：" + (etymologySource.name || sourceUrl.hostname);
        const etymologyLine = Array.from(formation.querySelectorAll(".formation-copy")).find((node) => node.textContent.startsWith("詞源："));
        if (etymologyLine) etymologyLine.after(sourceLink);
      }
    } catch {}
  }
  if (formation && entry.word_formation && entry.word_formation.status === "no_reliable_analysis") {
    formation.querySelector(".morpheme-chain")?.remove();
    formation.querySelector(".formation-grid")?.remove();
    const note = document.createElement("p");
    note.className = "formation-confidence";
    note.textContent = "目前沒有足夠可靠的構詞分析；不強行拆解。";
    formation.insertBefore(note, formation.querySelector(".formation-copy"));
  }

}

function renderSpellingSuggestions(word, data) {
  const suggestions = data.similar_spelling || [];
  const suggestionMarkup = suggestions.length
    ? `<p>你是否想查以下單字？點選後可直接查詢。</p><div class="word-chips">${suggestions.map((suggestion) => `<button class="word-chip" type="button" data-word="${escapeHTML(suggestion)}">${escapeHTML(suggestion)}</button>`).join("")}</div>`
    : `<p class="empty-similar">目前沒有找到拼字相近的常用單字，請確認拼字後再試。</p>`;
  result.innerHTML = `<article class="card spelling-suggestion-card"><p class="eyebrow">WORD NOT FOUND</p><h2>找不到「${escapeHTML(word)}」</h2><p>${escapeHTML(data.lookup_error || "沒有找到完整的單字詞條。")}</p>${suggestionMarkup}</article>`;
}

async function lookup(word, fromRelation = false) {
  if (!fromRelation) networkHistory = [];
  const requestId = ++lookupRequestSequence;
  input.value = word;
  statusBox.hidden = true;
  statusBox.textContent = "";
  result.innerHTML = `<div class="loading" role="status">正在查詢「${escapeHTML(word)}」…</div>`;
  button.disabled = true;
  try {
    await savedReady;
    const response = await fetchWithTimeout("/api/lookup", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ word, include_synonyms: document.querySelector("#include-synonyms").checked, include_word_family: document.querySelector("#include-word-family").checked }) }, 65000);
    let data;
    try {
      data = await response.json();
    } catch {
      if (!response.ok) throw new Error("字典服務暫時無法連線（HTTP " + response.status + "），請稍後重試。");
      throw new Error("伺服器回應格式錯誤，請稍後重試。");
    }
    if (requestId !== lookupRequestSequence) return;
    if (!response.ok) throw new Error(data.detail || "查詢失敗，請稍後重試。");
    if (data.suggestions_only) {
      renderSpellingSuggestions(word, data);
      return;
    }
    rememberWord(word);
    renderEntry(data);
    const enrichmentWarnings = [];
    if (data.synonym_error) enrichmentWarnings.push("同義字比較暫時無法載入");
    if (data.word_family_error) enrichmentWarnings.push("同字根詞性暫時無法載入");
    if (enrichmentWarnings.length) {
      statusBox.textContent = "單字已查到；" + enrichmentWarnings.join("；") + "，之後可重試。";
      statusBox.hidden = false;
    }
  } catch (error) {
    if (requestId !== lookupRequestSequence) return;
    result.innerHTML = "";
    statusBox.textContent = error.message || "網路連線失敗，請稍後重試。";
    statusBox.hidden = false;
  } finally {
    if (requestId === lookupRequestSequence) button.disabled = false;
    refreshUsage();
  }
}

form.addEventListener("submit", (event) => { event.preventDefault(); if (input.value.trim()) lookup(input.value.trim()); });
document.querySelector("#saved-toggle").addEventListener("click", () => {
  const opening = savedPanel.hidden;
  savedPanel.hidden = !opening;
  document.querySelector("#saved-toggle").setAttribute("aria-expanded", String(opening));
});
document.querySelector("#saved-close").addEventListener("click", () => {
  savedPanel.hidden = true;
  document.querySelector("#saved-toggle").setAttribute("aria-expanded", "false");
});
document.querySelector("#saved-sort").addEventListener("change", () => {
  savedPage = 0;
  renderSaved();
});
document.querySelector("#saved-pagination").addEventListener("click", (event) => {
  const pageButton = event.target.closest("[data-saved-page]");
  if (!pageButton || pageButton.disabled) return;
  savedPage = Number(pageButton.dataset.savedPage);
  renderSaved();
  document.querySelector(".saved-panel-heading").scrollIntoView({ behavior: "smooth", block: "nearest" });
});
result.addEventListener("click", async (event) => {
  const candidate = event.target.closest("[data-word]");
  if (candidate) return lookup(candidate.dataset.word);
  const retryFormation = event.target.closest("[data-retry-word-formation]");
  if (retryFormation) return lookup(retryFormation.dataset.retryWordFormation);
  const audio = event.target.closest("[data-speak]");
  if (audio) return speak(audio.dataset.speak, audio.dataset.accent);
  const save = event.target.closest("[data-save-word]");
  if (save) {
    if (!(await savedReady)) return;
    const word = save.dataset.saveWord;
    const currentlySaved = isSaved(word);
    try {
      if (currentlySaved) {
        await savedApi(`/api/saved/${encodeURIComponent(word)}`, { method: "DELETE" });
      } else {
        await savedApi("/api/saved", {
          method: "POST",
          body: JSON.stringify({ word }),
        });
      }
      const next = currentlySaved
        ? savedWords().filter((item) => item.word.toLocaleLowerCase() !== word.toLocaleLowerCase())
        : [{ word, saved_at: new Date().toISOString() }, ...savedWords()];
      savedPage = 0;
      setSavedWords(next);
      statusBox.hidden = true;
    } catch (error) {
      statusBox.textContent = error.message || "收藏儲存失敗，請再試一次。";
      statusBox.hidden = false;
      return;
    }
    const current = result.querySelector(".save-button");
    current.classList.toggle("is-saved", isSaved(word));
    current.textContent = isSaved(word) ? "★ 已收藏" : "☆ 收藏";
  }
});
document.querySelector("#saved-words").addEventListener("click", (event) => { const item = event.target.closest("[data-word]"); if (item) lookup(item.dataset.word); });
document.querySelector("#recent-words").addEventListener("click", (event) => { const item = event.target.closest("[data-word]"); if (item) lookup(item.dataset.word); });
const savedReady = syncSavedWords();
refreshUsage();
renderSaved();
renderRecent();

const NETWORK_LABELS = { prefix: "字首", root: "字根", suffix: "字尾", word_family: "詞族", spelling: "相似拼字", phonetic: "相近讀音", sound_pattern: "共同發音片段", context: "情境", collocation: "常用搭配" };
let compareSelection = new Set();
let activeLearningCollection = "";
let currentNetworkWord = "";
let networkRecommendationLimit = 10;
let networkExpandedLimit = 30;
let networkSequence = 0;
let networkRequestSequence = 0;
let networkHistory = [];
const renderEntryWithNetwork = renderEntry;
renderEntry = function(data) {
  renderEntryWithNetwork(data);
  const tabs = Object.entries(NETWORK_LABELS).map(([key, label], index) =>
    '<button class="network-tab' + (index === 0 ? ' is-active' : '') + '" type="button" role="tab" aria-selected="' + (index === 0) + '" data-network-category="' + key + '">' + label + '</button>'
  ).join("");
  const back = networkHistory.length ? '<button class="text-button" type="button" data-network-back>← 返回上一個單字</button>' : "";
  result.querySelector(".card").insertAdjacentHTML("beforeend",
    '<section class="extra-section network-section"><h3 class="section-title">單字關聯網絡</h3>' + back +
    '<div class="network-tabs" role="tablist" aria-label="單字關聯分類">' + tabs +
    '</div><div class="explore-controls"><label>排序<select data-network-sort><option value="recommended">推薦</option><option value="similarity">相似度</option><option value="frequency">語料線索</option><option value="toeic_context">TOEIC 情境（資料不足時降級）</option><option value="unfamiliar">較不熟悉（資料不足時降級）</option><option value="all">完整搜尋</option></select></label><button class="text-button" type="button" data-network-expand>展開更多</button><button class="text-button" type="button" data-add-selected-learning>加入已勾選單字</button><button class="text-button" type="button" data-compare>比較所選（2–4）</button><label>學習清單<select data-learning-collection><option value="">選擇／建立清單</option></select></label><button class="text-button" type="button" data-create-collection>建立清單</button><button class="text-button" type="button" data-export-collection>匯出</button></div><div id="learning-items" class="comparison-panel"></div><div id="comparison-panel" class="comparison-panel" hidden></div>' +
    '</div><div id="network-content" class="network-content" aria-live="polite"><p class="loading">正在載入詞族關聯…</p></div>' +
    '<p class="network-note">關聯候選尚未經編輯審核；音標只在可靠字典詞條中提供。</p><p class="network-note collection-sharing-note">此服務目前沒有登入或清單使用者隔離；學習清單是服務共用資料，請勿存放私人資料。</p></section>');
  loadNetwork(data.entry.word, "word_family", ++networkSequence);
};
async function loadNetwork(word, category, sequence = networkSequence, offset = 0) {
  const requestSequence = ++networkRequestSequence;
  const panel = document.querySelector("#network-content");
  if (!panel) return;
  currentNetworkWord = word;
  document.querySelectorAll("[data-network-category]").forEach((tab) => {
    tab.classList.toggle("is-active", tab.dataset.networkCategory === category);
    tab.setAttribute("aria-selected", String(tab.dataset.networkCategory === category));
  });
  if (!offset) panel.innerHTML = '<p class="loading">正在載入' + escapeHTML(NETWORK_LABELS[category]) + '…</p>';
  try {
    const localCategory = { spelling: "spelling", phonetic: "phonetics", sound_pattern: "phonetics" }[category];
    const sort = document.querySelector("[data-network-sort]")?.value || "recommended";
    const query = new URLSearchParams({ word, category, sort, offset: String(offset) });
    if (offset === networkRecommendationLimit) query.set("limit", String(Math.max(1, networkExpandedLimit - networkRecommendationLimit)));
    else if (offset > networkRecommendationLimit) query.set("limit", String(networkExpandedLimit));
    let response;
    if (localCategory === "morphology") {
      query.set("kind", category === "root" ? "root" : category === "prefix" || category === "suffix" ? category : "word_family");
      response = await fetchWithTimeout("/api/vocabulary/explore?" + query, {}, 12000);
    } else if (localCategory === "spelling") {
      response = await fetchWithTimeout("/api/vocabulary/explore?" + query, {}, 12000);
    } else if (localCategory === "phonetics") {
      response = await fetchWithTimeout("/api/vocabulary/explore?" + query, {}, 12000);
    } else {
      response = await fetchWithTimeout("/api/relations", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ word, category }) }, 65000);
    }
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || "關聯資料暫時無法載入。");
    networkRecommendationLimit = data.recommendation_limit || networkRecommendationLimit;
    networkExpandedLimit = data.expanded_limit || networkExpandedLimit;
    const expandButton = result.querySelector("[data-network-expand]");
    if (expandButton) expandButton.hidden = sort === "all" || offset > 0 || !data.has_more;
    if (!localCategory) refreshUsage();
    if (sequence !== networkSequence || requestSequence !== networkRequestSequence || !document.querySelector("#network-content")) return;
    const items = localCategory ? (data.results || []).map((item) => ({ ...item, part_of_speech: [item.pos || item.part_of_speech || item.classification || item.categories?.join(" · ") || item.category || "", item.locale ? item.locale + " variant " + item.pronunciation_variant : ""].filter(Boolean).join(" · "), meaning_zh: item.analysis || (item.normalized_distance != null ? "正規化距離 " + item.normalized_distance + " · 學習排序 " + item.learning_value : "") || item.ipa || item.evidence || "", reason_zh: item.edits?.length ? "拼字操作：" + item.edits.map((edit) => edit.type + " " + (edit.from || "∅") + " → " + (edit.to || "∅")).join("、") : item.difference?.length ? "音素差異：" + item.difference.map((edit) => (edit.from || "∅") + " → " + (edit.to || "∅")).join("、") + " · stress " + (item.stress || []).join(",") + " · word-level (source sense unavailable)" : item.shared_phones?.length ? "共同發音片段：" + item.shared_phones.join(" ") : [item.root ? "共用字根 " + item.root : "", item.evidence || ""].filter(Boolean).join(" · "), source: typeof item.source === "string" ? item.source : item.source?.kind || "curated_root_seed", subtype: item.categories?.join(" · ") || item.category || item.classification || item.kind || "", ipa: item.ipa || "" })) : data.relations;
    const markup = items.length ? '<div class="network-list">' + items.map((item) =>
      '<article class="network-item"><div class="network-item-heading"><button class="network-word" type="button" data-word="' + escapeHTML(item.word) + '">' + escapeHTML(item.word) + '</button><span>' + escapeHTML(item.part_of_speech) + '</span><label><input type="checkbox" data-compare-word="' + escapeHTML(item.word) + '" ' + (compareSelection.has(item.word.toLowerCase()) ? 'checked' : '') + '> 比較</label><label><input type="checkbox" data-learning-word="' + escapeHTML(item.word) + '"> 加入清單</label></div><p>' + escapeHTML(item.meaning_zh) + '</p><p>' + escapeHTML(item.reason_zh) + '</p><div class="network-actions"><span>' + (item.ipa ? escapeHTML(item.ipa) : "IPA：查詢詞條後提供") + '</span><button class="audio-button" type="button" data-speak="' + escapeHTML(item.word) + '" data-accent="us">▶ 發音</button><button class="text-button" type="button" data-save-word="' + escapeHTML(item.word) + '">' + (isSaved(item.word) ? "★ 已收藏" : "☆ 收藏") + '</button><button class="text-button" type="button" data-add-learning="' + escapeHTML(item.word) + '">加入學習</button><button class="text-button" type="button" data-word="' + escapeHTML(item.word) + '">查詢詞條</button></div><small>' + escapeHTML(item.source || "AI") + ' · ' + escapeHTML(item.status || "unverified") + ' · ' + escapeHTML(item.subtype) + ' · ' + escapeHTML((item.ranking_reasons || []).join("；")) + '</small></article>'
    ).join("") + '</div>' + (data.has_more ? '<button class="text-button" type="button" data-network-more="' + escapeHTML(category) + '" data-offset="' + (data.offset + data.limit) + '">載入更多</button>' : '') : '<p class="empty-similar">目前沒有可靠的' + escapeHTML(NETWORK_LABELS[category]) + '候選。</p>';
    if (offset && items.length) {
      const old = panel.querySelector(".network-list");
      const more = panel.querySelector("[data-network-more]");
      if (old) old.insertAdjacentHTML("beforeend", markup.match(/<div class="network-list">([\s\S]*?)<\/div>/)?.[1] || "");
      if (more) more.remove();
      panel.insertAdjacentHTML("beforeend", markup.includes("data-network-more") ? markup.slice(markup.lastIndexOf("<button")) : "");
    } else panel.innerHTML = markup;
  } catch (error) {
    refreshUsage();
    if (sequence === networkSequence && requestSequence === networkRequestSequence) panel.innerHTML = '<p class="formation-error">' + escapeHTML(error.message) + '</p><button class="text-button" data-network-retry="' + escapeHTML(category) + '">重試</button>';
  }
}

async function refreshLearningCollections() {
  const select = document.querySelector("[data-learning-collection]");
  if (!select) return;
  try {
    const data = await (await fetch("/api/learning/collections")).json();
    select.innerHTML = '<option value="">選擇清單</option>' + data.collections.map((c) => '<option value="' + escapeHTML(c.collection_id) + '">' + escapeHTML(c.title) + ' (' + c.items.length + ')</option>').join("");
    if (activeLearningCollection) select.value = activeLearningCollection;
    const current = data.collections.find((c) => c.collection_id === activeLearningCollection);
    const panel = document.querySelector("#learning-items");
    if (panel) panel.innerHTML = current ? '<strong>' + escapeHTML(current.title) + '</strong><div class="word-chips">' + current.items.map((item) => '<span class="word-chip-wrap"><button class="word-chip" data-word="' + escapeHTML(item.word) + '">' + escapeHTML(item.word) + '</button><button class="text-button" data-remove-learning="' + escapeHTML(item.word) + '">移除</button><small>' + escapeHTML(item.source_word) + ' · ' + escapeHTML(item.relation_category) + '</small></span>').join("") + '</div>' : "";
  } catch {}
}
result.addEventListener("change", (event) => {
  const box = event.target.closest("[data-compare-word]");
  if (!box) return;
  const word = box.dataset.compareWord.toLowerCase();
  if (box.checked && compareSelection.size >= 4) { box.checked = false; statusBox.textContent = "比較清單最多 4 個單字。"; statusBox.hidden = false; return; }
  box.checked ? compareSelection.add(word) : compareSelection.delete(word);
});
result.addEventListener("change", (event) => { if (event.target.matches("[data-learning-collection]")) { activeLearningCollection = event.target.value; refreshLearningCollections(); } });
result.addEventListener("change", (event) => { if (event.target.matches("[data-network-sort]")) loadNetwork(currentNetworkWord, document.querySelector("[data-network-category].is-active")?.dataset.networkCategory || "word_family"); });
result.addEventListener("click", async (event) => {
  if (event.target.closest("[data-network-expand]")) loadNetwork(currentNetworkWord, document.querySelector("[data-network-category].is-active")?.dataset.networkCategory || "word_family", networkSequence, networkRecommendationLimit);
  if (event.target.closest("[data-create-collection]")) {
    const title = prompt("學習主題名稱"); if (!title?.trim()) return;
    const response = await fetch("/api/learning/collections", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title: title.trim() }) });
    const data = await response.json(); if (!response.ok) { alert(data.detail || "建立失敗"); return; }
    activeLearningCollection = data.collection_id; await refreshLearningCollections();
  }
  const removeLearning = event.target.closest("[data-remove-learning]");
  if (removeLearning && activeLearningCollection) { await fetch("/api/learning/collections/" + encodeURIComponent(activeLearningCollection) + "/items/" + encodeURIComponent(removeLearning.dataset.removeLearning), { method: "DELETE" }); refreshLearningCollections(); }
  if (event.target.closest("[data-add-selected-learning]")) {
    if (!activeLearningCollection) { alert("請先建立或選擇學習清單。"); return; }
    const words = [...document.querySelectorAll("[data-learning-word]:checked")].map((box) => box.dataset.learningWord);
    for (const word of words) await fetch("/api/learning/collections/" + encodeURIComponent(activeLearningCollection) + "/items", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ word, source_word: currentNetworkWord, relation_category: document.querySelector("[data-network-category].is-active")?.dataset.networkCategory || "word_family" }) });
    document.querySelectorAll("[data-learning-word]:checked").forEach((box) => { box.checked = false; }); refreshLearningCollections();
  }
  const add = event.target.closest("[data-add-learning]");
  if (add) {
    if (!activeLearningCollection) { alert("請先建立或選擇學習清單。"); return; }
    const response = await fetch("/api/learning/collections/" + encodeURIComponent(activeLearningCollection) + "/items", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ word: add.dataset.addLearning, source_word: currentNetworkWord, relation_category: document.querySelector("[data-network-category].is-active")?.dataset.networkCategory || "word_family" }) });
    const data = await response.json(); if (!response.ok) alert(data.detail || "加入失敗"); else { add.textContent = "已加入"; refreshLearningCollections(); }
  }
  if (event.target.closest("[data-export-collection]")) {
    if (!activeLearningCollection) { alert("請先選擇學習清單。"); return; }
    const data = await (await fetch("/api/learning/collections")).json(); const collection = data.collections.find((c) => c.collection_id === activeLearningCollection); if (!collection) return;
    const format = prompt("輸出格式：輸入 text 匯出純文字，其他輸入匯出 JSON", "json"); const body = format?.toLowerCase() === "text" ? collection.items.map((item) => item.word + "\t" + item.source_word + "\t" + item.relation_category).join("\n") : JSON.stringify(collection, null, 2); const ext = format?.toLowerCase() === "text" ? "txt" : "json"; const blob = new Blob([body], { type: "text/plain;charset=utf-8" }); const link = document.createElement("a"); link.href = URL.createObjectURL(blob); link.download = (collection.title || "vocabulary").replace(/[^\w-]+/g, "_") + "." + ext; link.click(); URL.revokeObjectURL(link.href);
  }
  if (event.target.closest("[data-compare]")) {
    const words = [...compareSelection]; if (words.length < 2 || words.length > 4) { alert("請選擇 2–4 個單字比較。"); return; }
    const panel = document.querySelector("#comparison-panel"); panel.hidden = false; panel.innerHTML = '<p class="loading">按需載入所選詞條…</p>';
    try {
      const entries = [];
      for (const word of words) { const response = await fetchWithTimeout("/api/lookup", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ word, include_synonyms: false, include_word_family: false }) }, 65000); const data = await response.json(); if (!response.ok) throw new Error(data.detail || "詞條載入失敗"); entries.push(data.entry); }
      const editComparisons = [];
      for (let i = 0; i < words.length; i++) for (let j = i + 1; j < words.length; j++) { const d = await (await fetch('/api/vocabulary/edit-script?source=' + encodeURIComponent(words[i]) + '&target=' + encodeURIComponent(words[j]))).json(); editComparisons.push(words[i] + ' → ' + words[j] + ': ' + (d.edits || []).map((e) => e.type + ' ' + (e.from || '∅') + '→' + (e.to || '∅')).join(', ')); }
      const phoneResponse = await fetchWithTimeout('/api/vocabulary/phoneme-compare?words=' + encodeURIComponent(words.join(',')) + '&locale=en-US');
      const phoneData = phoneResponse.ok ? await phoneResponse.json() : { variants: {}, pairs: [] };
      const contextResponse = await fetchWithTimeout('/api/vocabulary/comparison-context?words=' + encodeURIComponent(words.join(',')));
      const contextData = contextResponse.ok ? await contextResponse.json() : { collocations: {} };
      const phonemeComparisons = (phoneData.pairs || []).map((pair) => pair.status === 'unknown' ? pair.left + ' / ' + pair.right + ': unknown' : pair.left + ' ' + pair.left_ipa + ' / ' + pair.right + ' ' + pair.right_ipa + ': ' + (pair.difference || []).map((d) => (d.from || '∅') + '→' + (d.to || '∅') + '@' + d.position).join(', ') + (pair.stress_difference ? ' · stress differs' : ' · stress matches') + ' · ' + pair.source);
      window.comparePlayback = entries.map((e) => e.word);
      panel.innerHTML = '<button class="text-button" type="button" data-play-comparison>依序播放所選單字</button><div class="comparison-grid">' + entries.map((e) => { const senses = e.senses || [e]; const variants = phoneData.variants?.[e.word.toLowerCase()] || []; const collocations = contextData.collocations?.[e.word] || []; return '<article class="network-item"><h3>' + escapeHTML(e.word) + '</h3><button class="audio-button" data-speak="' + escapeHTML(e.word) + '" data-accent="uk">▶ 英音瀏覽器 TTS</button> <button class="audio-button" data-speak="' + escapeHTML(e.word) + '" data-accent="us">▶ 美音瀏覽器 TTS</button><p>CMUdict en-US variants: ' + escapeHTML(variants.map((v) => v.ipa + ' (v' + v.variant + ', stress ' + v.stress.map((x) => x.position + ':' + x.level).join('/') + ')').join(' · ') || 'unknown') + '</p><div>' + senses.map((s) => '<p><b>' + escapeHTML(s.part_of_speech || "POS unknown") + '</b> · ' + escapeHTML(s.definition_zh || "中文解釋 unknown") + '<br>UK IPA: unknown（無可靠英式音素來源） · US entry IPA (unverified): ' + escapeHTML(s.pronunciation_us || "unknown") + '<br>搭配：' + escapeHTML([...(s.collocations || []), ...collocations.map((x) => x.word + " (" + x.status + ")")].join(", ") || "unknown") + '<br>' + escapeHTML((s.examples || []).map((x) => x.sentence + (x.translation_zh ? "（" + x.translation_zh + "）" : "")).join(" / ") || "例句 unknown") + '</p>').join("") + '</div><small>詞條來源未完整記錄 · verification unverified</small></article>'; }).join("") + '</div><p>拼字編輯操作（Damerau–Levenshtein）：' + escapeHTML(editComparisons.join("；")) + '</p><p>Pairwise 音素差異與重音：' + escapeHTML(phonemeComparisons.join("；") || "unknown") + '</p><p>CMUdict 僅供 en-US，依 ARPAbet 確定性轉 IPA；英式 IPA 維持 unknown。搭配僅讀取已持久化關聯，不在比較時呼叫模型。</p>';
      refreshUsage();
    } catch (error) { panel.innerHTML = '<p class="formation-error">' + escapeHTML(error.message) + '</p><button class="text-button" type="button" data-compare-retry>重試比較</button>'; }
  }
  if (event.target.closest("[data-compare-retry]")) document.querySelector("[data-compare]")?.click();
  if (event.target.closest("[data-play-comparison]")) {
    const words = window.comparePlayback || []; let index = 0;
    const playNext = () => { if (index >= words.length) return; const utterance = new SpeechSynthesisUtterance(words[index++]); utterance.lang = "en-US"; utterance.onend = playNext; speechSynthesis.speak(utterance); };
    if ("speechSynthesis" in window && "SpeechSynthesisUtterance" in window) { speechSynthesis.cancel(); playNext(); }
  }
});
refreshLearningCollections();

let morphologySequence = 0;
async function runMorphologySearch(term, kind) {
  const panel = document.querySelector("#morphology-results");
  const sequence = ++morphologySequence;
  panel.innerHTML = '<p class="loading">正在依所選方向探索「' + escapeHTML(term) + '」…</p>';
  try {
    const response = await fetchWithTimeout("/api/relations", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ word: term, category: kind }) }, 65000);
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || "關聯探索失敗。");
    if (sequence !== morphologySequence) return;
    const items = data.relations || [];
    panel.innerHTML = items.length ? '<div class="network-list">' + items.map((item) => '<article class="network-item"><div class="network-item-heading"><button class="network-word" type="button" data-word="' + escapeHTML(item.word) + '">' + escapeHTML(item.word) + '</button><span>' + escapeHTML(item.part_of_speech || "") + '</span></div><p>' + escapeHTML(item.meaning_zh || "") + '</p><p>' + escapeHTML(item.reason_zh || "") + '</p><small>來源：' + escapeHTML(item.source?.kind || "model_generated") + ' · ' + escapeHTML(item.status || data.status || "unverified") + ' · ' + escapeHTML(item.subtype || kind) + '</small></article>').join("") + '</div>' : '<p class="empty-similar">此單字目前沒有可靠的「' + escapeHTML(NETWORK_LABELS[kind] || kind) + '」候選；關係不明時不會只靠拼字推定。</p>';
  } catch (error) { if (sequence === morphologySequence) panel.innerHTML = '<p class="formation-error">' + escapeHTML(error.message) + '</p>'; }
}
document.querySelector("#morphology-form").addEventListener("submit", (event) => {
  event.preventDefault();
  runMorphologySearch(document.querySelector("#morphology-term").value.trim(), document.querySelector("#morphology-kind").value);
});
document.querySelector("#morphology-results").addEventListener("click", (event) => {
  const candidate = event.target.closest("[data-word]");
  if (candidate) lookup(candidate.dataset.word, true);
});
result.addEventListener("click", (event) => {
  const more = event.target.closest("[data-network-more]");
  if (more) loadNetwork(input.value.trim(), more.dataset.networkMore, networkSequence, Number(more.dataset.offset));
});
result.addEventListener("click", (event) => {
  const tab = event.target.closest("[data-network-category]");
  if (tab) loadNetwork(input.value.trim(), tab.dataset.networkCategory);
  const retry = event.target.closest("[data-network-retry]");
  if (retry) loadNetwork(input.value.trim(), retry.dataset.networkRetry);
});
result.addEventListener("click", (event) => {
  const back = event.target.closest("[data-network-back]");
  if (!back) return;
  event.stopImmediatePropagation();
  const previous = networkHistory.pop();
  if (!previous) return;
  networkSequence += 1;
  input.value = previous.word;
  result.innerHTML = previous.html;
  window.scrollTo({ top: previous.scrollY, behavior: "smooth" });
  if (previous.focusWord) [...result.querySelectorAll(".network-item [data-word]")].find((node) => node.dataset.word === previous.focusWord)?.focus({ preventScroll: true });
}, true);
result.addEventListener("click", (event) => {
  const candidate = event.target.closest(".network-item [data-word]");
  if (!candidate) return;
  event.stopImmediatePropagation();
  networkHistory.push({ word: input.value.trim(), html: result.innerHTML, scrollY: window.scrollY, focusWord: candidate.dataset.word });
  networkHistory = networkHistory.slice(-20);
  networkSequence += 1;
  lookup(candidate.dataset.word, true);
}, true);

const initialWord = new URLSearchParams(location.search).get("word");
if (initialWord) lookup(initialWord);
