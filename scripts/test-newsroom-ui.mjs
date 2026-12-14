// Local integration smoke test. Requires npm run stage and npm run build. No network feeds or API keys.
import { spawn, spawnSync } from "node:child_process";
import { createInterface } from "node:readline";
import { createRequire } from "node:module";
import { randomBytes } from "node:crypto";
import { mkdtempSync } from "node:fs";
import { resolve, join } from "node:path";
import { once } from "node:events";
import assert from "node:assert/strict";
import { preview } from "vite";
import { stagedRuntime } from "./python.mjs";

const root=process.cwd(), {python,env,engine}=stagedRuntime(root);
const data=mkdtempSync(resolve("build","news-ui-"));
const token=randomBytes(32).toString("hex");
const puppeteer=createRequire(import.meta.url)(join(env.AIGC_MOTION_MODULES,"puppeteer-core"));
const fixture=spawnSync(python,["-c",String.raw`
import sys, time
from pathlib import Path
sys.path.insert(0,'backend')
from media_catalog import Store
from news_sources import FEEDS
store=Store(Path(sys.argv[1]))
item=dict(title="北港新线通车，通勤时间会缩短吗？",summary="测试用虚构事件。北港公布了试运行安排。",host="example.org",
          id="local",revision="s1",published=time.time(),url="https://example.org/news")
store.save("feeds",FEEDS[0],dict(items=[item],last=time.time()))
`,data],{env});
assert.equal(fixture.status,0,fixture.stderr?.toString());
const start=String.raw`
import sys
sys.path[:0]=['backend','backend/tests']
import youtube_search, server, clip_suggestions
from test_youtube import fixtures
youtube_search.request_api=fixtures
set_keys = server.Studio.set_credentials
def with_fixture(self,keys):
    set_keys(self,{**keys,"GOOGLE_CLOUD_API_KEY":"offline-fixture"})
server.Studio.set_credentials=with_fixture
def fake_infer(secret, model, narration, frames):
    assert secret == "offline-fixture" and len(frames)==5 and all(f.startswith(b"\xff\xd8") for f in frames)
    return [{"frame":3, "reason":"测试帧"}]
clip_suggestions.infer=fake_infer
server.main()
`;
const service=spawn(python,["-u","-c",start,"--engine",engine,"--data",data,"--workspace",join(data,"projects")],
  {env:{...env,STUDIO_TOKEN:token,YOUTUBE_API_KEY:"offline-fixture"},stdio:["pipe","pipe","inherit"]});
let browser,web;
try {
  const [line]=await once(createInterface({input:service.stdout}),"line");
  const port=JSON.parse(line).port;
  web=await preview({configFile:false,preview:{host:"127.0.0.1",port:0,proxy:{"/api":{
    target:"http://127.0.0.1:"+port,headers:{Authorization:"Bearer "+token}
  }}}});
  browser=await puppeteer.launch({executablePath:env.AIGC_BROWSER_PATH,headless:true,pipe:true});
  const page=await browser.newPage();
  await page.setRequestInterception(true);
  page.on("request",req=>{
    const host = new URL(req.url()).hostname;
    if(host==="www.youtube-nocookie.com")return req.respond({contentType:"text/html",body:"Offline player fixture"});
    if(host==="i.ytimg.com")return req.respond({contentType:"image/svg+xml",
      body:'<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><rect width="100%" height="100%" fill="#314553"/><text x="90" y="95" fill="white">Offline fixture</text></svg>'});
    if(host && host!=="127.0.0.1")return req.abort();
    return req.continue();
  });
  const errors=[];
  page.on("pageerror",e=>errors.push(e.message));
  page.on("response",r=>{if(r.status()>=400)errors.push(r.status()+" "+new URL(r.url()).pathname);});
  await page.setViewport({width:1320,height:840});
  await page.evaluateOnNewDocument(()=>localStorage.setItem("studio-language","zh-CN"));
  await page.goto(web.resolvedUrls.local[0]);
  const click=async selector=>{await page.waitForSelector(selector,{visible:true,timeout:14000});await page.click(selector);};
  const capture=async name=>page.screenshot({path:resolve("build","news-"+name+".png")});
  try {
    await click(".desk-tab:nth-child(2)");
    await click(".desk-sidebar button:nth-child(4)");
    await click(".desk-wide .desk-check input");
    await click(".desk-wide .primary:not(:disabled)");
    await page.waitForSelector(".yt-search");
    await click(".yt-search summary");
    await page.select(".yt-search details select:first-of-type","7");
    await click(".yt-search details input[type=checkbox]");
    await click(".yt-search details .button");
    await page.waitForFunction(()=>document.querySelector(".yt-search details .button").innerText.includes("已保存"));
    await click(".desk-tab");
    await page.waitForSelector(".desk-inspector textarea");
    await click(".desk-inspector .desk-check:last-of-type input:not(:disabled)");
    await capture("topics");
    await click(".desk-inspector .button.primary");
    await page.waitForSelector(".brief-panel",{visible:true});
    await click(".brief-panel summary");
    await capture("brief");
    await click(".desk-tab:nth-child(2)");
    await click(".desk-sidebar button:nth-child(3)");
    await page.type(".desk-wide textarea","地铁首班车已出发");
    await page.type(".desk-wide label input","北港交通 · 12月14日");
    await click(".desk-wide .primary");
    await page.waitForSelector(".desk-poster");
    await page.waitForFunction(()=>document.querySelector(".desk-poster")?.naturalWidth>0);
    await capture("media");
    await page.select(".desk-review select","approved");
    assert.equal(await page.$eval(".desk-review .button", el=>el.disabled),true);
    await page.type(".desk-review textarea","自制资料卡");
    await click(".desk-review .button");
    await page.waitForFunction(()=>!document.querySelector(".desk-review")?.open);
    const api=async (route,body)=>{
      const res=await fetch("http://127.0.0.1:"+port+"/api"+route,{
        method:body?"POST":"GET",headers:{Authorization:"Bearer "+token,"Content-Type":"application/json"},
        body:body?JSON.stringify(body):undefined
      });
      const json=await res.json();
      assert.ok(res.ok,json.error);
      return json;
    };
    const project="/projects/"+encodeURIComponent((await api("/projects"))[0].id);
    await api(project+"/save",{kind:"script",expected_hash:"",value:{segments:[
      {index:1,content:"测试铁路",visualizer:"image",estimated_duration:4},
      {index:2,content:"地铁首班车已出发",visualizer:"image",estimated_duration:5}
    ]}});
    const path=(await api(project)).path;
    const video=join(data,"original.mp4");
    for (const args of [
      ["-f","lavfi","-i","testsrc2=size=320x180:rate=30:duration=5","-c:v","libx264","-threads","2",video],
      ["-f","lavfi","-i","sine=duration=1",join(path,"voice","voice_1.wav")]
    ]) {
      const generated=spawnSync(env.AIGC_FFMPEG_PATH,["-v","error",...args],{env});
      assert.equal(generated.status,0,generated.stderr?.toString());
    }
    await page.reload();
    await page.waitForFunction(()=>Array.from(document.querySelectorAll(".project-workspace button"))
      .some(button=>button.innerText.trim()==="智能素材库" && !button.disabled));
    await page.evaluate(()=>Array.from(document.querySelectorAll(".project-workspace button"))
      .find(button=>button.innerText.trim()==="智能素材库").click());
    await page.waitForSelector(".desk-sidebar select");
    await page.select(".desk-sidebar select","2");
    await page.waitForSelector(".desk-inspector .button.primary");
    await capture("apply");
    await click(".desk-inspector .button.primary");
    await page.waitForSelector(".desk-surface",{hidden:true,timeout:12000});
    const result=await api(project);
    assert.equal(result.segments[1].binding.role,"card");
    assert.ok(!result.segments[0].binding);
    const stale=await fetch("http://127.0.0.1:"+port+"/api"+project+"/release-media", {
      method:"POST",headers:{Authorization:"Bearer "+token,"Content-Type":"application/json"},
      body:JSON.stringify({index:2,revision:"stale"}),
    });
    assert.equal(stale.status,409);
    assert.ok((await api(project)).segments[1].binding);
    await page.evaluate(()=>Array.from(document.querySelectorAll(".project-workspace button"))
      .find(button=>button.innerText.trim()==="智能素材库").click());
    await page.waitForSelector(".desk-sidebar select");
    await page.select(".desk-sidebar select","1");
    await click(".desk-sidebar button:nth-child(4)");
    await click(".yt-results .desk-tile");
    assert.equal(await page.$eval(".yt-search details select:first-of-type",el=>el.value),"7");
    assert.equal(await page.$eval(".yt-search details input[type=checkbox]",el=>el.checked),true);
    await page.waitForSelector(".yt-clip");
    await page.$eval(".yt-clip input",el=>el.select());
    await page.keyboard.type("2");
    await click(".yt-clip .primary");
    await page.waitForSelector(".yt-player");
    assert.match(await page.$eval(".yt-player",el=>el.src),/embed\/demoVideo01.*start=2&end=3/);
    await capture("youtube");
    await click(".yt-clip .desk-row:last-of-type .button");
    await page.waitForSelector(".yt-clip [role=status]");
    await click(".desk-sidebar button:first-child");
    await page.waitForSelector(".yt-clip",{hidden:true});
    await click(".desk-sidebar button:nth-child(4)");
    await click(".yt-results .desk-tile");
    await page.waitForFunction(()=>document.querySelector(".yt-clip input")?.value==="0");
    await click(".yt-link + button");
    await page.waitForFunction(()=>document.querySelector(".yt-clip input").value==="2");
    const file=await page.$(".yt-clip input[type=file]");
    await file.uploadFile(video);
    await page.waitForSelector(".desk-range input");
    assert.equal(await page.$eval(".desk-range input",el=>el.value),"2");
    assert.equal(await page.$eval(".desk-inspector .primary",el=>el.disabled),true);
    await page.select(".desk-review select","approved");
    await page.type(".desk-review textarea","自制视频样例");
    await click(".desk-review .button");
    await click(".yt-shots summary");
    assert.equal(await page.$eval(".yt-shots .button",el=>el.disabled),true);
    await click(".yt-shots input[type=checkbox]");
    await click(".yt-shots .button:not(:disabled)");
    await click(".yt-shots article .button");
    assert.equal(await page.$eval(".desk-range input",el=>el.value),"2");
    await click(".desk-inspector .button.primary:not(:disabled)");
    await page.waitForSelector(".desk-surface",{hidden:true,timeout:18000});
    const bound=await api(project);
    assert.equal(bound.segments[0].binding.in_ms,2000);
    assert.equal(bound.segments[0].binding.out_ms,3000);
    assert.equal(bound.segments[0].binding.url,"https://www.youtube.com/watch?v=demoVideo01");
    assert.equal(bound.segments[1].binding.role,"card");
    assert.deepEqual(errors,[]);
    console.log("Topics, YouTube search, preview bounds, original import and independent segment bindings passed");
  } catch(e) {
    await capture("failure");
    console.error(errors,await page.evaluate(()=>document.body.innerText.slice(0,600)));
    throw e;
  }
} finally {
  await browser?.close();
  web?.httpServer.close();
  service.stdin.end("shutdown\n");
}
