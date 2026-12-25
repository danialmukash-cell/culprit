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
    stateOf: () => 'untested', measuredAt: () => null, calibration: () => null, fixExperiment: () => null,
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
