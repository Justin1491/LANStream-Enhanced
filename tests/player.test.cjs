// Run with: node --test tests/player.test.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const template = fs.readFileSync(path.join(__dirname, '../templates/player.html'), 'utf8');
const script = template.match(/<script>([\s\S]*?)<\/script>/)[1];

function player(direct = true, nativeHls = false, fetcher = async () => ({ok:true, json:async () => ({state:'ready'})}), autoplay = true, vr = null, query = '') {
  const elements = {};
  for (const id of ['playerShell', 'video', 'playerMessage', 'playerControls', 'togglePlay',
    'back30', 'forward30', 'seek', 'currentLabel', 'volume', 'fullscreenTop',
    'playbackDiagnostics', 'playbackReport', 'tryCompatible', 'audioSelect', 'subtitleSelect']) {
    const classes = new Set();
    elements[id] = Object.assign(new EventTarget(), {
      paused: true, value:'',
      classList: {
        add: name => classes.add(name), remove: name => classes.delete(name),
        contains: name => classes.has(name),
        toggle: (name, active) => active ? classes.add(name) : classes.delete(name),
      },
      setAttribute(name, value) { this[name] = value; },
      removeAttribute(name) { delete this[name]; },
    });
  }
  elements.tryCompatible.hidden = true;
  if (vr) for (const id of ['enterVr', 'returnFromVr', 'vrShell']) elements[id] = Object.assign(new EventTarget(), {focus() {}});
  const qualityModes = ['normal', 'low'].map(value => Object.assign(new EventTarget(), {value, checked:false}));
  const document = Object.assign(new EventTarget(), {
    getElementById: id => elements[id] || null,
    querySelectorAll: () => qualityModes,
    createElement: () => ({}),
  });
  let tracks=[];
  Object.assign(elements.video, {readyState:1, currentTime:0, querySelectorAll:() => tracks.slice(), load() {},
    appendChild(track) { tracks.push(track); track.remove=()=>{tracks=tracks.filter(item=>item!==track);}; },
    canPlayType: type => nativeHls && type === 'application/vnd.apple.mpegurl' ? 'maybe' : ''});
  const window = Object.assign(new EventTarget(), {performance, setTimeout:(fn, ms) => setTimeout(fn, ms).unref(), clearTimeout});
  const context = vm.createContext({document, window, fetch:fetcher, AbortController, lanstreamVr:vr});
  vm.runInContext(script.replace('{{ "true" if native else "false" }}', String(direct))
    .replace('{{ (vr180_available and vr180_suggested)|tojson }}', String(!!vr?.suggested))
    .replace('{{ autoplay|tojson }}', String(autoplay))
    .replace(/{{ url_for\('transcoded_media'.*?}}/, JSON.stringify('/stream'+query))
    .replace(/{{ url_for\('hls_media'.*?}}/, JSON.stringify('/hls'+query))
    .replace('{{ duration }}', '60').replace(/{{.*?}}/g, '"/fixture"'), context);
  return {document, window, qualityModes, ...elements};
}

test('a failed 2D startup suggests VR once available and keeps the browser error in details', () => {
  const p = player(false, false, undefined, true, {suggested:true});
  p.video.play = async () => {};
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  p.video.error = {code:4};
  p.video.dispatchEvent(new Event('error'));
  assert.match(p.playerMessage.textContent, /browser error 4/);
  p.enterVr.dispatchEvent(Object.assign(new Event('vravailability'), {detail:true}));
  assert.match(p.playerMessage.textContent, /may be a VR180 video.*Enter VR.*original/i);
  assert.doesNotMatch(p.playerMessage.textContent, /failed|error/i);
  assert.equal(p.playbackDiagnostics.hidden, false);
  assert.equal(JSON.parse(p.playbackReport.textContent).browser.error, 4);
  p.enterVr.dispatchEvent(Object.assign(new Event('vravailability'), {detail:false}));
  assert.match(p.playerMessage.textContent, /browser error 4/);
});

test('VR advice does not replace unrelated, network, or midstream errors', () => {
  for(const [suggested, played, code] of [[false,false,4], [true,false,2], [true,true,3]]) {
    const p = player(false, false, undefined, true, {suggested});
    p.video.play = async () => {};
    p.enterVr.dispatchEvent(Object.assign(new Event('vravailability'), {detail:true}));
    p.window.dispatchEvent(new Event('DOMContentLoaded'));
    if(played)p.video.dispatchEvent(new Event('playing'));
    p.video.error = {code};
    p.video.dispatchEvent(new Event('error'));
    assert.match(p.playerMessage.textContent, /Playback failed/);
  }
});

test('VR advice for an encoder startup failure retains the server report', async () => {
  const p = player(false, true, async () => ({ok:false, json:async () => ({
    state:'failed', phase:'encoder_exit', exit_code:3,
  })}), true, {suggested:true});
  p.enterVr.dispatchEvent(Object.assign(new Event('vravailability'), {detail:true}));
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  await new Promise(setImmediate);
  assert.match(p.playerMessage.textContent, /Enter VR/);
  assert.equal(JSON.parse(p.playbackReport.textContent).server.exit_code, 3);
});

test('Enter VR unloads 2D, blocks hidden shortcuts, and returns paused at the VR position', () => {
  let options, plays = 0, loads = 0;
  const p = player(true, false, undefined, true, {start(value) { options=value; value.beforeStart(); }});
  const clock=stallClock(p);
  p.video.play = () => { plays++; return Promise.resolve(); };
  p.video.pause = () => { p.video.paused = true; };
  p.video.load = () => { loads++; };
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  assert.equal(clock.count(), 1);
  p.video.currentTime = 23;p.video.volume = 0.5;
  p.enterVr.onclick();
  assert.equal(clock.count(), 0);
  p.video.error={code:4};p.video.dispatchEvent(new Event('error'));p.video.error=null;
  assert.equal(options.time, 23);
  assert.equal(options.volume, 0.5);
  assert.equal(p.video.src, undefined);
  assert.equal(p.playerShell.hidden, true);
  assert.equal(p.vrShell.hidden, false);
  p.playerShell.requestFullscreen = () => assert.fail('Hidden player must ignore fullscreen shortcuts');
  for(const key of [' ', 'f']) p.document.dispatchEvent(Object.assign(new Event('keydown'), {key}));
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  assert.equal(plays, 1);
  options.onEnd(41);
  assert.equal(p.seek.value, 41);
  assert.equal(p.playerShell.hidden, false);
  assert.equal(p.vrShell.hidden, true);
  assert.equal(plays, 1, 'Return must wait for Play rather than autostart a second decoder');
  p.togglePlay.onclick();
  assert.equal(p.video.currentTime, 41);
  assert.equal(plays, 2);
  assert.equal(loads, 3);
});

test('Enter VR aborts pending HLS preparation and ignores its late completion', async () => {
  let options, signal, release;
  const p = player(false, true, (url, opts) => {signal=opts.signal;return new Promise(resolve=>{release=resolve;});}, true,
    {start(value) { options=value; value.beforeStart(); }});
  p.video.pause = () => {};
  p.video.play = () => assert.fail('Abandoned HLS must never start playback');
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  p.enterVr.onclick();
  assert.equal(signal.aborted, true);
  release({ok:true,json:async()=>({state:'ready'})});
  await new Promise(setImmediate);
  assert.equal(p.video.src, undefined);
  options.onEnd(17, 'VR unavailable');
  assert.equal(p.seek.value, 17);
  assert.equal(p.playerMessage.textContent, 'VR unavailable');
});

test('iPhone Safari enters and exits native video fullscreen and updates the button', async () => {
  const p = player();
  let entries = 0, exits = 0;
  p.video.webkitEnterFullscreen = () => {
    entries++;
    p.video.webkitDisplayingFullscreen = true;
    p.video.dispatchEvent(new Event('webkitbeginfullscreen'));
  };
  p.video.webkitExitFullscreen = () => {
    exits++;
    p.video.webkitDisplayingFullscreen = false;
    p.video.dispatchEvent(new Event('webkitendfullscreen'));
  };
  await p.fullscreenTop.onclick();
  assert.equal(entries, 1, 'the button must call Safari video fullscreen');
  assert.equal(p.fullscreenTop['aria-label'], 'Exit fullscreen');
  await p.fullscreenTop.onclick();
  assert.equal(exits, 1);
  assert.equal(p.fullscreenTop['aria-label'], 'Enter fullscreen');
  await p.fullscreenTop.onclick();
  // Safari's Done button exits without clicking the page button.
  p.video.webkitDisplayingFullscreen = false;
  p.video.dispatchEvent(new Event('webkitendfullscreen'));
  assert.equal(p.fullscreenTop.textContent, 'Fullscreen');
  assert.equal(p.playerShell.classList.contains('is-fullscreen'), false);
});

for (const prefix of ['', 'webkit']) {
  test(`${prefix || 'standard'} page fullscreen still takes priority over native video`, async () => {
    const p = player();
    const request = prefix ? 'webkitRequestFullscreen' : 'requestFullscreen';
    const exit = prefix ? 'webkitExitFullscreen' : 'exitFullscreen';
    const state = prefix ? 'webkitFullscreenElement' : 'fullscreenElement';
    const event = prefix ? 'webkitfullscreenchange' : 'fullscreenchange';
    p.video.webkitEnterFullscreen = () => assert.fail('page fullscreen should be preferred');
    p.playerShell[request] = () => {
      p.document[state] = p.playerShell;
      p.document.dispatchEvent(new Event(event));
    };
    p.document[exit] = () => {
      p.document[state] = null;
      p.document.dispatchEvent(new Event(event));
    };
    await p.fullscreenTop.onclick();
    assert.equal(p.document[state], p.playerShell);
    assert.equal(p.fullscreenTop['aria-label'], 'Exit fullscreen');
    await p.fullscreenTop.onclick();
    assert.equal(p.document[state], null);
    assert.equal(p.fullscreenTop['aria-label'], 'Enter fullscreen');
  });

  test(`disabled ${prefix || 'standard'} page fullscreen uses native video`, async () => {
    const p = player();
    p.document[prefix ? 'webkitFullscreenEnabled' : 'fullscreenEnabled'] = false;
    p.playerShell[prefix ? 'webkitRequestFullscreen' : 'requestFullscreen'] = () => assert.fail('API is disabled');
    let entered = false;
    p.video.webkitEnterFullscreen = () => { entered = true; };
    await p.fullscreenTop.onclick();
    assert.equal(entered, true);
  });
}

test('unavailable fullscreen explains the problem', async () => {
  const p = player();
  await p.fullscreenTop.onclick();
  assert.match(p.playerMessage.textContent || '', /fullscreen.*not supported/i);
  assert.equal(p.playerMessage.classList.contains('hidden'), false);
});

for (const api of ['requestFullscreen', 'webkitEnterFullscreen']) {
  test(`${api} failure gives visible guidance`, async () => {
    const p = player();
    if (api === 'requestFullscreen') {
      p.playerShell[api] = () => Promise.reject(new Error('Denied'));
    } else {
      p.video[api] = () => { throw new Error('Metadata not loaded'); };
    }
    await p.fullscreenTop.onclick();
    assert.match(p.playerMessage.textContent || '', /fullscreen.*playback.*try again/i);
    assert.equal(p.playerMessage.classList.contains('hidden'), false);
  });
}

for (const direct of [true, false]) {
  test(`${direct ? 'direct' : 'transcoded'} autoplay denial prompts for Play and recovers on tap`, async () => {
    const p = player(direct);
    p.video.play = () => Promise.reject(Object.assign(new Error('Gesture required'), {name:'NotAllowedError'}));
    p.window.dispatchEvent(new Event('DOMContentLoaded'));
    await new Promise(setImmediate);
    assert.equal(p.playerMessage.textContent, 'Tap Play to start playback.');
    assert.equal(p.playerMessage.classList.contains('hidden'), false);
    p.video.dispatchEvent(new Event('waiting'));
    assert.equal(p.playerMessage.textContent, 'Tap Play to start playback.', 'paused video must not overwrite the prompt with Buffering');

    p.video.play = () => {
      p.video.paused = false;
      p.video.dispatchEvent(new Event('playing'));
      return Promise.resolve();
    };
    p.togglePlay.onclick();
    await new Promise(setImmediate);
    assert.equal(p.playerMessage.classList.contains('hidden'), true);
    assert.equal(p.togglePlay['aria-label'], 'Pause');
    p.video.dispatchEvent(new Event('waiting'));
    assert.equal(p.playerMessage.textContent, 'Buffering…', 'active playback should still report buffering');
  });
}

test('paused video does not report buffering and final transcoder failures retain their error', async () => {
  const p = player(false);
  p.video.play = () => Promise.reject(Object.assign(new Error('Load replaced'), {name:'AbortError'}));
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  await new Promise(setImmediate);
  p.video.dispatchEvent(new Event('waiting'));
  assert.notEqual(p.playerMessage.textContent, 'Buffering…');
  p.video.error = {code:4};
  p.video.dispatchEvent(new Event('error'));
  p.video.dispatchEvent(new Event('waiting'));
  assert.match(p.playerMessage.textContent, /Playback failed \(browser error 4\)/);
});

for (const direct of [true, false]) {
  test(`${direct ? 'direct' : 'transcoded'} autoplay off waits for Play, including quality selection`, async () => {
    let requests = 0, plays = 0;
    const p = player(direct, false, async () => { requests++; }, false);
    p.video.play = () => { plays++; return Promise.resolve(); };
    p.window.dispatchEvent(new Event('DOMContentLoaded'));
    assert.equal(p.video.src, undefined);
    assert.equal(plays, 0);
    assert.equal(requests, 0);
    assert.equal(p.playerMessage.textContent, 'Tap Play to start playback.');
    const low = p.qualityModes.find(radio => radio.value === 'low');
    low.checked = true; low.dispatchEvent(new Event('change'));
    assert.equal(plays, 0);
    assert.equal(p.video.src, undefined);
    p.togglePlay.onclick();
    assert.equal(plays, 1);
    assert.match(p.video.src, /low=1$/);
    p.video.dispatchEvent(new Event('playing'));
    assert.equal(p.togglePlay['aria-label'], 'Pause');
    p.video.dispatchEvent(new Event('pause'));
    assert.equal(p.togglePlay['aria-label'], 'Play');
  });
}

test('Normal and Low Bandwidth preserve position when switching and seeking', () => {
  const p = player(false);
  p.video.play = () => Promise.resolve();
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  p.video.currentTime = 12;
  const low = p.qualityModes.find(radio => radio.value === 'low');
  low.checked = true;
  low.dispatchEvent(new Event('change'));
  assert.match(p.video.src, /start=12&audio=&low=1$/);
  p.video.currentTime = 3;
  p.forward30.onclick();
  assert.match(p.video.src, /start=45&audio=&low=1$/);
  const normal = p.qualityModes.find(radio => radio.value === 'normal');
  normal.checked = true;
  normal.dispatchEvent(new Event('change'));
  assert.match(p.video.src, /start=48&audio=$/);
});

test('direct metadata startup preserves the latest early seek', () => {
  const p = player();
  let plays = 0;
  p.video.readyState = 0;
  p.video.play = () => { plays++; return Promise.resolve(); };
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  p.seek.value = '24'; p.seek.onchange();
  p.seek.value = '39'; p.seek.onchange();
  p.video.readyState = 1;
  p.video.dispatchEvent(new Event('loadedmetadata'));
  assert.equal(p.video.currentTime, 39);
  assert.equal(plays, 1);
});

test('direct metadata callback cannot seek or play a replacement stream', () => {
  const p = player();
  let plays = 0;
  p.video.readyState = 0;
  p.video.play = () => { plays++; return Promise.resolve(); };
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  p.seek.value = '24'; p.seek.onchange();
  const low = p.qualityModes.find(radio => radio.value === 'low');
  low.checked = true; low.dispatchEvent(new Event('change'));
  p.video.currentTime = 2;
  const before = plays;
  p.video.readyState = 1;
  p.video.dispatchEvent(new Event('loadedmetadata'));
  assert.equal(p.video.currentTime, 2);
  assert.equal(plays, before);
});

for (const nativeHls of [false, true]) {
  test(`a rejected direct source gets one Normal ${nativeHls?'HLS':'MP4'} fallback at its pending seek`, async () => {
    const requests=[];
    const p=player(true, nativeHls, async url => {
      requests.push(url);
      return {ok:true, json:async()=>({state:'ready'})};
    }, true, null, '?even=1');
    let plays=0;
    p.video.play=()=>{plays++;return Promise.resolve();};
    p.video.readyState=0;
    p.audioSelect.value='2';
    p.subtitleSelect.value='3';
    p.window.dispatchEvent(new Event('DOMContentLoaded'));
    p.seek.value='12';p.seek.onchange();
    assert.equal(p.video.src,'/fixture');
    assert.equal(requests.length,0);
    p.video.error={code:4};p.video.dispatchEvent(new Event('error'));
    await new Promise(setImmediate);
    assert.match(p.video.src,nativeHls?/^\/hls\?even=1&stream=.*&start=12&audio=2$/:/^\/stream\?even=1&start=12&audio=2$/);
    assert.match(p.video.querySelectorAll('track')[0].src,/stream=3&start=12$/);
    p.video.dispatchEvent(new Event('loadedmetadata'));
    p.video.dispatchEvent(new Event('error'));
    assert.equal(requests.length,nativeHls?1:0);
    assert.equal(plays,1);
    assert.match(p.playerMessage.textContent,/Playback failed \(browser error 4\)/);
  });
}

test('a midstream decoder error resumes from the last observed frame and keeps compatible Normal after a quality change', () => {
  const p=player();
  p.video.play=()=>Promise.resolve();
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  p.video.currentTime=17;p.video.dispatchEvent(new Event('timeupdate'));
  p.video.currentTime=0;p.video.error={code:3};
  p.video.dispatchEvent(new Event('pause')); // A failed decoder can pause its own element.
  p.video.dispatchEvent(new Event('error'));
  assert.match(p.video.src,/^\/stream\?start=17&audio=$/);
  for(const radio of [p.qualityModes[1],p.qualityModes[0]]){
    radio.checked=true;radio.dispatchEvent(new Event('change'));
  }
  assert.match(p.video.src,/^\/stream\?start=17&audio=$/);
});

test('a failure while the viewer is paused defers the encoder until Play', () => {
  const p=player();
  p.video.play=()=>Promise.resolve();
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  p.video.currentTime=9;p.video.dispatchEvent(new Event('pause'));
  p.video.error={code:3};p.video.dispatchEvent(new Event('error'));
  assert.equal(p.video.src,'/fixture');
  assert.match(p.playerMessage.textContent,/Tap Play/);
  p.togglePlay.onclick();
  assert.match(p.video.src,/^\/stream\?start=9&audio=$/);
});

test('a decoder failure after blocked autoplay waits for the viewer to press Play', async () => {
  const p=player(),clock=stallClock(p);
  p.video.play=()=>Promise.reject(Object.assign(new Error('Gesture required'),{name:'NotAllowedError'}));
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  await new Promise(setImmediate);
  assert.equal(clock.count(),0);
  p.video.error={code:4};p.video.dispatchEvent(new Event('error'));
  assert.equal(p.video.src,'/fixture');
  p.video.play=()=>Promise.resolve();
  p.togglePlay.onclick();
  assert.match(p.video.src,/^\/stream\?start=0&audio=$/);
});

function stallClock(p) {
  let now=0,timer=null,arms=0;
  p.window.performance={now:()=>now};
  p.window.setTimeout=(fn,delay)=>{
    assert.equal(timer,null);
    arms++;
    return timer={fn,at:now+delay};
  };
  p.window.clearTimeout=id=>{if(timer===id)timer=null;};
  function advance(ms){
    const end=now+ms;
    while(timer&&timer.at<=end){const {fn,at}=timer;now=at;timer=null;fn();}
    now=end;
  }
  return {advance,arms:()=>arms,count:()=>Number(timer!==null),expire:()=>advance(timer.at-now)};
}

test('a direct startup stuck before metadata offers compatible playback only on request', () => {
  const p=player(), clock=stallClock(p);
  let plays=0;
  p.video.readyState=0;p.video.play=()=>{plays++;return Promise.resolve();};
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  p.video.dispatchEvent(new Event('stalled'));
  p.seek.value='21';p.seek.onchange();
  assert.equal(clock.count(),1);
  assert.equal(p.tryCompatible.hidden,true);
  clock.expire();
  assert.equal(p.tryCompatible.hidden,false);
  assert.equal(p.video.src,'/fixture');
  assert.equal(plays,0);
  p.tryCompatible.onclick();
  assert.equal(p.tryCompatible.hidden,true);
  assert.match(p.video.src,/^\/stream\?start=21&audio=$/);
  assert.equal(plays,1);
});

test('brief or resolved stalls, manual pauses and network errors leave direct playback in place', () => {
  const p=player(),clock=stallClock(p);
  p.video.play=()=>Promise.resolve();
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  p.video.paused=false;p.video.readyState=4;p.video.dispatchEvent(new Event('playing'));
  assert.equal(clock.count(),0);
  p.video.dispatchEvent(new Event('waiting'));
  p.video.dispatchEvent(new Event('timeupdate'));
  assert.equal(clock.count(),1,'An unchanged playback position is not recovery');
  p.video.readyState=4;p.video.currentTime=1;p.video.dispatchEvent(new Event('timeupdate'));
  assert.equal(clock.count(),0);
  assert.equal(p.tryCompatible.hidden,true);
  p.video.dispatchEvent(new Event('waiting'));clock.expire();
  assert.equal(p.tryCompatible.hidden,false);
  p.video.paused=true;p.video.dispatchEvent(new Event('pause'));
  assert.equal(p.tryCompatible.hidden,true);
  p.video.dispatchEvent(new Event('stalled'));
  assert.equal(clock.count(),0);
  p.video.error={code:2};p.video.dispatchEvent(new Event('error'));
  assert.equal(p.video.src,'/fixture');
  assert.match(p.playerMessage.textContent,/Playback failed \(browser error 2\)/);
});

test('partial progress during buffering starts a full grace period from the last advance', () => {
  const p=player(),clock=stallClock(p);
  p.video.play=()=>Promise.resolve();
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  p.video.paused=false;p.video.readyState=2;p.video.dispatchEvent(new Event('playing'));
  const arms=clock.arms();
  for(let i=1;i<=12;i++){
    clock.advance(1000);p.video.currentTime=i*0.05;p.video.dispatchEvent(new Event('timeupdate'));
  }
  assert.equal(clock.arms(),arms,'Progress updates extend the deadline without creating a timer per frame');
  clock.advance(14999);
  assert.equal(p.tryCompatible.hidden,true);
  clock.advance(1);
  assert.equal(p.tryCompatible.hidden,false);
  p.video.currentTime=1;p.video.dispatchEvent(new Event('timeupdate'));
  assert.equal(p.tryCompatible.hidden,true);
  clock.advance(10000);p.video.currentTime=1.5; // Some browsers coalesce timeupdate events.
  clock.advance(5000);
  assert.equal(p.tryCompatible.hidden,true);
  clock.advance(15000);
  assert.equal(p.tryCompatible.hidden,false);
  assert.equal(p.video.src,'/fixture');
});

test('native HLS uses a fresh stream for seeking and quality changes', async () => {
  const p = player(false, true);
  p.video.play = () => Promise.resolve();
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  await new Promise(setImmediate);
  assert.match(p.video.src, /\?stream=.*-1&start=0&audio=$/);
  p.video.currentTime = 3;
  p.forward30.onclick();
  await new Promise(setImmediate);
  assert.match(p.video.src, /\?stream=.*-2&start=33&audio=$/);
  const low = p.qualityModes.find(radio => radio.value === 'low');
  low.checked = true;
  low.dispatchEvent(new Event('change'));
  await new Promise(setImmediate);
  assert.match(p.video.src, /\?stream=.*-3&start=36&audio=&low=1$/);
  const normal = p.qualityModes.find(radio => radio.value === 'normal');
  normal.checked = true;
  normal.dispatchEvent(new Event('change'));
  await new Promise(setImmediate);
  assert.match(p.video.src, /\?stream=.*-4&start=39&audio=$/);
});

test('native HLS support preserves direct playback for compatible files', () => {
  const p = player(true, true);
  p.video.play = () => Promise.resolve();
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  assert.equal(p.video.src, '/fixture');
});

test('native HLS resumes from the paused position with a fresh stream', async () => {
  const p = player(false, true);
  p.video.play = () => Promise.resolve();
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  await new Promise(setImmediate);
  p.video.currentTime = 7;
  p.video.dispatchEvent(new Event('pause'));
  p.togglePlay.onclick();
  await new Promise(setImmediate);
  assert.match(p.video.src, /-2&start=7&audio=$/);
  p.video.currentTime = 2;
  p.video.dispatchEvent(new Event('pause'));
  p.video.dispatchEvent(new Event('play'));
  await new Promise(setImmediate);
  assert.match(p.video.src, /-3&start=9&audio=$/);
});

test('switching from paused HLS to direct playback clears its resume position', async () => {
  const p = player(true, true);
  p.video.play = () => Promise.resolve();
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  const low = p.qualityModes.find(radio => radio.value === 'low');
  low.checked = true;
  low.dispatchEvent(new Event('change'));
  await new Promise(setImmediate);
  p.video.currentTime = 7;
  p.video.dispatchEvent(new Event('pause'));
  const normal = p.qualityModes.find(radio => radio.value === 'normal');
  normal.checked = true;
  normal.dispatchEvent(new Event('change'));
  p.video.currentTime = 9;
  p.video.dispatchEvent(new Event('play'));
  assert.equal(p.video.src, '/fixture');
  assert.equal(p.video.currentTime, 9);
});

test('HLS waits through server startup before asking Safari to load the playlist', async () => {
  const requests = [];
  const p = player(false, true, async url => {
    requests.push(url);
    return {ok:true, json:async () => requests.length === 1
      ? {state:'starting', phase:'first_segment', progress:{frames:12}}
      : {state:'ready'}};
  });
  let poll, plays = 0;
  p.window.setTimeout = callback => { poll = callback; return 1; };
  p.video.pause = () => {};
  p.video.play = () => { plays++; return Promise.resolve(); };
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  await new Promise(setImmediate);
  assert.equal(p.video.src, undefined, 'Safari must not receive an unpublished playlist');
  assert.equal(plays, 0);
  assert.match(requests[0], /&prepare=1$/);
  assert.match(p.playbackReport.textContent, /first_segment/);
  poll();
  await new Promise(setImmediate);
  assert.equal(plays, 1);
  assert.match(p.video.src, /-1&start=0&audio=$/);
  assert.equal(requests.length, 2);
});

test('failed HLS startup shows the server failure without loading failed media', async () => {
  const p = player(false, true, async () => ({ok:false, json:async () => ({
    state:'failed', phase:'encoder_exit', backend:'qsv', exit_code:3,
  })}));
  p.video.pause = () => {};
  p.video.play = () => assert.fail('A failed encoder cannot produce playable media');
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  await new Promise(setImmediate);
  assert.equal(p.video.src, undefined);
  assert.match(p.playerMessage.textContent, /server.*encoder.*failed/i);
  assert.match(p.playbackReport.textContent, /"exit_code": 3/);
  assert.equal(p.playbackDiagnostics.hidden, false);
});

for (const finalReport of [{running:true, segments:3}, {running:false, segments:2}]) {
  test(`a rejected short HLS playlist retries the same encoder once (running=${finalReport.running})`, async () => {
    const requests = [];
    const reports = [{running:true, segments:1}, {running:true, segments:2}, finalReport];
    const p = player(false, true, async url => {
      requests.push(url);
      const {running, segments} = reports.shift();
      return {ok:true, json:async () => ({state:'ready', running, files:{segments}})};
    });
    let poll, plays = 0;
    p.window.setTimeout = (callback, delay) => { if (delay === 1000) poll = callback; return 1; };
    p.video.play = () => { plays++; return Promise.resolve(); };
    p.window.dispatchEvent(new Event('DOMContentLoaded'));
    await new Promise(setImmediate);
    const original = p.video.src;
    assert.equal(plays, 1, 'healthy clients can start after the first published segment');
    p.video.error = {code:4};
    p.video.dispatchEvent(new Event('error'));
    await new Promise(setImmediate);
    assert.equal(plays, 1);
    poll();
    await new Promise(setImmediate);
    assert.equal(plays, 2);
    assert.equal(p.video.src, original);
    assert.deepEqual(requests, Array(3).fill(original + '&prepare=1'));
    p.video.dispatchEvent(new Event('error'));
    assert.equal(requests.length, 3);
    assert.match(p.playerMessage.textContent, /Playback failed/);
  });
}

for (const stalled of ['request', 'response body']) {
  test(`HLS preparation aborts a stalled ${stalled} at its deadline and Play can retry`, async () => {
    let requests = 0, signal;
    const p = player(false, true, async (url, options) => {
      requests++;
      if (requests > 1) return {ok:true, json:async () => ({state:'ready'})};
      signal = options.signal;
      const pending = new Promise((resolve, reject) => {
        signal?.addEventListener('abort', () => reject(new Error('Aborted')), {once:true});
      });
      return stalled === 'request' ? pending : {ok:true, json:() => pending};
    });
    let expire;
    const cleared = [];
    p.window.setTimeout = (callback, delay) => {
      assert.equal(delay, 90000);
      expire = callback;
      return 42;
    };
    p.window.clearTimeout = timer => cleared.push(timer);
    p.video.pause = () => {};
    p.video.play = () => Promise.resolve();
    p.window.dispatchEvent(new Event('DOMContentLoaded'));
    await new Promise(setImmediate);
    assert.equal(typeof expire, 'function', 'Preparation must arm a deadline before awaiting the network');
    expire();
    await new Promise(setImmediate);
    assert.equal(signal.aborted, true);
    assert.equal(p.video.src, undefined);
    assert.match(p.playerMessage.textContent, /after 90 seconds/);
    assert.deepEqual(cleared, [42]);
    p.togglePlay.onclick();
    await new Promise(setImmediate);
    assert.equal(requests, 2, 'Play must start a new preparation after timeout');
    assert.match(p.video.src, /-2&start=0&audio=$/);
    assert.deepEqual(cleared, [42, 42], 'Successful preparation also clears its timer');
  });
}

test('seeking and returning to direct playback abort superseded HLS requests', async () => {
  const signals = [];
  const p = player(true, true, (url, {signal}) => new Promise((resolve, reject) => {
    signals.push(signal);
    signal.addEventListener('abort', () => reject(new Error('Aborted')), {once:true});
  }));
  p.video.play = () => Promise.resolve();
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  const [normal, low] = p.qualityModes;
  low.checked = true;
  low.dispatchEvent(new Event('change'));
  p.forward30.onclick();
  assert.deepEqual(signals.map(signal => signal.aborted), [true, false]);
  normal.checked = true;
  normal.dispatchEvent(new Event('change'));
  await new Promise(setImmediate);
  assert.equal(signals[1].aborted, true);
  assert.equal(p.video.src, '/fixture');
  assert.equal(p.video.currentTime, 30);
  assert.doesNotMatch(p.playerMessage.textContent, /90 seconds/);
});

test('an expired old HLS preparation cannot interrupt a newer preparation', async () => {
  let release;
  const p = player(false, true, (url, {signal} = {}) => url.includes('-1&')
    ? new Promise((resolve, reject) => signal?.addEventListener('abort', () => reject(new Error('Aborted'))))
    : new Promise(resolve => { release = resolve; }));
  const deadlines = [];
  p.window.setTimeout = callback => { deadlines.push(callback); return deadlines.length; };
  p.window.clearTimeout = () => {};
  p.video.pause = () => {};
  p.video.play = () => Promise.resolve();
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  const low = p.qualityModes.find(radio => radio.value === 'low');
  low.checked = true;
  low.dispatchEvent(new Event('change'));
  const message = p.playerMessage.textContent;
  assert.equal(deadlines.length, 2);
  deadlines[0]();
  await new Promise(setImmediate);
  assert.equal(p.playerMessage.textContent, message);
  release({ok:true, json:async () => ({state:'ready'})});
  await new Promise(setImmediate);
  assert.match(p.video.src, /-2&start=0&audio=&low=1$/);
});

test('late readiness for a replaced generation cannot restart old playback', async () => {
  let release;
  const p = player(false, true, url => url.includes('-1&')
    ? new Promise(resolve => { release = resolve; })
    : Promise.resolve({ok:true, json:async () => ({state:'ready'})}));
  p.video.pause = () => {};
  p.video.play = () => Promise.resolve();
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  const low = p.qualityModes.find(radio => radio.value === 'low');
  low.checked = true;
  low.dispatchEvent(new Event('change'));
  await new Promise(setImmediate);
  assert.match(p.video.src, /-2&start=0&audio=&low=1$/);
  assert.equal(typeof release, 'function');
  release({ok:true, json:async () => ({state:'ready'})});
  await new Promise(setImmediate);
  assert.match(p.video.src, /-2&start=0&audio=&low=1$/);
});

test('an HLS autoplay denial is retried inside the Play gesture without another preparation', async () => {
  let requests=0, plays=0;
  const p=player(false,true,async()=>{requests++;return {ok:true,json:async()=>({state:'ready'})};});
  p.video.pause=()=>{};
  p.video.play=()=>{
    if(++plays===1)return Promise.reject(Object.assign(new Error('Gesture required'),{name:'NotAllowedError'}));
    return Promise.resolve();
  };
  p.window.dispatchEvent(new Event('DOMContentLoaded'));
  await new Promise(setImmediate);
  assert.equal(p.playerMessage.textContent,'Tap Play to start playback.');
  p.togglePlay.onclick();
  assert.equal(plays,2,'The click itself must call play, preserving the Safari user gesture');
  await new Promise(setImmediate);
  assert.equal(requests,1,'Do not replace the ready stream to retry autoplay');
});
