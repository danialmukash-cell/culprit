const fs = require('fs');
const vm = require('vm');
const path = require('path');
const html = fs.readFileSync(process.argv[2] || path.join(__dirname, '../src/culprit/web/static/index.html'), 'utf8');
const source = html.slice(html.indexOf('  function subscribe()'), html.indexOf('  // ---------------------------------------------------------------- views'));
const presets = html.slice(html.indexOf('  const SCENARIOS = ['), html.indexOf('  async function start()'));
let resolveOld;
const streams = [];
const ctx = vm.createContext({
  current: 'run-A', record: {run_id:'run-A', status:'running'}, es:null, lastSeq:0,
  pollTimer:null, openGen:1,
  clearTimeout(){}, setTimeout(){},
  EventSource: class { constructor(url){this.url=url;streams.push(this);this.listeners={};} close(){} addEventListener(k,fn){this.listeners[k]=fn;} },
  api: () => new Promise(r => {resolveOld=r;}),
  handle(){},paint(){},loadRuns(){},say(){},pollWhilePaused(){},$:()=>({})
});
vm.runInContext(source,ctx);
(async()=>{
  ctx.subscribe();
  const pending = streams[0].listeners.done();
  ctx.current='run-B';ctx.record={run_id:'run-B',status:'running'};ctx.openGen++;
  ctx.subscribe();
  resolveOld({run_id:'run-A',status:'completed'});
  await pending;
  if(ctx.record.run_id!=='run-B') throw Error('Stale SSE completion overwrote run-B with '+ctx.record.run_id);
  console.log('PASS: stale completion cannot overwrite the newly selected run');

  const seen = [];
  Object.assign(ctx, {
    current:'run-C', record:{run_id:'run-C',status:'running'}, es:null, lastSeq:7,
    handle: (ev) => seen.push(ev.kind),
    api: async (url) => url === '/api/runs/run-C/events?after=7'
      ? [{seq:8,kind:'report'}] : {run_id:'run-C',status:'completed'},
  });
  ctx.subscribe();
  await streams[streams.length - 1].listeners.done();
  if(ctx.record.status!=='completed' || seen.join()!=='report') throw Error('Events missed by the stream were not fetched: '+seen);
  console.log('PASS: events the stream did not deliver are fetched when it ends');

  const elements = {}, posted = [];
  const page = vm.createContext({
    config: {demo_repo_exists:true, demo_repo:'/demo/churn-model'}, esc:String, ico:()=>'', toast(m){throw Error(m);},
    $: (id) => elements[id] ||= {querySelectorAll: () => []},
    api: async (url, opts) => { posted.push([url, JSON.parse(opts.body)]); return {path:'/demo/fraud-risk', created:true, metric:'pr_auc', metric_good:0.8, metric_bad:0.45}; },
  });
  vm.runInContext(presets + '\nrenderPresets();', page);
  const click = (scenario) => vm.runInContext(`usePreset(SCENARIOS.find(s => s.scenario === '${scenario}'))`, page);
  await click('churn');
  if(posted.length || elements.repoInput.value!=='/demo/churn-model') throw Error('An existing demo repository must be used as it is');
  await click('fraud');
  if(JSON.stringify(posted)!=='[["/api/demo/init",{"scenario":"fraud"}]]') throw Error('Unexpected request: '+JSON.stringify(posted));
  if(elements.repoInput.value!=='/demo/fraud-risk' || !elements.startHint.textContent.includes('pr_auc went 0.8 → 0.45')) throw Error('The created demo is not offered: '+elements.startHint.textContent);
  console.log('PASS: both demo presets can be created from the page');

  const commits = html.slice(html.indexOf('  const CMT_CHIP = {'), html.indexOf('  // ---------------------------------------------------------------- activity log'));
  const list = {commitsBody:{}, commitsSub:{}};
  const board = vm.createContext({
    S: {candidates:[{sha:'aaa',subject:'a',author:'x'},{sha:'bbb',subject:'b',author:'y'}], boundaries:{good:'g',bad:'b'}, experiments:[]},
    record: {metric:'f1'}, found: null, esc:String, ico:()=>'', short:String, fmt:String, $: (id) => list[id],
    stateOf: () => 'untested', shownFor: () => null, fixExperiment: () => null,
  });
  vm.runInContext('const culpritSha = () => found;' + commits + '\nrenderCommits();', board);
  if(list.commitsBody.innerHTML.includes('not needed')) throw Error('A commit is "not needed" before the culprit is known');
  board.found = 'aaa';
  vm.runInContext('renderCommits();', board);
  if((list.commitsBody.innerHTML.match(/not needed/g) || []).length !== 1) throw Error('The other commit must be "not needed" once the culprit is known');
  console.log('PASS: commits are called "not needed" only when the culprit is known');

  const verdicts = html.slice(html.indexOf('  const isFix = (e) =>'), html.indexOf('  // ---------------------------------------------------------------- answer card'));
  const tried = vm.createContext({
    S: {testing:{}, report:null, regression:null, fixBranch:null, candidates:null, experiments:[
      {status:'failed',sha:'aaa1',ref:'aaa1'}, {status:'failed',sha:'bbb2',ref:'bbb2'}, {status:'ok',sha:'bbb2',ref:'bbb2',value:0.9}]},
    record: {status:'running'}, short:String,
  });
  const states = vm.runInContext(verdicts + "\n['aaa1','bbb2','ccc3'].map(stateOf).join()", tried);
  if(states !== 'failed,measured,untested') throw Error('Commit states: '+states);
  if(!html.includes('    failed:   () =>')) throw Error('A failed experiment needs its own chip');
  console.log('PASS: a commit whose experiment failed is not called untested');

  const head = 'b'.repeat(12);
  const withFix = (experiments) => vm.createContext({
    S: {testing:{}, report:null, candidates:null, fixBranch:'culprit/fix-1', threshold:0.03, higherIsBetter:true,
      regression:{last_good_commit:'good',first_bad_commit:head}, experiments},
    record: {status:'completed'}, short:String,
  });
  const onFix = (value) => ({status: value == null ? 'failed' : 'ok', sha:head+'+wip', ref:'culprit/fix-1', value});
  const ask = (code, ...experiments) => vm.runInContext(verdicts + '\n' + code, withFix(experiments));
  const good = {status:'ok',sha:'good',ref:'good',value:0.9}, broken = {status:'failed',sha:head,ref:head};
  if(ask(`stateOf('${head}')`, good, onFix(0.9)) !== 'untested') throw Error('An experiment on the fix says nothing about the commit below it');
  for(const [value, wanted] of [[0.9,'fixed'], [0.88,'fixed'], [0.95,'fixed'], [0.5,'bad']])
    if(ask('fixState()', good, broken, onFix(value)) !== wanted) throw Error(`The metric was NaN and is ${value} with the fix: ` + ask('fixState()', good, broken, onFix(value)));
  if(ask('fixState()', good, onFix(0.9)) !== 'measured') throw Error('Nothing is known about the bad commit, so there is no verdict on the fix');
  const twice = ask('S.experiments.map(experimentState).join()', good, {...broken,status:'ok',value:0.5}, onFix(null), onFix(0.5), onFix(0.9));
  if(twice !== 'good,bad,failed,bad,fixed') throw Error('Every attempt needs its own verdict: ' + twice);
  console.log('PASS: a fix is judged by its own value, also when the metric had become NaN');

  // The page repeats what evidence.py decided; it has no rule of its own for naming a commit or passing a fix.
  const answer = html.slice(html.indexOf('  const isFix = (e) =>'), html.indexOf('  function renderReport() {'));
  const rail = html.slice(html.indexOf('  const STAGES = ['), html.indexOf('  function renderRail() {'));
  const events = html.slice(html.indexOf('  const blank = () =>'), html.indexOf('  const toolEls = {};'))
    + html.slice(html.indexOf('  function handle(ev) {'), html.indexOf('  function paint() {'));
  const steps = [0.9, 0.875, 0.85, 0.825].map((value, i) => ({sha: `${i}`.repeat(12), value}));
  const show = (status, evs, history) => {
    const parts = {};
    const pageCtx = vm.createContext({
      record: {metric:'f1', status}, config: {}, current:'r', lastSeq:0, renderEvent(){}, renderReport(){}, esc:String, ico:()=>'',
      short: (s) => String(s).slice(0, 7), fmt:String, safeHref:String, $: (id) => parts[id] ||= {},
    });
    vm.runInContext(events + rail + answer, pageCtx);
    pageCtx.evs = [
      ...(history || [['metrics', {runs:[], regression:{last_good_commit:steps[0].sha, first_bad_commit:steps[3].sha, baseline_value:0.9, regressed_value:0.825},
        regression_threshold:0.03, higher_is_better:true}]]),
      ['candidates', {good_ref:steps[0].sha, bad_ref:steps[3].sha,
        commits: steps.slice(1).map((s, i) => ({sha:s.sha, subject:'s', author:'x', parents:[steps[i].sha]}))}],
      ...evs].map(([kind, data], i) => ({seq:i + 1, kind, data}));
    vm.runInContext('evs.forEach(handle); renderAnswer(); var stages = stageStates();', pageCtx);
    return {text: Object.values(parts).map(p => p.innerHTML || '').join(' ').replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' '), ...pageCtx.stages};
  };
  const ran = (s, proven, more) => ['experiment', {status:'ok', sha:s.sha, ref:s.sha, value:s.value, config:'smoke', proven, ...more}];
  const small = steps.map(s => ran(s, []));
  for(const [status, evs] of [['running', small], ['failed', small], ['awaiting_human', [...small, ['interrupt', {interrupts:[{}]}]]]]) {
    const seen = show(status, evs);
    if(seen.text.includes('Broken by') || seen.prove === 'done') throw Error(`Four small steps prove no commit (${status}): ${seen.text}`);
    if(seen.text.includes('Looking for the commit') !== (status === 'running')) throw Error(`Still looking? (${status}): ${seen.text}`);
  }
  // The model may list a narrower range later; what is proven does not depend on it.
  const narrower = ['candidates', {good_ref:steps[1].sha, bad_ref:steps[3].sha, commits:[{sha:steps[2].sha, subject:'s', author:'x'}]}];
  if(show('running', [...small, ran(steps[2], [steps[1].sha, steps[2].sha]), narrower]).text.includes('Broken by')) throw Error('Two proven drops, one of them outside the last list');
  const old = small.map(([kind, {proven, ...data}]) => [kind, data]);
  if(!show('failed', old).text.includes('not checked against')) throw Error('A log from an older version says nothing about proof: ' + show('failed', old).text);
  if(!show('running', [...small, ran(steps[2], [steps[2].sha])]).text.includes('Broken by 2222222')) throw Error('A proven commit is not named');
  if(show('running', [...small, ran(steps[2], [steps[1].sha, steps[2].sha])]).text.includes('Broken by')) throw Error('Two proven drops do not single out one commit');
  console.log('PASS: before the report the page names only a commit that the run has proven');

  const fixRun = (value, more) => ran({sha:steps[3].sha + '+wip', value}, [], {ref:'culprit/fix-1', ...more});
  const fixed = (report, ...evs) => show('completed', [...small, ['fix_started', {branch:'culprit/fix-1'}], ...evs,
    ['report', {report: {culprit_commit:'2222222', confidence:'high', files_changed:['a.py'], not_proven:[], recovered_value:null, pull_request:null, ...report}}]]);
  const stale = fixed({not_proven:['The fix changed after it was measured (a.py).']}, fixRun(0.9), ['tests', {passed:true}], ['edit', {}]);
  for(const claim of ['after fix', 'recovered', 'green', 'Proved']) if(stale.text.includes(claim)) throw Error(`"${claim}" for a fix that is not verified: ${stale.text}`);
  if(!stale.text.includes('fix not verified') || stale.fix !== 'fail') throw Error('The fix is not verified: ' + stale.fix + ' ' + stale.text);
  const alias = fixed({recovered_value:0.9, pull_request:'u'}, fixRun(0.9, {ref:'fix'}), fixRun(0.31, {config:'full'}));
  if(!alias.text.includes('0.9 after fix') || !alias.text.includes('Proved, fixed and verified') || alias.fix !== 'done') throw Error('A verified fix: ' + alias.fix + ' ' + alias.text);
  const nameless = fixed({recovered_value:0.9, pull_request:'u', culprit_commit:null, not_proven:['No commit is proven']}, fixRun(0.9));
  if(nameless.fix !== 'done' || nameless.prove !== 'fail' || nameless.text.includes('not verified')) throw Error('Only the commit is open: ' + nameless.text);
  const partial = fixed({recovered_value:0.88, pull_request:'u', not_proven:['The recovery is partial']}, fixRun(0.88));
  if(partial.text.includes('Proved, fixed') || partial.text.includes('not verified')) throw Error('A partial recovery: ' + partial.text);
  const live = (...evs) => show('running', [...small, ['fix_started', {branch:'culprit/fix-1'}], ...evs]);
  const recovered = {value:0.9, config:'smoke', without_fix:0.825, good:0.9};
  const verified = [fixRun(0.9, {recovered}), ['write', {path:'tests/test_guard.py', recovered}]];
  if(!live(...verified).text.includes('metric recovered') || live(...verified).fix !== 'done') throw Error('A new test does not outdate the measurement: ' + live(...verified).text);
  const changed = live(...verified, ['edit', {path:'a.py', recovered:null}]);
  if(changed.text.includes('recovered') || changed.text.includes('after fix 0') || changed.fix !== 'active') throw Error('The code changed after the measurement: ' + changed.text);
  const waits = show('awaiting_human', [...small.slice(1), ['fix_started', {branch:'culprit/fix-1'}], fixRun(0.9), ['interrupt', {interrupts:[{}]}]]);
  if(waits.text.includes('not proven')) throw Error('The human is asked only about a verified fix: ' + waits.text);
  const older = fixed({recovered_value:0.9, not_proven:undefined}, fixRun(0.9));
  if(!older.text.includes('not checked against')) throw Error('A report from an older version was never checked: ' + older.text);
  console.log('PASS: the page calls a fix verified only when the report does');

  // Two configs measure different values for the same code: 0.9/0.7 and 0.6/0.4.
  const board2 = (last) => {
    const at = (s, value, config) => ['experiment', {status:'ok', sha:s.sha, ref:s.sha, value, config, proven:[steps[3].sha], recovered:null}];
    const runs = {full: [at(steps[0], 0.9, 'full'), at(steps[3], 0.7, 'full')], smoke: [at(steps[0], 0.6, 'smoke'), at(steps[3], 0.4, 'smoke')]};
    const parts = {};
    const pageCtx = vm.createContext({
      record: {metric:'f1', status:'completed'}, config: {}, current:'r', lastSeq:0, renderEvent(){}, renderReport(){}, esc:String, ico:()=>'',
      short: (s) => String(s).slice(0, 7), fmt:String, safeHref:String, $: (id) => parts[id] ||= {},
    });
    vm.runInContext(events + rail + answer + commits, pageCtx);
    pageCtx.evs = [
      ['metrics', {runs:[], regression:{last_good_commit:steps[0].sha, first_bad_commit:steps[3].sha, baseline_value:0.9, regressed_value:0.7}, regression_threshold:0.03, higher_is_better:true}],
      ['candidates', {good_ref:steps[0].sha, bad_ref:steps[3].sha, commits:steps.slice(1).map(s => ({sha:s.sha, subject:'s', author:'x'}))}],
      ...(last === 'full' ? [...runs.smoke, ...runs.full] : [...runs.full, ...runs.smoke]),
      ['fix_started', {branch:'culprit/fix-1'}], fixRun(0.6, {recovered:{value:0.6, config:'smoke', without_fix:0.4, good:0.6}}),
    ].map(([kind, data], i) => ({seq:i + 1, kind, data}));
    return vm.runInContext('evs.forEach(handle); renderAnswer(); renderCommits(); [S.experiments.map(experimentState).join(), stateOf(S.boundaries.good), stateOf(S.boundaries.bad), fixState()].join(";")', pageCtx)
      + ' ' + Object.values(parts).map(p => p.innerHTML || '').join(' ').replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ');
  };
  for(const last of ['full', 'smoke']) {
    const seen = board2(last);
    if(!seen.startsWith('good,bad,good,bad,fixed;good;bad;fixed ')) throw Error(`Every value is compared with its own config (${last} last): ` + seen);
    if(!seen.includes('0.6 after fix · smoke') || !seen.includes('0.4 without the fix, 0.6 at the good commit')) throw Error('What is 0.6 compared with? ' + seen);
  }
  console.log('PASS: values of different configs are not compared with each other');

  const noHistory = (status, ...evs) => {
    const all = show(status, evs, []);
    return all;
  };
  const complete = {culprit_commit:'3333333', confidence:'high', files_changed:['a.py'], not_proven:[], baseline_value:0.9, regressed_value:0.5, recovered_value:0.9, pull_request:'u'};
  const without = noHistory('completed', ...small, ['fix_started', {branch:'culprit/fix-1'}], fixRun(0.9), ['pull_request', {url:'u'}], ['report', {report:complete}]);
  if([without.detect, without.prove, without.fix, without.ship].join() !== 'done,done,done,done') throw Error('A finished run without a metric history: ' + JSON.stringify(without));
  if(!without.text.includes('0.9 f1 before') || !without.text.includes('0.5 broken')) throw Error('The report holds both values: ' + without.text);
  const nothing = noHistory('completed', ['metrics', {runs:[], regression:null}], ['report', {report:{...complete, culprit_commit:null, files_changed:[], recovered_value:null, pull_request:null, not_proven:['x']}}]);
  if(nothing.detect === 'active' || nothing.prove === 'fail') throw Error('Nothing was wrong, so nothing is in progress or failed: ' + JSON.stringify(nothing));
  console.log('PASS: a run without a regression in the history does not look unfinished');

  // The history shows 0.9 -> 0.825; the run was about a later drop, and only the report knows that.
  const later = fixed({baseline_value:0.75, regressed_value:0.6, recovered_value:0.75, pull_request:'u'}, fixRun(0.75), ['pull_request', {url:'u'}]);
  if(!later.text.includes('0.75 f1 before') || !later.text.includes('0.6 broken')) throw Error('The numbers of the report count: ' + later.text);
  console.log('PASS: the headline shows the drop that the report is about');

  const proof = {recovered:{value:0.9, config:'smoke', without_fix:0.5, good:0.9}};
  const hook = ['pull_request', {mode:'failed', error:'a git hook changed a.py', recovered:null}];
  const halted = show('running', [...small, ['fix_started', {branch:'culprit/fix-1'}], fixRun(0.9, proof), ['tests', {passed:true}], ['decision', {decision:'approve'}], hook]);
  if(!halted.text.includes('a git hook changed a.py')) throw Error('Why is there no pull request? ' + halted.text);
  for(const claim of ['metric recovered', 'green']) if(halted.text.includes(claim)) throw Error(`"${claim}" after a hook changed the fix: ${halted.text}`);
  const unopened = fixed({recovered_value:0.9}, fixRun(0.9, proof), ['decision', {decision:'approve'}], ['pull_request', {mode:'failed', error:'no network'}]);
  if(unopened.ship !== 'fail' || !unopened.text.includes('no network')) throw Error('The pull request was approved and not opened: ' + JSON.stringify(unopened));
  console.log('PASS: the page says why an approved pull request was not opened');

  const card = html.slice(html.indexOf('  function renderAsk() {'), html.indexOf('  let askReturnFocus = null;'));
  const askFor = (reason) => {
    const slot = {dataset:{}, querySelectorAll:()=>[]}, other = {scrollIntoView(){}, focus(){}};
    const cardCtx = vm.createContext({
      record:{status:'awaiting_human'}, current:'r', S:{interrupts:[{id:'1', name:'x', reason}]}, esc:String, ico:()=>'', md:String, say(){}, respond(){},
      document:{}, prefersReducedMotion:()=>true, askReturnFocus:null, $: (id) => id === 'askSlot' ? slot : other,
    });
    vm.runInContext(card + '\nrenderAsk();', cardCtx);
    return slot.innerHTML;
  };
  if(!askFor({tool:'open_pull_request', input:{body:'b'}}).includes('Approve — open the pull request')) throw Error('The button for a pull request');
  if(askFor({tool:'notify', input:{message:'m'}}).includes('open the pull request')) throw Error('Approving a message opens no pull request');
  console.log('PASS: the approval button says what it approves');

  const chart = html.slice(html.indexOf('  function renderSpark() {'), html.indexOf("  window.addEventListener('resize'"));
  const drawn = {spark:{clientWidth:300,setAttribute(){},querySelectorAll:()=>[]}, sparkCap:{}, tip:{}};
  const night = (i, value) => ({run_id:'n'+i,commit:'c'+i,status:'success',timestamp:'2026-01-0'+i,metrics:{f1:value}});
  const spark = vm.createContext({
    S: {metrics:[night(1,0.9),night(2,0.9),night(3,null)], regression:{first_bad_commit:'c3',first_bad_run:'n3'}},
    record: {metric:'f1'}, esc:String, short:String, fmt:String, fixExperiment: () => null, $: (id) => drawn[id],
  });
  vm.runInContext(chart + '\nrenderSpark();', spark);
  const red = [...drawn.spark.innerHTML.matchAll(/<text[^>]*var\(--bad\)[^>]*>([^<]*)/g)].map(m => m[1]);
  if(red.join() !== 'n/a') throw Error('Red labels: '+red);
  if(!drawn.sparkCap.innerHTML.includes('3 nightly runs') || !drawn.sparkCap.innerHTML.includes('2026-01-03')) throw Error('Caption: '+drawn.sparkCap.innerHTML);
  spark.S.metrics[2] = night(3,0.5);
  vm.runInContext('renderSpark();', spark);
  if(!/var\(--bad\)">0.5</.test(drawn.spark.innerHTML) || drawn.spark.innerHTML.includes('n/a')) throw Error('The drop is not labelled');
  console.log('PASS: a night that ended in NaN is drawn as n/a, not as the last healthy value');
})().catch(e=>{console.error(e.message);process.exit(1)});
