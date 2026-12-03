import React from 'react';
import ReactDOM from 'react-dom/client';
// フォント（Zen Maru Gothic）は、自分のサイトから配る（Google Fonts からは読まない）
import '@fontsource/zen-maru-gothic/500.css';
import '@fontsource/zen-maru-gothic/700.css';
import charConfig from './character-config';
import { makeAudioEngine, micErrorMessage } from './audio-engine.js';
import { clamp, frameDt, stepToward, pointerTarget, gridCell, startAutoBlink } from './motion.js';
import { useTweaks, TweaksPanel, TweakSection, TweakSlider, TweakToggle, TweakColor } from './tweaks-panel.jsx';

const { useState, useEffect, useRef, useMemo } = React;

const TALK_DEFAULTS = /*EDITMODE-BEGIN*/{
  "followRange": 340,
  "smoothing": 0.3,
  "charSize": 64,
  "bgColor": "#FFF8EE",
  "micGain": 1.6,
  "thHalf": 0.07,
  "thFull": 0.2,
  "release": 0.12,
  "autoBlink": true
}/*EDITMODE-END*/;

const { rows: ROWS, cols: COLS } = charConfig;
// シート: 目開け×口[とじ/中間/開け] = A/B/C, 目閉じ×口[とじ/中間/開け] = D/E/F
const SHEETS = [
  charConfig.sheets.eyesOpen.close,   // A
  charConfig.sheets.eyesOpen.half,    // B
  charConfig.sheets.eyesOpen.open,    // C
  charConfig.sheets.eyesClosed.close, // D
  charConfig.sheets.eyesClosed.half,  // E
  charConfig.sheets.eyesClosed.open,  // F
];
const sheetFor = (eyesClosed, mouth) => SHEETS[(eyesClosed ? 3 : 0) + mouth];
const SRC = (sheet, r, c) => charConfig.src(sheet, r, c);
// 最後のグリーンは、OBS などのクロマキーで背景を抜くため（トマリの絵には緑を使っていない）
const BG_OPTIONS = ['#FFF8EE', '#FDEFEF', '#EEF4FB', '#2B2926', '#00FF00'];
// 色の名前（読み上げ・ツールチップ用。前は "#FFF8EE" のような色の番号を読み上げていた）
const BG_LABELS = ['クリーム', 'うすいピンク', 'うすい水色', '暗い灰色（ダーク）', 'グリーン（クロマキー用）'];

// 音声ファイルを再生できなかった時に、画面に出す文
const FILE_ERROR_MESSAGE = 'この音声ファイルは再生できません（このブラウザが対応していない形式か、ファイルが壊れています）';
const AUTOPLAY_HINT = 'ブラウザが自動の再生を止めました。再生バーの ▶ を押してください';
const AUDIO_OUT_ERROR = '音を出す準備ができませんでした（スピーカー・イヤホンのつながりを確かめて、ページを読み込み直してください）';

// しきい値の刻み（0.005）で足し引きした時の、小数の誤差を消す
const round3 = (v) => Math.round(v * 1000) / 1000;

function App() {
  const [t, setTweak] = useTweaks(TALK_DEFAULTS);
  const [cell, setCell] = useState({ r: 2, c: 2 });
  const [mouth, setMouth] = useState(0);        // 0:とじ 1:中間 2:開け
  const [blink, setBlink] = useState(false);
  const [micOn, setMicOn] = useState(false);
  const [micPending, setMicPending] = useState(false); // マイクの許可を待つ間など（ボタンの表示用）
  const micBusyRef = useRef(false); // 同じ理由の、すぐに効く印（描き直しを待たない）
  const [micErr, setMicErr] = useState('');
  const [fileErr, setFileErr] = useState(''); // 音声ファイルを再生できなかった時の文
  const [fileName, setFileName] = useState('');

  const charRef = useRef(null);
  const audioElRef = useRef(null);
  const fileUrlRef = useRef(null); // 今、再生バーに渡している音声ファイルの URL
  const fileSeqRef = useRef(0); // 何番目に選んだファイルか（前のファイルの、遅れて届いた失敗を無視する）
  const fileInputRef = useRef(null);
  const meterRef = useRef(null);
  const engine = useMemo(() => makeAudioEngine({
    // マイクが向こうの都合で切れたら（抜いた・ほかのアプリに取られた など）、「マイク開始」に戻す
    onMicEnded: () => {
      setMicOn(false);
      setMicErr('マイクが切れました（抜けた・ほかのアプリに取られた など）。もう一度「マイク開始」を押してください');
    },
  }), []);
  const target = useRef({ x: 0, y: 0 });
  const current = useRef({ x: 0, y: 0 });
  const env = useRef(0);
  const tweaksRef = useRef(t);
  tweaksRef.current = t;

  // マウス追従
  useEffect(() => {
    function onMove(e) {
      const el = charRef.current;
      if (!el) return;
      target.current = pointerTarget(e.clientX, e.clientY, el.getBoundingClientRect(), tweaksRef.current.followRange);
    }
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerdown', onMove);
    return () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerdown', onMove);
    };
  }, []);

  // メインループ: 追従 + 音声レベル → 口段階
  useEffect(() => {
    let raf;
    let last = { r: 2, c: 2 };
    let lastMouth = 0;
    let lastSwitch = 0;
    let lastTime = null;
    function tick(now) {
      const tw = tweaksRef.current;
      // 追従・口の開け閉めの速さを、実際のフレームの間隔に合わせる（120Hz・144Hz でも 60Hz と同じ速さ）
      const dt = frameDt(now, lastTime);
      lastTime = now;
      current.current.x = stepToward(current.current.x, target.current.x, tw.smoothing, dt);
      current.current.y = stepToward(current.current.y, target.current.y, tw.smoothing, dt);
      const { r, c } = gridCell(current.current.x, current.current.y, ROWS, COLS);
      if (r !== last.r || c !== last.c) { last = { r, c }; setCell(last); }
      const raw = engine.level() * tw.micGain;
      env.current = stepToward(env.current, raw, raw > env.current ? 0.6 : tw.release, dt);
      if (meterRef.current) {
        meterRef.current.style.width = `${clamp(env.current / 0.4, 0, 1) * 100}%`;
      }
      const lv = env.current;
      const m = lv >= tw.thFull ? 2 : lv >= tw.thHalf ? 1 : 0;
      if (m !== lastMouth && now - lastSwitch > 70) {
        lastMouth = m; lastSwitch = now; setMouth(m);
      }
      raf = requestAnimationFrame(tick);
    }
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [engine]);

  // 自動まばたき（中身は src/motion.js。ぐるぐる版と同じ）
  useEffect(() => {
    if (!t.autoBlink) { setBlink(false); return undefined; }
    return startAutoBlink(setBlink);
  }, [t.autoBlink]);

  async function toggleMic() {
    if (micBusyRef.current) return; // 許可を待つ間の押し直しは無視する（ボタンも無効にしてある）
    setMicErr('');
    if (micOn) { engine.stopMic(); setMicOn(false); return; }
    micBusyRef.current = true;
    setMicPending(true);
    try {
      // 本当に始まった時だけ「マイク停止」にする
      if (await engine.startMic()) setMicOn(true);
    } catch (e) {
      // 原因を追えるよう、コンソールにも出す（SUPPORT.md は、コンソールのエラーを頼んでいる）
      console.error('[トマリトーク] マイクを始められませんでした:', e);
      setMicErr(micErrorMessage(e));
    } finally {
      micBusyRef.current = false;
      setMicPending(false);
    }
  }

  // 音声ファイルを再生できなかった時は、画面に出し、原因を追えるようコンソールにも出す
  // （前は何も出さず、選んでも何も起きないように見えていた。SUPPORT.md は、コンソールのエラーを頼んでいる）
  function showFileError(message, detail) {
    console.error('[トマリトーク] 音声ファイルを再生できませんでした:', detail);
    setFileErr(message);
  }

  // 音の処理（AudioContext）を動かす（止まっていると、音も口パクも出ない）
  function resumeAudio() {
    engine.resume().then((err) => {
      if (err) showFileError(AUDIO_OUT_ERROR, err);
    });
  }

  function onFilePick(e) {
    const input = e.target;
    const f = input.files && input.files[0];
    // 選んだ物を空にしておく（同じファイルをもう一度選んでも、読み込み直せるように）。
    // 先に空にする（この後で失敗しても、同じファイルを選び直せるように）
    input.value = '';
    if (!f) return;
    const el = audioElRef.current;
    const seq = ++fileSeqRef.current;
    setFileErr('');
    try {
      engine.attachAudioEl(el);
    } catch (err) {
      showFileError(AUDIO_OUT_ERROR, err);
      return;
    }
    resumeAudio();
    // 前に選んだファイルの URL は、もう使わないので放す（残すと、閉じるまでメモリに残る）
    const prevUrl = fileUrlRef.current;
    el.src = fileUrlRef.current = URL.createObjectURL(f);
    if (prevUrl) URL.revokeObjectURL(prevUrl);
    setFileName(f.name);
    el.play().catch((err) => {
      if (seq !== fileSeqRef.current) return; // 次のファイルを選んだ後に届いた、前のファイルの失敗
      if (el.error) return; // 読み込めない形式・壊れたファイルは、<audio> の onError で知らせる
      if (err && err.name === 'AbortError') return; // 一時停止・読み込み直しで、中断されただけ
      // Safari など、ファイルを選んだだけでは自動で再生させないブラウザ
      showFileError(err && err.name === 'NotAllowedError' ? AUTOPLAY_HINT : FILE_ERROR_MESSAGE, err);
    });
  }

  const allFrames = useMemo(() => {
    const arr = [];
    for (const s of SHEETS) for (let r = 0; r < ROWS; r++) for (let c = 0; c < COLS; c++) arr.push({ s, r, c });
    return arr;
  }, []);
  const activeSheet = sheetFor(blink, mouth);

  const dark = t.bgColor === '#2B2926';
  const inkColor = dark ? 'rgba(255,248,238,0.85)' : 'rgba(60,48,38,0.8)';
  const subColor = dark ? 'rgba(255,248,238,0.45)' : 'rgba(60,48,38,0.45)';
  const panelBg = dark ? 'rgba(48,45,42,0.92)' : 'rgba(255,255,255,0.88)';
  const lineColor = dark ? 'rgba(255,248,238,0.14)' : 'rgba(60,48,38,0.12)';

  const sizeVmin = t.charSize * 4 / 3;

  return (
    <div style={{
      position: 'fixed', inset: 0, background: t.bgColor,
      overflow: 'hidden', transition: 'background 0.4s ease',
      display: 'flex', alignItems: 'center', justifyContent: 'center',
      cursor: 'crosshair', fontFamily: "'Zen Maru Gothic', sans-serif"
    }}>
      <div ref={charRef} className="bob" style={{
        position: 'relative',
        width: `${sizeVmin}vmin`, height: `${sizeVmin}vmin`,
        maxWidth: 1200, maxHeight: 1200,
        userSelect: 'none', touchAction: 'none'
      }}>
        {allFrames.map(({ s, r, c }) => (
          <img key={`${s}${r}${c}`} src={SRC(s, r, c)} alt="" draggable="false" style={{
            position: 'absolute', inset: 0, width: '100%', height: '100%',
            opacity: s === activeSheet && r === cell.r && c === cell.c ? 1 : 0,
            pointerEvents: 'none'
          }}></img>
        ))}
      </div>

      <div style={{ position: 'absolute', top: '3.5vh', left: 0, right: 0, textAlign: 'center', pointerEvents: 'none' }}>
        <div style={{ fontSize: 'clamp(18px, 2.4vmin, 26px)', fontWeight: 700, color: inkColor, letterSpacing: '0.18em' }}>トマリトーク</div>
        <div style={{ fontSize: 'clamp(12px, 1.6vmin, 16px)', color: subColor, marginTop: 4, letterSpacing: '0.08em' }}>音声に合わせて口パク・まばたきするよ</div>
      </div>

      {/* 下の中央に、上から エラーの文・音声ファイルの再生バー・操作バー の順に積む。
          （再生バーを右下に置くと、右下の Tweaks のボタン・パネルと重なっていた）
          置き場所と幅は talk.html の .talk-dock（狭い画面では、Tweaks のボタンの上に出す） */}
      <div className="talk-dock" style={{
        display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 10
      }}>
        {micErr ? (
          // 暗い背景では、明るい赤にする（#B3261E のままだとコントラスト比が 2.2:1 で読みにくい）
          <div role="alert" style={{ color: dark ? '#FF8A80' : '#B3261E', fontSize: 13, fontWeight: 700, textAlign: 'center' }}>{micErr}</div>
        ) : null}
        {fileErr ? (
          <div role="alert" style={{ color: dark ? '#FF8A80' : '#B3261E', fontSize: 13, fontWeight: 700, textAlign: 'center' }}>{fileErr}</div>
        ) : null}
        {/* 再生バーから再生した時も、音の処理（AudioContext）を動かす（止まっていると、音も口パクも出ない）。
            読み込めない・壊れたファイルは onError で知らせ、▶ で再生が始まったら「▶ を押して」の文を消す */}
        <audio ref={audioElRef} controls onPlay={resumeAudio}
          onError={(e) => {
            // MediaError は、そのままではコンソールに「MediaError」としか出ないので、番号と中身を出す
            const err = e.currentTarget.error;
            showFileError(FILE_ERROR_MESSAGE, err ? `MediaError ${err.code}: ${err.message}` : e.type);
          }}
          onPlaying={() => setFileErr((m) => (m === AUTOPLAY_HINT ? '' : m))} style={{
            width: 260, display: fileName ? 'block' : 'none', cursor: 'default'
          }}></audio>
        {/* 入りきらない時は、字を 1 文字ずつ折り返さず、ボタンごと次の段へ */}
        <div style={{
          display: 'flex', alignItems: 'center', gap: 14,
          flexWrap: 'wrap', justifyContent: 'center',
          background: panelBg, backdropFilter: 'blur(10px)',
          border: `1px solid ${lineColor}`, borderRadius: 18,
          padding: '12px 18px', cursor: 'default',
          boxShadow: '0 6px 24px rgba(60,48,38,0.10)'
        }}>
          <button onClick={toggleMic} disabled={micPending} aria-busy={micPending} style={{
            display: 'flex', alignItems: 'center', gap: 8,
            fontFamily: 'inherit', fontWeight: 700, fontSize: 14, whiteSpace: 'nowrap',
            color: micOn ? '#fff' : inkColor,
            background: micOn ? '#D96C4F' : 'transparent',
            border: `1.5px solid ${micOn ? '#D96C4F' : lineColor}`,
            borderRadius: 12, padding: '9px 16px', cursor: micPending ? 'wait' : 'pointer',
            minHeight: 44, opacity: micPending ? 0.6 : 1
          }}>
            <span style={{
              width: 9, height: 9, borderRadius: '50%',
              background: micOn ? '#fff' : '#D96C4F',
              animation: micOn ? 'pulse 1.2s ease-in-out infinite' : 'none'
            }}></span>
            {micOn ? 'マイク停止' : 'マイク開始'}
          </button>

          {/* ボタンにして、キーボード（Tab・Enter・Space）でも選べるようにする（前は label で、Tab で届かなかった） */}
          <button type="button" onClick={() => fileInputRef.current && fileInputRef.current.click()} style={{
            display: 'flex', alignItems: 'center', gap: 8,
            fontFamily: 'inherit', fontWeight: 700, fontSize: 14, color: inkColor, whiteSpace: 'nowrap',
            background: 'transparent',
            border: `1.5px solid ${lineColor}`, borderRadius: 12,
            padding: '9px 16px', cursor: 'pointer', minHeight: 44, boxSizing: 'border-box'
          }}>
            ♪ 音声ファイル
          </button>
          <input ref={fileInputRef} type="file" accept="audio/*" onChange={onFilePick} style={{ display: 'none' }}></input>

          <div style={{ display: 'flex', flexDirection: 'column', gap: 5, minWidth: 150 }}>
            <div style={{ fontSize: 11, color: subColor, letterSpacing: '0.06em', display: 'flex', justifyContent: 'space-between' }}>
              <span>音量</span>
              <span>{['とじ', 'はんびらき', 'ぜんかい'][mouth]}</span>
            </div>
            <div style={{ position: 'relative', height: 10, borderRadius: 5, background: lineColor, overflow: 'hidden' }}>
              <div ref={meterRef} style={{
                position: 'absolute', left: 0, top: 0, bottom: 0, width: '0%',
                borderRadius: 5, background: 'linear-gradient(90deg, #8FBC8F, #E8B04B, #D96C4F)'
              }}></div>
              <div style={{ position: 'absolute', top: 0, bottom: 0, width: 2, background: inkColor, opacity: 0.5, left: `${clamp(t.thHalf / 0.4, 0, 1) * 100}%` }}></div>
              <div style={{ position: 'absolute', top: 0, bottom: 0, width: 2, background: inkColor, opacity: 0.5, left: `${clamp(t.thFull / 0.4, 0, 1) * 100}%` }}></div>
            </div>
          </div>
        </div>
      </div>

      <a href="guruguru.html" style={{
        position: 'absolute', top: 18, left: 18, fontSize: 13, fontWeight: 700,
        color: subColor, textDecoration: 'none', letterSpacing: '0.06em'
      }}>← ぐるぐる版</a>

      <TweaksPanel>
        <TweakSection label="口パク"></TweakSection>
        <TweakSlider label="マイク感度" value={t.micGain} min={0.3} max={5} step={0.1}
          onChange={(v) => setTweak('micGain', v)}></TweakSlider>
        {/* はんびらき < ぜんかい を保つ（逆になると、はんびらきの口が一度も出なくなる） */}
        <TweakSlider label="しきい値（はんびらき）" value={t.thHalf} min={0.01} max={0.3} step={0.005}
          onChange={(v) => setTweak(v >= t.thFull ? { thHalf: v, thFull: round3(v + 0.005) } : { thHalf: v })}></TweakSlider>
        <TweakSlider label="しきい値（ぜんかい）" value={t.thFull} min={0.05} max={0.4} step={0.005}
          onChange={(v) => setTweak(v <= t.thHalf ? { thFull: v, thHalf: round3(v - 0.005) } : { thFull: v })}></TweakSlider>
        <TweakSlider label="口を閉じる速さ" value={t.release} min={0.03} max={0.4} step={0.01}
          onChange={(v) => setTweak('release', v)}></TweakSlider>
        <TweakToggle label="自動まばたき" value={t.autoBlink}
          onChange={(v) => setTweak('autoBlink', v)}></TweakToggle>
        <TweakSection label="動き"></TweakSection>
        <TweakSlider label="追従範囲" value={t.followRange} min={120} max={1200} step={10} unit="px"
          onChange={(v) => setTweak('followRange', v)}></TweakSlider>
        <TweakSlider label="追従速度" value={t.smoothing} min={0.04} max={0.5} step={0.01}
          onChange={(v) => setTweak('smoothing', v)}></TweakSlider>
        <TweakSection label="見た目"></TweakSection>
        <TweakSlider label="キャラサイズ" value={t.charSize} min={30} max={92} unit="vmin"
          onChange={(v) => setTweak('charSize', v)}></TweakSlider>
        <TweakColor label="背景色" value={t.bgColor} options={BG_OPTIONS} optionLabels={BG_LABELS}
          onChange={(v) => setTweak('bgColor', v)}></TweakColor>
      </TweaksPanel>
    </div>
  );
}

ReactDOM.createRoot(document.getElementById('root')).render(<App></App>);
