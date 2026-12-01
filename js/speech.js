/**
 * speech.js — 語音導覽
 * 使用瀏覽器內建的 Web Speech API（speechSynthesis），完全免費、離線也可使用（視裝置語音而定）。
 * 長文會拆成句子逐句朗讀，避免部分瀏覽器（Chrome）朗讀超過約 15 秒自動中斷的問題。
 */
import { t } from './i18n.js';
import { toast, bus } from './util.js';

const synth = window.speechSynthesis;
let voices = [];
let session = 0;       // 每次 speak() 都會遞增，用來取消舊的朗讀
let speaking = false;
let warned = false;

function loadVoices() { voices = synth ? synth.getVoices() : []; }
if (synth) {
  loadVoices();
  synth.addEventListener?.('voiceschanged', loadVoices);
}

/** 依語系挑選最合適的聲音（優先：完全符合 → 同語言 → 雲端高品質聲音） */
function pickVoice(lang) {
  if (!voices.length) loadVoices();
  const base = lang.split('-')[0];
  const exact = voices.filter((v) => v.lang.replace('_', '-').toLowerCase() === lang.toLowerCase());
  const same = voices.filter((v) => v.lang.toLowerCase().startsWith(base));
  // 中文：zh-TW 找不到時，優先改用 zh-HK，再退到其他中文
  const zhAlt = base === 'zh' ? voices.filter((v) => /zh[-_](HK|Hant)/i.test(v.lang)) : [];
  const pool = exact.length ? exact : zhAlt.length ? zhAlt : same;
  return pool.find((v) => /Natural|Online|Google|Premium|Enhanced/i.test(v.name)) || pool[0] || null;
}

/** 把文章拆成適合朗讀的句子 */
function splitSentences(text) {
  return text
    .replace(/\s+/g, ' ')
    .split(/(?<=[。！？!?．.；;])\s*/)
    .map((s) => s.trim())
    .filter(Boolean);
}

/** 是否支援語音合成 */
export const speechSupported = () => !!synth && typeof SpeechSynthesisUtterance !== 'undefined';
export const isSpeaking = () => speaking;

/**
 * 朗讀文字。
 * @param {string} text 要朗讀的內容
 * @param {string} lang 語系（例如 ja-JP）
 * @returns {Promise<boolean>} 正常唸完為 true，被中斷為 false
 */
export function speak(text, lang) {
  stop();
  if (!speechSupported()) { toast(t('noVoice')); return Promise.resolve(false); }
  const my = ++session;
  const voice = pickVoice(lang);
  if (!voice && !warned) { warned = true; toast(t('voiceFallback'), 3500); }
  const parts = splitSentences(text);
  speaking = true;
  bus.emit('speech', true);

  return new Promise((resolve) => {
    let i = 0;
    const finish = (ok) => {
      if (my !== session) return resolve(false);
      speaking = false;
      bus.emit('speech', false);
      resolve(ok);
    };
    const next = () => {
      if (my !== session) return resolve(false);
      if (i >= parts.length) return finish(true);
      const u = new SpeechSynthesisUtterance(parts[i++]);
      u.lang = voice?.lang || lang;
      if (voice) u.voice = voice;
      u.rate = lang.startsWith('en') ? 1.0 : 1.05;
      u.onend = next;
      u.onerror = (e) => (e.error === 'interrupted' || e.error === 'canceled' ? finish(false) : next());
      synth.speak(u);
    };
    // 某些瀏覽器在 cancel() 後立即 speak() 會被吞掉，稍等一下再開始
    setTimeout(next, 60);
  });
}

/** 停止朗讀 */
export function stop() {
  session++;
  if (synth && (synth.speaking || synth.pending)) synth.cancel();
  if (speaking) { speaking = false; bus.emit('speech', false); }
}
