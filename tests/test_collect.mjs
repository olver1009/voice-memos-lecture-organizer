import test from 'node:test';
import assert from 'node:assert/strict';
import {collectInventory, recordingRows} from '../scripts/collect.mjs';

const row = (title, duration = '1시간, 2분, 3초') => ({title, duration});
const folders = ['표본관측', '통계실습', '자료해석', '예시 강의', '현장연구'];
class FakeApp {
  constructor(pages, overrides = {}) {
    Object.assign(this, {pages, page: 0, total: new Set(pages.flat().map(r => JSON.stringify(r))).size,
      visibleSidebar: true, selected: true, search: '', version: 0, secondary: true, folders,
      actions: [], locked: false, recording: false}, overrides);
  }
  async getAXState(options) {
    assert.deepEqual(options, {disableDiffing: true, emit: false});
    this.version++;
    this.base = this.version * 100;
    const b = this.base;
    if (this.locked) return 'Screen locked';
    const lines = ['Window: "모든 녹음 항목", App: 음성 메모.',
      `${b} 표준 윈도우 모든 녹음 항목, ID: SceneWindow`,
      `\t${b+1} container ID: Main Window`,
      `\t\t${b+4} container Description: 보관함, ID: RecordingsList, Secondary Actions: Cancel${this.secondary ? ', Scroll Down, Scroll Up' : ''}`];
    for (const [n, r] of this.pages[this.page].entries()) {
      lines.push(`\t\t\t${b+5+n} 버튼 Description: ${r.title}, 화요일, 전사문을 사용할 수 있음, Value: ${r.duration}, Secondary Actions: Cancel, 즐겨찾기, 삭제, 이동`);
    }
    if (this.recording) lines.push(`\t${b+80} 버튼 Description: 녹음 중지, Secondary Actions: Cancel`);
    if (this.visibleSidebar) {
      lines.push(`\t${b+22} 버튼${this.selected ? ' (selected)' : ''} Description: 모든 녹음 항목, ${this.total}개의 녹음 항목, Secondary Actions: Cancel`);
      for (const [n, folder] of this.folders.entries()) {
        lines.push(`\t${b+24+n} 버튼 Description: ${folder}, 1개의 녹음 항목, Secondary Actions: Cancel, 삭제, 이름 변경`);
      }
    }
    lines.push(`\t${b+32} 버튼 사이드바`,
      `\t${b+33} 텍스트 필드 검색 (settable) Description: 제목, 전사문${this.search ? ', Value: '+this.search : ''}, Secondary Actions: Cancel`);
    return lines.join('\n');
  }
  async click(index) {
    this.actions.push(['click', index]);
    if (index === this.base+32) this.visibleSidebar = true;
    else if (index === this.base+22) this.selected = true;
    else assert.fail('Stale or incorrect click index');
  }
  async setValue(index, value) {
    assert.equal(index, this.base+33, 'use fresh search index');
    assert.equal(value, ''); this.search = value; this.actions.push(['search']);
  }
  async performSecondaryAction(index, action) {
    assert.equal(index, this.base+4, 'use fresh list index');
    assert.ok(this.secondary); assert.ok(['Scroll Up', 'Scroll Down'].includes(action));
    this.actions.push([action]); this.page = Math.max(0, Math.min(this.pages.length-1, this.page + (action === 'Scroll Up' ? -1 : 1)));
    this.onScroll?.(action);
  }
  async scroll(index, direction, pages) {
    assert.equal(index, this.base+4); assert.equal(pages, 1);
    this.actions.push(['fallback', direction]); this.page = Math.max(0, Math.min(this.pages.length-1, this.page + (direction === 'up' ? -1 : 1)));
  }
}

test('rewinds a scrolled list and collects overlapping pages exactly once', async () => {
  const a = row('10월 6일 예시 강의'), b = row('10월 5일 표본관측'), c = row('9월 22일 예시 강의');
  const app = new FakeApp([[a,b],[b,c]], {page: 1});
  const result = await collectInventory(app);
  assert.equal(result.total_count, 3); assert.deepEqual(result.rows, [a,b,c]); assert.deepEqual(result.folders, folders);
});

test('opens sidebar, selects All Recordings and clears search with fresh indices', async () => {
  const app = new FakeApp([[row('새로운 녹음')]], {visibleSidebar: false, selected: false, search: '기후'});
  const result = await collectInventory(app);
  assert.equal(result.total_count, 1); assert.equal(app.search, ''); assert.equal(app.selected, true);
  assert.equal(app.actions.filter(a => a[0] === 'click').length, 2);
});

test('sidebar, selection, search and scroll can each return a stale first tree', async () => {
  const a = row('첫 녹음'), b = row('둘째 녹음');
  const app = new FakeApp([[a], [b]], {visibleSidebar: false, selected: false, search: '검색어'});
  const observe = app.getAXState.bind(app);
  const click = app.click.bind(app), setValue = app.setValue.bind(app);
  const scroll = app.performSecondaryAction.bind(app);
  let stale;
  app.click = async index => {
    stale = index === app.base + 32
      ? state => state.split('\n').filter(line => !line.includes('개의 녹음 항목')).join('\n')
      : state => state.replace('(selected) Description: 모든 녹음 항목', 'Description: 모든 녹음 항목');
    await click(index);
  };
  app.setValue = async (...args) => {
    await setValue(...args);
    stale = state => state.replace('전사문, Secondary Actions: Cancel', '전사문, Value: 검색어, Secondary Actions: Cancel');
  };
  app.performSecondaryAction = async (index, action) => {
    await scroll(index, action);
    if (action === 'Scroll Down') stale = state => state.replace('둘째 녹음', '첫 녹음');
  };
  app.getAXState = async options => {
    const state = await observe(options), transform = stale;
    stale = undefined;
    return transform ? transform(state) : state;
  };
  assert.deepEqual((await collectInventory(app)).rows, [a, b]);
  assert.equal(app.actions.filter(a => a[0] === 'click').length, 2);
  assert.equal(app.actions.filter(a => a[0] === 'search').length, 1);
  assert.equal(app.actions.filter(a => a[0] === 'Scroll Down').length, 1);
});

test('empty inventory is valid', async () => {
  const result = await collectInventory(new FakeApp([[]]));
  assert.equal(result.total_count, 0); assert.deepEqual(result.rows, []);
});

test('uses general scroll when secondary actions are absent', async () => {
  const app = new FakeApp([[row('하나')],[row('둘')]], {secondary: false});
  assert.equal((await collectInventory(app)).rows.length, 2);
  assert.ok(app.actions.some(a => a[0] === 'fallback'));
});

test('incomplete inventory cannot be returned as complete', async () => {
  await assert.rejects(collectInventory(new FakeApp([[row('하나')]], {total: 2})), /Incomplete/);
});

test('duplicate identities on the same screen are rejected', async () => {
  await assert.rejects(collectInventory(new FakeApp([[row('같은 이름'),row('같은 이름')]], {total: 2})), /Ambiguous/);
});

test('duplicate identities on separated pages fail total-count reconciliation', async () => {
  await assert.rejects(collectInventory(new FakeApp([[row('같은 이름')],[row('중간')],[row('같은 이름')]], {total: 3})), /Incomplete/);
});

test('a new recording arriving during scrolling stops collection', async () => {
  const app = new FakeApp([[row('하나')],[row('둘')]]);
  app.onScroll = action => {if (action === 'Scroll Down') app.total++;};
  await assert.rejects(collectInventory(app), /changed during collection/);
});

test('folder change during scrolling stops collection', async () => {
  const app = new FakeApp([[row('하나')],[row('둘')]]);
  app.onScroll = action => {if (action === 'Scroll Down') app.folders = ['다른 폴더'];};
  await assert.rejects(collectInventory(app), /changed during collection/);
});

test('locked window and active recording stop before UI actions', async () => {
  for (const override of [{locked: true}, {recording: true}]) {
    const app = new FakeApp([[row('하나')]], override);
    await assert.rejects(collectInventory(app)); assert.deepEqual(app.actions, []);
  }
});

test('control-like recording and folder titles are data, including 완료', async () => {
  const names = ['완료', '일시 정지', '녹음 중지', '녹음 일시 정지'];
  const app = new FakeApp([names.map(name => row(name))], {folders: names});
  assert.deepEqual((await collectInventory(app)).rows.map(r => r.title), names);
});

test('the ordinary selected-recording Done button does not mean active recording', async () => {
  const app = new FakeApp([[row('완료')]]);
  const original = app.getAXState.bind(app);
  app.getAXState = async options => (await original(options)) + '\n\t190 버튼 Description: 완료, ID: RecordingView/DoneButton, Secondary Actions: Cancel';
  assert.equal((await collectInventory(app)).rows[0].title, '완료');
});

test('commas and decomposed Korean titles are preserved, date-like folder buttons are excluded', async () => {
  const title = '9월 22일 예시, 강의'.normalize('NFD');
  const app = new FakeApp([[row(title)]], {folders: ['폴더, 2026. 10. 6.']});
  assert.equal((await collectInventory(app)).rows[0].title, title);
});

test('unknown date description fails instead of silently dropping a recording', async () => {
  const privateTitle = '개인 녹음 제목';
  const app = new FakeApp([[row(privateTitle)]]);
  const ax = (await app.getAXState({disableDiffing:true,emit:false})).replace('화요일, 전사문', 'unknown date, 전사문');
  assert.throws(() => recordingRows(ax), error => /Unsupported/.test(error.message) && !error.message.includes(privateTitle));
});

test('same-day timestamps and yesterday identify daily and delayed recordings', async () => {
  const app = new FakeApp([[row('새로운 녹음 2')]]);
  const ax = await app.getAXState({disableDiffing:true,emit:false});
  for (const time of ['오전 9:02', '오후 3:02', '오후 4:32', '어제', '오늘', '14:30', '방금 전', '5분 전', '5 분 전',
    '11월 16일', '2037년 11월 16일', '11월 16일, 14:30', '2037년 11월 16일 오후 2:30', '오늘, 14:30']) {
    assert.equal(recordingRows(ax.replace('화요일, 전사문', `${time}, 전사문`))[0].title, '새로운 녹음 2');
  }
  assert.equal(recordingRows(ax.replace('새로운 녹음 2, 화요일', '회의, 오늘, 화요일'))[0].title, '회의, 오늘');
});

test('empty folders and empty All Recordings with 녹음 항목 없음 are collected', async () => {
  const app = new FakeApp([[row('새로운 녹음 8')]]);
  const original = app.getAXState.bind(app);
  app.getAXState = async options => (await original(options))
    .replace('Description: 예시 강의, 1개의 녹음 항목,', 'Description: 예시 강의, 녹음 항목 없음,');
  const result = await collectInventory(app);
  assert.ok(result.folders.includes('예시 강의'));

  const emptyApp = new FakeApp([[]]);
  const emptyOriginal = emptyApp.getAXState.bind(emptyApp);
  emptyApp.getAXState = async options => (await emptyOriginal(options))
    .replace('Description: 모든 녹음 항목, 0개의 녹음 항목,', 'Description: 모든 녹음 항목, 녹음 항목 없음,');
  const emptyResult = await collectInventory(emptyApp);
  assert.equal(emptyResult.total_count, 0);
  assert.deepEqual(emptyResult.rows, []);
});
