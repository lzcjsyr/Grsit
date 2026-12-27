// Browser capture only: clip time belongs to the composition, never the wall clock.
const fs = require('node:fs');
const path = require('node:path');
const { createRequire } = require('node:module');
const spec = JSON.parse(fs.readFileSync(0, 'utf8'));
const puppeteer = createRequire(path.join(spec.modules, 'package.json'))('puppeteer-core');

function writeJsonAtomic(targetPath, payload) {
  if (!targetPath) return;
  fs.mkdirSync(path.dirname(targetPath), {recursive: true});
  const temporary = `${targetPath}.${process.pid}.${Date.now()}.tmp`;
  try {
    fs.writeFileSync(temporary, JSON.stringify(payload, null, 2));
    fs.renameSync(temporary, targetPath);
  } catch (err) {
    try { fs.unlinkSync(temporary); } catch {}
    throw err;
  }
}

(async () => {
  const root = fs.realpathSync(spec.work);
  const {openAssets} = require('./browser_assets.cjs');
  let assets;
  let browser;
  let cancelled = false;
  let cancelSignal = null;
  const fastPng = spec.fastPng !== false;
  const screenshotOpts = fastPng ? {type: 'png', optimizeForSpeed: true} : {type: 'png'};
  const errors = [];
  const timings = {
    launchMs: 0,
    checkMs: 0,
    renderInitMs: 0,
    drawMs: 0,
    screenshotMs: 0,
    writeMs: 0,
    totalMs: 0,
  };
  const startedAt = performance.now();
  const report = {
    success: false,
    width: spec.width,
    height: spec.height,
    fps: spec.fps,
    frames: 0,
    fastPng,
    errors,
    timings,
  };

  const statusTarget = spec.statusPath === null
    ? null
    : (spec.statusPath || path.join(root, 'render-status.json'));

  const status = (phase, completed = 0, total = 0) => {
    if (!statusTarget) return;
    try {
      const temporary = `${statusTarget}.${process.pid}.tmp`;
      fs.mkdirSync(path.dirname(statusTarget), {recursive: true});
      fs.writeFileSync(temporary, JSON.stringify({phase, completed, total, updatedAt: Date.now()}));
      fs.renameSync(temporary, statusTarget);
    } catch {
      // Status updates are best-effort; never abort rendering because of a transient rename error.
    }
  };

  const onSignal = sig => {
    cancelled = true;
    cancelSignal = sig;
    if (browser) {
      browser.close().catch(() => {});
    }
  };
  process.on('SIGTERM', () => onSignal('SIGTERM'));
  process.on('SIGINT', () => onSignal('SIGINT'));

  const ensureNotCancelled = () => {
    if (cancelled) {
      const err = new Error(`Browser capture cancelled by ${cancelSignal || 'signal'}`);
      err.cancelled = true;
      throw err;
    }
  };

  const openIsolatedScene = async (pageErrors) => {
    const context = await browser.createBrowserContext();
    const page = await context.newPage();
    try {
      await page.setViewport({width: spec.width, height: spec.height, deviceScaleFactor: 1});
      page.on('pageerror', err => pageErrors.push(String(err)));
      page.on('console', msg => { if (msg.type() === 'error') pageErrors.push(msg.text()); });
      await assets.attach(page, pageErrors);
      page.on('response', response => {
        if (response.status() >= 400) pageErrors.push(`HTTP ${response.status()}: ${response.url()}`);
      });
      await page.evaluateOnNewDocument(payload => {
        window.clipPayload = payload;
        window.clipTools = {
          async seekVideo(video, time) {
            video.pause();
            if (video.readyState < 1) await new Promise((resolve, reject) => {
              video.addEventListener('loadedmetadata', resolve, {once: true});
              video.addEventListener('error', () => reject(Error('Video failed: ' + video.src)), {once: true});
            });
            const target = Math.max(0, Math.min(time, Number.isFinite(video.duration) ? Math.max(0, video.duration - 1 / 1000) : time));
            if (Math.abs(video.currentTime - target) < 1e-7 && video.readyState >= 2 && !video.seeking) return;
            await new Promise((resolve, reject) => {
              const done = () => { cleanup(); resolve(); };
              const fail = () => { cleanup(); reject(Error('Video seek failed: ' + video.src)); };
              const timer = setTimeout(fail, 10000);
              const cleanup = () => { clearTimeout(timer); video.removeEventListener('seeked', done); video.removeEventListener('error', fail); };
              video.addEventListener('seeked', done, {once: true});
              video.addEventListener('error', fail, {once: true});
              video.currentTime = target;
            });
            // seeked means the decoder finished; allow its texture to reach the compositor.
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          }
        };
      }, spec.payload);
      await page.goto(assets.origin + '/' + spec.entry.split('/').map(encodeURIComponent).join('/'), {waitUntil: 'networkidle0', timeout: 30000});
      await page.waitForFunction(() => window.clip && typeof window.clip.renderAt === 'function', {timeout: 10000});
      await page.evaluate(async () => {
        if (!window.clip.ready || typeof window.clip.ready.then !== 'function') throw Error('clip.ready must be a Promise');
        await Promise.race([window.clip.ready, new Promise((_, reject) => setTimeout(() => reject(Error('clip.ready timed out')), 30000))]);
        await document.fonts.ready;
        await Promise.all([...document.images].filter(img => img.currentSrc || img.getAttribute('src')).map(img => img.decode()));
      });
      const contract = await page.evaluate(() => ({width: clip.width, height: clip.height, durationSeconds: clip.durationSeconds}));
      if (contract.width !== spec.width || contract.height !== spec.height || !(contract.durationSeconds > 0)) {
        throw Error('clip width/height must match the requested canvas; durationSeconds must be positive. Regenerate the clip for a changed canvas.');
      }
      return {context, page, contract};
    } catch (err) {
      await context.close().catch(() => {});
      throw err;
    }
  };

  const makeDraw = (page, contract, duration, pageErrors) => async time => {
    ensureNotCancelled();
    const td0 = performance.now();
    // Preserve authored pacing if the narration length was changed after design.
    await page.evaluate(async t => {
      await Promise.race([window.clip.renderAt(t), new Promise((_, reject) => setTimeout(() => reject(Error('clip.renderAt timed out')), 10000))]);
    }, time * contract.durationSeconds / duration);
    timings.drawMs += performance.now() - td0;
    if (pageErrors.length) throw Error(pageErrors.join('\n'));
  };

  const runCheckPhase = async (checkTimes, checkDest, checkReportPath, duration, count) => {
    const tc0 = performance.now();
    const checkErrors = [];
    const checkReport = {
      success: false,
      width: spec.width,
      height: spec.height,
      fps: spec.fps,
      frames: 0,
      fastPng,
      browserMode: report.browserMode,
      gpu: report.gpu,
      fallbackReason: report.fallbackReason,
      browser: report.browser,
      errors: checkErrors,
    };
    const {context, page, contract} = await openIsolatedScene(checkErrors);
    try {
      checkReport.authoredDuration = contract.durationSeconds;
      report.authoredDuration = contract.durationSeconds;
      if (spec.strictDuration && Math.abs(contract.durationSeconds - duration) > 0.5 / spec.fps) {
        throw Error('Custom HTML duration does not match its scene.');
      }
      status('checking', 0, checkTimes.length);
      if (checkDest) fs.mkdirSync(checkDest, {recursive: true});
      const draw = makeDraw(page, contract, duration, checkErrors);
      for (let i = 0; i < checkTimes.length; i++) {
        ensureNotCancelled();
        await draw(checkTimes[i]);
        const issues = await page.evaluate(captionZone => {
          const found = [];
          const segRoot = document.getElementById('segment-root');
          if (captionZone && !segRoot) return ['Missing #segment-root'];
          if (document.documentElement.scrollWidth > innerWidth || document.documentElement.scrollHeight > innerHeight) found.push('Canvas overflow');
          const wrapper = document.getElementById('content-wrapper');
          if (captionZone && !wrapper) found.push('Missing #content-wrapper');
          for (const el of (captionZone && wrapper ? [wrapper, ...wrapper.querySelectorAll('*')] : [])) {
            const s = getComputedStyle(el), r = el.getBoundingClientRect();
            if (s.display === 'none' || s.visibility === 'hidden' || +s.opacity === 0 || !r.width || !r.height) continue;
            if (r.left < -.5 || r.top < -.5 || r.right > innerWidth + .5 || r.bottom > innerHeight * .8 + .5) {
              found.push(`Foreground outside caption-safe canvas: ${el.id || el.tagName}`);
            }
          }
          return found;
        }, spec.captionZone);
        if (issues.length) throw Error(issues.join('\n'));

        const ts0 = performance.now();
        const bytes = await page.screenshot(screenshotOpts);
        timings.screenshotMs += performance.now() - ts0;

        await draw((count - 1) / spec.fps);
        await draw(checkTimes[i]);
        const ts1 = performance.now();
        const again = await page.screenshot(screenshotOpts);
        timings.screenshotMs += performance.now() - ts1;

        if (!Buffer.from(bytes).equals(Buffer.from(again))) {
          // GPU video scaling may vary by a few levels at isolated edge pixels.
          // Reject changed content while tolerating bounded rasterization noise.
          const difference = await page.evaluate(async pngs => {
            const pixels = await Promise.all(pngs.map(async value => {
              const bitmap = await createImageBitmap(await (await fetch('data:image/png;base64,' + value)).blob());
              const canvas = new OffscreenCanvas(bitmap.width, bitmap.height);
              const ctx = canvas.getContext('2d', {willReadFrequently: true});
              ctx.drawImage(bitmap, 0, 0);
              const data = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
              bitmap.close();
              return data;
            }));
            let max = 0, changed = 0;
            for (let j = 0; j < pixels[0].length; j += 4) {
              let delta = 0;
              for (let c = 0; c < 4; c++) delta = Math.max(delta, Math.abs(pixels[0][j + c] - pixels[1][j + c]));
              max = Math.max(max, delta);
              if (delta > 2) changed++;
            }
            return {max, changed, total: pixels[0].length / 4};
          }, [Buffer.from(bytes).toString('base64'), Buffer.from(again).toString('base64')]);
          if (difference.max > 12 || difference.changed > Math.max(1, Math.ceil(difference.total * .0001))) {
            const diagDir = checkDest || path.join(root, 'snapshots');
            try {
              fs.mkdirSync(diagDir, {recursive: true});
              const prefix = spec.entry === 'index.html' ? '' : `${spec.entry.replace(/\//g, '_')}.`;
              fs.writeFileSync(path.join(diagDir, `${prefix}nonrepeatable-before.png`), bytes);
              fs.writeFileSync(path.join(diagDir, `${prefix}nonrepeatable-after.png`), again);
            } catch {}
            throw Error(`Non-repeatable frame at ${checkTimes[i]}s (${JSON.stringify(difference)})`);
          }
          checkReport.rasterNoiseTolerance = {maxChannelDelta: 12, maxChangedFraction: .0001};
          report.rasterNoiseTolerance = checkReport.rasterNoiseTolerance;
        }
        if (checkDest) {
          const tw0 = performance.now();
          fs.writeFileSync(path.join(checkDest, `frame-${String(i).padStart(6, '0')}.png`), bytes);
          timings.writeMs += performance.now() - tw0;
        }
        checkReport.frames++;
        if (i === 0 || (i + 1) % 30 === 0 || i === checkTimes.length - 1) {
          status('checking', i + 1, checkTimes.length);
        }
      }
      checkReport.success = true;
      checkReport.durationSeconds = duration;
      timings.checkMs = +(performance.now() - tc0).toFixed(1);
      checkReport.checkMs = timings.checkMs;
      if (checkReportPath) writeJsonAtomic(checkReportPath, checkReport);
      return checkReport;
    } catch (err) {
      checkErrors.push(String(err));
      timings.checkMs = +(performance.now() - tc0).toFixed(1);
      checkReport.checkMs = timings.checkMs;
      if (checkReportPath) {
        try { writeJsonAtomic(checkReportPath, checkReport); } catch {}
      }
      throw err;
    } finally {
      await context.close().catch(() => {});
    }
  };

  try {
    status('starting');
    const tLaunch0 = performance.now();
    const {launchBrowser} = require('./browser.cjs');
    const launched = await launchBrowser(puppeteer, spec.browser, spec.browserMode);
    browser = launched.browser;
    report.browserMode = launched.mode;
    report.gpu = launched.gpu;
    report.fallbackReason = launched.fallbackReason;
    report.browser = await browser.version();
    assets = await openAssets(root);
    timings.launchMs = +(performance.now() - tLaunch0).toFixed(1);

    console.log('Browser GPU: ' + report.gpu);
    if (/SwiftShader|llvmpipe|software/i.test(report.gpu)) {
      console.log('Browser hardware GPU unavailable; software fallback: ' + report.gpu);
    }

    const duration = spec.duration;
    const count = Math.ceil(duration * spec.fps - 1e-9);

    if (spec.mode === 'check') {
      const checkTimes = spec.times;
      const checkReport = await runCheckPhase(checkTimes, spec.destination, null, duration, count);
      report.frames = checkReport.frames;
      report.authoredDuration = checkReport.authoredDuration;
      report.durationSeconds = duration;
      report.success = true;
      status('checked', checkTimes.length, checkTimes.length);
    } else {
      if (spec.mode === 'check_and_render') {
        const checkTimes = spec.checkTimes || spec.times;
        await runCheckPhase(checkTimes, spec.checkDestination || null, spec.checkReport || null, duration, count);
        // Keep check phase timing inside checkMs so drawMs/screenshotMs/writeMs reflect render phase cleanly.
        timings.drawMs = 0;
        timings.screenshotMs = 0;
        timings.writeMs = 0;
      }
      ensureNotCancelled();
      // Reset dependency tracker right before opening the fresh isolated render page so ONLY
      // resources loaded during the full 0..count-1 render (never check) are recorded.
      assets.resetDependencies();
      const tInit0 = performance.now();
      const {context, page, contract} = await openIsolatedScene(errors);
      timings.renderInitMs = +(performance.now() - tInit0).toFixed(1);
      try {
        report.authoredDuration = contract.durationSeconds;
        const isRender = spec.mode === 'render' || spec.mode === 'check_and_render';
        const times = isRender ? Array.from({length: count}, (_, i) => i / spec.fps) : spec.times;
        status(isRender ? 'capture' : 'checking', 0, times.length);
        fs.mkdirSync(spec.destination, {recursive: true});
        const draw = makeDraw(page, contract, duration, errors);
        for (let i = 0; i < times.length; i++) {
          ensureNotCancelled();
          await draw(times[i]);
          const ts0 = performance.now();
          const bytes = await page.screenshot(screenshotOpts);
          timings.screenshotMs += performance.now() - ts0;
          const tw0 = performance.now();
          fs.writeFileSync(path.join(spec.destination, `frame-${String(i).padStart(6, '0')}.png`), bytes);
          timings.writeMs += performance.now() - tw0;
          report.frames++;
          if (i === 0 || (i + 1) % 30 === 0 || i === times.length - 1) {
            status(isRender ? 'capture' : 'checking', i + 1, times.length);
            if (isRender) console.log(`Captured ${i + 1}/${times.length} frames`);
          }
        }
        if (isRender) {
          report.dependencies = assets.getDependencies();
        }
        report.success = true;
        report.durationSeconds = duration;
        status(isRender ? 'encoding' : 'checked', times.length, times.length);
      } finally {
        await context.close().catch(() => {});
      }
    }
  } catch (err) {
    status(cancelled ? 'cancelled' : 'failed');
    errors.push(String(err));
    process.exitCode = cancelled ? (cancelSignal === 'SIGINT' ? 130 : 143) : 1;
  } finally {
    timings.drawMs = +timings.drawMs.toFixed(1);
    timings.screenshotMs = +timings.screenshotMs.toFixed(1);
    timings.writeMs = +timings.writeMs.toFixed(1);
    timings.totalMs = +(performance.now() - startedAt).toFixed(1);
    if (browser) await browser.close().catch(() => {});
    if (assets) await assets.close().catch(() => {});
    try {
      writeJsonAtomic(spec.report, report);
    } catch (writeErr) {
      errors.push(String(writeErr));
    }
    if (errors.length) console.error(errors.join('\n'));
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
