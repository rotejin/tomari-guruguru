import { existsSync, readFileSync, readdirSync } from 'node:fs';
import { join, posix } from 'node:path';
import charConfig from '../src/character-config.js';

const DIST = 'dist';
const BASE = '/tomari-guruguru/';
const HTML_FILES = ['index.html', 'talk.html', 'guruguru.html'];
// キャラの画像の置き場所・形式・枚数は、ページと同じ src/character-config.js から読む
// （basePath や ext を変えた時に、古い slices2 を見て合格にしないため）
const { basePath: SLICES, ext: EXT, rows: ROWS, cols: COLS } = charConfig;
const SHEETS = [...Object.values(charConfig.sheets.eyesOpen), ...Object.values(charConfig.sheets.eyesClosed)];

function fail(message) {
  console.error(`Pages build verification failed: ${message}`);
  process.exit(1);
}

function assertFile(path) {
  if (!existsSync(path)) fail(`missing file: ${path}`);
}

function readDistHtml(file) {
  const path = join(DIST, file);
  assertFile(path);
  return readFileSync(path, 'utf8');
}

function assertNoRootAssetReference(file, html) {
  const badPatterns = ['src="/assets/', 'href="/assets/'];
  for (const pattern of badPatterns) {
    if (html.includes(pattern)) {
      fail(`${file} contains root asset reference: ${pattern}`);
    }
  }
}

function assertBaseAssetReference(file, html) {
  if (!html.includes(`${BASE}assets/`)) {
    fail(`${file} does not reference ${BASE}assets/`);
  }
}

function assertReferencedBaseAssetsExist(file, html) {
  const attrPattern = /\b(?:src|href)="(\/tomari-guruguru\/[^"]+)"/g;
  for (const match of html.matchAll(attrPattern)) {
    const urlPath = match[1];
    if (!urlPath.startsWith(BASE)) continue;
    const relative = urlPath.slice(BASE.length);
    assertFile(join(DIST, ...relative.split('/')));
  }
}

// 画像が、最後まで書かれているか（前は、あるかだけを見ていて、0 バイトや書きかけの物でも合格にしていた）。
// WebP は、頭の RIFF の大きさとファイルの大きさが合うか、PNG は、最後の IEND まであるかで見る。
const PNG_SIGNATURE = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
const PNG_IEND = Buffer.from([0x49, 0x45, 0x4e, 0x44, 0xae, 0x42, 0x60, 0x82]);

function assertCompleteImage(path) {
  const data = readFileSync(path);
  let ok = data.length > 0;
  if (EXT === 'webp') {
    ok = data.length >= 12 && data.toString('latin1', 0, 4) === 'RIFF'
      && data.toString('latin1', 8, 12) === 'WEBP' && data.readUInt32LE(4) + 8 === data.length;
  } else if (EXT === 'png') {
    ok = data.length >= 20 && data.subarray(0, 8).equals(PNG_SIGNATURE) && data.subarray(-8).equals(PNG_IEND);
  }
  if (!ok) fail(`${path} is empty or cut off (${data.length} bytes), not a complete ${EXT} file`);
}

function assertSliceImages() {
  const expected = ROWS * COLS;
  for (const sheet of SHEETS) {
    const dir = join(DIST, ...SLICES.split('/'), sheet);
    assertFile(dir);
    const frames = readdirSync(dir).filter((name) => name.endsWith(`.${EXT}`));
    if (frames.length !== expected) {
      fail(`${posix.join('dist', SLICES, sheet)} should contain ${expected} ${EXT} files, found ${frames.length}`);
    }
    for (let r = 0; r < ROWS; r += 1) {
      for (let c = 0; c < COLS; c += 1) {
        // ページが使うのと同じ名前（character-config.js の src()）で確かめる
        const frame = join(DIST, ...charConfig.src(sheet, r, c).split('/'));
        assertFile(frame);
        assertCompleteImage(frame);
      }
    }
  }
}

// ページは、外のサイトから何も読み込まない（フォントも自分で配る。SECURITY.md）
function assertNoExternalLoads(file, html) {
  const external = html.match(/\b(?:src|href)="(?:https?:)?\/\/[^"]+"/g);
  if (external) fail(`${file} loads from another site: ${external.join(', ')}`);
}

// フォント（Zen Maru Gothic）は woff2 だけを配り、ライセンスの文（SIL OFL 1.1）を一緒に置く
function assertSelfHostedFont() {
  const assets = readdirSync(join(DIST, 'assets'));
  if (!assets.some((name) => name.endsWith('.woff2'))) fail('no woff2 font in dist/assets');
  const woff = assets.filter((name) => name.endsWith('.woff'));
  if (woff.length) fail(`dist/assets should not contain woff fonts (woff2 only), found ${woff.length}`);
  for (const name of assets.filter((n) => n.endsWith('.css') || n.endsWith('.js'))) {
    if (/fonts\.(?:googleapis|gstatic)\.com/.test(readFileSync(join(DIST, 'assets', name), 'utf8'))) {
      fail(`dist/assets/${name} still refers to Google Fonts`);
    }
  }
  const license = join(DIST, 'licenses', 'zen-maru-gothic-OFL.txt');
  assertFile(license);
  if (!readFileSync(license, 'utf8').includes('SIL OPEN FONT LICENSE')) fail(`${license} is not the SIL OFL text`);
}

for (const file of HTML_FILES) {
  const html = readDistHtml(file);
  assertNoRootAssetReference(file, html);
  assertReferencedBaseAssetsExist(file, html);
  assertNoExternalLoads(file, html);
  if (file !== 'index.html') assertBaseAssetReference(file, html);
}

assertSliceImages();
assertSelfHostedFont();

console.log('Pages build verification passed.');
