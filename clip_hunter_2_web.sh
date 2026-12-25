# ═══ Clip Hunter · PART 2/2 · web (tools.jsx + launcher) ═══
# Paste the whole block into the Codespaces terminal.

mkdir -p viral_tools/web/src

cat << 'EOF' > viral_tools/web/index.html
<!doctype html>
<html lang="km">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
    <meta name="theme-color" content="#000000" />
    <title>Viral Radar · Clip Hunter</title>
  </head>
  <body style="margin: 0; background: #000">
    <div id="root"></div>
    <script type="module" src="/src/main.jsx"></script>
  </body>
</html>
EOF

cat << 'EOF' > viral_tools/web/package.json
{
  "name": "clip-hunter-web",
  "private": true,
  "type": "module",
  "scripts": {
    "dev": "vite",
    "build": "vite build"
  },
  "dependencies": {
    "react": "^19.2.0",
    "react-dom": "^19.2.0"
  },
  "devDependencies": {
    "vite": "^6.4.5"
  }
}
EOF

cat << 'EOF' > viral_tools/web/vite.config.js
import { defineConfig } from "vite";

const apiPort = process.env.CLIP_API_PORT || "8010";

export default defineConfig({
  esbuild: { jsx: "automatic" },
  server: {
    host: "0.0.0.0",
    port: 5173,
    strictPort: true,
    // Codespaces forwarded URLs end with .app.github.dev
    allowedHosts: [".app.github.dev"],
    hmr: process.env.CODESPACES ? { clientPort: 443 } : undefined,
    // The browser only talks to Vite; API keys stay on the server side.
    proxy: { "/api": { target: `http://127.0.0.1:${apiPort}` } },
  },
});
EOF

cat << 'EOF' > viral_tools/web/src/main.jsx
import React from "react";
import { createRoot } from "react-dom/client";
import ClipHunterTools from "./tools.jsx";

createRoot(document.getElementById("root")).render(<ClipHunterTools />);
EOF

cat << 'EOF' > viral_tools/run.sh
#!/usr/bin/env bash
# Starts the API (background) and the web app (foreground). Ctrl+C stops both.
set -euo pipefail
cd "$(dirname "$0")"
export CLIP_API_PORT="${CLIP_API_PORT:-8010}"
STATUS_URL="http://127.0.0.1:$CLIP_API_PORT/api/v1/clip-hunter/status"

if [ ! -x .venv/bin/python ]; then python3 -m venv .venv; fi
./.venv/bin/python -m pip install -q -r backend/requirements.txt
if [ ! -x web/node_modules/.bin/vite ]; then (cd web && npm install --no-audit --no-fund); fi
if [ ! -f backend/.env ]; then cp backend/.env.example backend/.env; fi

if curl -fs "$STATUS_URL" >/dev/null 2>&1; then
  echo "❌ Port $CLIP_API_PORT already runs a Clip Hunter API. Stop it first."
  exit 1
fi

./.venv/bin/python -m uvicorn clip_api:app --app-dir backend \
  --host 127.0.0.1 --port "$CLIP_API_PORT" > api.log 2>&1 &
API_PID=$!
trap 'kill "$API_PID" 2>/dev/null || true' EXIT

for _ in $(seq 1 30); do
  if curl -fs "$STATUS_URL" >/dev/null 2>&1; then break; fi
  if ! kill -0 "$API_PID" 2>/dev/null; then break; fi
  sleep 1
done

if ! kill -0 "$API_PID" 2>/dev/null || ! curl -fs "$STATUS_URL" >/dev/null 2>&1; then
  echo "❌ API did not start. Last lines of api.log:"
  tail -n 25 api.log
  exit 1
fi

echo "✅ API ready: $(curl -fs "$STATUS_URL")"
echo "👉 Port 5173 is configured to auto-forward as Public in VS Code."
if [ -n "${CODESPACE_NAME:-}" ]; then
  echo "🌐 Codespaces link: https://${CODESPACE_NAME}-5173.app.github.dev"
fi
echo "ℹ️ API port $CLIP_API_PORT is not forwarded directly."
cd web
npm run dev
EOF

cat << 'EOF' > viral_tools/web/src/tools.jsx
// tools.jsx : VIRAL RADAR · Clip Hunter
// Needs only React. Talks to backend/clip_api.py through `apiBase`.
import React, { useCallback, useEffect, useRef, useState } from "react";

const STORE_KEY = "viralRadar.clipHunter.v1";
const LAST_SEARCH_KEY = `${STORE_KEY}.lastSearch`;
const SUGGESTIONS_CACHE_KEY = `${STORE_KEY}.suggestions`;

const FEEDBACK_REASONS = {
  liked: [
    ["plot_twist", "Clear plot twist"],
    ["high_absurdity", "High absurdity"],
    ["instant_karma", "Instant karma"],
    ["chain_reaction", "Chain reaction"],
    ["good_pacing", "Good 5–15s pacing"],
  ],
  disliked: [
    ["generic_random", "Generic/random"],
    ["predictable", "Too predictable"],
    ["no_twist", "No real twist"],
    ["compilation_long", "Compilation/too long"],
    ["unsafe_injury", "Risky/injury"],
    ["watermark_repost", "Watermark/repost"],
  ],
};

const RANKING_PRESET = {
  query: "funny fail plot twist caught camera",
  category: "funny_fails",
  overrides: {
    timeWindow: "7d",
    topN: 5,
    minSeconds: 5,
    maxSeconds: 15,
    singleClipOnly: true,
    region: "US",
  },
};

/* ---------- presets (edit these to change the defaults) ---------- */

const CATEGORIES = [
  {
    id: "auto", icon: "✨", label: "Auto", seed: "", guidance: "", brief: "",
    exclude: "compilation, reaction",
  },
  {
    id: "funny_fails", icon: "🤣", label: "Funny Fails",
    seed: "funny fail caught on camera",
    guidance: "A real, unplanned funny fail with metadata clues of a high-contrast reversal, instant karma, or absurd chain reaction. Skip generic slips with no twist and unsafe stunts.",
    brief: "ចង់បាន fail ពិតៗដែលមានសញ្ញាថា ចាប់ផ្ដើមដោយទំនុកចិត្ត រួចបែរជាលទ្ធផលផ្ទុយ ឬមានខ្សែសង្វាក់ហេតុការណ៍ចម្លែក។ រំលងការរអិលដួលធម្មតា និង clip ដែលមានហានិភ័យ របួសធ្ងន់ ឬឈាម។",
    exclude: "compilation, reaction, prank, skit, ai generated, gameplay",
  },
  {
    id: "animals", icon: "🐶", label: "Animals", seed: "funny pet moment",
    guidance: "One real, funny or surprising animal moment.",
    brief: "ចង់បានសត្វធ្វើរឿងគួរឲ្យអស់សំណើច ឬភ្ញាក់ផ្អើល ជា clip ពិត។ មិនយក clip ដែលសត្វត្រូវគេធ្វើបាប។",
    exclude: "compilation, reaction, ai generated, cartoon",
  },
  {
    id: "unexpected", icon: "😲", label: "Unexpected",
    seed: "unexpected ending caught on camera",
    guidance: "A real moment with a surprising twist at the end.",
    brief: "ចង់បាន clip ពិត ដែលចុងបញ្ចប់ធ្វើឲ្យភ្ញាក់ផ្អើល។ មិនយកឈុតកាត់ពីកុន។",
    exclude: "compilation, reaction, ai generated, movie scene, skit",
  },
  {
    id: "sports", icon: "⚽", label: "Sports", seed: "sports fail moment",
    guidance: "One real sports moment: a funny fail or a jaw-dropping play.",
    brief: "ចង់បានឈុតកីឡាពិត តែមួយឈុត៖ fail គួរឲ្យអស់សំណើច ឬការលេងដ៏អស្ចារ្យ។",
    exclude: "compilation, reaction, gameplay, fifa, podcast",
  },
  {
    id: "satisfying", icon: "🫧", label: "Satisfying", seed: "oddly satisfying moment",
    guidance: "A visually satisfying real process or moment.",
    brief: "ចង់បានឈុតការងារពិត ដែលមើលហើយស្កប់ចិត្ត។",
    exclude: "compilation, reaction, ai generated, animation",
  },
  {
    id: "skills", icon: "🔥", label: "Skills", seed: "amazing skill caught on camera",
    guidance: "A real person showing an impressive skill.",
    brief: "ចង់បានមនុស្សពិតបង្ហាញជំនាញពូកែគួរឲ្យកោតសរសើរ។",
    exclude: "compilation, reaction, ai generated, tutorial",
  },
  {
    id: "gaming", icon: "🎮", label: "Gaming", seed: "funny gaming fail clip",
    guidance: "One funny or incredible in-game moment.",
    brief: "ចង់បានឈុត game គួរឲ្យអស់សំណើច ឬអស្ចារ្យ តែមួយឈុត។",
    exclude: "compilation, reaction, tutorial, walkthrough, trailer",
  },
  {
    id: "wholesome", icon: "💖", label: "Wholesome",
    seed: "wholesome moment caught on camera",
    guidance: "A genuine heart-warming moment.",
    brief: "ចង់បានឈុតពិតដែលកក់ក្ដៅបេះដូង។ មិនយកឈុតរៀបចំដើម្បីយក view។",
    exclude: "compilation, reaction, ai generated, skit",
  },
  {
    id: "food", icon: "🍜", label: "Food", seed: "street food making",
    guidance: "A short, visual food moment: street food or cooking.",
    brief: "ចង់បានឈុតធ្វើម្ហូប ឬ street food ដែលគួរឲ្យចាប់អារម្មណ៍។",
    exclude: "compilation, reaction, mukbang, review",
  },
];

const COMMANDS = [
  { text: "/top 5 funny fail plot twist this week", cat: "funny_fails", about: "Funny fail មាន plot twist ក្នុង 7 ថ្ងៃ" },
  { text: "/top 5 funny pets today", cat: "animals", about: "សត្វកំប្លែង ក្នុង 24 ម៉ោង" },
  { text: "/top 5 unexpected moments this week", cat: "unexpected", about: "ចុងបញ្ចប់ភ្ញាក់ផ្អើល" },
  { text: "/top 10 sports fails this week", cat: "sports", about: "Fail ក្នុងវិស័យកីឡា" },
  { text: "/top 5 oddly satisfying this week", cat: "satisfying", about: "មើលហើយស្កប់ចិត្ត" },
  { text: "/top 5 amazing skills this week", cat: "skills", about: "ជំនាញអស្ចារ្យរបស់មនុស្សពិត" },
  { text: "/top 5 gaming fails today", cat: "gaming", about: "ឈុត game កំប្លែង" },
  { text: "/top 5 wholesome moments this week", cat: "wholesome", about: "ឈុតកក់ក្ដៅបេះដូង" },
  { text: "/top 5 street food this week", cat: "food", about: "Street food គួរឲ្យចាប់អារម្មណ៍" },
];

const BRIEF_CHIPS = [
  "តែ clip ពិត មិនមែន AI ឬ CGI",
  "មួយឈុតច្បាស់ៗ មិនមែនកាត់ផ្គុំច្រើនឈុត",
  "គ្មានរបួសធ្ងន់ ឬហិង្សា",
  "គ្មាន reaction ឬមនុស្សនិយាយពន្យល់ពីលើ",
  "មើលយល់ ទោះមិនចេះភាសា",
];

const WINDOWS = [["24h", "24 ម៉ោង"], ["7d", "7 ថ្ងៃ"], ["30d", "30 ថ្ងៃ"], ["any", "ទាំងអស់"]];
const WIDER = { "24h": "7d", "7d": "30d", "30d": "any" };
const TABS = [["hunt", "🎯", "Hunt"], ["commands", "⚡", "Commands"], ["saved", "★", "Saved"], ["system", "⚙", "System"]];
const SITES = [
  ["YouTube", "https://www.youtube.com/results?search_query="],
  ["TikTok", "https://www.tiktok.com/search/video?q="],
  ["Facebook", "https://www.facebook.com/search/videos/?q="],
];

const DROP_LABELS = {
  blocked: "អ្នកបាន 👎 ពីមុន",
  no_duration: "មិនដឹងប្រវែង",
  too_long: "វែងពេក",
  too_old: "ចាស់ជាងពេលដែលកំណត់",
  low_views: "views តិចពេក",
  excluded_word: "មានពាក្យហាម",
  compilation: "មើលទៅជា compilation",
  duplicate: "ស្ទួន (re-upload)",
  too_short: "ខ្លីពេក",
};

const WARNING_LABELS = {
  llm_not_configured: "AI មិនទាន់ configure ដូច្នេះ clips មិនទាន់បានពិនិត្យទេ",
  planner_failed: "AI រៀបផែនការមិនបាន ប្រើពាក្យគន្លឹះផ្ទាល់ជំនួស",
  judge_failed: "AI ពិនិត្យមិនបានអស់។ clip ដែលមិនបានពិនិត្យ មិនចូល Top ទេ",
  judge_incomplete: "AI រំលង clip ខ្លះ។ clip ទាំងនោះមិនចូល Top ទេ",
  platform_not_configured: "Platform នេះមិនទាន់មាន key",
  youtube_partial: "YouTube search ខ្លះបរាជ័យ",
  youtube_failed: "YouTube បរាជ័យ",
  tiktok_failed: "TikTok បរាជ័យ",
  comments_unavailable: "YouTube comments មិនអាចទាញបានសម្រាប់ clip ខ្លះ—AI ប្រើ metadata ជំនួស",
};

const OFFLINE_TEXT = "ភ្ជាប់ backend មិនបាន។ ពិនិត្យថា run.sh កំពុងដំណើរការ ហើយមើល viral_tools/api.log";

const DEFAULT_STORE = {
  category: "auto",
  replyLang: "km",
  filters: {
    timeWindow: "7d", topN: 5, minSeconds: 0, maxSeconds: 60, minScore: 70, minViews: 0,
    singleClipOnly: true, platforms: ["youtube"], region: "", includeComments: true,
  },
  briefs: {},
  excludes: {},
  feedback: {},
  blocked: [],
  saved: [],
  history: [],
};

/* ---------- helpers ---------- */

function loadStore() {
  try {
    const raw = JSON.parse(window.localStorage.getItem(STORE_KEY)) || {};
    return { ...DEFAULT_STORE, ...raw, filters: { ...DEFAULT_STORE.filters, ...raw.filters } };
  } catch {
    return DEFAULT_STORE;
  }
}

function loadLastSearch() {
  try {
    const saved = JSON.parse(window.localStorage.getItem(LAST_SEARCH_KEY));
    const data = saved?.data;
    if (
      typeof saved?.query !== "string" ||
      !data?.plan ||
      !data?.effective ||
      !data?.stats ||
      !Array.isArray(data.results) ||
      !Array.isArray(data.more) ||
      !Array.isArray(data.rejected) ||
      !Array.isArray(data.unverified) ||
      !Array.isArray(data.warnings) ||
      !Array.isArray(data.filtered?.items)
    ) return null;
    return saved;
  } catch {
    return null;
  }
}

function saveLastSearch(data) {
  try {
    window.localStorage.setItem(LAST_SEARCH_KEY, JSON.stringify({ query: data.query, data }));
    return true;
  } catch {
    return false;
  }
}

function clearLastSearch() {
  try {
    window.localStorage.removeItem(LAST_SEARCH_KEY);
    return true;
  } catch {
    return false;
  }
}

function localDateKey() {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
}

function loadSuggestionCache() {
  try {
    const saved = JSON.parse(window.localStorage.getItem(SUGGESTIONS_CACHE_KEY));
    if (
      saved?.date !== localDateKey() ||
      !Array.isArray(saved.suggestions) ||
      saved.suggestions.some((idea) => (
        typeof idea?.topic !== "string" ||
        typeof idea?.query !== "string" ||
        !idea.query.trim()
      ))
    ) return null;
    return saved.suggestions;
  } catch {
    return null;
  }
}

function saveSuggestionCache(suggestions) {
  try {
    window.localStorage.setItem(SUGGESTIONS_CACHE_KEY, JSON.stringify({
      date: localDateKey(),
      suggestions,
    }));
    return true;
  } catch {
    return false;
  }
}

function clearSuggestionCache() {
  try {
    window.localStorage.removeItem(SUGGESTIONS_CACHE_KEY);
    return true;
  } catch {
    return false;
  }
}

const categoryById = (id) => CATEGORIES.find((c) => c.id === id) || CATEGORIES[0];
const briefOf = (store, cat) => store.briefs[cat.id] ?? cat.brief;
const excludeOf = (store, cat) => store.excludes[cat.id] ?? cat.exclude;
const windowLabel = (id) => (WINDOWS.find(([key]) => key === id) || [id, id])[1];
const lengthLabel = (s) => (s < 120 ? `≤${s}s` : `≤${s / 60} នាទី`);
const splitWords = (text) => text.split(/[,\n]/).map((w) => w.trim()).filter(Boolean).slice(0, 30);
const safeUrl = (url) => (/^https:\/\/(www\.)?(youtube\.com|tiktok\.com)\//.test(url || "") ? url : "#");

function compact(n) {
  if (n === null || n === undefined) return "-";
  return new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 }).format(n);
}

function clockText(seconds) {
  if (!seconds) return "?";
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

function ago(iso) {
  const hours = (Date.now() - Date.parse(iso)) / 36e5;
  if (!Number.isFinite(hours)) return "";
  if (hours < 1) return "ទើបតែ";
  if (hours < 48) return `${Math.round(hours)} ម៉ោងមុន`;
  return `${Math.round(hours / 24)} ថ្ងៃមុន`;
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const area = document.createElement("textarea");
    area.value = text;
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch {
      ok = false;
    }
    area.remove();
    return ok;
  }
}

function errorText(status, body) {
  const detail = body?.detail;
  if (Array.isArray(detail)) {
    return "Request មិនត្រឹមត្រូវ៖ " + detail.map((d) => `${d.loc?.at(-1)}: ${d.msg}`).join(", ");
  }
  if (detail?.message) return detail.message;
  if (typeof detail === "string") return detail;
  return `Backend ឆ្លើយ HTTP ${status}។ ${OFFLINE_TEXT}`;
}

function buildRequest(text, categoryId, store, overrides, ignoreTimeWords) {
  const cat = categoryById(categoryId);
  const f = { ...store.filters, ...overrides };
  const learned = store.feedback[cat.id] || { liked: [], disliked: [] };
  return {
    query: text,
    category: cat.id,
    category_guidance: cat.guidance,
    seed_query: cat.seed,
    instruction: briefOf(store, cat),
    exclude_words: splitWords(excludeOf(store, cat)),
    platforms: f.platforms,
    time_window: f.timeWindow,
    ignore_time_words: ignoreTimeWords,
    max_seconds: f.maxSeconds,
    min_seconds: f.minSeconds,
    top_n: f.topN,
    min_score: f.minScore,
    min_views: f.minViews,
    single_clip_only: f.singleClipOnly,
    region: f.region,
    reply_language: store.replyLang,
    liked: learned.liked.map((x) => ({ title: x.title, reasons: x.reasons || [] })),
    disliked: learned.disliked.map((x) => ({ title: x.title, reasons: x.reasons || [] })),
    blocked_ids: store.blocked,
    include_comments: f.includeComments,
  };
}

/* ---------- small components ---------- */

function Choice({ label, value, options, onChange }) {
  return (
    <div className="ch-field">
      <span className="ch-label">{label}</span>
      <div className="ch-chips" role="group" aria-label={label}>
        {options.map(([key, text]) => (
          <button type="button" key={key} className="ch-chip" aria-pressed={value === key} onClick={() => onChange(key)}>
            {text}
          </button>
        ))}
      </div>
    </div>
  );
}

function Fold({ title, count, children, startOpen }) {
  if (count === 0) return null;
  return (
    <details className="ch-fold" open={startOpen || undefined}>
      <summary>
        {title} {count === undefined ? null : <b>({count})</b>}
      </summary>
      <div className="ch-fold-body">{children}</div>
    </details>
  );
}

function ClipCard({ clip, rank, liked, hidden, saved, onVote, onSave, onCopy }) {
  const judged = typeof clip.match_score === "number";
  return (
    <article className={hidden ? "ch-panel ch-card is-hidden" : "ch-panel ch-card"}>
      <div className="ch-card-top">
        <a className="ch-thumb" href={safeUrl(clip.url)} target="_blank" rel="noreferrer" aria-label={`បើក ${clip.title}`}>
          {clip.thumbnail ? (
            <img src={clip.thumbnail} alt="" loading="lazy" referrerPolicy="no-referrer"
              onError={(e) => { e.currentTarget.style.display = "none"; }} />
          ) : null}
          <span className="ch-dur">{clockText(clip.duration_seconds)}</span>
        </a>
        <div className="ch-info">
          {clip.hook ? <p className="ch-hook">🔎 Hook៖ {clip.hook}</p> : null}
          <div className="ch-tags">
            {rank ? <span className="ch-rank">#{rank}</span> : null}
            <span className="ch-platform">{clip.platform === "tiktok" ? "TikTok" : "YouTube"}</span>
            {clip.visual_status ? <span className="ch-status">{clip.visual_status}</span> : null}
          </div>
          <h3>{clip.title}</h3>
          <p className="ch-meta">{clip.channel}</p>
          <p className="ch-meta">👁 {compact(clip.views)} · ⚡ {compact(clip.views_per_hour)}/h · {ago(clip.published_at)}</p>
        </div>
      </div>
      {judged ? (
        <div className="ch-score">
          <span>AI match <b>{clip.match_score}</b></span>
          <span className="ch-bar"><span style={{ width: `${clip.match_score}%` }} /></span>
          <span>Viral <b>{clip.viral_score}</b></span>
        </div>
      ) : (
        <p className="ch-warn">⚠ AI មិនទាន់ពិនិត្យ អាចខុសគោលដៅ</p>
      )}
      {clip.twist_hypothesis || clip.reason ? (
        <p className="ch-reason">🧠 {clip.twist_hypothesis || clip.reason}</p>
      ) : null}
      <Fold title="💬 YouTube top comments ដែល AI បានឃើញ" count={clip.top_comments?.length}>
        {clip.top_comments?.map((comment, index) => (
          <p className="ch-meta" key={`${index}-${comment}`}>“{comment}”</p>
        ))}
      </Fold>
      {clip.visual_check ? <p className="ch-meta">👀 ពេលមើល សូមផ្ទៀងផ្ទាត់៖ {clip.visual_check}</p> : null}
      {clip.risk_note ? <p className="ch-warn">⚠ {clip.risk_note}</p> : null}
      {clip.edit_idea ? <p className="ch-meta">🎬 Edit idea៖ {clip.edit_idea}</p> : null}
      {clip.violates?.length ? <p className="ch-violates">✕ {clip.violates.join(" · ")}</p> : null}
      {hidden ? <p className="ch-warn">👎 នឹងមិនបង្ហាញក្នុងការស្វែងរកក្រោយទេ (ចុច 👎 ម្ដងទៀតដើម្បី undo)</p> : null}
      <div className="ch-actions">
        <a className="ch-btn primary" href={safeUrl(clip.url)} target="_blank" rel="noreferrer">▶ មើល</a>
        <button type="button" className="ch-btn" onClick={() => onCopy(clip.url, "Copy link រួច")}>⧉ Link</button>
        <button type="button" className="ch-btn icon" aria-pressed={saved} aria-label="រក្សាទុក" onClick={() => onSave(clip)}>
          {saved ? "★" : "☆"}
        </button>
        {onVote ? (
          <>
            <button type="button" className="ch-btn icon" aria-pressed={liked} aria-label="ត្រូវគោលដៅ" onClick={() => onVote(clip, "liked")}>👍</button>
            <button type="button" className="ch-btn icon" aria-pressed={hidden} aria-label="ខុសគោលដៅ" onClick={() => onVote(clip, "disliked")}>👎</button>
          </>
        ) : null}
      </div>
    </article>
  );
}

function PlanPanel({ data, onEditBrief }) {
  const { plan, effective, stats } = data;
  const queries = [...new Set(effective.platforms.flatMap((p) => (p === "tiktok" ? plan.tiktok_queries : plan.youtube_queries)))];
  return (
    <section className="ch-panel">
      <h2 className="ch-h2">{plan.source === "ai" ? "🧠 AI យល់ថាអ្នកចង់បាន" : "🔤 ស្វែងរកតាមពាក្យគន្លឹះ (មិនបានប្រើ AI)"}</h2>
      <p>{plan.intent}</p>
      {plan.must_have.length ? (
        <ul className="ch-rules ok">{plan.must_have.map((rule) => <li key={rule}>{rule}</li>)}</ul>
      ) : null}
      {plan.must_not.length ? (
        <ul className="ch-rules no">{plan.must_not.map((rule) => <li key={rule}>{rule}</li>)}</ul>
      ) : null}
      <p className="ch-meta">🔍 Exact Search Queries៖ {queries.join(" | ")}</p>
      <p className="ch-meta">
        {windowLabel(effective.time_window)} · Top {effective.top_n} · {effective.min_seconds ? `${effective.min_seconds}–${effective.max_seconds}s` : lengthLabel(effective.max_seconds)} · match ≥{effective.min_score}
        {effective.from_query.length ? " (ខ្លះយកពីពាក្យក្នុងសំណើរបស់អ្នក)" : ""}
      </p>
      <p className="ch-meta">
        រកឃើញ {stats.found} → ឆ្លង filter {stats.after_filters} → AI ពិនិត្យ {stats.ai_checked} → ត្រូវគោលដៅ {stats.matched}
      </p>
      <button type="button" className="ch-link" onClick={onEditBrief}>AI យល់ខុស? កែ AI Brief ↑</button>
    </section>
  );
}

/* ---------- main ---------- */

export default function ClipHunterTools({ apiBase = "/api/v1/clip-hunter" }) {
  const [store, setStore] = useState(loadStore);
  const [lastSearch] = useState(loadLastSearch);
  const [tab, setTab] = useState("hunt");
  const [query, setQuery] = useState(() => lastSearch?.query ?? "");
  const [data, setData] = useState(() => lastSearch?.data ?? null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [startedAt, setStartedAt] = useState(0);
  const [elapsed, setElapsed] = useState(0);
  const [viewScore, setViewScore] = useState(null);
  const [commandFilter, setCommandFilter] = useState("");
  const [status, setStatus] = useState(null);
  const [toast, setToast] = useState("");
  const [confirmReset, setConfirmReset] = useState(false);
  const [pendingFeedback, setPendingFeedback] = useState(null);
  const [selectedFeedbackReasons, setSelectedFeedbackReasons] = useState([]);
  const [suggestions, setSuggestions] = useState(() => loadSuggestionCache() || []);
  const [suggestionStatus, setSuggestionStatus] = useState(() => loadSuggestionCache() ? "ready" : "idle");
  const [suggestionError, setSuggestionError] = useState("");
  const [suggestionCacheWarning, setSuggestionCacheWarning] = useState(false);
  const abortRef = useRef(null);
  const briefRef = useRef(null);
  const toastTimer = useRef(0);
  const suggestionsInFlight = useRef(false);

  const cat = categoryById(store.category);
  const filters = store.filters;
  const learned = store.feedback[cat.id] || { liked: [], disliked: [] };

  useEffect(() => {
    try {
      window.localStorage.setItem(STORE_KEY, JSON.stringify(store));
    } catch {
      /* private mode or full storage: the app still works for this visit */
    }
  }, [store]);

  const refreshStatus = useCallback(async () => {
    try {
      const response = await fetch(`${apiBase}/status`);
      if (!response.ok) throw new Error("offline");
      setStatus({ ...(await response.json()), online: true });
    } catch {
      setStatus({ online: false });
    }
  }, [apiBase]);

  useEffect(() => { refreshStatus(); }, [refreshStatus]);
  useEffect(() => () => {
    abortRef.current?.abort();
    clearTimeout(toastTimer.current);
  }, []);
  useEffect(() => {
    if (!loading) return undefined;
    setElapsed(0);
    const timer = setInterval(() => setElapsed(Math.floor((Date.now() - startedAt) / 1000)), 500);
    return () => clearInterval(timer);
  }, [loading, startedAt]);

  const notify = (message) => {
    setToast(message);
    clearTimeout(toastTimer.current);
    toastTimer.current = setTimeout(() => setToast(""), 1800);
  };
  const copy = async (text, done = "Copy រួច") => notify((await copyText(text)) ? done : "Copy មិនបាន");

  const patch = (changes) => setStore((s) => ({ ...s, ...changes }));
  const setFilter = (key, value) => setStore((s) => ({ ...s, filters: { ...s.filters, [key]: value } }));
  const setCategoryText = (field, text) => setStore((s) => ({ ...s, [field]: { ...s[field], [cat.id]: text } }));

  const resetCategoryText = () => setStore((s) => {
    const briefs = { ...s.briefs };
    const excludes = { ...s.excludes };
    delete briefs[cat.id];
    delete excludes[cat.id];
    return { ...s, briefs, excludes };
  });

  const addToBrief = (line) => {
    const current = briefOf(store, cat);
    if (!current.includes(line)) {
      setCategoryText("briefs", `${current}${current ? "\n" : ""}${line}`.slice(0, 2000));
    }
  };

  const togglePlatform = (name) => {
    const on = filters.platforms.includes(name);
    const next = on ? filters.platforms.filter((p) => p !== name) : [...filters.platforms, name];
    if (next.length) setFilter("platforms", next);
  };

  const beginFeedback = (clip, kind, categoryId) => {
    const existing = (store.feedback[categoryId]?.[kind] || []).find((item) => item.id === clip.id);
    setPendingFeedback({ clip, kind, categoryId });
    setSelectedFeedbackReasons(existing?.reasons || []);
  };

  const saveFeedback = () => {
    if (!pendingFeedback || !selectedFeedbackReasons.length) return;
    const { clip, kind, categoryId } = pendingFeedback;
    setStore((s) => {
      const before = s.feedback[categoryId] || { liked: [], disliked: [] };
      const without = (list) => list.filter((item) => item.id !== clip.id);
      const next = { liked: without(before.liked), disliked: without(before.disliked) };
      next[kind] = [{
        id: clip.id,
        title: clip.title.slice(0, 160),
        reasons: selectedFeedbackReasons,
      }, ...next[kind]].slice(0, 30);
      let blocked = s.blocked.filter((id) => id !== clip.id);
      if (kind === "disliked") blocked = [clip.id, ...blocked].slice(0, 500);
      return { ...s, blocked, feedback: { ...s.feedback, [categoryId]: next } };
    });
    setPendingFeedback(null);
    setSelectedFeedbackReasons([]);
  };

  const removeFeedback = () => {
    if (!pendingFeedback) return;
    const { clip, categoryId } = pendingFeedback;
    setStore((s) => {
      const before = s.feedback[categoryId] || { liked: [], disliked: [] };
      const without = (list) => list.filter((item) => item.id !== clip.id);
      return {
        ...s,
        blocked: s.blocked.filter((id) => id !== clip.id),
        feedback: {
          ...s.feedback,
          [categoryId]: { liked: without(before.liked), disliked: without(before.disliked) },
        },
      };
    });
    setPendingFeedback(null);
    setSelectedFeedbackReasons([]);
  };

  const toggleSave = (clip) => setStore((s) => ({
    ...s,
    saved: s.saved.some((x) => x.id === clip.id)
      ? s.saved.filter((x) => x.id !== clip.id)
      : [clip, ...s.saved].slice(0, 100),
  }));

  const cancel = () => {
    abortRef.current?.abort();
    abortRef.current = null;
    setLoading(false);
  };

  const applyRankingPreset = () => {
    setStore((s) => ({
      ...s,
      category: RANKING_PRESET.category,
      filters: { ...s.filters, ...RANKING_PRESET.overrides },
    }));
    setQuery(RANKING_PRESET.query);
    notify("បានជ្រើស Plot-Twist Ranking preset · 5–15s · US");
  };

  async function requestSuggestions({ refresh = false } = {}) {
    const cached = refresh ? null : loadSuggestionCache();
    if (cached) {
      setSuggestions(cached);
      setSuggestionStatus("ready");
      return;
    }
    if (suggestionsInFlight.current) return;
    suggestionsInFlight.current = true;
    setSuggestionStatus("loading");
    setSuggestionError("");
    setSuggestionCacheWarning(false);
    const learnedExamples = Object.values(store.feedback).flatMap((feedback) => feedback.liked || []);
    const avoidedExamples = Object.values(store.feedback).flatMap((feedback) => feedback.disliked || []);
    try {
      const response = await fetch(`${apiBase}/suggestions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          history: store.history.slice(0, 10).map((item) => item.text),
          saved: store.saved.slice(0, 10).map((item) => item.title),
          liked: learnedExamples.slice(0, 20).map(({ title, reasons = [] }) => ({ title, reasons })),
          disliked: avoidedExamples.slice(0, 20).map(({ title, reasons = [] }) => ({ title, reasons })),
          reply_language: store.replyLang,
        }),
      });
      const body = await response.json().catch(() => null);
      if (!response.ok || !Array.isArray(body?.suggestions)) {
        throw new Error(errorText(response.status, body));
      }
      setSuggestions(body.suggestions);
      setSuggestionStatus("ready");
      setSuggestionCacheWarning(!saveSuggestionCache(body.suggestions));
    } catch (err) {
      setSuggestionError(err instanceof TypeError ? OFFLINE_TEXT : err.message);
      setSuggestionStatus("error");
    } finally {
      suggestionsInFlight.current = false;
    }
  }

  useEffect(() => {
    if (tab === "commands" && suggestionStatus === "idle") requestSuggestions();
  }, [tab]);

  async function runSearch({ text = query, categoryId = store.category, overrides = {}, ignoreTimeWords = false } = {}) {
    const wanted = text.trim();
    setTab("hunt");
    if (wanted.length < 2) {
      setError("សូមសរសេរថាចង់បាន clip អ្វី ឬជ្រើស command មួយ");
      return;
    }
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setQuery(wanted);
    patch({ category: categoryId });
    setError("");
    setData(null);
    setViewScore(null);
    setStartedAt(Date.now());
    setLoading(true);
    try {
      const response = await fetch(`${apiBase}/search`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(buildRequest(wanted, categoryId, store, overrides, ignoreTimeWords)),
        signal: controller.signal,
      });
      const body = await response.json().catch(() => null);
      if (!response.ok || !body) throw new Error(errorText(response.status, body));
      if (abortRef.current !== controller) return;
      const result = { ...body, query: wanted, categoryId, overrides };
      setData(result);
      if (!saveLastSearch(result)) {
        notify("Results បង្ហាញបាន តែរក្សាទុកក្នុង browser មិនបាន");
      }
      setStore((s) => ({
        ...s,
        history: [{ text: wanted, cat: categoryId }, ...s.history.filter((h) => h.text !== wanted)].slice(0, 10),
      }));
    } catch (err) {
      if (err.name !== "AbortError" && abortRef.current === controller) {
        setError(err instanceof TypeError ? OFFLINE_TEXT : err.message);
      }
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
        setLoading(false);
        refreshStatus();
      }
    }
  }

  const editCommand = (text, categoryId) => {
    setQuery(text);
    patch({ category: categoryId });
    setTab("hunt");
  };

  const focusBrief = () => {
    briefRef.current?.scrollIntoView({ behavior: "smooth", block: "center" });
    briefRef.current?.focus({ preventScroll: true });
  };

  /* The threshold can be re-applied here for free: every scored clip is already loaded. */
  let view = null;
  if (data) {
    const threshold = viewScore ?? data.effective.min_score;
    const scored = [...data.results, ...data.more, ...data.rejected]
      .sort((a, b) => b.final_score - a.final_score || b.match_score - a.match_score);
    const matched = scored.filter((c) => c.match_score >= threshold);
    view = {
      threshold,
      top: matched.slice(0, data.effective.top_n),
      more: matched.slice(data.effective.top_n),
      rejected: scored.filter((c) => c.match_score < threshold).sort((a, b) => b.match_score - a.match_score),
    };
  }

  const card = (clip, rank) => (
    <ClipCard
      key={clip.id}
      clip={clip}
      rank={rank}
      liked={Boolean(store.feedback[data.categoryId]?.liked.some((x) => x.id === clip.id))}
      hidden={store.blocked.includes(clip.id)}
      saved={store.saved.some((x) => x.id === clip.id)}
      onVote={(c, kind) => beginFeedback(c, kind, data.categoryId)}
      onSave={toggleSave}
      onCopy={copy}
    />
  );

  const linkList = (clips) => clips.map((c, i) => `${i + 1}. ${c.title}\n${c.url}`).join("\n\n");

  function renderResults() {
    const lower = Math.max(50, view.threshold - 10);
    const canLower = view.rejected.some((c) => c.match_score >= lower);
    const wider = WIDER[data.effective.time_window];
    const visibleTop = view.top.filter((c) => !store.blocked.includes(c.id));
    const manual = data.plan.youtube_queries.slice(0, 2);
    return (
      <>
        <PlanPanel data={data} onEditBrief={focusBrief} />
        {data.warnings.map((w) => (
          <p className="ch-panel ch-warn" key={w.code + w.detail}>
            ⚠ {WARNING_LABELS[w.code] || w.code}
            {w.detail ? <span className="ch-meta">{w.detail}</span> : null}
          </p>
        ))}
        {view.top.length < data.effective.top_n ? (
          <section className="ch-panel ch-short">
            <p><b>រកបាន {view.top.length}/{data.effective.top_n} ដែលត្រូវគោលដៅ។</b> មិនបំពេញចំនួនដោយ clips random ទេ។</p>
            {canLower ? (
              <button type="button" className="ch-btn" onClick={() => setViewScore(lower)}>
                មើល clips ពិន្ទុ ≥{lower} (មិនអស់ quota)
              </button>
            ) : null}
            {wider ? (
              <button type="button" className="ch-btn" onClick={() => runSearch({
                text: data.query, categoryId: data.categoryId,
                overrides: { ...data.overrides, timeWindow: wider }, ignoreTimeWords: true,
              })}>
                ស្វែងរកថ្មី៖ {windowLabel(wider)}
              </button>
            ) : null}
          </section>
        ) : null}
        {viewScore !== null ? (
          <button type="button" className="ch-link" onClick={() => setViewScore(null)}>
            កំពុងបង្ហាញពិន្ទុ ≥{viewScore} · ត្រឡប់ទៅ ≥{data.effective.min_score}
          </button>
        ) : null}
        {view.top.map((clip, index) => card(clip, index + 1))}
        {visibleTop.length ? (
          <button type="button" className="ch-btn primary" onClick={() => copy(linkList(visibleTop), "Copy links រួច")}>
            ⧉ Copy links ទាំងអស់ ({visibleTop.length})
          </button>
        ) : null}
        <Fold title="➕ ត្រូវគោលដៅផ្សេងទៀត" count={view.more.length}>
          {view.more.map((clip) => card(clip))}
        </Fold>
        <Fold title="❔ AI មិនទាន់ពិនិត្យ (មិនរាប់ចូល Top)" count={data.unverified.length} startOpen={!data.stats.ai_checked}>
          {data.unverified.map((clip) => card(clip))}
        </Fold>
        <Fold title="🚫 AI កាត់ចោលថាខុសគោលដៅ" count={view.rejected.length}>
          {view.rejected.map((clip) => card(clip))}
        </Fold>
        <Fold title="🧹 Filter កាត់ចោល" count={data.filtered.items.length}>
          <p className="ch-meta">
            {Object.entries(data.filtered.counts).map(([code, n]) => `${DROP_LABELS[code] || code}: ${n}`).join(" · ")}
          </p>
          {data.filtered.items.map((item) => (
            <a className="ch-dropped" key={item.id} href={safeUrl(item.url)} target="_blank" rel="noreferrer">
              <span>{item.title}</span>
              <small>{DROP_LABELS[item.code] || item.code}{item.detail ? ` (${item.detail})` : ""}</small>
            </a>
          ))}
        </Fold>
        <Fold title="🔎 បើកស្វែងរកដោយដៃ (មិនឆ្លង AI)" count={manual.length}>
          {manual.map((q) => (
            <div className="ch-field" key={q}>
              <span className="ch-label">{q}</span>
              <div className="ch-actions">
                {SITES.map(([name, base]) => (
                  <a className="ch-btn" key={name} href={base + encodeURIComponent(q)} target="_blank" rel="noreferrer">{name}</a>
                ))}
              </div>
            </div>
          ))}
        </Fold>
      </>
    );
  }

  function renderHunt() {
    return (
      <>
        <form className="ch-search" onSubmit={(e) => { e.preventDefault(); runSearch(); }}>
          <input className="ch-input" type="search" enterKeyHint="search" maxLength={300} value={query}
            aria-label="ចង់បាន clip អ្វី" placeholder="ឧ. TOP 5 viral funny fails today"
            onChange={(e) => setQuery(e.target.value)} />
          {loading
            ? <button type="button" className="ch-btn" onClick={cancel}>✕ ឈប់</button>
            : <button type="submit" className="ch-btn primary">ស្វែងរក</button>}
        </form>

        <div className="ch-chips" role="group" aria-label="ប្រភេទវីដេអូ">
          {CATEGORIES.map((c) => (
            <button type="button" key={c.id} className="ch-chip" aria-pressed={c.id === cat.id} onClick={() => patch({ category: c.id })}>
              {c.icon} {c.label}
            </button>
          ))}
        </div>

        <section className="ch-panel">
          <div className="ch-row">
            <h2 className="ch-h2">🎬 Plot-Twist Ranking preset</h2>
            <span className="ch-status">5–15s · US · Top 5</span>
          </div>
          <p className="ch-meta">ជ្រើស preset ដោយមិនស្វែងរកសិន។ Run នឹងប្រើ YouTube quota តាមធម្មតា។</p>
          <div className="ch-actions">
            <button type="button" className="ch-btn" onClick={applyRankingPreset}>ដាក់ preset ចូល form</button>
            <button type="button" className="ch-btn primary" onClick={() => {
              applyRankingPreset();
              runSearch({
                text: RANKING_PRESET.query,
                categoryId: RANKING_PRESET.category,
                overrides: RANKING_PRESET.overrides,
              });
            }}>▶ Run preset</button>
          </div>
        </section>

        <section className="ch-panel">
          <div className="ch-row">
            <label htmlFor="ch-brief" className="ch-h2">🧠 AI Brief · {cat.label}</label>
            <button type="button" className="ch-link" onClick={resetCategoryText}>↺ default</button>
          </div>
          <textarea id="ch-brief" ref={briefRef} className="ch-input" rows={4} maxLength={2000}
            value={briefOf(store, cat)}
            placeholder="ប្រាប់ AI ឲ្យច្បាស់៖ ចង់បានឈុតបែបណា ចុងបញ្ចប់បែបណា និងអ្វីដែលមិនចង់បាន"
            onChange={(e) => setCategoryText("briefs", e.target.value)} />
          <div className="ch-chips">
            {BRIEF_CHIPS.map((line) => (
              <button type="button" key={line} className="ch-chip" onClick={() => addToBrief(line)}>+ {line}</button>
            ))}
          </div>
          <p className="ch-meta">
            រក្សាទុកស្វ័យប្រវត្តិ ដាច់ដោយឡែកតាមប្រភេទ · 🎓 ឧទាហរណ៍ដែល AI រៀន៖ 👍 {learned.liked.length} · 👎 {learned.disliked.length}
          </p>
        </section>

        <details className="ch-fold">
          <summary>
            ⚙ Filters
            <span className="ch-meta">
              {windowLabel(filters.timeWindow)} · Top {filters.topN} · {filters.minSeconds ? `${filters.minSeconds}–${filters.maxSeconds}s` : lengthLabel(filters.maxSeconds)} · match ≥{filters.minScore}
            </span>
          </summary>
          <div className="ch-fold-body">
            <Choice label="ពេលវេលា" value={filters.timeWindow} options={WINDOWS} onChange={(v) => setFilter("timeWindow", v)} />
            <Choice label="ចំនួន Top" value={filters.topN} options={[[3, "Top 3"], [5, "Top 5"], [10, "Top 10"]]}
              onChange={(v) => setFilter("topN", v)} />
            <Choice label="ប្រវែងអតិបរមា" value={filters.maxSeconds}
              options={[15, 30, 60, 90, 180].map((s) => [s, lengthLabel(s)])} onChange={(v) => setFilter("maxSeconds", v)} />
            <label className="ch-field">
              <span className="ch-label">AI តឹងរ៉ឹងប៉ុណ្ណា៖ ត្រូវបាន match ≥ {filters.minScore}</span>
              <input type="range" min="50" max="95" step="5" value={filters.minScore}
                onChange={(e) => setFilter("minScore", Number(e.target.value))} />
            </label>
            <label className="ch-field">
              <span className="ch-label">ពាក្យហាម (បំបែកដោយ , )</span>
              <input className="ch-input" value={excludeOf(store, cat)}
                onChange={(e) => setCategoryText("excludes", e.target.value)} />
            </label>
            <label className="ch-check">
              <input type="checkbox" checked={filters.singleClipOnly}
                onChange={(e) => setFilter("singleClipOnly", e.target.checked)} />
              យកតែឈុតតែមួយ (កាត់ compilation និងវីដេអូ “Top N”)
            </label>
            <label className="ch-check">
              <input type="checkbox" checked={filters.includeComments}
                onChange={(e) => setFilter("includeComments", e.target.checked)} />
              ប្រើ top comments របស់ YouTube ជាជំនួយ AI (អាចបន្ថែមដល់ 5 API calls/search)
            </label>
            <div className="ch-field">
              <span className="ch-label">Platforms</span>
              <div className="ch-chips">
                <button type="button" className="ch-chip" aria-pressed={filters.platforms.includes("youtube")}
                  onClick={() => togglePlatform("youtube")}>YouTube</button>
                <button type="button" className="ch-chip" aria-pressed={filters.platforms.includes("tiktok")}
                  onClick={() => togglePlatform("tiktok")}>
                  TikTok (Apify គិតលុយ){status?.online && !status.tiktok ? " · គ្មាន token" : ""}
                </button>
              </div>
            </div>
            <div className="ch-grid">
              <label className="ch-field">
                <span className="ch-label">Views អប្បបរមា</span>
                <select className="ch-input" value={filters.minViews} onChange={(e) => setFilter("minViews", Number(e.target.value))}>
                  {[0, 1000, 10000, 100000, 1000000].map((n) => <option key={n} value={n}>{n ? compact(n) : "មិនកំណត់"}</option>)}
                </select>
              </label>
              <label className="ch-field">
                <span className="ch-label">Region (YouTube)</span>
                <select className="ch-input" value={filters.region} onChange={(e) => setFilter("region", e.target.value)}>
                  {["", "US", "GB", "KH", "TH", "VN", "ID", "PH", "IN", "JP", "KR"].map((r) => (
                    <option key={r} value={r}>{r || "មិនកំណត់"}</option>
                  ))}
                </select>
              </label>
            </div>
          </div>
        </details>

        {error ? <p className="ch-panel ch-error" role="alert">{error}</p> : null}
        {loading ? (
          <section className="ch-panel" role="status">
            <div className="ch-loading"><span className="ch-spin" /> <b>កំពុងស្រាវជ្រាវ… {elapsed}s</b></div>
            <p className="ch-meta">AI យល់សំណើ → ស្វែងរក → filter → AI ពិនិត្យ clips</p>
          </section>
        ) : null}
        {data ? renderResults() : null}
        {!data && !loading ? (
          <section className="ch-panel">
            <h2 className="ch-h2">⚡ Quick start</h2>
            {COMMANDS.slice(0, 4).map((c) => (
              <button type="button" className="ch-btn ch-quick" key={c.text} onClick={() => runSearch({ text: c.text, categoryId: c.cat })}>
                {categoryById(c.cat).icon} {c.text}
              </button>
            ))}
          </section>
        ) : null}
      </>
    );
  }

  function renderCommands() {
    const needle = commandFilter.trim().toLowerCase();
    const list = COMMANDS.filter((c) => `${c.text} ${c.about} ${categoryById(c.cat).label}`.toLowerCase().includes(needle));
    return (
      <>
        <h2 className="ch-h2">⚡ Command Directory</h2>
        <section className="ch-panel">
          <div className="ch-row">
            <h3 className="ch-h2">🧠 Smart Topic Ideas · USA</h3>
            {suggestionStatus === "loading" ? <span className="ch-meta">កំពុងគិត…</span> : null}
          </div>
          <p className="ch-meta">
            គំនិត AI ផ្អែកលើ history, saved និង 👍/👎 របស់អ្នក—មិនមែន live trend data ទេ។
            Auto-cache ម្តងក្នុងមួយថ្ងៃ/browser; retry ប្រើ LLM call បន្ថែម។ 0 YouTube Search calls (server cap 5/day)។
          </p>
          {suggestionStatus === "loading" ? (
            <div className="ch-loading" role="status"><span className="ch-spin" /><b>បង្កើត topic ideas…</b></div>
          ) : null}
          {suggestionStatus === "error" ? (
            <div className="ch-error" role="alert">
              <p>{suggestionError}</p>
              <button type="button" className="ch-btn" onClick={() => requestSuggestions({ refresh: true })}>↻ សាក LLM ម្ដងទៀត</button>
            </div>
          ) : null}
          {suggestionCacheWarning ? (
            <p className="ch-warn">រក្សាទុក daily cache ក្នុង browser មិនបាន—refresh អាចប្រើ LLM call ម្ដងទៀត។</p>
          ) : null}
          {suggestionStatus === "ready" && suggestions.length ? (
            <button type="button" className="ch-link" onClick={() => requestSuggestions({ refresh: true })}>
              ↻ បង្កើតគំនិតថ្មី (ប្រើ LLM call បន្ថែម)
            </button>
          ) : null}
          {suggestions.map((idea) => (
            <article className="ch-suggestion" key={idea.query}>
              <h3>{idea.topic}</h3>
              <code>{idea.query}</code>
              <p className="ch-meta">{idea.angle}</p>
              <p>{idea.why}</p>
              <div className="ch-actions">
                <button type="button" className="ch-btn" onClick={() => editCommand(idea.query, "funny_fails")}>ប្រើ topic</button>
                <button type="button" className="ch-btn primary" onClick={() => {
                  applyRankingPreset();
                  runSearch({
                    text: idea.query,
                    categoryId: "funny_fails",
                    overrides: RANKING_PRESET.overrides,
                  });
                }}>▶ Run Now</button>
              </div>
            </article>
          ))}
          {suggestionStatus === "ready" && !suggestions.length ? (
            <p className="ch-warn">AI មិនបានផ្ដល់ topic ត្រឹមត្រូវ។ សាកម្ដងទៀត ឬប្រើ command ខាងក្រោម។</p>
          ) : null}
        </section>
        <input className="ch-input" type="search" aria-label="ស្វែងរក command" placeholder="ស្វែងរក command…"
          value={commandFilter} onChange={(e) => setCommandFilter(e.target.value)} />
        {list.map((c) => (
          <section className="ch-panel" key={c.text}>
            <code>{c.text}</code>
            <p className="ch-meta">{categoryById(c.cat).icon} {categoryById(c.cat).label} · {c.about}</p>
            <div className="ch-actions">
              <button type="button" className="ch-btn primary" onClick={() => runSearch({ text: c.text, categoryId: c.cat })}>▶ Run</button>
              <button type="button" className="ch-btn" onClick={() => editCommand(c.text, c.cat)}>✎ កែ</button>
              <button type="button" className="ch-btn" onClick={() => copy(c.text)}>⧉ Copy</button>
            </div>
          </section>
        ))}
        {list.length ? null : <p className="ch-meta">រកមិនឃើញ command</p>}
        <Fold title="🕘 ប្រវត្តិស្វែងរក" count={store.history.length}>
          {store.history.map((h) => (
            <button type="button" className="ch-btn ch-quick" key={h.text} onClick={() => editCommand(h.text, h.cat)}>
              {categoryById(h.cat).icon} {h.text}
            </button>
          ))}
        </Fold>
      </>
    );
  }

  function renderSaved() {
    return (
      <>
        <h2 className="ch-h2">★ Clips ដែលបានរក្សាទុក ({store.saved.length})</h2>
        {store.saved.length ? (
          <button type="button" className="ch-btn primary" onClick={() => copy(linkList(store.saved), "Copy links រួច")}>
            ⧉ Copy links ទាំងអស់
          </button>
        ) : <p className="ch-meta">មិនទាន់មានទេ។ ចុច ☆ លើ clip ណាមួយ។</p>}
        {store.saved.map((clip) => (
          <ClipCard key={clip.id} clip={clip} saved onSave={toggleSave} onCopy={copy} />
        ))}
      </>
    );
  }

  function renderSystem() {
    const rows = [
      ["Backend API", status?.online, ""],
      ["YouTube Data API", status?.youtube, ""],
      ["AI (LLM)", status?.llm, status?.llm_model || ""],
      ["TikTok (Apify, optional)", status?.tiktok, ""],
    ];
    const taught = Object.entries(store.feedback).filter(([, f]) => f.liked.length + f.disliked.length);
    return (
      <>
        <section className="ch-panel">
          <h2 className="ch-h2">🛰 System Status</h2>
          {rows.map(([name, ok, extra]) => (
            <div className="ch-row" key={name}>
              <span>{name} {extra ? <small className="ch-meta">{extra}</small> : null}</span>
              <b className={ok ? "ch-ok" : "ch-bad"}>{ok ? "✓ ready" : "✕ មិនទាន់"}</b>
            </div>
          ))}
          {status?.online ? (
            <p className="ch-meta">
              YouTube search calls (server)៖ {status.youtube_searches_today}/{status.youtube_search_daily_limit} · Comments API calls (server)៖ {status.youtube_comment_calls_today || 0}
            </p>
          ) : <p className="ch-warn">{OFFLINE_TEXT}</p>}
          <button type="button" className="ch-btn" onClick={refreshStatus}>↻ ពិនិត្យម្ដងទៀត</button>
        </section>
        <section className="ch-panel">
          <Choice label="ភាសាដែល AI ពន្យល់" value={store.replyLang} options={[["km", "ខ្មែរ"], ["en", "English"]]}
            onChange={(v) => patch({ replyLang: v })} />
        </section>
        <section className="ch-panel">
          <h2 className="ch-h2">🎓 អ្វីដែល AI រៀនពីអ្នក</h2>
          {taught.map(([id, f]) => (
            <div className="ch-row" key={id}>
              <span>{categoryById(id).icon} {categoryById(id).label}៖ 👍 {f.liked.length} · 👎 {f.disliked.length}</span>
              <button type="button" className="ch-link" onClick={() => setStore((s) => {
                const feedback = { ...s.feedback };
                delete feedback[id];
                return { ...s, feedback };
              })}>លុប</button>
            </div>
          ))}
          {taught.length ? null : <p className="ch-meta">ចុច 👍 👎 លើលទ្ធផល ដើម្បីបង្រៀន AI</p>}
          <button type="button" className="ch-btn" disabled={!store.blocked.length} onClick={() => patch({ blocked: [] })}>
            បង្ហាញឡើងវិញនូវ clips ដែលបានលាក់ ({store.blocked.length})
          </button>
        </section>
        <section className="ch-panel">
          <h2 className="ch-h2">🛡 របៀបកាត់ clips ខុសគោលដៅ</h2>
          <ul className="ch-rules ok">
            <li>AI បំប្លែងសំណើ និង Brief ជាច្បាប់ ត្រូវមាន / ហាមមាន</li>
            <li>Code កាត់តាមប្រវែង ពេលវេលា ពាក្យហាម compilation និង clip ស្ទួន</li>
            <li>AI ដាក់ពិន្ទុ match។ មានតែ clip ដែលដល់ពិន្ទុកំណត់ ទើបចូល Top</li>
            <li>Links ទាំងអស់មកពី API របស់ platform មិនមែន AI បង្កើតទេ</li>
          </ul>
          <p className="ch-warn">⚠ AI វិនិច្ឆ័យតាម metadata និង top-level YouTube comments (បើបើក) ប៉ុណ្ណោះ។ Comments ជាសញ្ញាប៉ាន់ស្មាន មិនមែនភស្តុតាងទេ។ AI មិនបានមើលវីដេអូ—សូមពិនិត្យផ្ទាល់។</p>
          <button type="button" className="ch-btn" onClick={() => {
            if (!confirmReset) { setConfirmReset(true); return; }
            setStore(DEFAULT_STORE);
            setData(null);
            setQuery("");
            setConfirmReset(false);
            setSuggestions([]);
            setSuggestionStatus("idle");
            setSuggestionError("");
            const clearedSearch = clearLastSearch();
            const clearedSuggestions = clearSuggestionCache();
            notify(clearedSearch && clearedSuggestions
              ? "Reset រួច"
              : "Reset រួច តែ browser មួយចំនួនមិនបានលុប cache");
          }}>
            {confirmReset ? "ចុចម្ដងទៀតដើម្បីបញ្ជាក់ Reset" : "♻ Reset ទាំងអស់"}
          </button>
        </section>
      </>
    );
  }

  const pages = { hunt: renderHunt, commands: renderCommands, saved: renderSaved, system: renderSystem };
  const pill = status === null ? "..." : status.online ? "ONLINE" : "OFFLINE";

  return (
    <div className="ch-root">
      <style>{CSS}</style>
      <main className="ch-wrap">
        <header className="ch-header">
          <div>
            <h1>VIRAL <b>RADAR</b></h1>
            <p className="ch-meta">Clip Hunter · ជំនួយការស្រាវជ្រាវ clips ខ្លី</p>
          </div>
          <button type="button" className={`ch-pill ${status?.online ? "on" : "off"}`} onClick={() => setTab("system")}>
            <i /> {pill}
          </button>
        </header>
        {pages[tab]()}
      </main>
      <nav className="ch-nav" aria-label="ម៉ឺនុយ">
        {TABS.map(([id, icon, label]) => (
          <button type="button" key={id} aria-current={tab === id ? "page" : undefined}
            onClick={() => { setTab(id); setConfirmReset(false); window.scrollTo(0, 0); }}>
            <span>{icon}</span>{label}
          </button>
        ))}
      </nav>
      {pendingFeedback ? (
        <div className="ch-modal-backdrop" onClick={() => setPendingFeedback(null)}>
          <section
            className="ch-panel ch-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="feedback-title"
            onClick={(event) => event.stopPropagation()}
          >
            <h2 id="feedback-title" className="ch-h2">
              {pendingFeedback.kind === "liked" ? "👍 ហេតុអ្វី clip នេះត្រូវគោលដៅ?" : "👎 ហេតុអ្វី clip នេះមិនត្រូវគោលដៅ?"}
            </h2>
            <p className="ch-meta">{pendingFeedback.clip.title}</p>
            <div className="ch-chips">
              {FEEDBACK_REASONS[pendingFeedback.kind].map(([id, label]) => (
                <button
                  type="button"
                  key={id}
                  className="ch-chip"
                  aria-pressed={selectedFeedbackReasons.includes(id)}
                  onClick={() => setSelectedFeedbackReasons((current) => (
                    current.includes(id) ? current.filter((reason) => reason !== id) : [...current, id].slice(0, 4)
                  ))}
                >{label}</button>
              ))}
            </div>
            <p className="ch-meta">ជ្រើស 1–4 reasons ដើម្បីឱ្យ AI ដឹងពីចំណូលចិត្ត។ រក្សាទុកក្នុង browser នេះ និងភ្ជាប់ទៅ search បន្ទាប់។</p>
            <div className="ch-actions">
              <button type="button" className="ch-btn" onClick={() => setPendingFeedback(null)}>បោះបង់</button>
              {(store.feedback[pendingFeedback.categoryId]?.[pendingFeedback.kind] || [])
                .some((item) => item.id === pendingFeedback.clip.id) ? (
                  <button type="button" className="ch-btn" onClick={removeFeedback}>លុប feedback</button>
                ) : null}
              <button type="button" className="ch-btn primary" disabled={!selectedFeedbackReasons.length} onClick={saveFeedback}>
                រក្សាទុក
              </button>
            </div>
          </section>
        </div>
      ) : null}
      {toast ? <div className="ch-toast" role="status">{toast}</div> : null}
    </div>
  );
}

/* ---------- theme: black + crimson / neon red ---------- */

const CSS = `
@import url("https://fonts.googleapis.com/css2?family=Chakra+Petch:wght@600;700&family=Kantumruy+Pro:wght@400;500;600;700&display=swap");
.ch-root{--neon:#ff1744;--crimson:#9e0b25;--line:rgba(255,23,68,.3);--text:#f9eef1;--muted:#c2a3aa;--ok:#5ee68c;--warn:#ffc04d;
  color-scheme:dark;min-height:100vh;background:radial-gradient(800px 360px at 50% -140px,rgba(158,11,37,.55),transparent 70%) no-repeat,#000;
  color:var(--text);font-family:"Kantumruy Pro","Noto Sans Khmer",system-ui,sans-serif;font-size:15px;line-height:1.65}
.ch-root *{box-sizing:border-box;min-width:0}
.ch-root :where(h1,h2,h3,p,ul){margin:0;padding:0}
.ch-wrap{max-width:720px;margin:0 auto;padding:0 16px calc(96px + env(safe-area-inset-bottom));display:flex;flex-direction:column;gap:12px}
.ch-header{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:14px 0 6px}
.ch-header h1{font-family:"Chakra Petch",ui-monospace,monospace;font-size:22px;letter-spacing:.14em;text-shadow:0 0 16px rgba(255,23,68,.85)}
.ch-header h1 b{color:var(--neon)}
.ch-pill{min-height:36px;padding:2px 12px;border-radius:999px;border:1px solid var(--line);background:#0b0305;color:var(--text);font:600 12px "Chakra Petch",ui-monospace,monospace;white-space:nowrap;cursor:pointer}
.ch-pill i{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:4px;background:var(--neon)}
.ch-pill.on i{background:var(--ok);box-shadow:0 0 10px var(--ok)}
.ch-panel{display:flex;flex-direction:column;gap:10px;padding:14px;border:1px solid var(--line);border-radius:16px;background:linear-gradient(180deg,#16060a,#0a0305);box-shadow:0 0 30px -16px rgba(255,23,68,.75);overflow-wrap:anywhere}
.ch-error{border-color:var(--neon);background:#220610}
.ch-short{border-color:var(--warn)}
.ch-input{width:100%;min-height:46px;padding:10px 12px;border:1px solid var(--line);border-radius:12px;background:#040102;color:var(--text);font:inherit;font-size:16px}
textarea.ch-input{resize:vertical}
.ch-input:focus{outline:none;border-color:var(--neon);box-shadow:0 0 0 3px rgba(255,23,68,.22)}
.ch-search{display:flex;gap:8px}
.ch-search .ch-input{flex:1}
.ch-btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;min-height:44px;padding:6px 14px;border:1px solid var(--line);border-radius:12px;background:#14060a;color:var(--text);font:inherit;font-weight:600;text-decoration:none;cursor:pointer}
.ch-btn.primary{border-color:transparent;background:linear-gradient(135deg,var(--neon),#8f0019);color:#fff;box-shadow:0 0 22px -6px var(--neon)}
.ch-btn[aria-pressed="true"]{border-color:var(--neon);background:rgba(255,23,68,.3)}
.ch-btn.icon{flex:0 0 44px;padding:0}
.ch-btn:disabled{opacity:.45;cursor:default}
.ch-quick{justify-content:flex-start;text-align:left}
.ch-link{align-self:flex-start;min-height:36px;padding:4px 0;border:0;background:none;color:#ff708a;font:inherit;font-size:13px;text-align:left;cursor:pointer}
.ch-chips{display:flex;flex-wrap:wrap;gap:8px}
.ch-chip{min-height:38px;padding:4px 13px;border:1px solid var(--line);border-radius:999px;background:#0d0406;color:var(--muted);font:inherit;font-size:13.5px;text-align:left;cursor:pointer}
.ch-chip[aria-pressed="true"]{border-color:var(--neon);background:rgba(255,23,68,.22);color:#fff;box-shadow:0 0 16px -5px var(--neon)}
.ch-row{display:flex;align-items:center;justify-content:space-between;gap:10px}
.ch-h2{font-size:15.5px;font-weight:700}
.ch-meta{display:block;color:var(--muted);font-size:12.5px;font-weight:400}
.ch-warn{color:var(--warn);font-size:13px}
.ch-ok{color:var(--ok);white-space:nowrap}
.ch-bad{color:var(--neon);white-space:nowrap}
.ch-card-top{display:flex;gap:12px}
.ch-thumb{position:relative;flex:0 0 108px;height:128px;overflow:hidden;border:1px solid var(--line);border-radius:12px;background:#1a070c}
.ch-thumb img{width:100%;height:100%;object-fit:cover}
.ch-dur{position:absolute;right:4px;bottom:4px;padding:0 6px;border-radius:6px;background:rgba(0,0,0,.85);color:#fff;font-size:12px}
.ch-info{flex:1;display:flex;flex-direction:column;gap:2px}
.ch-info h3{display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;font-size:14.5px;line-height:1.55}
.ch-tags{display:flex;align-items:center;gap:8px}
.ch-status{padding:0 6px;border:1px solid rgba(255,192,77,.45);border-radius:6px;color:var(--warn);font-size:9px;line-height:1.6}
.ch-hook{color:#ff9daf;font-size:13px;font-weight:600;line-height:1.4}
.ch-rank{color:var(--neon);font:700 18px "Chakra Petch",ui-monospace,monospace;text-shadow:0 0 10px rgba(255,23,68,.8)}
.ch-platform{padding:0 7px;border:1px solid var(--line);border-radius:6px;color:var(--muted);font-size:11px}
.ch-score{display:flex;align-items:center;gap:10px;color:var(--muted);font-size:12.5px;white-space:nowrap}
.ch-score b{color:var(--text);font-size:14px}
.ch-bar{flex:1;display:block;height:6px;overflow:hidden;border-radius:99px;background:#2b0a12}
.ch-bar span{display:block;height:100%;background:linear-gradient(90deg,var(--crimson),var(--neon))}
.ch-reason{padding-left:10px;border-left:2px solid var(--neon);font-size:13.5px}
.ch-violates{color:#ff8da1;font-size:12.5px}
.ch-card.is-hidden .ch-card-top,.ch-card.is-hidden .ch-score,.ch-card.is-hidden .ch-reason{opacity:.35}
.ch-actions{display:flex;gap:6px}
.ch-actions .ch-btn:not(.icon){flex:1 1 auto;padding:6px 8px}
.ch-rules{list-style:none;font-size:13.5px}
.ch-rules li::before{margin-right:8px;font-weight:700}
.ch-rules.ok li::before{content:"✓";color:var(--ok)}
.ch-rules.no li::before{content:"✕";color:var(--neon)}
.ch-fold{border:1px solid var(--line);border-radius:14px;background:#070204}
.ch-fold summary{display:flex;flex-wrap:wrap;align-items:center;gap:8px;min-height:46px;padding:9px 14px;font-weight:600;list-style:none;cursor:pointer}
.ch-fold summary::-webkit-details-marker{display:none}
.ch-fold summary::before{content:"▸";color:var(--neon)}
.ch-fold[open] summary::before{content:"▾"}
.ch-fold-body{display:flex;flex-direction:column;gap:12px;padding:4px 12px 12px}
.ch-field{display:flex;flex-direction:column;gap:6px}
.ch-label{color:var(--muted);font-size:13px;font-weight:600}
.ch-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.ch-root input[type="range"]{width:100%;min-height:32px;accent-color:var(--neon)}
.ch-check{display:flex;align-items:center;gap:10px;min-height:44px;font-size:13.5px}
.ch-check input{flex:0 0 20px;width:20px;height:20px;accent-color:var(--neon)}
.ch-dropped{display:flex;flex-direction:column;padding:8px 10px;border:1px solid var(--line);border-radius:10px;color:var(--text);font-size:13px;text-decoration:none;overflow-wrap:anywhere}
.ch-dropped small{color:var(--warn)}
.ch-loading{display:flex;align-items:center;gap:10px}
.ch-spin{width:22px;height:22px;border:3px solid rgba(255,23,68,.25);border-top-color:var(--neon);border-radius:50%;animation:ch-spin .8s linear infinite}
@keyframes ch-spin{to{transform:rotate(360deg)}}
.ch-root code{color:#ff8da1;font-family:"Chakra Petch",ui-monospace,monospace;font-size:15px}
.ch-nav{position:fixed;left:0;right:0;bottom:0;z-index:10;display:flex;justify-content:center;gap:4px;padding:6px 8px calc(6px + env(safe-area-inset-bottom));border-top:1px solid var(--line);background:rgba(4,0,1,.97)}
.ch-nav button{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;max-width:176px;min-height:52px;border:0;border-radius:12px;background:none;color:var(--muted);font:inherit;font-size:12px;line-height:1.35;cursor:pointer}
.ch-nav button[aria-current="page"]{background:rgba(255,23,68,.18);color:#fff;box-shadow:inset 0 2px 0 var(--neon)}
.ch-toast{position:fixed;left:50%;bottom:calc(82px + env(safe-area-inset-bottom));z-index:20;transform:translateX(-50%);padding:6px 16px;border:1px solid var(--neon);border-radius:999px;background:#1c050b;color:#fff;font-size:13px;white-space:nowrap}
.ch-root :focus-visible{outline:2px solid var(--neon);outline-offset:2px}
.ch-suggestion{display:flex;flex-direction:column;gap:7px;padding:12px;border:1px solid var(--line);border-radius:12px;background:#090305}
.ch-suggestion h3{font-size:15px}
.ch-modal-backdrop{position:fixed;inset:0;z-index:30;display:flex;align-items:center;justify-content:center;padding:16px;background:rgba(0,0,0,.82)}
.ch-modal{width:min(100%,520px);max-height:85vh;overflow:auto}
@media (prefers-reduced-motion:reduce){.ch-spin{animation-duration:3s}}
`;
EOF

echo ""
echo "━━ Verify · PART 2/2 ━━"
bad=0
chk() { if [ -f "$1" ] && [ "$(wc -l < "$1")" = "$2" ] && [ "$(sha256sum "$1" | cut -c1-64)" = "$3" ]; then echo "✅ created $1 ($2 lines)"; else echo "❌ BAD or missing: $1 (paste was cut off, paste this part again)"; bad=1; fi; }
chk viral_tools/web/index.html 13 675ddfa86c87cbfade857809149a2fd27cd8a460a3d02cf31a8a595a31a6911d
chk viral_tools/web/package.json 16 8dd2daa4ab661ad6642d2eb609501af16b3bfba988f98094d93676545e2b2a5f
chk viral_tools/web/vite.config.js 17 b05e93e339663f2add858381d6811fb6aa4b08fd414288fa12cdc37e67134131
chk viral_tools/web/src/main.jsx 5 4730c809548ebc5a2093c29a1f4545d39abae3b1d5e0e4efbea1b27680bb2b33
chk viral_tools/run.sh 42 958be3e7b0c4d73073754f8680d275e198a012b651ce27c631949aa9e37539fc
chk viral_tools/web/src/tools.jsx 1333 0ff0dd8a5c117f0afda40c8fa96f4cb612a746acb32f7fbe21a2903c26fe4154
wc -l viral_tools/web/src/*.jsx viral_tools/run.sh
grep -n "export default function ClipHunterTools" viral_tools/web/src/tools.jsx
bash -n viral_tools/run.sh && echo '✅ run.sh syntax OK'
if [ "$bad" = 0 ]; then echo "✅ PART 2/2 OK → next: python3 viral_tools/backend/set_keys.py   then   bash viral_tools/run.sh"; else echo "❌ PART 2/2 FAILED (see ❌ lines above)"; fi
